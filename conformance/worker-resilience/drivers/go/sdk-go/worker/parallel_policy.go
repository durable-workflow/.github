package worker

import (
	"errors"
)

const (
	// groupPoliciesCapability is the worker capability and manifest key
	// that registers parallel group failure policies.
	groupPoliciesCapability = "parallel_group_policies"
	groupPoliciesVersion    = 1
	// groupCancellationSchema names the cause Native records on a sibling
	// that a cancel_remaining group cancelled at its first failure.
	groupCancellationSchema = "durable-workflow.parallel-group-cancellation/v1"
)

// groupCancellationCause is the parallel_group_cancellation field of a
// sibling cancelled by a cancel_remaining group.
type groupCancellationCause struct {
	Schema          string `json:"schema"`
	Policy          string `json:"policy"`
	FailureSequence int    `json:"failure_event_sequence"`
	FailedMember    *int   `json:"failed_member_index"`
}

// recordGroupSiblingCancellation consumes Native's cancellation of an open
// sibling in a cancel_remaining group. It follows the group's first
// failure, names that failure and its member, and is a stop the workflow
// didn't author, so replay keeps the first failure as the outcome.
func recordGroupSiblingCancellation(event historyEvent, payload stepEvent, steps []replayStep) error {
	invalid := errors.New("parallel group cancellation does not match an open sibling after the group's first failure")
	cause := payload.GroupCancellation
	if cause.Schema != groupCancellationSchema || cause.Policy != groupPolicyCancelRemaining || cause.FailedMember == nil ||
		event.CommandID != "" || event.Recorded.IsZero() || payload.Index < 1 || payload.Index > len(steps) {
		return invalid
	}
	step := &steps[payload.Index-1]
	group := step.parallelBarrier
	kind := "activity"
	if event.Kind == "TimerCancelled" {
		kind = "timer"
	}
	member, err := payload.parallelGroup.barrier(payload.Index, kind)
	if err != nil || group.base == 0 || member != group || group.policy != groupPolicyCancelRemaining ||
		len(steps)-group.base+1 < group.size || step.resolvedAt != 0 || step.groupCancelled || stepLeafKind(*step) != kind {
		return invalid
	}
	outcome := barrierOutcome(steps[group.base-1 : group.base-1+group.size])
	if !outcome.failed || outcome.sequence != cause.FailureSequence || outcome.member != *cause.FailedMember ||
		event.Sequence <= outcome.sequence || outcome.member == group.index {
		return invalid
	}
	if kind == "activity" {
		if step.activity.stop != nil || payload.ActivityID != step.id || payload.Activity != step.activity.name {
			return invalid
		}
		step.activity.stop = &activityStopHistory{eventID: event.ID, attemptID: payload.AttemptID, recordedAt: event.Recorded}
	} else if payload.TimerID != step.id {
		return invalid
	}
	step.groupCancelled = true
	return nil
}
