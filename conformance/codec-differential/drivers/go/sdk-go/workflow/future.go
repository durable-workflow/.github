package workflow

import (
	"errors"
	"reflect"
	"sync"
	"time"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// Future is a durable operation prepared in the current workflow execution.
// PrepareActivity, PrepareChildWorkflow, PrepareTimer, PrepareSignal,
// PrepareCondition, PrepareChildGroup and PrepareServiceOperation create
// futures. Get, All and Select start the operation at that point in workflow
// history. Keep a future within the workflow execution that prepared it.
//
// More operation kinds may return a *Future in later releases. Their Get,
// All and Select behavior follows the rules documented here.
type Future[T any] struct {
	operation preparedOperation
	mu        sync.Mutex
	resolving bool
	resolved  bool
	result    T
	err       error
	// run and gather belong to a child group: run waits for its children,
	// and gather reads their results after the group wins a selection.
	run    func(Context, workflowcontext.Source) (T, error)
	gather func() T
}

type operationKind int

const (
	activityOperation operationKind = iota + 1
	timerOperation
	childOperation
	signalOperation
	conditionOperation
	groupOperation
	serviceOperationKind
)

func (kind operationKind) String() string {
	switch kind {
	case activityOperation:
		return "activity"
	case timerOperation:
		return "timer"
	case childOperation:
		return "child"
	case signalOperation:
		return "signal"
	case conditionOperation:
		return "condition"
	case groupOperation:
		return "group"
	case serviceOperationKind:
		return "service_operation"
	}
	return ""
}

type preparedOperation struct {
	kind      operationKind
	name      string
	arguments string
	options   workflowcontext.ActivityOptions
	delay     time.Duration
	child     workflowcontext.ChildWorkflowOptions
	condition workflowcontext.Condition
	predicate func() bool
	children  []Awaitable
}

// Awaitable is a future of any result type. Select takes Awaitable values so
// one call can wait on futures with different results. Only *Future
// implements it.
type Awaitable interface {
	prepared() preparedOperation
	claimSelection() error
	settle(won bool, failure error)
	release()
	destination() any
}

// PrepareActivity snapshots the activity arguments with default options.
// The first Get, All or Select call schedules the activity.
func PrepareActivity[In, Out any](ref durableworkflow.ActivityRef[In, Out], input In) (*Future[Out], error) {
	return PrepareActivityWithOptions(ref, input, ActivityOptions{})
}

// PrepareActivityWithOptions snapshots the activity arguments and options.
// The first Get, All or Select call schedules the activity.
func PrepareActivityWithOptions[In, Out any](ref durableworkflow.ActivityRef[In, Out], input In, options ActivityOptions) (*Future[Out], error) {
	prepared, err := options.prepare()
	if err != nil {
		return nil, err
	}
	name, arguments, err := activityArguments(ref, input)
	if err != nil {
		return nil, err
	}
	return &Future[Out]{operation: preparedOperation{
		kind: activityOperation, name: name, arguments: arguments, options: prepared,
	}}, nil
}

// PrepareChildWorkflow snapshots a child workflow's input with default
// policies. The first Get or All call starts the child.
func PrepareChildWorkflow[In, Out any](ref durableworkflow.WorkflowRef[In, Out], input In) (*Future[Out], error) {
	return PrepareChildWorkflowWithOptions(ref, input, ChildWorkflowOptions{})
}

// PrepareChildWorkflowWithOptions snapshots a child workflow's input and
// policies. The first Get or All call starts the child. In an All group, a
// child takes no explicit cancellation policy.
func PrepareChildWorkflowWithOptions[In, Out any](ref durableworkflow.WorkflowRef[In, Out], input In, options ChildWorkflowOptions) (*Future[Out], error) {
	name, arguments, prepared, err := childCall(ref, input, options)
	if err != nil {
		return nil, err
	}
	return &Future[Out]{operation: preparedOperation{
		kind: childOperation, name: name, arguments: arguments, child: prepared,
	}}, nil
}

// PrepareSignal prepares a wait for the next input of a signal, for Select.
// Get waits for the signal as AwaitSignal does, including in a cancellation
// scope. All does not take signal futures.
func PrepareSignal[In any](ref durableworkflow.SignalRef[In]) (*Future[In], error) {
	name := names.TrimWire(ref.Name())
	if !names.Valid(name) || reflect.TypeFor[In]().Kind() != reflect.Struct {
		return nil, errors.New("signal future requires a valid wire name and an input struct")
	}
	if names.Reserved(name) {
		return nil, errors.New("signal name " + name + " is reserved by the workflow runtime")
	}
	return &Future[In]{operation: preparedOperation{kind: signalOperation, name: name}}, nil
}

// PrepareCondition prepares a durable condition wait, for Select. Get waits
// for the predicate as AwaitCondition does: it returns true when the
// predicate holds and false when the timeout expires first. Like
// AwaitCondition, Get in a cancellation scope joins the scope. All does not
// take condition futures.
func PrepareCondition(options ConditionOptions, predicate func() bool) (*Future[bool], error) {
	if predicate == nil {
		return nil, errors.New("condition future requires a predicate")
	}
	return &Future[bool]{operation: preparedOperation{
		kind: conditionOperation, condition: workflowcontext.Condition(options), predicate: predicate,
	}}, nil
}

// PrepareChildGroup prepares child workflow futures as one durable group,
// for Select. The group owns the futures: Get on the group waits for all of
// them as All does and returns their results in order, and Get on each child
// future returns that child's outcome once the group has settled. As a
// Select member the group finishes when its last child completes, or at the
// first child failure, which the group and each of its children return.
//
// The futures must be distinct child workflow futures that have not
// started, without an explicit cancellation policy. All does not take
// child group futures.
func PrepareChildGroup[T any](futures ...*Future[T]) (*Future[[]T], error) {
	if len(futures) == 0 {
		return nil, errors.New("child group requires at least one child workflow future")
	}
	seen := make(map[*Future[T]]struct{}, len(futures))
	for _, future := range futures {
		if future == nil || future.operation.kind != childOperation {
			return nil, errors.New("child group takes child workflow futures only")
		}
		if _, repeated := seen[future]; repeated {
			return nil, errors.New("child group takes each child workflow future once")
		}
		if future.operation.child.CancellationPolicy != "" {
			return nil, errors.New("a grouped child takes no explicit cancellation policy")
		}
		seen[future] = struct{}{}
	}
	children := make([]Awaitable, 0, len(futures))
	for _, future := range futures {
		if err := future.claimSelection(); err != nil {
			for _, claimed := range futures[:len(children)] {
				claimed.release()
			}
			return nil, err
		}
		children = append(children, future)
	}
	group := &Future[[]T]{operation: preparedOperation{kind: groupOperation, children: children}}
	group.run = func(ctx Context, source workflowcontext.Source) ([]T, error) {
		callbacks := make([]func(Context) (T, error), len(futures))
		for i, future := range futures {
			callbacks[i] = func(ctx Context) (T, error) { return future.call(ctx, source) }
		}
		values, err := parallel(ctx, source, callbacks)
		for i, future := range futures {
			var value T
			if err == nil {
				value = values[i]
			}
			future.finish(value, err)
		}
		return values, err
	}
	group.gather = func() []T {
		values := make([]T, len(futures))
		for i, future := range futures {
			values[i] = future.result
		}
		return values
	}
	return group, nil
}

// PrepareTimer prepares a durable timer with the same duration rules as
// Sleep. The first Get, All or Select call starts the timer.
func PrepareTimer(duration time.Duration) *Future[durableworkflow.Unit] {
	return &Future[durableworkflow.Unit]{operation: preparedOperation{kind: timerOperation, delay: duration}}
}

// Get waits for the operation and reuses the result of any earlier successful
// or failed resolution of this future. Return suspension errors promptly so
// the worker can join the coroutine at the task boundary.
func (future *Future[T]) Get(ctx Context) (T, error) {
	value, claimed, err := future.claim()
	if !claimed {
		return value, err
	}
	defer future.release()
	value, err = future.call(ctx, workflowcontext.Caller())
	future.finish(value, err)
	return value, err
}

// All starts the still-pending futures as one durable group and returns
// results in input order, including repeated references to the same future.
// A terminal failure ends the group and is retained on each future started
// by that call. Activity retries leave the group pending. The futures may mix
// activities, child workflows and timers, with the same group restrictions as
// Parallel.
func All[T any](ctx Context, futures ...*Future[T]) ([]T, error) {
	outcomes, err := allFutures(ctx, workflowcontext.Caller(), "", futures)
	if err != nil {
		return nil, err
	}
	return outcomeValues(outcomes), nil
}

// AllWithOptions starts the still-pending futures as All does, under the
// options' failure policy. See ParallelOptions.
func AllWithOptions[T any](ctx Context, options ParallelOptions, futures ...*Future[T]) ([]T, error) {
	switch options.FailurePolicy {
	case "", ParallelPropagate, ParallelCancelRemaining:
	case ParallelSettle:
		return nil, errors.New("a settled group returns outcomes: use workflow.AllSettled")
	default:
		return nil, errors.New("invalid parallel failure policy")
	}
	outcomes, err := allFutures(ctx, workflowcontext.Caller(), string(options.FailurePolicy), futures)
	if err != nil {
		return nil, err
	}
	return outcomeValues(outcomes), nil
}

// AllSettled starts the still-pending futures as one group under
// ParallelSettle and returns each future's result or error in input order,
// once every member has an outcome. A future that already finished keeps
// its outcome. The returned error reports a group that couldn't run.
func AllSettled[T any](ctx Context, futures ...*Future[T]) ([]ParallelOutcome[T], error) {
	return allFutures(ctx, workflowcontext.Caller(), string(ParallelSettle), futures)
}

func outcomeValues[T any](outcomes []ParallelOutcome[T]) []T {
	values := make([]T, len(outcomes))
	for i, outcome := range outcomes {
		values[i] = outcome.Value
	}
	return values
}

// allFutures runs the still-pending futures as one group. Unless the
// policy is settle, a member's error ends the group and is returned.
func allFutures[T any](ctx Context, source workflowcontext.Source, policy string, futures []*Future[T]) ([]ParallelOutcome[T], error) {
	settled := policy == string(ParallelSettle)
	positions := make(map[*Future[T]]int, len(futures))
	outcomes := make([]ParallelOutcome[T], len(futures))
	var pending []*Future[T]
	var callbacks []func(Context) (T, error)
	defer func() {
		for _, future := range pending {
			future.release()
		}
	}()
	for i, future := range futures {
		if _, seen := positions[future]; seen {
			continue
		}
		positions[future] = i
		if future != nil && future.operation.kind == signalOperation {
			return nil, errors.New("workflow.All does not take signal futures")
		}
		if future != nil && (future.operation.kind == conditionOperation || future.operation.kind == groupOperation) {
			return nil, errors.New("workflow.All does not take condition or child group futures")
		}
		if future != nil && future.operation.kind == serviceOperationKind {
			return nil, errors.New("workflow.All does not take service operation futures")
		}
		value, claimed, err := future.claim()
		if err != nil && !(settled && future != nil && future.isResolved()) {
			return nil, err
		}
		if claimed {
			pending = append(pending, future)
			callbacks = append(callbacks, func(ctx Context) (T, error) { return future.call(ctx, source) })
		} else {
			outcomes[i] = ParallelOutcome[T]{Value: value, Err: err}
		}
	}
	if len(pending) != 0 {
		memberErrors := make([]error, len(pending))
		if settled {
			for i, callback := range callbacks {
				callbacks[i] = func(ctx Context) (T, error) {
					value, err := callback(ctx)
					memberErrors[i] = err
					return value, nil
				}
			}
		}
		values, err := parallelWithPolicy(ctx, source, policy, callbacks)
		for i, future := range pending {
			var value T
			memberErr := err
			if err == nil {
				value, memberErr = values[i], memberErrors[i]
				outcomes[positions[future]] = ParallelOutcome[T]{Value: value, Err: memberErr}
			}
			future.finish(value, memberErr)
		}
		if err != nil {
			return nil, err
		}
	}
	for i, future := range futures {
		outcomes[i] = outcomes[positions[future]]
	}
	return outcomes, nil
}

func (future *Future[T]) call(ctx Context, source workflowcontext.Source) (T, error) {
	defer workflowcontext.Pause(ctx.state())()
	var out T
	var err error
	switch operation := future.operation; operation.kind {
	case timerOperation:
		err = workflowcontext.Sleep(ctx.state(), operation.delay, source)
	case childOperation:
		err = workflowcontext.CallChildWorkflow(ctx.state(), operation.name, operation.arguments, operation.child, &out, source)
	case signalOperation:
		err = workflowcontext.AwaitSignal(ctx.state(), operation.name, &out, source)
	case conditionOperation:
		var satisfied bool
		satisfied, err = workflowcontext.AwaitCondition(ctx.state(), operation.condition, operation.predicate, source)
		*any(&out).(*bool) = satisfied
	case groupOperation, serviceOperationKind:
		return future.run(ctx, source)
	default:
		err = workflowcontext.CallActivity(ctx.state(), operation.name, operation.arguments, operation.options, &out, source)
	}
	return out, err
}

func (future *Future[T]) claim() (T, bool, error) {
	var zero T
	if future == nil || future.operation.kind == 0 {
		return zero, false, errors.New("workflow future is uninitialized")
	}
	future.mu.Lock()
	defer future.mu.Unlock()
	if future.resolved {
		return future.result, false, future.err
	}
	if future.resolving {
		return zero, false, errors.New("workflow future already has a waiter")
	}
	future.resolving = true
	return zero, true, nil
}

func (future *Future[T]) finish(value T, err error) {
	future.mu.Lock()
	defer future.mu.Unlock()
	future.result, future.err, future.resolved = value, err, true
}

// isResolved reports whether the future holds an outcome.
func (future *Future[T]) isResolved() bool {
	future.mu.Lock()
	defer future.mu.Unlock()
	return future.resolved
}

func (future *Future[T]) release() {
	future.mu.Lock()
	defer future.mu.Unlock()
	future.resolving = false
}

func (future *Future[T]) prepared() preparedOperation {
	if future == nil {
		return preparedOperation{}
	}
	return future.operation
}

func (future *Future[T]) claimSelection() error {
	if future == nil || future.operation.kind == 0 {
		return errors.New("workflow future is uninitialized")
	}
	future.mu.Lock()
	defer future.mu.Unlock()
	if future.resolved || future.resolving {
		return errors.New("workflow selection requires futures that have not started")
	}
	future.resolving = true
	return nil
}

// settle records a Select outcome. The winner's result is already decoded.
func (future *Future[T]) settle(won bool, failure error) {
	future.mu.Lock()
	defer future.mu.Unlock()
	for _, child := range future.operation.children {
		child.settle(won, failure)
	}
	if !won {
		var zero T
		future.result, failure = zero, ErrSelectionLost
	} else if failure == nil && future.gather != nil {
		future.result = future.gather()
	}
	future.err, future.resolved, future.resolving = failure, true, false
}

func (future *Future[T]) destination() any { return &future.result }
