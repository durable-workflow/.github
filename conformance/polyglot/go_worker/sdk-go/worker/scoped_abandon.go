package worker

import (
	"context"
	"errors"
	"time"
)

// Scoped abandon activities. A scope's
// delivery does not fence an activity under ActivityCancellationAbandon: it
// writes nothing for it, and the activity keeps running to its own
// schedule-to-close deadline. Its outcome is recorded as usual, before or
// after the scope's CancellationScopeDelivered.

// scopedAbandon reports a remote activity that joined a scope under the
// abandon policy.
func (step replayStep) scopedAbandon() bool {
	return step.scope != "" && step.activity != nil && !step.activity.local &&
		step.activity.schedule.CancellationPolicy == "abandon"
}

// abandonedOutcomeFirst reports a scoped abandon activity whose outcome
// history records before the scope's delivery at it. Awaiting it returns
// that outcome, not the scope's cancellation.
func (step replayStep) abandonedOutcomeFirst() bool {
	delivered := step.scopeDelivery
	return step.scopedAbandon() && delivered != nil && delivered.delivered != nil && step.activity.stop == nil &&
		step.resolvedAt != 0 && step.resolvedAt < delivered.delivered.event &&
		(step.activity.failure != nil || step.activity.resultSequence != 0)
}

// abandonedAfterDelivery reports an abandon activity whose wait a delivery of
// its scope's or the run's cancellation already settled for the workflow.
func (step replayStep) abandonedAfterDelivery() bool {
	return step.scopedAbandon() && step.scopeDelivery != nil && step.scopeDelivery.delivered != nil ||
		step.leftBehind() && step.activity != nil
}

// deliveredAt is the history sequence of the delivery that ended the wait of
// an activity for which abandonedAfterDelivery holds.
func (step replayStep) deliveredAt() int {
	if step.leftBehind() {
		return step.cancellation.delivery
	}
	return step.scopeDelivery.delivered.event
}

// recordAbandonedActivity reads a lifecycle event of an abandon activity
// after the delivery that ended its wait. The activity still runs, so it may
// start, heartbeat, retry and finish while the workflow goes on. Its outcome
// is checked like any activity outcome but does not change what the await
// returned: the cancellation.
func (step *replayStep) recordAbandonedActivity(ctx context.Context, event historyEvent, payload stepEvent, reader replayPayloadReader) error {
	activity := step.activity
	if activity.lateOutcome || step.resolvedAt != step.deliveredAt() {
		return errors.New("abandoned scoped activity records an event after its outcome")
	}
	late := *step
	late.resolved = time.Time{}
	if err := late.record(ctx, event, payload, reader); err != nil {
		return err
	}
	activity.lateOutcome = !late.resolved.IsZero()
	return nil
}

// recordAbandonedCloseCleanup reads the run_closed ActivityCancelled with
// which Native settles a scoped abandon activity that still runs when the
// run closes. It reports false for any other activity.
func recordAbandonedCloseCleanup(event historyEvent, payload stepEvent, steps []replayStep) (bool, error) {
	if payload.Index < 1 || payload.Index > len(steps) || !steps[payload.Index-1].abandonedAfterDelivery() {
		return false, nil
	}
	step := &steps[payload.Index-1]
	activity := step.activity
	attempt := activity.attempt
	if attempt == "" {
		attempt = activity.previousAttempt
	}
	if event.Kind != "ActivityCancelled" || event.CommandID != "" || event.ID == "" || event.Recorded.IsZero() ||
		activity.lateOutcome || activity.stop != nil || payload.ActivityID != step.id || payload.Activity != activity.name ||
		payload.AttemptID != attempt {
		return true, errors.New("run close cleanup does not match the running abandoned scoped activity")
	}
	activity.stop = &activityStopHistory{eventID: event.ID, attemptID: attempt, recordedAt: event.Recorded}
	return true, nil
}
