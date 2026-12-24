package worker

import (
	"errors"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// raceSignalKey marks the side effect that records which signal decided a
// selection when it began (durable-workflow/.github#942). Such a selection
// starts nothing. Without the record, replay couldn't tell it from the next
// selection.
const raceSignalKey = "durable_workflow.signal_taken"

// raceSignal returns the ID of the signal that a side effect records as the
// winner of a selection, or "".
func (step replayStep) raceSignal() string {
	if step.sideEffect == nil {
		return ""
	}
	var record map[string]string
	if step.sideEffect.result.Decode(&record) != nil || len(record) != 1 {
		return ""
	}
	return record[raceSignalKey]
}

// decidedBySignal reports the first signal member that has already arrived
// when the selection begins, or -1. It decodes the signal's input into the
// member's destination. Nothing else of the selection starts.
func (r *workflowReplay) decidedBySignal(members []workflowcontext.SelectMember, source workflowcontext.Source) (int, error) {
	if r.cursor < len(r.steps) {
		return r.recordedSignalDecision(members, source)
	}
	for index, member := range members {
		if member.Kind != "signal" {
			continue
		}
		receipt := r.peekSignal(member.Name)
		if receipt == nil && (!r.undelivered[member.Name] || r.cancellation != nil && r.cancellation.delivery == 0) {
			continue
		}
		if r.observing || r.offline {
			// The record is a new step, which only a workflow task can take.
			return -1, r.yield(nil)
		}
		if receipt == nil {
			// The signal has arrived, but the Server gives it only to a wait.
			return -1, r.yield(&workflowCommand{
				Type: "open_signal_wait", Sequence: r.nextSequence(), SignalName: member.Name, source: source,
			})
		}
		if err := r.decodeSignal(r.takeSignal(member.Name), member.Destination); err != nil {
			return -1, err
		}
		return index, r.recordSideEffect(func() (avro.Value, error) {
			return avro.ValueOf(map[string]string{raceSignalKey: receipt.SignalID})
		}, &map[string]string{})
	}
	return -1, nil
}

func (r *workflowReplay) recordedSignalDecision(members []workflowcontext.SelectMember, source workflowcontext.Source) (int, error) {
	step := r.steps[r.cursor]
	recorded := step.raceSignal()
	for index, member := range members {
		if member.Kind != "signal" {
			continue
		}
		if step.signal != nil && step.selectionHistory == nil && step.signal.name == member.Name {
			if step.resolved.IsZero() {
				return -1, r.yield(nil)
			}
			if err := r.decodeSignal(step.signal.receipt, member.Destination); err != nil {
				return -1, err
			}
			return index, r.advance(step.resolved)
		}
		if receipt := r.peekSignal(member.Name); recorded != "" && receipt != nil && receipt.SignalID == recorded {
			if err := r.decodeSignal(r.takeSignal(member.Name), member.Destination); err != nil {
				return -1, err
			}
			r.advanceReplayCursor()
			return index, nil
		}
	}
	if recorded != "" {
		return -1, r.wrongCommand("selection", "a selection that a signal had decided", source)
	}
	return -1, nil
}

// cancelUnstarted answers CancelLosers for a selection that started nothing.
// There is nothing to cancel. The kinds that can't be cancelled return the
// same error as after any other selection.
func cancelUnstarted(loser workflowcontext.SelectMember) func(workflowcontext.Source) error {
	return func(workflowcontext.Source) error {
		if loser.Kind != "activity" && loser.Kind != "timer" {
			return errLoserStays
		}
		return nil
	}
}

var errLoserStays = errors.New("the Server cancels only activity and timer selection losers")

// recordsSelection reports whether the next recorded step is the selection
// with this condition.
func (r *workflowReplay) recordsSelection(condition *selectionCondition, base int) bool {
	if r.cursor == len(r.steps) || r.steps[r.cursor].selectionHistory == nil || r.steps[r.cursor].selection.base != base {
		return false
	}
	block, _ := selectionSteps(r.steps, r.cursor+1)
	for _, step := range block {
		if step.condition != nil && !r.sameOccurrence(condition.conditionWait, step.condition) {
			return false
		}
	}
	return true
}
