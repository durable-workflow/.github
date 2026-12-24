package worker

import (
	"errors"
	"strconv"
)

// Delete this in the first release after the one for Server 3.77.0. Then no
// run has a history from a Server before 3.77.0.
//
// Such a Server woke a condition with one signal at a time. The worker then
// said whether the condition was true, and opened the wait again if not:
//
//   - A ConditionWaitSatisfied that a ConditionWaitOpened with the same
//     occurrence follows didn't end the wait. It goes on in the new one.
//   - A condition that was already true recorded nothing.
//   - A signal applied while no condition was open reached its handler at the
//     workflow's next condition.
//   - An update was applied when it was answered, and its handler's scope
//     cancellations stand before that.
//   - A condition didn't move the workflow's clock.
//   - A cleanup couldn't open a scope, signal another workflow or call a Nexus
//     operation. The worker refused the step, and the workflow went on.

// refusedInOldCleanup reports whether the cleanup asked for a step that the
// worker refused with such a Server. The step that it took instead is recorded.
func (r *workflowReplay) refusedInOldCleanup(same func(replayStep) bool) bool {
	return r.cancellationApplied && r.cursor < len(r.steps) && !same(r.steps[r.cursor])
}

// appliedLate reports whether such a Server applied the signal while no
// condition was open. Its SignalApplied has the signal's value.
func appliedLate(payload signalPayload, steps []replayStep) bool {
	return len(payload.Value) != 0 && !conditionOpen(steps)
}

// updateApplied is the place in history from which the workflow sees an
// update: its UpdateApplied, or before the cancellations that its handler
// requested in the same task.
func updateApplied(event historyEvent, steps []replayStep) int {
	applied, task := event.Sequence, selectionTaskID(event.TaskID)
	for index := len(steps) - 1; index >= 0; index-- {
		step := steps[index]
		if task == "" || step.scopeStep == nil || !step.scopeStep.request || step.scopeStep.taskID != task {
			break
		}
		applied = step.openedAt - 1
	}
	return applied
}

// runLateSignals runs the handlers of the signals that were applied late.
func (r *workflowReplay) runLateSignals() error {
	for _, message := range r.arrived {
		if !message.late || message.handled {
			continue
		}
		if err := r.runSignalHandler(message); err != nil {
			r.fault = err
			return err
		}
	}
	return nil
}

// recordConditionSignal applies the signal that ended a condition's wait. The
// run's SignalApplied is missing if the Server didn't know its signals.
func (log *messageLog) recordConditionSignal(event historyEvent, payload stepEvent, lost bool) {
	receipt := log.receipts[payload.ConditionSignalID]
	if receipt == nil {
		return
	}
	delete(log.receipts, payload.ConditionSignalID)
	log.messages = append(log.messages, &workflowMessage{applied: event.Sequence - 1, signal: receipt, kept: lost, late: lost})
}

// continueCondition links a wait to the one it goes on from, if there is one.
func continueCondition(steps []replayStep, step *replayStep, selected selectionMember, group parallelConditionMember) (bool, error) {
	occurrence := step.condition.Occurrence
	if occurrence == "" {
		return false, nil
	}
	for index := len(steps) - 1; index >= 0; index-- {
		previous := &steps[index]
		if previous.condition == nil || previous.condition.Occurrence != occurrence {
			continue
		}
		if previous.resolved.IsZero() || previous.condition.fired || previous.condition.Key != step.condition.Key ||
			previous.condition.Revision != step.condition.Revision {
			return false, errors.New("reopened condition does not match the wait it goes on from")
		}
		previous.condition.next = len(steps) + 1
		step.scope = previous.scope
		step.selection, step.selectionHistory, step.parallelCondition = selected, previous.selectionHistory, group
		if step.selectionHistory != nil {
			step.selection.reopen = true
			step.selectionHistory.condition = len(steps) + 1
		}
		return true, nil
	}
	return false, nil
}

// sameOccurrence reports whether a recorded wait can be this one. Its
// occurrence counts the workflow's conditions.
func (r *workflowReplay) sameOccurrence(wait *conditionWait, recorded *conditionStep) bool {
	if recorded.Occurrence == "" || recorded.Occurrence == "go:condition:v1:"+strconv.FormatUint(wait.ordinal, 10) {
		return true
	}
	for _, binding := range r.conditionBindings {
		if binding.GoOccurrence == wait.ordinal && binding.Key == wait.fields.Key &&
			"revision:v1:"+binding.GoRevision == wait.fields.Revision && recorded.Key == binding.Key &&
			recorded.Revision == binding.RecordedFingerprint && recorded.Occurrence == binding.RecordedOccurrence {
			wait.fields.Revision = recorded.Revision
			return true
		}
	}
	return false
}
