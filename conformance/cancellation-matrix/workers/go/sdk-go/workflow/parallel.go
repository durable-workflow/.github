package workflow

import (
	"errors"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// Parallel executes branches in authored order up to their durable waits. When
// all waits have completed, it resumes the branches in authored order and
// returns their results in that order. Return its error promptly so the worker
// can unwind the workflow at a task boundary.
//
// Each branch may call one activity, call one child workflow, sleep once, await
// one condition, call Parallel once to nest a group, or return immediately. A
// nested group's leaves join the enclosing group's barrier, and its results
// return to the branch that called it. A group may mix activities, child
// workflows and timers; condition waits can't share a group with them.
// Activity retries stay inside the barrier. The first recorded terminal
// activity or child failure returns at once, without continuing the parked
// branches.
// When the run is cancelled while the group waits, the Server cancels every
// open member and Parallel returns the *CancellationError without continuing
// the parked branches. A group that finished before the request returns its
// results, and the cancellation reaches the next wait. A grouped child takes no
// explicit cancellation policy.
//
// An update that arrives while the group waits runs at the group: its handler
// sees the workflow state from before the group returns, and the branches
// resume after it. It can make a condition of the group true. Use the branch context
// supplied to each callback.
func Parallel[T any](ctx Context, branches ...func(Context) (T, error)) ([]T, error) {
	return parallel(ctx, workflowcontext.Caller(), branches)
}

func parallel[T any](ctx Context, source workflowcontext.Source, branches []func(Context) (T, error)) ([]T, error) {
	return parallelWithPolicy(ctx, source, "", branches)
}

func parallelWithPolicy[T any](ctx Context, source workflowcontext.Source, policy string, branches []func(Context) (T, error)) ([]T, error) {
	results := make([]T, len(branches))
	callbacks := make([]func(workflowcontext.Context) error, len(branches))
	for index, branch := range branches {
		if branch == nil {
			return nil, errors.New("parallel workflow branch must be a function")
		}
		callbacks[index] = func(branchContext workflowcontext.Context) error {
			var err error
			results[index], err = branch(Context(branchContext))
			return err
		}
	}
	if err := workflowcontext.Parallel(workflowcontext.WithParallelPolicy(ctx.state(), policy), callbacks, source); err != nil {
		return nil, err
	}
	return results, nil
}
