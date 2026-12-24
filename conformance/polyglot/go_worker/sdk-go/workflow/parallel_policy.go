package workflow

import (
	"errors"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// ParallelFailurePolicy decides what a parallel group does when a member
// fails. The Server records an explicit policy with the group, and replay
// checks it.
type ParallelFailurePolicy string

const (
	// ParallelPropagate returns the first recorded failure at once and
	// leaves the other members running, as a group without a policy does,
	// but records the policy with the group.
	ParallelPropagate ParallelFailurePolicy = "propagate"
	// ParallelCancelRemaining makes the Server cancel the group's open
	// activities and timers at the first failure, then return that failure.
	// Grouped children take no cancellation policy, so they keep running.
	ParallelCancelRemaining ParallelFailurePolicy = "cancel_remaining"
	// ParallelSettle waits until every member has an outcome. Use
	// ParallelSettled or AllSettled, which return each member's result or
	// error.
	ParallelSettle ParallelFailurePolicy = "settle"
)

// ParallelOptions controls a parallel group.
type ParallelOptions struct {
	// FailurePolicy is ParallelPropagate or ParallelCancelRemaining. Empty
	// keeps the default, which returns the first failure without recording
	// a policy. A nested
	// Parallel call takes the outermost group's policy and can't name its
	// own, and groups of condition waits take none.
	FailurePolicy ParallelFailurePolicy
}

// ParallelOutcome is one member's outcome in a settled group: its result, or
// the error it returned.
type ParallelOutcome[T any] struct {
	Value T
	Err   error
}

// ParallelWithOptions runs branches as Parallel does, under the options'
// failure policy.
func ParallelWithOptions[T any](ctx Context, options ParallelOptions, branches ...func(Context) (T, error)) ([]T, error) {
	switch options.FailurePolicy {
	case "", ParallelPropagate, ParallelCancelRemaining:
	case ParallelSettle:
		return nil, errors.New("a settled parallel group returns outcomes: use workflow.ParallelSettled")
	default:
		return nil, errors.New("invalid parallel failure policy")
	}
	return parallelWithPolicy(ctx, workflowcontext.Caller(), string(options.FailurePolicy), branches)
}

// ParallelSettled runs branches as Parallel does under ParallelSettle: the
// group returns once every member has an outcome, with each branch's
// result or error in authored order. A failed member doesn't end the group
// or cancel its siblings. The returned error reports a group that couldn't
// run, such as a suspension or a cancellation delivered while it waited.
func ParallelSettled[T any](ctx Context, branches ...func(Context) (T, error)) ([]ParallelOutcome[T], error) {
	outcomes := make([]ParallelOutcome[T], len(branches))
	settled := make([]func(Context) (T, error), len(branches))
	for index, branch := range branches {
		if branch == nil {
			return nil, errors.New("parallel workflow branch must be a function")
		}
		settled[index] = func(ctx Context) (T, error) {
			outcomes[index].Value, outcomes[index].Err = branch(ctx)
			return outcomes[index].Value, nil
		}
	}
	if _, err := parallelWithPolicy(ctx, workflowcontext.Caller(), string(ParallelSettle), settled); err != nil {
		return nil, err
	}
	return outcomes, nil
}
