package worker

import (
	"encoding/json"
	"errors"
	"time"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

const cancelSelectionCommand = "cancel_selection_operation"

func selectionKeyOf(member workflowcontext.SelectMember) string {
	if member.Kind == "signal" {
		encoded, _ := json.Marshal(member.Name)
		return string(encoded)
	}
	return `"` + member.Kind + `"`
}

// selectionLeaf is one command sequence of a selection: a member, or one
// child of a group member.
type selectionLeaf struct {
	workflowcontext.SelectMember
	planned selectionMember
}

// selectionCondition is a condition member's authored wait.
type selectionCondition struct {
	*conditionWait
	member   int
	position int
}

func (r *workflowReplay) selectMembers(members []workflowcontext.SelectMember, view workflowcontext.ReadOnlyContext, source workflowcontext.Source) (workflowcontext.Selection, error) {
	var result workflowcontext.Selection
	if err := r.canRun(); err != nil {
		return result, err
	}
	if err := r.scopeMember(r.takeScope(), "a selection"); err != nil {
		return result, err
	}
	if len(members) != selectionSize {
		r.fault = errors.New("workflow selection has an unsupported member pair")
		return result, r.fault
	}
	group, admitted := selectionPair(members[0].Kind, members[1].Kind)
	if !admitted || selectionKeyOf(members[0]) == selectionKeyOf(members[1]) {
		r.fault = errors.New("workflow selection has an unsupported member pair")
		return result, r.fault
	}
	base := r.nextSequence()
	var leaves []selectionLeaf
	var condition *selectionCondition
	waits := false
	for index, member := range members {
		children := []workflowcontext.SelectMember{member}
		if member.Kind == "group" {
			children = member.Group
		}
		if len(children) == 0 || len(leaves)+len(children) > parallelBatchLimit {
			r.fault = errors.New("workflow selection group has no children or exceeds the command batch limit")
			return result, r.fault
		}
		memberBase := base + len(leaves)
		for _, child := range children {
			if member.Kind == "group" && child.Kind != "child" {
				r.fault = errors.New("workflow selection group holds a member that is not a child workflow")
				return result, r.fault
			}
			leaves = append(leaves, selectionLeaf{SelectMember: child, planned: selectionMember{
				base: base, index: len(leaves), member: index, memberBase: memberBase, memberSize: len(children),
				key: selectionKeyOf(member), kind: member.Kind, group: group,
			}})
		}
		switch member.Kind {
		case "child", "signal", "group":
			waits = true
		case "condition":
			waits = true
			wait, err := newConditionWait(member.Condition, member.Predicate, source)
			if err != nil {
				r.fault = err
				return result, err
			}
			condition = &selectionCondition{conditionWait: wait, member: index, position: len(leaves) - 1}
		}
	}
	for index := range leaves {
		leaves[index].planned.size = len(leaves)
	}
	delays := make([]int64, len(leaves))
	for index, leaf := range leaves {
		if leaf.Kind == "timer" {
			delay, err := r.timerDelay(leaf.Delay)
			if err != nil {
				r.fault = err
				return result, err
			}
			delays[index] = delay
		}
	}
	if waits {
		winner, err := r.decidedBySignal(members, source)
		if err != nil || winner >= 0 {
			if err == nil {
				result.Winner, result.Cancel = winner, cancelUnstarted(members[1-winner])
			}
			return result, err
		}
	}
	if condition != nil {
		won, err := r.decidedByCondition(condition, base)
		if err != nil || won {
			result.Winner, result.Satisfied = condition.member, condition.satisfied
			result.Cancel = cancelUnstarted(members[1-condition.member])
			return result, err
		}
	}
	if cancelled, err := r.groupCancellation(base, len(leaves), source); cancelled {
		return result, err
	}
	if r.cursor == len(r.steps) {
		return result, r.scheduleSelection(leaves, delays, condition, source)
	}
	block, complete := selectionSteps(r.steps, r.cursor+1)
	matches := complete && len(block) == len(leaves)
	for index, leaf := range leaves {
		if !matches {
			break
		}
		step := block[index]
		matches = step.selection == leaf.planned
		switch leaf.Kind {
		case "activity":
			matches = matches && step.activity != nil && step.activity.name == leaf.Name
		case "timer":
			// The recorded duration applies.
		case "child":
			matches = matches && step.child != nil && step.child.identity.WorkflowType == leaf.Name &&
				step.child.identity.RequestedID == leaf.Child.WorkflowID
		case "signal":
			matches = matches && step.signal != nil && step.signal.name == leaf.Name
		case "condition":
			matches = matches && step.condition != nil
			if matches {
				if err := r.matchCondition(condition.conditionWait, step); err != nil {
					return result, err
				}
			}
		}
	}
	if !matches {
		return result, r.wrongCommand("recorded selection", r.steps[r.cursor].kind(), source)
	}
	for index, leaf := range leaves {
		if leaf.Kind != "activity" {
			continue
		}
		if err := r.checkArguments(block[index].activity, "activity", base+index, leaf.Arguments, source); err != nil {
			return result, err
		}
	}
	history := block[0].selectionHistory
	decided := condition != nil && history.resolvedAt != 0 && history.winner == condition.member && !r.steps[history.condition-1].condition.fired
	if cancel := r.cancellation; cancel != nil && cancel.delivery == 0 && !decided &&
		(history.resolvedAt == 0 || history.resolvedAt >= cancel.request) {
		return result, r.requestGroupCancellation(base, len(leaves))
	}
	span := selectionSpan(r.steps, r.cursor)
	if condition != nil {
		condition.step = history.condition - 1
	}
	switch {
	case history.resolvedAt != 0:
		clock, err := r.selectionWinnerOutcome(&result, members[history.winner], block, history, condition, span)
		if err != nil {
			return result, err
		}
		result.Winner = history.winner
		if err := r.advanceBy(span, clock); err != nil {
			return result, err
		}
	case condition == nil:
		return result, r.yield(nil)
	default:
		// The condition is the only member that the workflow decides itself.
		if err := r.resolveConditions([]*conditionWait{condition.conditionWait}, span); err != nil {
			return result, err
		}
		if !condition.ended {
			return result, r.yield(nil)
		}
		result.Winner, result.Satisfied = condition.member, true
		if err := r.advanceBy(span, r.now); err != nil {
			return result, err
		}
	}
	// The loser's first command sequence. An activity or timer member
	// spans one sequence.
	loser := block[0]
	if result.Winner == 0 {
		loser = block[len(block)-1]
	}
	if kind := loser.selection.kind; kind != "activity" && kind != "timer" {
		result.Cancel = func(workflowcontext.Source) error {
			return errLoserStays
		}
		return result, nil
	}
	result.Cancel = func(source workflowcontext.Source) error {
		return r.cancelSelectionLoser(history, loser, source)
	}
	return result, nil
}

// decidedByCondition reports whether the condition member is already true when
// the selection begins. It then wins, and nothing else starts.
func (r *workflowReplay) decidedByCondition(condition *selectionCondition, base int) (bool, error) {
	condition.ordinal = r.nextCondition
	r.nextCondition++
	if err := r.beginCondition(); err != nil {
		return false, err
	}
	if r.recordsCondition(condition.conditionWait) {
		condition.step = r.cursor
		if r.steps[r.cursor].resolved.IsZero() {
			return false, r.conditionMismatch("condition_wait_predicate_mismatch", "the selection's decided condition has no recorded end", condition.source)
		}
		if err := r.endCondition(condition.conditionWait, 1); err != nil {
			return false, err
		}
		return true, r.advance(r.now)
	}
	if r.recordsSelection(condition, base) {
		return false, nil
	}
	holds, err := r.conditionHolds(condition.conditionWait, rootScope)
	condition.satisfied = holds
	return holds, err
}

// scheduleSelection sends every member's command in one batch.
func (r *workflowReplay) scheduleSelection(leaves []selectionLeaf, delays []int64, condition *selectionCondition, source workflowcontext.Source) error {
	if r.offline {
		return r.yield(nil)
	}
	base := leaves[0].planned.base
	if err := r.requestGroupCancellation(base, len(leaves)); err != nil {
		return err
	}
	explicitPolicy := false
	for _, leaf := range leaves {
		explicitPolicy = explicitPolicy || leaf.Activity.CancellationPolicy != "" || leaf.Child.CancellationPolicy != ""
	}
	if len(r.prefix)+len(leaves) > parallelBatchLimit || explicitPolicy {
		r.fault = errors.New("workflow selection has too many members, or one with a cancellation policy")
		return r.fault
	}
	for index, leaf := range leaves {
		var command workflowCommand
		switch leaf.Kind {
		case "activity":
			command = activityCommand(leaf.Name, leaf.Arguments, leaf.Activity, source)
		case "timer":
			command = workflowCommand{Type: "start_timer", DelaySeconds: delays[index], source: source}
		case "child":
			command = childWorkflowCommand(leaf.Name, leaf.Arguments, leaf.Child, source)
		case "signal":
			command = workflowCommand{Type: "open_signal_wait", SignalName: leaf.Name, source: source}
		case "condition":
			command = condition.open(0)
		}
		command.Sequence, command.parallelGroup = base+index, leaf.planned.wire()
		r.prefix = append(r.prefix, command)
	}
	return r.yield(nil)
}

// selectionWinnerOutcome reads the recorded winner's result or failure. It
// returns the workflow clock after the selection.
func (r *workflowReplay) selectionWinnerOutcome(result *workflowcontext.Selection, member workflowcontext.SelectMember, block []replayStep, history *selectionHistory, condition *selectionCondition, span int) (time.Time, error) {
	winner := r.steps[history.terminal]
	switch member.Kind {
	case "group":
		if winner.child.failure != nil {
			result.Failure = winner.child.failure
			return winner.resolved, nil
		}
		offset := 0
		for _, step := range block {
			if step.selection.member != history.winner {
				continue
			}
			if err := r.decodeChildResult(step.child, member.Group[offset].Destination); err != nil {
				return time.Time{}, err
			}
			offset++
		}
		return winner.resolved, nil
	case "condition":
		condition.step = history.terminal
		err := r.endCondition(condition.conditionWait, span)
		result.Satisfied = condition.satisfied
		return r.now, err
	}
	switch {
	case winner.activity != nil:
		if winner.activity.failure != nil {
			result.Failure = winner.activity.failure
		} else if err := r.decodeActivityResult(winner.activity, member.Destination); err != nil {
			return time.Time{}, err
		}
	case winner.child != nil:
		if winner.child.failure != nil {
			result.Failure = winner.child.failure
		} else if err := r.decodeChildResult(winner.child, member.Destination); err != nil {
			return time.Time{}, err
		}
	case winner.signal != nil:
		if err := r.decodeSignal(winner.signal.receipt, member.Destination); err != nil {
			return time.Time{}, err
		}
	}
	return winner.resolved, nil
}

func (r *workflowReplay) nextSelectionCancellation() *selectionHistory {
	var next *selectionHistory
	for _, group := range r.cancelSelections {
		if !group.consumed && (next == nil || group.cancelledAt < next.cancelledAt) {
			next = group
		}
	}
	return next
}

func (r *workflowReplay) cancelSelectionLoser(group *selectionHistory, loser replayStep, source workflowcontext.Source) error {
	if err := r.canExecute(); err != nil {
		return err
	}
	if group.consumed {
		return nil
	}
	if group.cancelledAt != 0 {
		if r.nextSelectionCancellation() != group || r.cursor != group.cancelCursor {
			r.fault = errors.New("workflow selection cancellation moved from its recorded position")
			return r.fault
		}
		group.consumed = true
		return nil
	}
	cut := r.historySize
	if len(r.turns) != 0 {
		cut = r.currentTurn().HistoryStart
	} else if r.cursor < len(r.steps) {
		cut = r.steps[r.cursor].openedAt - 1
	}
	if loser.resolvedAt != 0 && loser.resolvedAt <= cut {
		group.consumed = true
		return nil
	}
	if r.offline && r.cursor == len(r.steps) {
		return r.yield(nil)
	}
	if r.offline || r.cursor < len(r.steps) || len(r.prefix) >= parallelBatchLimit {
		r.fault = errors.New("workflow selection cancellation has no matching recorded command or live capability")
		return r.fault
	}
	group.consumed = true
	r.prefix = append(r.prefix, workflowCommand{
		Type: cancelSelectionCommand, selectionReceipt: loser.selection.cancellation(loser.id), source: source,
	})
	return nil
}
