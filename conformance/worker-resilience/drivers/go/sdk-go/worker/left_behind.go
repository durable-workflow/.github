package worker

import "encoding/json"

// The delivery of a run's cancellation ends the wait for a child workflow or
// an activity, but the work itself can go on: a child under abandon or
// try_cancel, and an activity under abandon. Native then records its later
// events among those of the cleanup.

// leftBehind reports a child or an abandon activity that still ran when the
// run's cancellation ended its wait, and after which the workflow went on.
func (step replayStep) leftBehind() bool {
	cancel := step.cancellation
	if cancel == nil || step.cancelledBeforeSchedule || step.resolvedAt != cancel.delivery ||
		step.parallelBarrier.base != 0 || step.selectionHistory != nil {
		return false
	}
	return step.child != nil || step.activity != nil && !step.activity.local &&
		step.activity.schedule.CancellationPolicy == "abandon"
}

// settledByRunCancellation reports an event of a child that the workflow left
// behind at its cancellation. The workflow sees the cancellation at that call
// instead, so nothing reads the child's own outcome.
func settledByRunCancellation(event historyEvent, steps []replayStep) bool {
	if event.Kind != "ChildRunStarted" && !isChildTerminalEvent(event.Kind) {
		return false
	}
	var payload struct {
		Index  int    `json:"sequence"`
		CallID string `json:"child_call_id"`
	}
	if json.Unmarshal(event.Payload, &payload) != nil || payload.Index < 1 || payload.Index > len(steps) {
		return false
	}
	step := steps[payload.Index-1]
	return step.cancellation != nil && step.child != nil && step.child.identity.CallID == payload.CallID
}

func isChildTerminalEvent(kind string) bool {
	switch kind {
	case "ChildRunCompleted", "ChildRunFailed", "ChildRunCancelled", "ChildRunTerminated":
		return true
	}
	return false
}
