package worker

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"time"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/transport"
)

const activityObservationInterval = 250 * time.Millisecond

type activityLifetime struct {
	stop         activityStop
	leaseExpires time.Time
}

func (claim *activityClaim) executionContext(ctx context.Context) (context.Context, context.CancelFunc) {
	deadline, kind := claim.Deadlines.StartToClose, durableworkflow.TimeoutStartToClose
	if schedule := claim.Deadlines.ScheduleToClose; !schedule.IsZero() && (deadline.IsZero() || schedule.Before(deadline)) {
		deadline, kind = schedule, durableworkflow.TimeoutScheduleToClose
	}
	if !deadline.IsZero() {
		return context.WithDeadlineCause(ctx, deadline, &ActivityTimeoutError{Kind: kind})
	}
	return context.WithCancel(ctx)
}

func (r *Registration) watchActivity(ctx context.Context, claim *activityClaim, stopCallback context.CancelCauseFunc, heartbeats <-chan activityHeartbeatRequest) func() activityLifetime {
	ctx, cancel := context.WithCancel(ctx)
	result := make(chan activityLifetime, 1)
	go func() {
		lifetime := r.watchActivityUntilStop(ctx, claim, heartbeats)
		if lifetime.stop.cause != nil {
			stopCallback(lifetime.stop.cause)
		}
		result <- lifetime
	}()
	return func() activityLifetime {
		cancel()
		return <-result
	}
}

func (r *Registration) watchActivityUntilStop(ctx context.Context, claim *activityClaim, heartbeats <-chan activityHeartbeatRequest) activityLifetime {
	lifetime := activityLifetime{leaseExpires: claim.LeaseExpires}
	observations := time.NewTicker(activityObservationInterval)
	defer observations.Stop()
	lifetime.stop = r.observeActivityBefore(ctx, claim, lifetime.leaseExpires)
	renewal := time.NewTimer(time.Until(lifetime.leaseExpires) / 2)
	defer renewal.Stop()
	for ctx.Err() == nil && lifetime.stop.cause == nil {
		select {
		case <-ctx.Done():
			return lifetime
		case <-observations.C:
			lifetime.stop = r.observeActivityBefore(ctx, claim, lifetime.leaseExpires)
		case heartbeat := <-heartbeats:
			expires, stop, err := r.sendActivityHeartbeat(ctx, claim, lifetime.leaseExpires, heartbeat)
			if stop.cause != nil {
				lifetime.stop = stop
				return lifetime
			}
			if !expires.IsZero() {
				lifetime.leaseExpires = expires
				renewal.Reset(max(time.Until(expires)/2, time.Millisecond))
			}
			heartbeat.result <- err
		case <-renewal.C:
			remaining := time.Until(lifetime.leaseExpires)
			if remaining <= 0 {
				lifetime.stop = activityStop{cause: ErrActivityWorkerLost}
				return lifetime
			}
			renewed, stop := r.extendActivityLease(ctx, claim, lifetime.leaseExpires)
			lifetime.stop = stop
			if renewed.IsZero() {
				renewal.Reset(min(activityObservationInterval, time.Until(lifetime.leaseExpires)))
			} else {
				lifetime.leaseExpires = renewed
				renewal.Reset(max(time.Until(renewed)/2, time.Millisecond))
			}
		}
	}
	return lifetime
}

func (r *Registration) observeActivityBefore(ctx context.Context, claim *activityClaim, expires time.Time) activityStop {
	request, cancel := context.WithDeadline(ctx, expires)
	defer cancel()
	return r.observeActivityOnce(request, claim)
}

func (r *Registration) extendActivityLease(ctx context.Context, claim *activityClaim, prior time.Time) (time.Time, activityStop) {
	const operation = "renew activity lease"
	budget := time.Now().Add(time.Second)
	if prior.Before(budget) {
		budget = prior
	}
	request, cancel := context.WithDeadline(ctx, budget)
	defer cancel()
	path := "/api/worker/activity-tasks/" + url.PathEscape(claim.TaskID) + "/renew-lease"
	var receipt struct {
		activityFence
		TaskID            string    `json:"task_id"`
		LeaseRenewed      bool      `json:"lease_renewed"`
		CanContinue       bool      `json:"can_continue"`
		HeartbeatRecorded *bool     `json:"heartbeat_recorded"`
		ServerTime        time.Time `json:"server_time"`
		LeaseExpires      time.Time `json:"lease_expires_at"`
	}
	if err := r.http.Request(request, operation, http.MethodPost, path, protocolHeader, protocolVersion, claim.fence(), &receipt); err != nil {
		var refused *transport.Error
		if ctx.Err() == nil && errors.As(err, &refused) && refused.StatusCode >= 400 &&
			refused.StatusCode < 500 && refused.StatusCode != http.StatusTooManyRequests && !r.ridesOut(refused) {
			if stop := r.observeActivityOnce(ctx, claim); stop.cause != nil {
				return time.Time{}, stop
			}
			return time.Time{}, activityStop{cause: errors.Join(activityStopCause(refused.Code), err)}
		}
		return time.Time{}, activityStop{}
	}
	if receipt.TaskID != claim.TaskID || receipt.activityFence != claim.fence() || !receipt.CanContinue || !receipt.LeaseRenewed ||
		receipt.HeartbeatRecorded == nil || *receipt.HeartbeatRecorded || receipt.ServerTime.IsZero() ||
		!receipt.LeaseExpires.After(receipt.ServerTime) || receipt.LeaseExpires.Before(prior) {
		return time.Time{}, activityStop{cause: errors.Join(ErrActivityWorkerLost, &transport.Error{
			Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_activity_lease_receipt",
		})}
	}
	return receipt.LeaseExpires, activityStop{}
}
