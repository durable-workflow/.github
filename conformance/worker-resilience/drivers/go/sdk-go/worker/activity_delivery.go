package worker

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
)

// activityDeliveryCapability is Native's split between reserving an activity
// for a worker and starting its attempt (activity delivery admission).
const activityDeliveryCapability = "activity_delivery_release_v1"

// activityDeliveryRequestBudget bounds each admit or release request. The
// reservation's own expiry bounds all tries together.
const activityDeliveryRequestBudget = 10 * time.Second

// ErrActivityDeliveryAbandoned reports a provisional activity delivery that
// the worker gave back without running its callback: it released the
// delivery while stopping, or the reservation ended before admission. The
// Server returns such a delivery to its queue without recording an attempt
// or a retry.
var ErrActivityDeliveryAbandoned = errors.New("provisional activity delivery abandoned")

type activityDeliveryReceipt struct {
	TaskID        string          `json:"task_id"`
	AttemptID     string          `json:"activity_attempt_id"`
	LeaseOwner    string          `json:"lease_owner"`
	Outcome       string          `json:"outcome"`
	AttemptNumber int             `json:"attempt_number"`
	LeaseExpires  time.Time       `json:"lease_expires_at"`
	Deadlines     json.RawMessage `json:"deadlines"`
}

// settleActivityDelivery admits a provisional delivery before its callback
// runs, or releases it when the worker is stopping. Admission replaces the claim's lease expiry and deadlines with
// the grant's. Any error means the callback must not run.
func (r *Registration) settleActivityDelivery(pollContext, taskContext context.Context, claim *activityClaim) error {
	release := pollContext.Err() != nil
	if !time.Now().Before(claim.LeaseExpires) {
		// The reservation already expired; the Server returns it to the queue.
		return errors.Join(ErrActivityDeliveryAbandoned, context.DeadlineExceeded)
	}
	action, outcome := "admit", "admitted"
	if release {
		action, outcome = "release", "released"
	}
	operation := action + " activity delivery"
	path := "/api/worker/activity-tasks/" + url.PathEscape(claim.TaskID) + "/" + action
	request := struct {
		AttemptID         string `json:"activity_attempt_id"`
		LeaseOwner        string `json:"lease_owner"`
		RegistrationToken string `json:"registration_token"`
	}{AttemptID: claim.AttemptID, LeaseOwner: claim.LeaseOwner, RegistrationToken: r.token}
	// A drain still settles the delivery it holds, so only the reservation
	// bounds the requests.
	ctx, cancel := context.WithDeadline(context.WithoutCancel(taskContext), claim.LeaseExpires)
	defer cancel()
	var receipt activityDeliveryReceipt
	var err error
	// Repeat an ambiguous answer with the same reservation and registration: a
	// repeated admit reports the existing grant, and a repeated release returns
	// the earlier receipt. The Server may have started the attempt already, so
	// giving up early would cost the attempt. A stopping worker tries twice.
	delay := firstReportRetryDelay
	for try := 0; ; try++ {
		receipt = activityDeliveryReceipt{}
		requestContext, cancelRequest := context.WithTimeout(ctx, activityDeliveryRequestBudget)
		err = r.http.Request(requestContext, operation, http.MethodPost, path, protocolHeader, protocolVersion, request, &receipt)
		cancelRequest()
		if err == nil || ctx.Err() != nil || !ambiguousDeliveryAnswer(err) || try > 0 && pollContext.Err() != nil {
			break
		}
		select {
		case <-time.After(delay):
		case <-ctx.Done():
		}
		delay = min(2*delay, maxReportRetryDelay)
	}
	if err != nil {
		var refused *transport.Error
		if errors.As(err, &refused) && refused.StatusCode == http.StatusConflict {
			// The reservation ended: it expired, the run was cancelled, a
			// deadline passed, or this registration was replaced.
			return errors.Join(ErrActivityDeliveryAbandoned, err)
		}
		if ctx.Err() != nil {
			return errors.Join(ErrActivityDeliveryAbandoned, ctx.Err(), err)
		}
		return err
	}
	if receipt.Outcome != outcome || receipt.TaskID != claim.TaskID || receipt.AttemptID != claim.AttemptID ||
		receipt.LeaseOwner != claim.LeaseOwner {
		return r.http.WrapError(operation, "invalid_activity_delivery_receipt", nil)
	}
	if release {
		return errors.Join(ErrActivityDeliveryAbandoned, pollContext.Err())
	}
	if receipt.AttemptNumber != claim.AttemptNumber || receipt.LeaseExpires.IsZero() ||
		!bytes.HasPrefix(bytes.TrimSpace(receipt.Deadlines), []byte("{")) {
		return r.http.WrapError(operation, "invalid_activity_admission_grant", nil)
	}
	var deadlines activityDeadlines
	if err := json.Unmarshal(receipt.Deadlines, &deadlines); err != nil {
		return r.http.WrapError(operation, "invalid_activity_admission_grant", err)
	}
	// Admission started the attempt's clocks; the grant replaces the
	// provisional lease and deadlines.
	claim.LeaseExpires, claim.Deadlines = receipt.LeaseExpires, deadlines
	return nil
}

// ambiguousDeliveryAnswer reports whether an admit or release may or may not
// have reached the Server: no complete answer, a timeout, or a retryable refusal.
func ambiguousDeliveryAnswer(err error) bool {
	var refused *transport.Error
	if !errors.As(err, &refused) {
		return true
	}
	return serverLost(err) || refused.StatusCode == 0 || refused.StatusCode == http.StatusTooManyRequests ||
		refused.StatusCode >= http.StatusInternalServerError
}
