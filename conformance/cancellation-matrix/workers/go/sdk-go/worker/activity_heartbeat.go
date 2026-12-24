package worker

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
)

// ActivityProgress is optional progress to record for the current activity
// attempt. Current and Total can point to zero. Details accepts a JSON object
// or array. A zero ActivityProgress records a heartbeat with no progress fields.
// With a payload Protector, Details stays in the worker, because it would be
// readable on the Server; a later attempt then finds none.
type ActivityProgress struct {
	Message string          `json:"message,omitempty"`
	Current *float64        `json:"current,omitempty"`
	Total   *float64        `json:"total,omitempty"`
	Unit    string          `json:"unit,omitempty"`
	Details json.RawMessage `json:"details,omitempty"`
}

// ErrActivityHeartbeatUnavailable indicates that the supplied context isn't
// an activity's.
var ErrActivityHeartbeatUnavailable = errors.New("activity heartbeat unavailable")

// ErrActivityHeartbeatTooLarge indicates that an encoded heartbeat would
// exceed the Server's request limit, including the attempt fence.
var ErrActivityHeartbeatTooLarge = errors.New("activity heartbeat exceeds the payload limit")

type activityHeartbeatKey struct{}

type activityHeartbeats struct {
	activity  context.Context
	fence     activityFence
	requests  chan<- activityHeartbeatRequest
	maxBytes  int
	protected bool
	// detailsLeftOut logs that a protected heartbeat leaves without its details.
	detailsLeftOut func()
	// local collects the reports of a local activity attempt, which the
	// worker sends with its workflow task.
	local *localHeartbeats
	// prepared records a prepared local attempt's heartbeats as they
	// happen.
	prepared *preparedHeartbeats
}

type activityHeartbeatRequest struct {
	ctx    context.Context
	body   json.RawMessage
	result chan error
}

// RecordActivityHeartbeat sends progress using the current attempt's fence.
// Pass the context from an activity callback or a context derived from it.
// It waits for the Server's response. A heartbeat can refresh the task lease
// and heartbeat timeout while the attempt's execution deadline stays fixed.
// The encoded request is limited to the Server's payload size, or 2 MiB
// if the Server doesn't name one.
func RecordActivityHeartbeat(ctx context.Context, progress ActivityProgress) error {
	heartbeats, ok := ctx.Value(activityHeartbeatKey{}).(activityHeartbeats)
	if !ok {
		return ErrActivityHeartbeatUnavailable
	}
	if heartbeats.local != nil {
		return heartbeats.local.record(progress)
	}
	if heartbeats.prepared != nil {
		return heartbeats.prepared.record(ctx, progress)
	}
	if heartbeats.protected && len(progress.Details) != 0 {
		progress.Details = nil
		heartbeats.detailsLeftOut()
	}
	body, err := encodeActivityHeartbeat(heartbeats.fence, progress, heartbeats.maxBytes)
	if err != nil {
		return err
	}
	heartbeat := activityHeartbeatRequest{ctx: ctx, body: body, result: make(chan error, 1)}
	select {
	case heartbeats.requests <- heartbeat:
	case <-heartbeats.activity.Done():
		return context.Cause(heartbeats.activity)
	case <-ctx.Done():
		return context.Cause(ctx)
	}
	select {
	case err := <-heartbeat.result:
		return err
	case <-heartbeats.activity.Done():
		return context.Cause(heartbeats.activity)
	case <-ctx.Done():
		return context.Cause(ctx)
	}
}

func encodeActivityHeartbeat(fence activityFence, progress ActivityProgress, maxBytes int) ([]byte, error) {
	if len(progress.Details) > maxBytes || len(progress.Message) > maxBytes || len(progress.Unit) > maxBytes {
		return nil, fmt.Errorf("%w of %d bytes", ErrActivityHeartbeatTooLarge, maxBytes)
	}
	if len(progress.Details) > 0 {
		details := bytes.TrimSpace(progress.Details)
		if !json.Valid(details) || (details[0] != '{' && details[0] != '[') {
			return nil, errors.New("activity heartbeat details must be a JSON object or array")
		}
	}
	body, err := json.Marshal(struct {
		activityFence
		ActivityProgress
	}{activityFence: fence, ActivityProgress: progress})
	if len(body) > maxBytes {
		return nil, fmt.Errorf("%w of %d bytes", ErrActivityHeartbeatTooLarge, maxBytes)
	}
	return body, err
}

func (r *Registration) sendActivityHeartbeat(ctx context.Context, claim *activityClaim, prior time.Time, heartbeat activityHeartbeatRequest) (time.Time, activityStop, error) {
	const operation = "record activity heartbeat"
	var unchanged time.Time
	if err := heartbeat.ctx.Err(); err != nil {
		return unchanged, activityStop{}, context.Cause(heartbeat.ctx)
	}
	budget := time.Now().Add(time.Second)
	if prior.Before(budget) {
		budget = prior
	}
	request, cancel := context.WithDeadline(ctx, budget)
	defer cancel()
	stopCancellation := context.AfterFunc(heartbeat.ctx, cancel)
	defer stopCancellation()
	path := "/api/worker/activity-tasks/" + url.PathEscape(claim.TaskID) + "/heartbeat"
	var receipt struct {
		activityStatus
		LeaseExpires time.Time `json:"lease_expires_at"`
		LastRecorded time.Time `json:"last_heartbeat_at"`
	}
	if err := r.http.Request(request, operation, http.MethodPost, path, protocolHeader, protocolVersion, heartbeat.body, &receipt); err != nil {
		var refused *transport.Error
		if errors.As(err, &refused) && refused.StatusCode == http.StatusConflict {
			stop := r.heartbeatStop(ctx, claim, prior, false, refused.Code)
			stop.cause = errors.Join(stop.cause, err)
			return unchanged, stop, stop.cause
		}
		return unchanged, activityStop{}, err
	}
	if receipt.TaskID == claim.TaskID && receipt.activityFence == claim.fence() &&
		receipt.CanContinue != nil && receipt.HeartbeatRecorded != nil {
		if !*receipt.CanContinue && !*receipt.HeartbeatRecorded {
			stop := r.heartbeatStop(ctx, claim, prior, receipt.CancelRequested, receipt.Reason)
			return unchanged, stop, stop.cause
		}
		if *receipt.CanContinue && *receipt.HeartbeatRecorded && !receipt.CancelRequested &&
			!receipt.LastRecorded.IsZero() && receipt.LeaseExpires.After(receipt.LastRecorded) {
			return receipt.LeaseExpires, activityStop{}, nil
		}
	}
	err := errors.Join(ErrActivityWorkerLost, &transport.Error{
		Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_activity_heartbeat_receipt",
	})
	return unchanged, activityStop{cause: err}, err
}

func (r *Registration) heartbeatStop(ctx context.Context, claim *activityClaim, prior time.Time, cancelled bool, reason string) activityStop {
	if stop := r.observeActivityBefore(ctx, claim, prior); stop.cause != nil {
		return stop
	}
	if cancelled {
		return activityStop{cause: ErrActivityCancelled}
	}
	return activityStop{cause: activityStopCause(reason)}
}
