package worker

import (
	"errors"
	"fmt"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

func conditionGroupID(member parallelConditionMember) string {
	return fmt.Sprintf("parallel-calls:%d:%d", member.base, member.size)
}

func (group parallelGroup) condition() (parallelConditionMember, error) {
	member, err := group.position("condition", "parallel-calls")
	return parallelConditionMember(member), err
}

// parallelConditions waits until each condition of a group has ended. The
// conditions that were already true aren't among them.
func (r *workflowReplay) parallelConditions(waits []*conditionWait, source workflowcontext.Source) error {
	if err := r.beginCondition(); err != nil {
		return err
	}
	base := r.nextSequence()
	if cancelled, err := r.groupCancellation(base, len(waits), source); cancelled {
		return err
	}
	member := func(index int) parallelConditionMember {
		return parallelConditionMember{base: base, size: len(waits), index: index}
	}
	if r.cursor == len(r.steps) {
		if err := r.requestGroupCancellation(base, len(waits)); err != nil {
			return err
		}
		if len(r.prefix)+len(waits) > parallelBatchLimit {
			r.fault = errors.New("parallel condition waits exceed the command batch limit")
			return r.fault
		}
		for index, wait := range waits {
			command := wait.open(base + index)
			command.parallelGroup = member(index).wire()
			r.prefix = append(r.prefix, command)
		}
		return r.yield(nil)
	}
	for index, wait := range waits {
		wait.step = r.cursor + index
		if wait.step >= len(r.steps) || r.steps[wait.step].condition == nil || r.steps[wait.step].parallelCondition != member(index) {
			return r.conditionMismatch("parallel_condition_identity_mismatch", "recorded condition does not match its authored sibling", wait.source)
		}
		if err := r.matchCondition(wait, r.steps[wait.step]); err != nil {
			return err
		}
		for r.steps[wait.step].condition.next != 0 {
			wait.step = r.steps[wait.step].condition.next - 1
		}
	}
	span := conditionGroupEnd(r.steps, r.cursor) - r.cursor
	open := len(waits)
	for ; open > 0; open-- {
		var next *conditionWait
		for _, wait := range waits {
			if at := r.steps[wait.step].resolvedAt; !wait.ended && at != 0 && (next == nil || at < r.steps[next.step].resolvedAt) {
				next = wait
			}
		}
		if next == nil {
			break
		}
		if err := r.endCondition(next, span); err != nil {
			return err
		}
	}
	if open > 0 {
		if err := r.requestGroupCancellation(base, len(waits)); err != nil {
			return err
		}
		if err := r.runMessages(span, 0); err != nil {
			return err
		}
		if next := r.stepAfter(span); next < len(r.steps) {
			return r.wrongCommand("parallel condition", r.steps[next].kind(), source)
		}
		if err := r.resolveConditions(waits, span); err != nil {
			return err
		}
		for _, wait := range waits {
			if !wait.ended {
				return r.yield(nil)
			}
		}
	}
	return r.advanceBy(span, r.now)
}
