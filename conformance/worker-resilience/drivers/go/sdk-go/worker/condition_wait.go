package worker

import (
	"errors"
	"fmt"
	"strings"
	"time"
	"unicode/utf8"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/workflow"
)

type conditionFields struct {
	Key      string `json:"condition_key,omitempty"`
	Revision string `json:"condition_definition_fingerprint,omitempty"`
	Timeout  *int64 `json:"timeout_seconds,omitempty"`
}

// conditionWait is a condition that the workflow waits for.
type conditionWait struct {
	fields    conditionFields
	predicate func() bool
	source    workflowcontext.Source
	// ordinal counts the workflow's conditions.
	ordinal uint64
	// step is the index of its recorded wait.
	step int
	// satisfied is the wait's result, once it has ended.
	satisfied, ended bool
}

func newConditionWait(options workflowcontext.Condition, predicate func() bool, source workflowcontext.Source) (*conditionWait, error) {
	if options.Key == "" || strings.TrimSpace(options.Key) != options.Key || !utf8.ValidString(options.Key) ||
		utf8.RuneCountInString(options.Key) > 191 || strings.ContainsRune(options.Key, 0) {
		return nil, errors.New("condition key must be 1 to 191 UTF-8 characters without surrounding whitespace or NUL")
	}
	if !workflowRevisionPattern.MatchString(options.Revision) {
		return nil, errors.New("condition requires a valid authored predicate revision")
	}
	if options.Timeout < 0 || options.Timeout%time.Second != 0 {
		return nil, errors.New("condition timeout must be a non-negative whole-second duration")
	}
	if predicate == nil {
		return nil, errors.New("condition requires a predicate")
	}
	wait := &conditionWait{predicate: predicate, source: source,
		fields: conditionFields{Key: options.Key, Revision: "revision:v1:" + options.Revision}}
	if options.Timeout > 0 {
		seconds := int64(options.Timeout / time.Second)
		wait.fields.Timeout = &seconds
	}
	return wait, nil
}

func (wait *conditionWait) open(sequence int) workflowCommand {
	return workflowCommand{Type: "open_condition_wait", Sequence: sequence, conditionFields: wait.fields, source: wait.source}
}

func (wait *conditionWait) resolve(sequence int) workflowCommand {
	return workflowCommand{Type: resolveConditionCommand, Sequence: sequence, source: wait.source}
}

const resolveConditionCommand = "resolve_condition_wait"

func later(left, right time.Time) time.Time {
	if right.After(left) {
		return right
	}
	return left
}

func (r *workflowReplay) awaitCondition(options workflowcontext.Condition, predicate func() bool, _ workflowcontext.ReadOnlyContext, source workflowcontext.Source) (bool, error) {
	if err := r.canRun(); err != nil {
		return false, err
	}
	scope := r.takeScope()
	wait, err := newConditionWait(options, predicate, source)
	if err != nil {
		r.fault = err
		return false, err
	}
	wait.ordinal = r.nextCondition
	r.nextCondition++
	if err := r.beginCondition(); err != nil {
		return false, err
	}
	if !r.recordsCondition(wait) {
		if holds, err := r.conditionHolds(wait, scope); holds || err != nil {
			return holds, err
		}
		if err := r.scopeMember(scope, conditionWaitMember); err != nil {
			return false, err
		}
		if err := r.beforeSchedule("condition", scope, source); err != nil {
			return false, err
		}
		if r.cursor == len(r.steps) {
			command := wait.open(r.nextSequence())
			command.scopeCommand = memberScope(scope)
			return false, r.yield(&command)
		}
		return false, r.wrongCondition(wait)
	}
	for r.steps[r.cursor].condition.next != 0 {
		if err := r.advance(r.now); err != nil {
			return false, err
		}
	}
	step := r.steps[r.cursor]
	if err := r.sameScope(step, scope, "condition wait", source); err != nil {
		return false, err
	}
	if err := r.atWait(step, "condition", source); err != nil {
		return false, err
	}
	if step.waitStop != nil {
		return false, r.raiseStoppedWait(step)
	}
	wait.step = r.cursor
	if !step.resolved.IsZero() {
		if err := r.endCondition(wait, 1); err != nil {
			return false, err
		}
		return wait.satisfied, r.advance(r.now)
	}
	if err := r.resolveConditions([]*conditionWait{wait}, 1); err != nil {
		return false, err
	}
	if !wait.ended {
		return false, r.yield(nil)
	}
	return true, r.advance(r.now)
}

// recordsCondition reports whether the next recorded step is this condition's
// own wait.
func (r *workflowReplay) recordsCondition(wait *conditionWait) bool {
	if r.cursor == len(r.steps) {
		return false
	}
	step := r.steps[r.cursor]
	return step.condition != nil && step.selectionHistory == nil && step.parallelCondition.base == 0 &&
		r.sameCondition(wait, step.condition)
}

func (r *workflowReplay) sameCondition(wait *conditionWait, recorded *conditionStep) bool {
	return r.sameOccurrence(wait, recorded) && recorded.Key == wait.fields.Key && recorded.Revision == wait.fields.Revision
}

// conditionHolds reports whether a condition is already true when the
// workflow reaches it. A workflow task then records its wait together with
// its end, and the workflow goes on. History records nothing for one that a
// worker before Server 3.77.0 reached, or in a scope that is already
// cancelled, where no step can follow.
func (r *workflowReplay) conditionHolds(wait *conditionWait, scope string) (bool, error) {
	if !r.evaluateCondition(wait.predicate) || r.fault != nil {
		return false, r.fault
	}
	if r.cursor < len(r.steps) || r.offline || r.observing || r.scopes.delivered(scope, r.cursor) != nil {
		return true, nil
	}
	command := wait.open(r.nextSequence())
	command.scopeCommand = memberScope(scope)
	r.prefix = append(r.prefix, command, wait.resolve(command.Sequence))
	r.now = later(r.now, r.taskStarted)
	return true, nil
}

// endCondition replays the recorded end of a condition's wait. The messages
// before it made the condition true, or left it false until its time limit.
func (r *workflowReplay) endCondition(wait *conditionWait, span int) error {
	step := r.steps[wait.step]
	if err := r.runMessages(span, step.resolvedAt); err != nil {
		return err
	}
	if step.condition.fired {
		r.now = later(r.now, step.resolved)
	}
	wait.satisfied, wait.ended = r.evaluateCondition(wait.predicate), true
	if r.fault != nil {
		return r.fault
	}
	if step.condition.fired {
		return nil
	}
	if !wait.satisfied {
		return r.conditionMismatch("condition_wait_predicate_mismatch", "the condition is recorded as true, and now it is false", wait.source)
	}
	r.now = later(r.now, step.condition.time)
	return nil
}

// resolveConditions evaluates the open conditions with everything that has
// arrived, and ends the wait of each one that is true.
func (r *workflowReplay) resolveConditions(waits []*conditionWait, span int) error {
	if err := r.runMessages(span, 0); err != nil {
		return err
	}
	if r.offline || r.observing || r.stepAfter(span) < len(r.steps) {
		return r.yield(nil)
	}
	for _, wait := range waits {
		if wait.ended {
			continue
		}
		if !r.evaluateCondition(wait.predicate) || r.fault != nil {
			if r.fault != nil {
				return r.fault
			}
			continue
		}
		wait.satisfied, wait.ended = true, true
		r.prefix = append(r.prefix, wait.resolve(wait.step+1))
		r.now = later(r.now, r.taskStarted)
	}
	return nil
}

func (r *workflowReplay) evaluateCondition(predicate func() bool) bool {
	r.evaluatingCondition = true
	defer func() { r.evaluatingCondition = false }()
	return predicate()
}

// wrongCondition says how the next recorded step differs from a condition
// that waits.
func (r *workflowReplay) wrongCondition(wait *conditionWait) error {
	step := r.steps[r.cursor]
	switch {
	case step.condition == nil:
		return r.wrongCommand("condition wait", step.kind(), wait.source)
	case step.parallelCondition.base != 0:
		return r.wrongCommand("condition wait", "parallel condition", wait.source)
	case step.selectionHistory != nil:
		return r.wrongCommand("condition wait", "selection", wait.source)
	}
	if err := r.matchCondition(wait, step); err != nil {
		return err
	}
	return r.conditionMismatch("condition_wait_occurrence_history_mismatch", "recorded condition belongs to another logical wait", wait.source)
}

// matchCondition compares a condition with its recorded wait.
func (r *workflowReplay) matchCondition(wait *conditionWait, step replayStep) error {
	recorded := step.condition
	switch {
	case wait.fields.Key != recorded.Key:
		return r.conditionMismatch("condition_wait_key_mismatch", "workflow changed the recorded condition key", wait.source)
	case wait.fields.Revision != recorded.Revision:
		return r.conditionMismatch("condition_wait_definition_history_mismatch", "workflow changed the recorded predicate revision", wait.source)
	}
	return nil
}

func (r *workflowReplay) conditionMismatch(reason, detail string, source workflowcontext.Source) error {
	r.fault = shapeMismatch(r.cursor+1, "condition wait", "condition wait", reason, detail, source)
	return r.fault
}

func (r *workflowReplay) executeSignalHandler(handler registeredHandler[workflow.Context], view workflowcontext.ReadOnlyContext, frame []byte, live bool) (err error) {
	defer func() {
		if cause := recover(); cause != nil {
			err = fmt.Errorf("workflow signal handler panicked: %v", cause)
		}
	}()
	ctx, stop := r.handlerContext(view, live)
	defer stop()
	_, err = handler.execute(workflow.Context(ctx), frame, r.watch.run)
	return err
}

type signalHandlerFault struct {
	sequence int
	cause    error
}

func (err *signalHandlerFault) Error() string {
	return fmt.Sprintf("Go workflow signal handler failed: %v", err.cause)
}

func (err *signalHandlerFault) Unwrap() error { return err.cause }
