package workflow

import (
	"errors"
	"reflect"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// CallActivity schedules one remote activity and waits for its result. Input
// must be a struct. Return a suspension error promptly so the worker can join
// the coroutine at the task boundary.
// A terminal failure or timeout recorded by the Server returns a
// *durableworkflow.ActivityError. A timeout sets TimeoutKind and has no
// application error cause. Cooperative workflow cancellation returns a
// *CancellationError at the recorded activity wait.
func CallActivity[In, Out any](ctx Context, ref durableworkflow.ActivityRef[In, Out], input In) (Out, error) {
	defer workflowcontext.Pause(ctx.state())()
	return callActivity(ctx, ref, input, workflowcontext.ActivityOptions{}, workflowcontext.Caller())
}

// CallActivityWithOptions schedules a remote activity with per-call routing,
// deadlines, retries, and cancellation. An explicit cancellation policy
// requires a cooperative Server and worker. Replay compares explicit overrides
// with the effective schedule in history. Unset options use the recorded
// schedule. See CallActivity for the result and suspension behavior.
func CallActivityWithOptions[In, Out any](ctx Context, ref durableworkflow.ActivityRef[In, Out], input In, options ActivityOptions) (Out, error) {
	defer workflowcontext.Pause(ctx.state())()
	prepared, err := options.prepare()
	if err != nil {
		var zero Out
		return zero, err
	}
	return callActivity(ctx, ref, input, prepared, workflowcontext.Caller())
}

func callActivity[In, Out any](ctx Context, ref durableworkflow.ActivityRef[In, Out], input In, options workflowcontext.ActivityOptions, source workflowcontext.Source) (Out, error) {
	var out Out
	name, blob, err := activityArguments(ref, input)
	if err != nil {
		return out, err
	}
	err = workflowcontext.CallActivity(ctx.state(), name, blob, options, &out, source)
	return out, err
}

func activityArguments[In, Out any](ref durableworkflow.ActivityRef[In, Out], input In) (string, string, error) {
	name := names.TrimWire(ref.Name())
	if !names.Valid(name) || reflect.TypeFor[In]().Kind() != reflect.Struct {
		return "", "", errors.New("workflow activity requires a name and one input struct")
	}
	args, err := avro.ValueOf([]any{input})
	if err != nil {
		return "", "", err
	}
	blob, err := avro.EncodeBlob(args)
	return name, blob, err
}
