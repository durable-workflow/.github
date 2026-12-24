package worker

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/transport"
)

const (
	workerSessionsCapability = "worker_sessions"
	// defaultWorkerSessions is Native's max_concurrent_worker_sessions when
	// a registration sends none.
	defaultWorkerSessions = 10
	// workerSessionRenewalCheck is how often the worker looks for session
	// leases that are half spent.
	workerSessionRenewalCheck = time.Second
)

// ErrWorkerSessionLost is the activity context cause, with
// ErrActivityWorkerLost, when the Server stops an activity because its
// worker session is no longer held by this worker: it was closed, its TTL
// passed, or another worker took it over.
var ErrWorkerSessionLost = errors.New("activity worker session lost")

var errWorkerSessionsNotNegotiated = errors.New("activities in a worker session need worker.Config.WorkerSessions on the workflow worker, and a Server that supports worker sessions")

// ErrNoWorkerSession is returned by CloseWorkerSession outside an activity
// that runs in a worker session this worker holds.
var ErrNoWorkerSession = errors.New("activity does not run in a held worker session")

// workerSessionReasons are the refusals Native gives an attempt whose
// session this worker no longer holds.
var workerSessionReasons = map[string]bool{
	"worker_session_unavailable": true, "session_not_active": true,
	"session_owner_mismatch": true, "session_not_found": true,
}

// reservedCapabilities are the protocol capability names a worker declares
// for itself. A session capability cannot reuse one.
var reservedCapabilities = []string{
	"local_activities", workerSessionsCapability, "sticky_execution", stickySuffixCapability,
	"cooperative_cancellation", "query_tasks", "workflow_updates", "update_validation_tasks",
	"condition_wait_update_settlement", "workflow_entry_arguments_validation", "lease_registration_token",
	"timeout_cleanup", protectedQueryCapability, protectedUpdateCapability, protectedSignalCapability,
	activityDeliveryCapability,
}

func validSessionCapability(capability string) bool {
	if !names.Valid(capability) || capability != names.TrimWire(capability) {
		return false
	}
	for _, reserved := range reservedCapabilities {
		if capability == reserved {
			return false
		}
	}
	for _, prefix := range []string{"prepared_local_", "cancellation_scope", "avro_json_", "worker_session", "activity_", "sdk_", "workflow_"} {
		if strings.HasPrefix(capability, prefix) {
			return false
		}
	}
	return true
}

// claimedWorkerSession is the session view an activity claim carries. An
// unreadable TTL leaves it unknown rather than refusing the claim.
type claimedWorkerSession struct {
	ID           string `json:"session_id"`
	Status       string `json:"status"`
	LeaseOwner   string `json:"lease_owner"`
	LeaseSeconds int64  `json:"lease_seconds"`
	TTLExpires   string `json:"ttl_expires_at"`
}

// workerSessions are the sessions this registration holds. The worker
// renews each one's lease at half its length while it holds it.
type workerSessions struct {
	limit int
	mu    sync.Mutex
	held  map[string]*heldWorkerSession
}

type heldWorkerSession struct {
	id      string
	lease   time.Duration
	renewed time.Time
	ttl     time.Time
	running int
	closing bool
	ended   bool
}

func newWorkerSessions(limit int) *workerSessions {
	return &workerSessions{limit: limit, held: map[string]*heldWorkerSession{}}
}

// begin records that an admitted activity runs in its session. The Server
// renewed the session's lease when it admitted the activity.
func (sessions *workerSessions) begin(view *claimedWorkerSession, workerID string) *heldWorkerSession {
	if sessions == nil || view == nil || view.ID == "" || view.Status != "active" || view.LeaseOwner != workerID {
		return nil
	}
	lease := time.Duration(view.LeaseSeconds) * time.Second
	if lease <= 0 {
		lease = time.Duration(defaultWorkerSessionLeaseSeconds) * time.Second
	}
	sessions.mu.Lock()
	defer sessions.mu.Unlock()
	held := sessions.held[view.ID]
	if held == nil || held.ended {
		held = &heldWorkerSession{id: view.ID}
		sessions.held[view.ID] = held
	}
	ttl, _ := time.Parse(time.RFC3339Nano, view.TTLExpires)
	held.lease, held.renewed, held.ttl = lease, time.Now(), ttl
	held.running++
	return held
}

// end records that an activity's outcome was reported, and reports whether
// the session should now be closed.
func (sessions *workerSessions) end(held *heldWorkerSession) bool {
	sessions.mu.Lock()
	defer sessions.mu.Unlock()
	held.running--
	return held.closing && held.running == 0 && !held.ended
}

func (sessions *workerSessions) requestClose(held *heldWorkerSession) error {
	sessions.mu.Lock()
	defer sessions.mu.Unlock()
	if held.ended {
		return ErrNoWorkerSession
	}
	held.closing = true
	return nil
}

func (sessions *workerSessions) drop(held *heldWorkerSession) {
	sessions.mu.Lock()
	defer sessions.mu.Unlock()
	held.ended = true
	if sessions.held[held.id] == held {
		delete(sessions.held, held.id)
	}
}

// available is the session slots the worker heartbeat reports.
func (sessions *workerSessions) available() int {
	sessions.mu.Lock()
	defer sessions.mu.Unlock()
	return max(0, sessions.limit-len(sessions.held))
}

// sessionRenewal is a held session that is due, with its lease.
type sessionRenewal struct {
	held  *heldWorkerSession
	lease time.Duration
}

// due lists the sessions whose leases are half spent.
func (sessions *workerSessions) due(now time.Time) []sessionRenewal {
	sessions.mu.Lock()
	defer sessions.mu.Unlock()
	var due []sessionRenewal
	for id, held := range sessions.held {
		if !held.ttl.IsZero() && !now.Before(held.ttl) {
			// The session's TTL has passed: Native ends it.
			held.ended = true
			delete(sessions.held, id)
			continue
		}
		if now.Sub(held.renewed) >= held.lease/2 {
			due = append(due, sessionRenewal{held: held, lease: held.lease})
		}
	}
	return due
}

func (sessions *workerSessions) ended(held *heldWorkerSession) bool {
	sessions.mu.Lock()
	defer sessions.mu.Unlock()
	return held.ended
}

func (sessions *workerSessions) all() []*heldWorkerSession {
	sessions.mu.Lock()
	defer sessions.mu.Unlock()
	all := make([]*heldWorkerSession, 0, len(sessions.held))
	for _, held := range sessions.held {
		all = append(all, held)
	}
	return all
}

const defaultWorkerSessionLeaseSeconds = 120

type workerSessionKey struct{}

type activityWorkerSession struct {
	sessions *workerSessions
	held     *heldWorkerSession
}

// CloseWorkerSession closes the worker session the calling activity runs
// in. Call it from an activity callback, usually in the last activity a
// workflow runs in the session. The worker closes the session when the
// callback returns, before it reports the activity's outcome, or, when
// other activities run in the session, when the last of them returns. A
// closed session ID can't be used again: later activities in it are never
// started.
//
// It returns ErrNoWorkerSession when the activity runs outside a session,
// or on a worker without Config.WorkerSessions. The close itself happens
// after the callback returns, so its failure is logged, not returned.
func CloseWorkerSession(ctx context.Context) error {
	session, ok := ctx.Value(workerSessionKey{}).(activityWorkerSession)
	if !ok {
		return ErrNoWorkerSession
	}
	return session.sessions.requestClose(session.held)
}

// beginSessionActivity tracks the claim's session and returns the context
// and the function to call once the callback has returned. The function
// closes the session when an activity asked for it and no other activity
// runs in it. Later calls do nothing.
func (r *Registration) beginSessionActivity(ctx context.Context, claim *activityClaim) (context.Context, func()) {
	held := r.sessions.begin(claim.WorkerSession, r.workerID)
	if held == nil {
		return ctx, func() {}
	}
	ctx = context.WithValue(ctx, workerSessionKey{}, activityWorkerSession{sessions: r.sessions, held: held})
	var once sync.Once
	return ctx, func() {
		once.Do(func() {
			if r.sessions.end(held) {
				closeContext, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
				defer cancel()
				r.closeHeldSession(closeContext, held, "closed_by_activity")
			}
		})
	}
}

// workerSessionRequest is the body of a session heartbeat or close.
type workerSessionRequest struct {
	WorkerID          string `json:"worker_id"`
	LeaseSeconds      int64  `json:"lease_seconds,omitempty"`
	Reason            string `json:"reason,omitempty"`
	RegistrationToken string `json:"registration_token"`
}

type workerSessionReceipt struct {
	Admitted bool   `json:"admitted"`
	Outcome  string `json:"outcome"`
	Session  struct {
		ID         string `json:"session_id"`
		Status     string `json:"status"`
		LeaseOwner string `json:"lease_owner"`
	} `json:"session"`
}

func (r *Registration) workerSessionPath(id string) string {
	return "/api/worker/sessions/" + url.PathEscape(id)
}

// renewWorkerSession renews one held session's lease. A refusal means the
// worker no longer holds the session.
func (r *Registration) renewWorkerSession(ctx context.Context, held *heldWorkerSession) error {
	const operation = "renew worker session"
	started := time.Now()
	r.sessions.mu.Lock()
	lease := held.lease
	r.sessions.mu.Unlock()
	request := workerSessionRequest{WorkerID: r.workerID, LeaseSeconds: int64(lease / time.Second), RegistrationToken: r.token}
	var receipt workerSessionReceipt
	err := r.http.Request(ctx, operation, http.MethodPost, r.workerSessionPath(held.id)+"/heartbeat", protocolHeader, protocolVersion, request, &receipt)
	if err == nil && (!receipt.Admitted || receipt.Outcome != "heartbeat_recorded" || receipt.Session.ID != held.id ||
		receipt.Session.Status != "active" || receipt.Session.LeaseOwner != r.workerID) {
		err = &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_worker_session_receipt"}
	}
	var refused *transport.Error
	switch {
	case err == nil:
		r.sessions.mu.Lock()
		held.renewed = started
		r.sessions.mu.Unlock()
	case errors.As(err, &refused) && (refused.Code == "invalid_worker_session_receipt" ||
		refused.StatusCode >= 400 && refused.StatusCode < 500 && refused.StatusCode != http.StatusTooManyRequests && !r.ridesOut(refused)):
		r.sessions.drop(held)
		r.logger.WarnContext(ctx, "Go worker no longer holds a worker session",
			append([]any{"worker_id", r.workerID, "worker_session_id", held.id}, failureAttrs(err)...)...)
	}
	return err
}

// closeHeldSession closes a session this worker holds. Native refuses a
// session another worker holds; either way this worker no longer holds it.
func (r *Registration) closeHeldSession(ctx context.Context, held *heldWorkerSession, reason string) {
	const operation = "close worker session"
	request := workerSessionRequest{WorkerID: r.workerID, Reason: reason, RegistrationToken: r.token}
	var receipt workerSessionReceipt
	err := r.http.Request(ctx, operation, http.MethodDelete, r.workerSessionPath(held.id), protocolHeader, protocolVersion, request, &receipt)
	if err == nil && (!receipt.Admitted || (receipt.Outcome != "closed" && receipt.Outcome != "already_closed") || receipt.Session.ID != held.id) {
		err = &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_worker_session_receipt"}
	}
	r.sessions.drop(held)
	if err != nil {
		r.logger.WarnContext(ctx, "Go worker could not close a worker session",
			append([]any{"worker_id", r.workerID, "worker_session_id", held.id}, failureAttrs(err)...)...)
	}
}

// runWorkerSessionRenewals renews held sessions until ctx ends.
func (r *Registration) runWorkerSessionRenewals(ctx context.Context) {
	ticker := time.NewTicker(workerSessionRenewalCheck)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-ticker.C:
			for _, renewal := range r.sessions.due(now) {
				request, cancel := context.WithTimeout(ctx, max(time.Second, renewal.lease/4))
				err := r.renewWorkerSession(request, renewal.held)
				cancel()
				if ctx.Err() != nil {
					return
				}
				if err != nil && !r.sessions.ended(renewal.held) {
					// The worker still holds the session, and the next check
					// retries.
					r.logger.WarnContext(ctx, "Go worker session renewal failed",
						append([]any{"worker_id", r.workerID, "worker_session_id", renewal.held.id}, failureAttrs(err)...)...)
				}
			}
		}
	}
}

// closeWorkerSessions closes every session the worker holds, as Native asks
// of a planned shutdown. It runs after the worker's activities drain.
func (r *Registration) closeWorkerSessions(ctx context.Context) {
	if r.sessions == nil {
		return
	}
	for _, held := range r.sessions.all() {
		r.closeHeldSession(ctx, held, "worker_shutdown")
	}
}

func sessionStopCause(reason string) error {
	return fmt.Errorf("%w: %w: %s", ErrActivityWorkerLost, ErrWorkerSessionLost, reason)
}
