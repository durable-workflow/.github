package workflow

import (
	"errors"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// SideEffect records the result of a nondeterministic observation, such as
// generating a random value. Replay uses the recorded value without calling
// callback. An uncommitted workflow task can run the callback again. Keep it
// free of external writes and durable workflow operations.
// The recorded value does not advance the workflow clock.
func SideEffect[T any](ctx Context, callback func() (T, error)) (T, error) {
	if callback == nil {
		var result T
		return result, errors.New("side effect requires a callback")
	}
	return sideEffect(ctx, workflowcontext.Caller(), callback)
}

func sideEffect[T any](ctx Context, source workflowcontext.Source, callback func() (T, error)) (T, error) {
	var result T
	compute := func() (avro.Value, error) {
		value, err := callback()
		if err != nil {
			return avro.Value{}, err
		}
		defer workflowcontext.Pause(ctx.state())()
		return avro.ValueOf(value)
	}
	err := workflowcontext.SideEffect(ctx.state(), compute, &result, source)
	return result, err
}
