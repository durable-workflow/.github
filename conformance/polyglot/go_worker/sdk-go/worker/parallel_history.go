package worker

import (
	"errors"
	"fmt"
	"math"
	"slices"
)

const parallelBatchLimit = 1000

type parallelGroupFrame struct {
	selectionMemberFields
	ID     string `json:"parallel_group_id,omitempty"`
	Kind   string `json:"parallel_group_kind,omitempty"`
	Base   int    `json:"parallel_group_base_sequence,omitempty"`
	Size   int    `json:"parallel_group_size,omitempty"`
	Index  *int   `json:"parallel_group_index,omitempty"`
	Mode   string `json:"parallel_group_mode,omitempty"`
	Policy string `json:"parallel_group_policy,omitempty"`
}

type parallelGroup struct {
	parallelGroupFrame
	Path []parallelGroupFrame `json:"parallel_group_path,omitempty"`
}

type parallelPosition struct {
	base  int
	size  int
	index int
}

type parallelBarrierMember struct {
	parallelPosition
	kind string
	nest string
	// policy is the outermost group's recorded failure policy, or empty
	// for the default.
	policy string
}

// Explicit parallel group failure policies (Server parallel-all-groups
// contract version 1).
const (
	groupPolicyPropagate       = "propagate"
	groupPolicyCancelRemaining = "cancel_remaining"
	groupPolicySettle          = "settle"
)

// groupPolicies lists the policies in the Server's canonical order.
var groupPolicies = []string{groupPolicyPropagate, groupPolicyCancelRemaining, groupPolicySettle}

func (member parallelBarrierMember) wire() parallelGroup {
	return member.wireWithKind(member.kind,
		fmt.Sprintf("%s:%d:%d", parallelBarrierPrefix(member.kind), member.base, member.size))
}

// parallelBarrierPrefix names a group's ID by its kind: one kind of leaf,
// or "mixed" for activities and timers together (Server parallel-all-groups
// contract).
func parallelBarrierPrefix(kind string) string {
	switch kind {
	case "activity":
		return "parallel-activities"
	case "child":
		return "parallel-children"
	case "mixed":
		return "parallel-calls"
	}
	return "parallel-timers"
}

func (member parallelBarrierMember) belongsTo(group parallelBarrierMember) bool {
	return member.base == group.base && member.size == group.size && member.kind == group.kind
}

func (member parallelPosition) wireWithKind(kind, id string) parallelGroup {
	index := member.index
	frame := parallelGroupFrame{ID: id, Kind: kind, Base: member.base, Size: member.size, Index: &index}
	return parallelGroup{parallelGroupFrame: frame, Path: []parallelGroupFrame{frame}}
}

// barrier reads a leaf's group membership. kind is the leaf's own kind. The
// member is keyed by the outermost frame of the leaf's path, which is the
// barrier every leaf of a nested group shares; nest records the inner
// frames. The top-level fields repeat the innermost frame (Server
// parallel-all-groups contract).
func (group parallelGroup) barrier(sequence int, kind string) (parallelBarrierMember, error) {
	top := group.parallelGroupFrame
	if top == (parallelGroupFrame{}) && group.Path == nil {
		return parallelBarrierMember{}, nil
	}
	invalid := errors.New("workflow history has invalid or unsupported parallel group metadata")
	path := group.Path
	if len(path) == 0 || len(path) > parallelBatchLimit || top.Index == nil {
		return parallelBarrierMember{}, invalid
	}
	inner := path[len(path)-1]
	if inner.Index == nil || top.ID != inner.ID || top.Kind != inner.Kind || top.Base != inner.Base ||
		top.Size != inner.Size || *top.Index != *inner.Index || top.Mode != inner.Mode || top.Policy != inner.Policy {
		return parallelBarrierMember{}, invalid
	}
	for i, frame := range path {
		if frame.Index == nil || frame.Base < 1 || frame.Size < 1 || frame.Size > parallelBatchLimit ||
			frame.Base > math.MaxInt-frame.Size || *frame.Index < 0 || *frame.Index >= frame.Size ||
			(frame.Mode != "" && frame.Mode != "all") ||
			// Every frame names the outermost group's policy.
			frame.Policy != path[0].Policy || (frame.Policy != "" && !slices.Contains(groupPolicies, frame.Policy)) ||
			(frame.Kind != kind && frame.Kind != "mixed") ||
			frame.ID != fmt.Sprintf("%s:%d:%d", parallelBarrierPrefix(frame.Kind), frame.Base, frame.Size) {
			return parallelBarrierMember{}, invalid
		}
		if sequence != frame.Base+*frame.Index {
			return parallelBarrierMember{}, errors.New("parallel member sequence does not match its authored position")
		}
		if i > 0 {
			outer := path[i-1]
			if frame.Base < outer.Base || frame.Base+frame.Size > outer.Base+outer.Size || frame.Size >= outer.Size {
				return parallelBarrierMember{}, invalid
			}
		}
	}
	outer := path[0]
	return parallelBarrierMember{
		parallelPosition: parallelPosition{base: outer.Base, size: outer.Size, index: *outer.Index},
		kind:             outer.Kind, nest: nestKey(path[1:]), policy: outer.Policy,
	}, nil
}

// nestKey identifies a leaf's inner group frames, so two leaves of one
// barrier compare equal only with the same nesting.
func nestKey(frames []parallelGroupFrame) string {
	key := ""
	for _, frame := range frames {
		key += fmt.Sprintf("%s/%d;", frame.ID, *frame.Index)
	}
	return key
}

func (group parallelGroup) position(kind, prefix string) (parallelPosition, error) {
	top := group.parallelGroupFrame
	if top == (parallelGroupFrame{}) && group.Path == nil {
		return parallelPosition{}, nil
	}
	invalid := errors.New("workflow history has invalid or unsupported parallel group metadata")
	if len(group.Path) != 1 || top.Index == nil || group.Path[0].Index == nil ||
		top.Kind != kind || top.Base < 1 || top.Size < 1 || top.Size > parallelBatchLimit ||
		top.Base > math.MaxInt-top.Size ||
		*top.Index < 0 || *top.Index >= top.Size ||
		(top.Mode != "" && top.Mode != "all") || top.Policy != "" {
		return parallelPosition{}, invalid
	}
	member := parallelPosition{base: top.Base, size: top.Size, index: *top.Index}
	path := group.Path[0]
	if top.ID != fmt.Sprintf("%s:%d:%d", prefix, top.Base, top.Size) || path.ID != top.ID || path.Kind != top.Kind ||
		path.Base != top.Base || path.Size != top.Size || *path.Index != member.index ||
		(path.Mode != "" && path.Mode != "all") || path.Policy != "" {
		return parallelPosition{}, invalid
	}
	return member, nil
}

// closeCancelledWait ends the last step if the run's cancellation was delivered
// there and the cleanup goes on. Until then the wait stays open, to validate a
// signal that arrived with the cancellation.
func closeCancelledWait(steps []replayStep) {
	if len(steps) == 0 {
		return
	}
	last := &steps[len(steps)-1]
	if last.cancellation != nil && last.resolved.IsZero() && last.parallelBarrier.base == 0 && last.selectionHistory == nil {
		last.resolved, last.resolvedAt = last.cancellation.at, last.cancellation.delivery
	}
}

func acceptsNextSchedule(steps []replayStep, member parallelBarrierMember) bool {
	beginning := member.base == 0 || member.index == 0
	// A scope cancellation request is not a wait. An update handler can
	// record one while an earlier operation is still open.
	for len(steps) != 0 && steps[len(steps)-1].scopeStep != nil && steps[len(steps)-1].scopeStep.request {
		steps = steps[:len(steps)-1]
	}
	if len(steps) == 0 {
		return beginning
	}
	previous := steps[len(steps)-1]
	if previous.cancellation != nil && previous.parallelCondition.base != 0 {
		return beginning
	}
	if previous.cancellation != nil && (previous.selectionHistory != nil || previous.parallelBarrier.base != 0) {
		// A cancellation delivered at the group settled it.
		return beginning && (previous.selectionHistory == nil || previous.selection.index == previous.selection.size-1) &&
			(previous.parallelBarrier.base == 0 || previous.parallelBarrier.index == previous.parallelBarrier.size-1)
	}
	if previous.selectionHistory != nil {
		last := previous.selection.reopen || previous.selection.index == previous.selection.size-1
		return beginning && last && previous.selectionHistory.resolvedAt != 0
	}
	if group := previous.parallelCondition; group.base != 0 {
		return beginning && conditionGroupSettled(steps, group.base)
	}
	group := previous.parallelBarrier
	if group.base == 0 {
		return beginning && !previous.resolved.IsZero()
	}
	if !beginning {
		return member.belongsTo(group) && member.index == group.index+1
	}
	if group.index != group.size-1 {
		return false
	}
	return barrierOutcome(steps[group.base-1:]).sequence != 0
}

type parallelBarrierOutcome struct {
	sequence int
	member   int
	failed   bool
}

// A barrier wakes on its first recorded activity failure or the last success.
// A settled barrier wakes only when every member has an outcome.
func barrierOutcome(steps []replayStep) parallelBarrierOutcome {
	settle := len(steps) != 0 && steps[0].parallelBarrier.policy == groupPolicySettle
	var last, failure parallelBarrierOutcome
	allResolved := true
	for index, step := range steps {
		if step.resolvedAt == 0 {
			allResolved = false
			continue
		}
		failed := step.activity != nil && step.activity.failure != nil || step.child != nil && step.child.failure != nil
		if failed && (failure.sequence == 0 || step.resolvedAt < failure.sequence) {
			failure = parallelBarrierOutcome{sequence: step.resolvedAt, member: index, failed: true}
		}
		if step.resolvedAt > last.sequence {
			last = parallelBarrierOutcome{sequence: step.resolvedAt, member: index}
		}
	}
	if failure.failed && !settle {
		return failure
	}
	if allResolved {
		return last
	}
	return parallelBarrierOutcome{}
}

// recordBarrierTimerCloseCleanup consumes Native's cancellation of a group's
// timer that was still open when the run closed: the group returned at a
// failure, and the workflow closed the run without waiting for the timer.
func recordBarrierTimerCloseCleanup(event historyEvent, payload stepEvent, steps []replayStep) error {
	invalid := errors.New("timer close cleanup does not match an open sibling of a failed group")
	if event.CommandID != "" || event.Recorded.IsZero() || payload.Index < 1 || payload.Index > len(steps) {
		return invalid
	}
	step := &steps[payload.Index-1]
	group := step.parallelBarrier
	member, err := payload.parallelGroup.barrier(payload.Index, "timer")
	if err != nil || group.base == 0 || member != group || len(steps)-group.base+1 < group.size ||
		stepLeafKind(*step) != "timer" || step.resolvedAt != 0 || step.groupCancelled || payload.TimerID != step.id ||
		!barrierOutcome(steps[group.base-1:group.base-1+group.size]).failed {
		return invalid
	}
	step.groupCancelled = true
	return nil
}

// Native cancels outstanding activities as part of failing the whole run.
// That cleanup is retained history, not a command or a barrier outcome.
func recordBarrierCloseCleanup(event historyEvent, payload stepEvent, steps []replayStep) error {
	invalid := errors.New("activity close cleanup does not match a pending barrier sibling")
	if event.CommandID != "" || event.Recorded.IsZero() || payload.Index < 1 || payload.Index > len(steps) {
		return invalid
	}
	step := &steps[payload.Index-1]
	group := step.parallelBarrier
	member, err := payload.parallelGroup.barrier(payload.Index, "activity")
	if err != nil || group.base == 0 || member != group || len(steps)-group.base+1 < group.size ||
		step.activity == nil || step.activity.stop != nil || step.resolvedAt != 0 ||
		payload.ActivityID != step.id || payload.Activity != step.activity.name ||
		!barrierOutcome(steps[group.base-1:group.base-1+group.size]).failed {
		return invalid
	}
	attempt := step.activity.attempt
	if attempt == "" {
		attempt = step.activity.previousAttempt
	}
	if payload.AttemptID != attempt {
		return invalid
	}
	step.activity.stop = &activityStopHistory{eventID: event.ID, attemptID: attempt, recordedAt: event.Recorded}
	return nil
}
