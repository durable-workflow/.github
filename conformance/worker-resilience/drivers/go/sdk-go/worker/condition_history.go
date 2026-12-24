package worker

import (
	"encoding/json"
	"errors"
	"slices"
	"time"
)

type conditionStep struct {
	conditionFields
	// Occurrence names the wait in a history from before Server 3.77.0.
	Occurrence     string
	timerID        string
	timerCancelled bool
	fired          bool
	// time is the workflow's time after the condition became true.
	time time.Time
	// next is the wait that goes on from this one, counted from 1, in a
	// history from before Server 3.77.0.
	next int
}

func newConditionStep(payload stepEvent) (replayStep, error) {
	if payload.ConditionID == "" || payload.Key == "" || payload.Revision == "" ||
		payload.Timeout != nil && *payload.Timeout < 0 {
		return replayStep{}, errors.New("invalid recorded condition wait")
	}
	return replayStep{id: payload.ConditionID, condition: &conditionStep{conditionFields: payload.conditionFields, Occurrence: payload.Occurrence}}, nil
}

// recordConditionEvent records what happened to a condition's wait: it became
// true, or its time limit started, passed or was cancelled. Only the first
// end counts.
func recordConditionEvent(event historyEvent, payload stepEvent, steps []replayStep, log *messageLog) error {
	if payload.Index < 1 || payload.Index > len(steps) || steps[payload.Index-1].condition == nil ||
		steps[payload.Index-1].id != payload.ConditionID {
		return errors.New("condition event has no matching wait")
	}
	step := &steps[payload.Index-1]
	open := step.resolved.IsZero() && !step.lostSelection()
	switch event.Kind {
	case "ConditionWaitSatisfied":
		log.recordConditionSignal(event, payload, step.lostSelection())
		if open {
			var resolution struct {
				At time.Time `json:"resolved_at"`
			}
			if err := json.Unmarshal(event.Payload, &resolution); err != nil {
				return errors.New("condition wait has an invalid resolution time")
			}
			step.condition.time = resolution.At
			step.resolved, step.resolvedAt = event.Recorded, event.Sequence
		}
	case "TimerScheduled":
		step.condition.timerID = payload.TimerID
	case "TimerCancelled":
		step.condition.timerCancelled = true
	case "TimerFired":
		if open {
			step.condition.fired = true
			step.resolved, step.resolvedAt = event.Recorded, event.Sequence
		}
	default:
		return errors.New("unsupported condition timer history event")
	}
	return nil
}

type parallelConditionMember parallelPosition

func (member parallelConditionMember) wire() parallelGroup {
	return parallelPosition(member).wireWithKind("condition", conditionGroupID(member))
}

// acceptsCondition reports whether a condition can be the next step: a member
// of the group that is being recorded, or the start of a new operation.
func acceptsCondition(steps []replayStep, member parallelConditionMember) bool {
	if member.base != 0 && member.index != 0 {
		previous := member
		previous.index--
		return len(steps) != 0 && steps[len(steps)-1].parallelCondition == previous && member.base+member.index == len(steps)+1
	}
	return (member.base == 0 || member.base == len(steps)+1) && acceptsNextSchedule(steps, parallelBarrierMember{})
}

// conditionGroupEnd is the index after the last step of the condition group
// that starts at first.
func conditionGroupEnd(steps []replayStep, first int) int {
	end := first
	for end < len(steps) && steps[end].parallelCondition.base == steps[first].parallelCondition.base {
		end++
	}
	return end
}

func conditionGroupSettled(steps []replayStep, base int) bool {
	group := steps[base-1 : conditionGroupEnd(steps, base-1)]
	return len(group) >= group[0].parallelCondition.size && !slices.ContainsFunc(group, func(step replayStep) bool {
		return step.resolved.IsZero()
	})
}
