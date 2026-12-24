package worker

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"time"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/transport"
)

// ErrActivityCancelled is the activity context cause when the Server cancels
// the claimed attempt.
var ErrActivityCancelled = errors.New("activity cancelled")

// ErrActivityWorkerLost is the activity context cause when the Server refuses
// continuation under the original fence.
var ErrActivityWorkerLost = errors.New("activity worker lost its claim")

// ActivityTimeoutError identifies the Server deadline that stopped an activity.
type ActivityTimeoutError struct {
	Kind durableworkflow.TimeoutKind
}

func (err *ActivityTimeoutError) Error() string { return "activity " + string(err.Kind) + " timeout" }

func (err *ActivityTimeoutError) Unwrap() error { return context.DeadlineExceeded }

type activityFence struct {
	AttemptID  string `json:"activity_attempt_id"`
	LeaseOwner string `json:"lease_owner"`
}

func (claim *activityClaim) fence() activityFence {
	return activityFence{AttemptID: claim.AttemptID, LeaseOwner: claim.LeaseOwner}
}

type activityStop struct {
	cause     error
	requestID string
	// cleanupEnds is when the Server stops waiting for the acknowledgement.
	cleanupEnds time.Time
}

// stopAcknowledgementGrace is how long an acknowledgement is repeated at least,
// also when this worker's clock is ahead of the Server's.
const stopAcknowledgementGrace = 5 * time.Second

type activityStatus struct {
	activityFence
	TaskID            string `json:"task_id"`
	CanContinue       *bool  `json:"can_continue"`
	CancelRequested   bool   `json:"cancel_requested"`
	HeartbeatRecorded *bool  `json:"heartbeat_recorded"`
	Reason            string `json:"reason"`
	TimeoutKind       string `json:"timeout_kind"`
	Cancellation      *struct {
		RequestID         string `json:"request_id"`
		CancellationEvent string `json:"cancellation_history_event_id"`
		CallbackState     string `json:"callback_state"`
		CleanupDeadline   string `json:"cleanup_deadline_at"`
	} `json:"cancellation_acknowledgement"`
}

func (r *Registration) observeActivityOnce(ctx context.Context, claim *activityClaim) activityStop {
	const operation = "observe activity"
	request, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	path := "/api/worker/activity-tasks/" + url.PathEscape(claim.TaskID) + "/status"
	var status activityStatus
	if err := r.http.Request(request, operation, http.MethodPost, path,
		protocolHeader, protocolVersion, claim.fence(), &status); err != nil {
		var refusal *transport.Error
		if ctx.Err() == nil && errors.As(err, &refusal) && refusal.StatusCode >= 400 &&
			refusal.StatusCode < 500 && refusal.StatusCode != http.StatusTooManyRequests && !r.ridesOut(refusal) {
			return activityStop{cause: errors.Join(ErrActivityWorkerLost, err)}
		}
		return activityStop{}
	}
	if status.TaskID != claim.TaskID || status.activityFence != claim.fence() || status.CanContinue == nil ||
		status.HeartbeatRecorded == nil || *status.HeartbeatRecorded || (*status.CanContinue && status.CancelRequested) {
		return activityStop{cause: errors.Join(ErrActivityWorkerLost, &transport.Error{
			Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_activity_status_receipt",
		})}
	}
	if *status.CanContinue {
		return activityStop{}
	}
	if status.CancelRequested {
		stop := activityStop{cause: ErrActivityCancelled}
		if receipt := status.Cancellation; receipt != nil && receipt.RequestID != "" &&
			receipt.CancellationEvent != "" && receipt.CallbackState == "unknown" {
			stop.requestID = receipt.RequestID
			if ends, err := time.Parse(time.RFC3339Nano, receipt.CleanupDeadline); err == nil {
				stop.cleanupEnds = ends
			}
		}
		return stop
	}
	if status.Reason == "attempt_closed" {
		switch status.TimeoutKind {
		case "schedule_to_start", "start_to_close", "schedule_to_close", "heartbeat":
			return activityStop{cause: &ActivityTimeoutError{Kind: durableworkflow.TimeoutKind(status.TimeoutKind)}}
		}
	}
	return activityStop{cause: activityStopCause(status.Reason)}
}

func activityStopCause(reason string) error {
	switch reason {
	case "activity_cancelled", "run_cancelled", "task_cancelled", "run_terminated":
		return ErrActivityCancelled
	case "start_to_close_timeout":
		return &ActivityTimeoutError{Kind: durableworkflow.TimeoutStartToClose}
	case "schedule_to_close_timeout":
		return &ActivityTimeoutError{Kind: durableworkflow.TimeoutScheduleToClose}
	case "schedule_to_start_timeout":
		return &ActivityTimeoutError{Kind: durableworkflow.TimeoutScheduleToStart}
	case "heartbeat_timeout":
		return &ActivityTimeoutError{Kind: durableworkflow.TimeoutHeartbeat}
	case "run_timeout":
		return &ActivityTimeoutError{Kind: durableworkflow.TimeoutRun}
	case "execution_timeout":
		return &ActivityTimeoutError{Kind: durableworkflow.TimeoutExecution}
	default:
		if workerSessionReasons[reason] {
			return sessionStopCause(reason)
		}
		return fmt.Errorf("%w: %s", ErrActivityWorkerLost, reason)
	}
}

// acknowledgeActivityStop tells the Server that a cancelled activity has
// stopped. The run waits for that until its cleanup time ends, so the
// acknowledgement is repeated for as long while the Server doesn't answer.
func (r *Registration) acknowledgeActivityStop(ctx context.Context, claim *activityClaim, stop activityStop) error {
	ends := time.Now().Add(stopAcknowledgementGrace)
	if stop.cleanupEnds.After(ends) {
		ends = stop.cleanupEnds
	}
	report, done := reportContext(ctx, ends)
	defer done()
	return r.deliverReport(report, "acknowledge activity cancellation", []any{"task_id", claim.TaskID},
		func(ctx context.Context, _ bool) error { return r.sendActivityStop(ctx, claim, stop.requestID) })
}

func (r *Registration) sendActivityStop(ctx context.Context, claim *activityClaim, requestID string) error {
	const operation = "acknowledge activity cancellation"
	path := "/api/worker/activity-tasks/" + url.PathEscape(claim.TaskID) + "/acknowledge-cancellation"
	request := struct {
		activityFence
		RequestID string `json:"request_id"`
	}{activityFence: claim.fence(), RequestID: requestID}
	var response struct {
		activityFence
		TaskID            string `json:"task_id"`
		RequestID         string `json:"request_id"`
		HistoryEvent      string `json:"history_event_id"`
		Acknowledged      bool   `json:"acknowledged"`
		HeartbeatRecorded *bool  `json:"heartbeat_recorded"`
	}
	if err := r.http.Request(ctx, operation, http.MethodPost, path, protocolHeader, protocolVersion, request, &response); err != nil {
		return err
	}
	if response.TaskID != claim.TaskID || response.activityFence != claim.fence() || response.RequestID != requestID ||
		response.HistoryEvent == "" || !response.Acknowledged || response.HeartbeatRecorded == nil || *response.HeartbeatRecorded {
		return &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_activity_stop_receipt"}
	}
	return nil
}
