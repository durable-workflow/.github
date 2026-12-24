package worker

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/transport"
)

// preparedClaimLimit bounds the prepared local calls of one workflow task.
const preparedClaimLimit = 256

// errPreparedReleased ends a task whose claim Native released when it
// scheduled a local activity's retry. The retry's own task continues the
// run, so the worker reports nothing.
var errPreparedReleased = errors.New("the Server released the workflow task claim to retry a local activity")

// errPreparedWaiting ends a task whose local activity retry is not due yet.
// The retry's own task wakes the run.
var errPreparedWaiting = errors.New("a local activity retry is not due yet")

// preparedReceipt is the answer of the prepare route.
type preparedReceipt struct {
	Prepared      bool   `json:"prepared"`
	Reason        string `json:"reason"`
	ExecutionID   string `json:"activity_execution_id"`
	AttemptID     string `json:"activity_attempt_id"`
	AttemptNumber int    `json:"attempt_number"`
	TaskID        string `json:"workflow_task_id"`
}

// preparedControl is the answer of an attempt's control and heartbeat
// routes.
type preparedControl struct {
	Active        bool      `json:"active"`
	Reason        string    `json:"reason"`
	Fenced        bool      `json:"fenced"`
	WorkflowLease time.Time `json:"workflow_lease_expires_at"`
	Scope         *struct {
		RequestID string `json:"request_id"`
	} `json:"cancellation_scope"`
	Request *struct {
		RequestID string `json:"request_id"`
	} `json:"cancellation_request"`
}

// preparedOutcome is the answer of an attempt's outcome route.
type preparedOutcome struct {
	Recorded  bool   `json:"recorded"`
	Reason    string `json:"reason"`
	EventType string `json:"event_type"`
	Released  bool   `json:"claim_released"`
}

type preparedCheckpointReceipt struct {
	Checkpointed bool   `json:"checkpointed"`
	TaskID       string `json:"task_id"`
	Start        int    `json:"start_sequence"`
	Refresh      string `json:"history_refresh_page_token"`
	Members      []struct {
		Sequence    int    `json:"sequence"`
		ExecutionID string `json:"activity_execution_id"`
	} `json:"local_activities"`
}

// preparedAttemptState is where an admitted attempt is.
type preparedAttemptState int

const (
	// attemptRunning: the callback runs.
	attemptRunning preparedAttemptState = iota
	// attemptReturned: the callback returned and its outcome waits.
	attemptReturned
	// attemptStopping: a cancellation fenced the attempt, and the worker
	// waits for the callback to return before it acknowledges the stop.
	attemptStopping
	// attemptSettled: the outcome or stop is recorded, or the callback
	// was left behind under try_cancel.
	attemptSettled
)

// preparedAttempt is one admitted attempt and its callback.
type preparedAttempt struct {
	call    preparedCall
	receipt preparedReceipt
	route   string
	cancel  context.CancelCauseFunc
	state   preparedAttemptState
	// report is the outcome to record once the callback returned.
	report map[string]any
	// stopRequest is the cancellation request whose stop the worker
	// acknowledges once the callback returns.
	stopRequest string
}

type preparedSignal struct {
	attempt *preparedAttempt
	reply   preparedControl
	err     error
}

type preparedReturn struct {
	attempt *preparedAttempt
	result  []byte
	err     error
}

// runPrepared does the next step of a prepared local intent and returns
// the refreshed history.
func (r *Registration) runPrepared(ctx context.Context, path string, claim *workflowClaim, history workflowHistoryPage,
	intent *preparedIntent, local *localActivities,
) (workflowHistoryPage, error) {
	if local == nil {
		return workflowHistoryPage{}, errors.New("a local activity needs a worker with LocalActivities")
	}
	switch {
	case len(intent.checkpoint) != 0:
		return r.checkpointLocal(ctx, path, claim, history, "/local-activities/checkpoint", intent.start, intent.checkpoint, 0)
	case len(intent.group) != 0:
		return r.checkpointLocal(ctx, path, claim, history, "/local-activities/checkpoint-group", intent.groupStart, intent.group,
			countLocalMembers(intent.group))
	}
	for _, call := range intent.calls {
		if call.recover {
			return r.recoverLocal(ctx, path, claim, history, call, local)
		}
	}
	return r.runLocalAttempts(ctx, path, claim, history, intent.calls, local)
}

func countLocalMembers(commands []workflowCommand) int {
	count := 0
	for _, command := range commands {
		if command.Type == preparedLocalGroupCommand {
			count++
		}
	}
	return count
}

// checkpointLocal commits a turn's commands, or admits a Parallel group,
// under the claim.
func (r *Registration) checkpointLocal(ctx context.Context, path string, claim *workflowClaim, history workflowHistoryPage,
	route string, start int, commands []workflowCommand, members int,
) (workflowHistoryPage, error) {
	commands = append([]workflowCommand{}, commands...)
	if err := r.prepareWorkflowCommands(commands); err != nil {
		return workflowHistoryPage{}, err
	}
	if err := r.uploadWorkflowResults(ctx, claim, commands); err != nil {
		return workflowHistoryPage{}, err
	}
	kind := "local"
	if members != 0 {
		kind = "group"
	}
	body := struct {
		workflowFence
		ID       string            `json:"checkpoint_id"`
		Start    int               `json:"start_sequence"`
		Commands []workflowCommand `json:"commands"`
	}{claim.workflowFence, fmt.Sprintf("%s:%d:%s:%d", claim.TaskID, claim.Attempt, kind, start), start, commands}
	var receipt preparedCheckpointReceipt
	operation := "checkpoint local activity prefix"
	if members != 0 {
		operation = "admit local activity group"
	}
	if err := r.checkpoint(ctx, claim, operation, path+route, body, &receipt); err != nil {
		return workflowHistoryPage{}, err
	}
	if !receipt.Checkpointed || receipt.TaskID != claim.TaskID || receipt.Start != start || len(receipt.Members) != members {
		return workflowHistoryPage{}, fmt.Errorf("%s receipt does not match the request", operation)
	}
	return r.refreshPrepared(ctx, path, claim, history, receipt.Refresh)
}

func (r *Registration) refreshPrepared(ctx context.Context, path string, claim *workflowClaim, history workflowHistoryPage,
	token string,
) (workflowHistoryPage, error) {
	if token == "" {
		token = "MA=="
	}
	return r.refreshCancellationHistory(ctx, path, claim, history, token)
}

// recoverLocal records the end of an attempt that a lost claim left
// running. Native retries it when attempts remain.
func (r *Registration) recoverLocal(ctx context.Context, path string, claim *workflowClaim, history workflowHistoryPage,
	call preparedCall, local *localActivities,
) (workflowHistoryPage, error) {
	body := struct {
		workflowFence
		Sequence   int             `json:"sequence"`
		Descriptor workflowCommand `json:"descriptor"`
	}{claim.workflowFence, call.sequence, call.descriptor}
	for {
		var receipt struct {
			Recovered bool   `json:"recovered"`
			Released  bool   `json:"claim_released"`
			EventType string `json:"event_type"`
		}
		err := r.http.Request(ctx, "recover local activity", http.MethodPost, path+"/local-activities/recover",
			protocolHeader, protocolVersion, body, &receipt)
		var refusal *transport.Error
		if errors.As(err, &refusal) && refusal.Code == "local_activity_previous_attempt_live" {
			// The interrupted attempt's lease has not run out yet.
			if err := local.waitRenewing(2 * localLeaseRenewal); err != nil {
				return workflowHistoryPage{}, err
			}
			continue
		}
		if errors.As(err, &refusal) && refusal.Code == "local_activity_previous_attempt_unresolved" {
			// Native's deadline enforcement closed the attempt first. The
			// timeout it records opens the next workflow task.
			return workflowHistoryPage{}, errPreparedWaiting
		}
		if err != nil {
			return workflowHistoryPage{}, err
		}
		if !receipt.Recovered {
			return workflowHistoryPage{}, errors.New("local activity recovery receipt does not match the request")
		}
		if receipt.Released {
			return workflowHistoryPage{}, errPreparedReleased
		}
		return r.refreshPrepared(ctx, path, claim, history, "")
	}
}

// waitRenewing sleeps for delay and renews the workflow task's lease.
func (local *localActivities) waitRenewing(delay time.Duration) error {
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-timer.C:
	case <-local.ctx.Done():
		return errLocalClaimLost
	}
	if err := local.renew(); err != nil || !local.requested {
		return err
	}
	return errLocalClaimLost // a new claim delivers the cancellation
}

// prepareAttempt admits the next attempt of call.
func (r *Registration) prepareAttempt(ctx context.Context, path string, claim *workflowClaim, call preparedCall) (*preparedAttempt, error) {
	body := struct {
		workflowFence
		Sequence   int             `json:"sequence"`
		AttemptID  string          `json:"worker_attempt_id"`
		Descriptor workflowCommand `json:"descriptor"`
	}{claim.workflowFence, call.sequence, localAttemptID(claim.TaskID, claim.Attempt, call.sequence, call.attempt), call.descriptor}
	var receipt preparedReceipt
	if err := r.http.Request(ctx, "prepare local activity", http.MethodPost, path+"/local-activities/prepare",
		protocolHeader, protocolVersion, body, &receipt); err != nil {
		return nil, err
	}
	if !receipt.Prepared || receipt.AttemptID == "" || receipt.ExecutionID == "" || receipt.TaskID != claim.TaskID {
		return nil, errors.New("local activity preparation receipt does not match the request")
	}
	return &preparedAttempt{
		call: call, receipt: receipt, route: path + "/local-activities/" + url.PathEscape(receipt.AttemptID),
	}, nil
}

// runLocalAttempts admits the calls' next attempts, runs their callbacks
// together, and records their outcomes. A completion is recorded at once.
// A failure or timeout waits until no sibling runs, because Native releases
// the claim when it schedules a retry.
func (r *Registration) runLocalAttempts(ctx context.Context, path string, claim *workflowClaim, history workflowHistoryPage,
	calls []preparedCall, local *localActivities,
) (workflowHistoryPage, error) {
	var attempts []*preparedAttempt
	defer func() {
		for _, attempt := range attempts {
			if attempt.cancel != nil {
				attempt.cancel(errLocalAttemptClosed)
			}
		}
	}()
	waiting := false
	for _, call := range calls {
		attempt, err := r.prepareAttempt(ctx, path, claim, call)
		var refusal *transport.Error
		if errors.As(err, &refusal) && refusal.Code == "local_activity_retry_not_due" {
			waiting = true
			continue
		}
		if errors.As(err, &refusal) && refusal.Code == "cancellation_requested" {
			// The run's cancellation reaches it through a new claim.
			return workflowHistoryPage{}, errors.Join(errLocalClaimLost, err)
		}
		if err != nil {
			return workflowHistoryPage{}, err
		}
		attempts = append(attempts, attempt)
	}
	if len(attempts) == 0 {
		if waiting {
			return workflowHistoryPage{}, errPreparedWaiting
		}
		return workflowHistoryPage{}, errors.New("prepared local intent has no attempt to run")
	}
	signals := make(chan preparedSignal, 4*len(attempts))
	returns := make(chan preparedReturn, len(attempts))
	for _, attempt := range attempts {
		r.startPreparedCallback(ctx, claim, attempt, signals, returns)
	}
	supervisor := preparedSupervisor{
		r: r, ctx: ctx, claim: claim, local: local, attempts: attempts,
	}
	renewal := time.NewTicker(localLeaseRenewal)
	defer renewal.Stop()
	for !supervisor.done() {
		select {
		case returned := <-returns:
			supervisor.returned(returned)
		case signal := <-signals:
			supervisor.observe(signal.attempt, signal.reply, signal.err)
		case <-renewal.C:
			supervisor.control()
		case <-ctx.Done():
			return workflowHistoryPage{}, errLocalClaimLost
		}
		if supervisor.err == nil {
			supervisor.flush()
		}
		if supervisor.err != nil {
			return workflowHistoryPage{}, supervisor.err
		}
	}
	if waiting && !supervisor.runCancelled {
		return workflowHistoryPage{}, errPreparedWaiting
	}
	// When the run's cancellation stopped the attempts, the refreshed history
	// has its request, and the claim goes on as a cancellation claim.
	return r.refreshPrepared(ctx, path, claim, history, "")
}

// startPreparedCallback runs an admitted attempt's callback.
func (r *Registration) startPreparedCallback(parent context.Context, claim *workflowClaim, attempt *preparedAttempt,
	signals chan<- preparedSignal, returns chan<- preparedReturn,
) {
	name := attempt.call.descriptor.ActivityType
	handler, registered := r.activities[name]
	ctx, cancel := context.WithCancelCause(parent)
	attempt.cancel = cancel
	if !registered {
		returns <- preparedReturn{attempt: attempt, err: &dw.ApplicationError{
			Type: "ActivityNotRegistered", Message: "The activity type is not registered", NonRetryable: true,
		}}
		return
	}
	arguments, err := json.Marshal(attempt.call.descriptor.Arguments)
	if err != nil {
		returns <- preparedReturn{attempt: attempt, err: err}
		return
	}
	activity := &activityClaim{
		TaskID: claim.TaskID, ExecutionID: attempt.receipt.ExecutionID, AttemptID: attempt.receipt.AttemptID,
		AttemptNumber: attempt.receipt.AttemptNumber, LeaseOwner: r.workerID, RunID: claim.RunID, WorkflowType: claim.Type,
		Type: name, PayloadCodec: "avro", Arguments: arguments, traceParent: claim.traceParent,
	}
	info := r.activityAttemptInfo(activity)
	ctx = withActivityLogger(ctx, r.logger, activity)
	ctx = context.WithValue(ctx, activityInfoKey{}, info.ActivityInfo)
	beats := &preparedHeartbeats{
		r: r, route: attempt.route, fence: claim.workflowFence, attempt: attempt, signals: signals, maxBytes: r.payloadLimits.payload(),
	}
	ctx = context.WithValue(ctx, activityHeartbeatKey{}, activityHeartbeats{activity: ctx, prepared: beats, maxBytes: r.payloadLimits.payload()})
	go func() {
		result, err := invokeActivity(ctx, handler, activity, r.payloadReader(), r.interceptors, info)
		returns <- preparedReturn{attempt: attempt, result: result, err: err}
	}()
}

// preparedHeartbeats records a prepared attempt's heartbeats on the Server
// as they happen.
type preparedHeartbeats struct {
	r        *Registration
	route    string
	fence    workflowFence
	attempt  *preparedAttempt
	signals  chan<- preparedSignal
	maxBytes int
}

func (beats *preparedHeartbeats) record(ctx context.Context, progress ActivityProgress) error {
	if len(progress.Details) > beats.maxBytes || len(progress.Message) > beats.maxBytes || len(progress.Unit) > beats.maxBytes {
		return fmt.Errorf("%w of %d bytes", ErrActivityHeartbeatTooLarge, beats.maxBytes)
	}
	if len(progress.Details) > 0 {
		details := bytes.TrimSpace(progress.Details)
		if !json.Valid(details) || (details[0] != '{' && details[0] != '[') {
			return errors.New("activity heartbeat details must be a JSON object or array")
		}
	}
	body := struct {
		workflowFence
		Progress ActivityProgress `json:"progress"`
	}{beats.fence, progress}
	var reply preparedControl
	err := beats.r.http.Request(ctx, "heartbeat local activity", http.MethodPost, beats.route+"/heartbeat",
		protocolHeader, protocolVersion, body, &reply)
	if err == nil && reply.Active {
		select {
		case beats.signals <- preparedSignal{attempt: beats.attempt, reply: reply}:
		default:
		}
		return nil
	}
	select {
	case beats.signals <- preparedSignal{attempt: beats.attempt, reply: reply, err: err}:
	case <-ctx.Done():
	}
	if err != nil {
		return err
	}
	return fmt.Errorf("%w: %s", errLocalAttemptClosed, reply.Reason)
}

// preparedSupervisor tracks the admitted attempts of one claim.
type preparedSupervisor struct {
	r        *Registration
	ctx      context.Context
	claim    *workflowClaim
	local    *localActivities
	attempts []*preparedAttempt
	// runCancelled records that the run's cancellation fenced an attempt.
	runCancelled bool
	err          error
}

func (s *preparedSupervisor) done() bool {
	for _, attempt := range s.attempts {
		if attempt.state != attemptSettled {
			return false
		}
	}
	return true
}

// control renews the claim through each attempt that is still open.
func (s *preparedSupervisor) control() {
	for _, attempt := range s.attempts {
		if attempt.state == attemptSettled || s.err != nil {
			continue
		}
		reply, err := s.controlAttempt(attempt)
		s.observe(attempt, reply, err)
	}
}

func (s *preparedSupervisor) controlAttempt(attempt *preparedAttempt) (preparedControl, error) {
	body := struct {
		workflowFence
		Renew bool `json:"renew_lease"`
	}{s.claim.workflowFence, true}
	var reply preparedControl
	err := s.r.http.Request(s.ctx, "control local activity", http.MethodPost, attempt.route+"/control",
		protocolHeader, protocolVersion, body, &reply)
	return reply, err
}

// observe applies a control or heartbeat answer.
func (s *preparedSupervisor) observe(attempt *preparedAttempt, reply preparedControl, err error) {
	if attempt.state == attemptSettled {
		return
	}
	if err != nil && (transientReportFailure(err) || s.r.ridesOutRefusal(err)) {
		return // The lease still runs, and the next renewal tries again.
	}
	var refusal *transport.Error
	if err != nil && errors.As(err, &refusal) && refusal.StatusCode != 0 && refusal.Code != "" {
		reply = preparedControl{Reason: refusal.Code}
	} else if err != nil {
		// A transport failure leaves the lease to the next renewal.
		return
	}
	if reply.Active {
		if !reply.WorkflowLease.IsZero() {
			s.local.lease.extend(reply.WorkflowLease)
			s.claim.LeaseExpires = reply.WorkflowLease
		}
		return
	}
	switch {
	case reply.Fenced && reply.Scope != nil && reply.Scope.RequestID != "":
		// The attempt's scope was cancelled. Under try_cancel the scope's
		// delivery does not wait for the callback.
		if attempt.state == attemptRunning {
			attempt.cancel(ErrActivityCancelled)
		}
		if attempt.call.descriptor.CancellationPolicy == "wait_cancellation_completed" {
			attempt.stopRequest = reply.Scope.RequestID
			s.stopWhenReturned(attempt)
			return
		}
		attempt.state = attemptSettled
	case reply.Request != nil && reply.Request.RequestID != "":
		// The run's cancellation fenced the attempt.
		s.runCancelled = true
		if attempt.state == attemptRunning {
			attempt.cancel(ErrActivityCancelled)
		}
		attempt.stopRequest = reply.Request.RequestID
		s.stopWhenReturned(attempt)
	case reply.Reason == "local_activity_deadline_expired" || reply.Reason == "local_activity_heartbeat_timeout":
		// Native records the timeout with the report.
		if attempt.state == attemptRunning {
			attempt.cancel(errors.New("local activity exceeded its timeout"))
			attempt.state, attempt.report = attemptReturned, map[string]any{"outcome": "timed_out"}
		}
	default:
		s.err = errors.Join(errLocalClaimLost, fmt.Errorf("local activity attempt stopped: %s", reply.Reason))
	}
}

func (s *preparedSupervisor) stopWhenReturned(attempt *preparedAttempt) {
	switch attempt.state {
	case attemptRunning:
		attempt.state = attemptStopping
	case attemptReturned:
		attempt.report = nil
		s.acknowledge(attempt)
	}
}

// returned handles a callback that returned.
func (s *preparedSupervisor) returned(returned preparedReturn) {
	attempt := returned.attempt
	switch attempt.state {
	case attemptRunning:
		attempt.state, attempt.report = attemptReturned, localReport(returned.result, returned.err, s.r.payloadCodec.DecodeOptions)
	case attemptStopping:
		s.acknowledge(attempt)
	}
}

// acknowledge records that a fenced callback returned.
func (s *preparedSupervisor) acknowledge(attempt *preparedAttempt) {
	body := struct {
		workflowFence
		RequestID string `json:"request_id"`
	}{s.claim.workflowFence, attempt.stopRequest}
	var receipt struct {
		Acknowledged bool `json:"acknowledged"`
	}
	err := s.r.http.Request(s.ctx, "acknowledge local activity cancellation", http.MethodPost, attempt.route+"/acknowledge-cancellation",
		protocolHeader, protocolVersion, body, &receipt)
	if err == nil && !receipt.Acknowledged {
		err = errors.New("local activity cancellation acknowledgement does not match the request")
	}
	if err != nil {
		s.err = err
		return
	}
	attempt.state = attemptSettled
}

// flush records the outcomes that are ready: completions at once, and
// failures and timeouts once no attempt runs. Non-retryable failures go
// before the outcomes that may schedule a retry, because a retry releases
// the claim and an outcome left unrecorded is later recovered as an
// interrupted attempt and retried.
func (s *preparedSupervisor) flush() {
	running := false
	for _, attempt := range s.attempts {
		running = running || attempt.state == attemptRunning || attempt.state == attemptStopping
	}
	for rank := range 3 {
		if rank > 0 && running {
			return
		}
		for _, attempt := range s.attempts {
			if s.err != nil {
				return
			}
			if attempt.state != attemptReturned || outcomeRank(attempt.report) != rank {
				continue
			}
			s.recordOutcome(attempt)
		}
	}
}

// outcomeRank orders outcome reports for flush: completions, then
// non-retryable failures, then outcomes that may schedule a retry.
func outcomeRank(report map[string]any) int {
	switch {
	case report["outcome"] == "completed":
		return 0
	case report["outcome"] == "failed" && report["non_retryable"] == true:
		return 1
	default:
		return 2
	}
}

func (s *preparedSupervisor) recordOutcome(attempt *preparedAttempt) {
	body := struct {
		workflowFence
		Report map[string]any `json:"report"`
	}{s.claim.workflowFence, attempt.report}
	var receipt preparedOutcome
	err := s.r.deliverReport(s.ctx, "record local activity outcome", (&claimedTask{workflow: s.claim}).attrs(), func(ctx context.Context, _ bool) error {
		return s.r.http.Request(ctx, "record local activity outcome", http.MethodPost, attempt.route+"/outcome",
			protocolHeader, protocolVersion, body, &receipt)
	})
	var refusal *transport.Error
	if errors.As(err, &refusal) && (refusal.Code == "cancellation_requested" || strings.HasPrefix(refusal.Code, "cancellation_scope_")) {
		// A cancellation fenced the attempt first. Its control answer
		// names the request whose stop the worker acknowledges.
		reply, err := s.controlAttempt(attempt)
		s.observe(attempt, reply, err)
		if attempt.state == attemptReturned && s.err == nil {
			s.err = errors.Join(errLocalClaimLost, refusal)
		}
		return
	}
	if err != nil {
		// The outcome may be recorded. The next claim recovers the attempt.
		s.err = errors.Join(errLocalClaimLost, err)
		return
	}
	if !receipt.Recorded {
		s.err = errors.Join(errLocalClaimLost, fmt.Errorf("local activity outcome was not recorded: %s", receipt.Reason))
		return
	}
	attempt.state = attemptSettled
	if receipt.Released {
		s.err = errPreparedReleased
	}
}

// localReport is the outcome report of a callback's return.
func localReport(result []byte, failed error, decode avro.DecodeOptions) map[string]any {
	if failed == nil {
		if _, err := decode.DecodeValue(result); err != nil {
			failed = &dw.ApplicationError{Type: "ActivityCodecError", Message: err.Error(), NonRetryable: true}
		} else {
			return map[string]any{
				"outcome": "completed",
				"result":  avroEnvelope{Codec: "avro", Blob: base64.StdEncoding.EncodeToString(result)},
			}
		}
	}
	app, _, _ := classifyActivityFailure(failed)
	message := boundedHandlerText(app.Message, localMessageBytes)
	if strings.TrimSpace(message) == "" {
		message = "Go local activity failed"
	}
	report := map[string]any{"outcome": "failed", "message": message, "non_retryable": app.NonRetryable}
	if kind := boundedHandlerText(strings.TrimSpace(app.Type), 255); kind != "" {
		report["exception_type"] = kind
	}
	return report
}
