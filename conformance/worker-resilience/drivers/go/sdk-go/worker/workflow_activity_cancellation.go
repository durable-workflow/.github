package worker

import (
	"encoding/json"
	"errors"
	"time"
)

type activityStopHistory struct {
	eventID      string
	attemptID    string
	recordedAt   time.Time
	acknowledged bool
}

func recordActivityStop(event historyEvent, payload stepEvent, steps []replayStep, cancel *cancellationReplay) error {
	if cancel == nil || event.CommandID != cancel.cause.RequestID || event.Sequence <= cancel.request ||
		event.ID == "" || event.Recorded.IsZero() || payload.Index < 1 || payload.Index > len(steps) {
		return errors.New("activity cancellation event is outside its recorded request")
	}
	step := &steps[payload.Index-1]
	activity := step.activity
	if activity == nil || payload.ActivityID != step.id {
		return errors.New("activity cancellation event does not match its recorded schedule")
	}
	if _, err := decodeHistoryJSON(event.Payload); err != nil {
		return err
	}
	if event.Kind == "ActivityCancelled" {
		attempt := activity.attempt
		if attempt == "" {
			attempt = activity.previousAttempt
		}
		single := payload.Index == len(steps) &&
			(cancel.delivery == 0 || (payload.Index == cancel.Operation && cancel.Kind == "activity"))
		member := step.inLastGroup(len(steps))
		if cancel.delivery != 0 {
			member = cancel.covers(payload.Index) && len(steps) == cancel.Operation+cancel.Span-1
		}
		if activity.stop != nil || !step.resolved.IsZero() || (!single && !member) ||
			(cancel.delivery != 0 && (event.Sequence >= cancel.delivery || event.Recorded.After(cancel.at))) ||
			payload.Activity != activity.name || payload.AttemptID != attempt || activity.schedule.CancellationPolicy == "abandon" {
			return errors.New("activity stop does not match the pending attempt")
		}
		activity.stop = &activityStopHistory{
			eventID: event.ID, attemptID: payload.AttemptID, recordedAt: event.Recorded,
		}
		return nil
	}

	var acknowledged struct {
		CancellationEventID string `json:"cancellation_history_event_id"`
		RequestID           string `json:"request_id"`
		CallbackState       string `json:"callback_state"`
	}
	stop := activity.stop
	if err := json.Unmarshal(event.Payload, &acknowledged); err != nil ||
		stop == nil || stop.acknowledged || stop.attemptID == "" || stop.attemptID != payload.AttemptID ||
		acknowledged.CancellationEventID != stop.eventID || acknowledged.RequestID != cancel.cause.RequestID ||
		acknowledged.CallbackState != "stopped" || event.Recorded.Before(stop.recordedAt) {
		return errors.New("activity stop acknowledgement does not match its recorded cancellation")
	}
	stop.acknowledged = true
	return nil
}

// inLastGroup reports whether step belongs to the group or selection that
// ends a history of count steps. Before a delivery, Native stops the running
// members of such a group one by one.
func (step *replayStep) inLastGroup(count int) bool {
	if group := step.parallelBarrier; group.base != 0 {
		return group.base+group.size-1 == count
	}
	return step.selectionHistory != nil && step.selection.base+selectionSize-1 == count
}

func (step *replayStep) validateActivityStop() error {
	activity := step.activity
	if !step.resolved.IsZero() {
		return nil
	}
	stop := activity.stop
	switch activity.schedule.CancellationPolicy {
	case "abandon":
		return nil
	case "", "try_cancel":
		if stop != nil {
			return nil
		}
	case "wait_cancellation_completed":
		if stop != nil && (stop.attemptID == "" || stop.acknowledged) {
			return nil
		}
	}
	return errors.New("workflow cancellation delivery lacks the required activity stop")
}
