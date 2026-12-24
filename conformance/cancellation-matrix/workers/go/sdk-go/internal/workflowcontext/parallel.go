package workflowcontext

import (
	"errors"
	"time"
)

func WithParallelRuntime(ctx Context, run func(Context, []func(Context) error, Source) error) Context {
	ctx.parallel = run
	return ctx
}

func Parallel(ctx Context, branches []func(Context) error, source Source) error {
	if ctx.parallel == nil {
		return errors.New("parallel workflow branches require an executing workflow")
	}
	ctx.observe()
	return ctx.parallel(ctx, branches, source)
}

// WithParallelPolicy names the failure policy of the group that Parallel
// starts with the returned context.
func WithParallelPolicy(ctx Context, policy string) Context {
	ctx.parallelPolicy = policy
	return ctx
}

// ParallelPolicy is the failure policy that the group's caller named, or
// empty for the default. Branch contexts never carry it.
func ParallelPolicy(ctx Context) string { return ctx.parallelPolicy }

// ParallelBranch shares the parent observations. Its dispatcher owns the wait.
// A nil localActivity refuses local activities in the branch.
func ParallelBranch(parent Context, sleep func(time.Duration, Source) error, activity func(string, string, ActivityOptions, any, Source) error,
	localActivity func(string, string, ActivityOptions, any, Source) error,
	child func(string, string, ChildWorkflowOptions, any, Source) error, condition func(Condition, func() bool, ReadOnlyContext, Source) (bool, error),
	nested func(Context, []func(Context) error, Source) error) Context {
	if localActivity == nil {
		localActivity = refuseParallelLocalActivity
	}
	return Context{view: parent.view, logger: parent.logger, offline: parent.offline, sleep: sleep, activity: activity,
		localActivity: localActivity, child: child, condition: condition, parallel: nested, scopes: parent.scopes}
}

func refuseParallelLocalActivity(string, string, ActivityOptions, any, Source) error {
	return errors.New("local activities cannot run inside parallel workflow branches")
}
