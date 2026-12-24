package workflowcontext

import (
	"errors"
	"time"
)

// Condition contains the authored identity and maximum wait time.
type Condition struct {
	Key      string
	Revision string
	Timeout  time.Duration
}

// WithConditionRuntime supplies the replay-owned condition operation.
func WithConditionRuntime(ctx Context, run func(Condition, func() bool, ReadOnlyContext, Source) (bool, error)) Context {
	ctx.condition = run
	return ctx
}

// AwaitCondition asks the workflow engine to wait for the predicate.
func AwaitCondition(ctx Context, condition Condition, predicate func() bool, source Source) (bool, error) {
	if ctx.condition == nil {
		return false, errors.New("condition waits require an executing workflow")
	}
	ctx.observe()
	return ctx.condition(condition, predicate, ctx.view, source)
}
