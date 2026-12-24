package worker

import (
	"encoding/json"
	"errors"
)

// Signal and condition waits can join a cancellation scope. A scope's delivery cancels each open wait with
// SignalWaitCancelled or ConditionWaitCancelled and fences its timeout.
const (
	signalWaitCancelledEvent    = "SignalWaitCancelled"
	conditionWaitCancelledEvent = "ConditionWaitCancelled"
	scopedWaitStopSchema        = "durable-workflow.scoped-wait-cancellation/v1"
	signalWaitMember            = "signal_wait"
	conditionWaitMember         = "condition_wait"
)

// scopedWaitStopEvent is a SignalWaitCancelled or ConditionWaitCancelled
// event with its scope block.
type scopedWaitStopEvent struct {
	Sequence      int     `json:"sequence"`
	SignalWait    string  `json:"signal_wait_id"`
	ConditionWait string  `json:"condition_wait_id"`
	TimerID       *string `json:"timer_id"`
	Stop          *struct {
		Schema      string `json:"schema"`
		RunID       string `json:"workflow_run_id"`
		ScopeID     string `json:"scope_id"`
		RequestID   string `json:"request_id"`
		Preparation string `json:"preparation_history_event_id"`
	} `json:"cancellation_scope"`
}

// preparedBy reports whether the preparation event id froze the scope:
// its own preparation, or the ancestor's that covered it.
func (scope *scopeRecord) preparedBy(eventID string) bool {
	return eventID != "" && (scope.prepared != nil && scope.prepared.eventID == eventID ||
		scope.coveredBy != nil && scope.coveredBy.prepared != nil && scope.coveredBy.prepared.eventID == eventID)
}

// recordScopedWaitStop projects a scope's cancellation of an open signal
// or condition wait. The wait's outcome is the scope's cancellation. It
// reports false for a wait cancellation without a scope block, which a
// failed group records and Go workflows don't author.
func recordScopedWaitStop(event historyEvent, scopes *scopeHistory, steps []replayStep) (bool, error) {
	if _, err := decodeHistoryJSON(event.Payload); err != nil {
		return true, err
	}
	var payload scopedWaitStopEvent
	if err := json.Unmarshal(event.Payload, &payload); err != nil {
		return true, errors.New("invalid workflow history payload")
	}
	stop := payload.Stop
	if stop == nil {
		return false, nil
	}
	invalid := errors.New("scoped wait cancellation does not match a scoped wait")
	scope := scopes.scope(stop.ScopeID)
	if scope == nil || stop.Schema != scopedWaitStopSchema || stop.RunID != scopes.runID || scope.request == nil ||
		stop.RequestID != scope.request.id || !scope.preparedBy(stop.Preparation) ||
		payload.Sequence < 1 || payload.Sequence > len(steps) || event.Recorded.IsZero() {
		return true, invalid
	}
	step := &steps[payload.Sequence-1]
	var matches bool
	if event.Kind == signalWaitCancelledEvent {
		matches = step.signal != nil && payload.SignalWait == step.id && payload.ConditionWait == "" && payload.TimerID == nil
	} else if wait := step.condition; wait != nil && payload.ConditionWait == step.id && payload.SignalWait == "" {
		matches = payload.TimerID == nil || *payload.TimerID == wait.timerID
	}
	// A wait with an outcome keeps it: Native records no cancellation for it.
	if !matches || step.scope == "" || !step.resolved.IsZero() || step.waitStop != nil || step.selectionHistory != nil ||
		step.parallelCondition.base != 0 || !scopes.descendsFrom(scopes.scope(step.scope), scope) {
		return true, invalid
	}
	step.scopeStopped, step.waitStop = true, scope
	step.resolved, step.resolvedAt = event.Recorded, event.Sequence
	return true, nil
}

// recordScopedConditionTimeout projects the scoped TimerCancelled that
// fences a cancelled condition wait's timeout in the same transaction.
func recordScopedConditionTimeout(event historyEvent, scoped scopedEventPayload, scopes *scopeHistory, steps []replayStep) error {
	if _, err := decodeHistoryJSON(event.Payload); err != nil {
		return err
	}
	var payload stepEvent
	if err := json.Unmarshal(event.Payload, &payload); err != nil {
		return errors.New("invalid workflow history payload")
	}
	invalid := errors.New("scoped condition timeout cancellation does not match a cancelled wait")
	scope := scopes.scope(scoped.Stop.ScopeID)
	if scope == nil || scoped.Stop.Schema != scopedTimerStopSchema || payload.Index < 1 || payload.Index > len(steps) {
		return invalid
	}
	step := &steps[payload.Index-1]
	// The wait's own cancellation, recorded just before, names the scope.
	if step.condition == nil || step.waitStop != scope {
		return invalid
	}
	step.condition.timerCancelled = true
	return nil
}

// raiseStoppedWait returns the cancellation of the scope that cancelled a
// wait whose delivery was recorded at another operation.
func (r *workflowReplay) raiseStoppedWait(step replayStep) error {
	if err := r.advance(step.resolved); err != nil {
		return err
	}
	cause := step.waitStop.request.cause
	return &cause
}
