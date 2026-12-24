package workflow

import (
	"errors"
	"reflect"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// AwaitSignal waits for the next input of the given signal. Return any error
// promptly so the worker can join the coroutine at a task boundary.
// Declare the signal with worker.RegisterSignal before starting the worker so
// the Server can admit it.
// A signal that arrived earlier, while the workflow waited on an activity,
// timer or child, returns at once in arrival order without opening a wait,
// unless a condition came in between. Inside a cancellation scope the wait joins the scope. The scope's cancellation returns a *CancellationError. See
// WithCancellationScope.
func AwaitSignal[In any](ctx Context, ref durableworkflow.SignalRef[In]) (In, error) {
	defer workflowcontext.Pause(ctx.state())()
	var input In
	name := names.TrimWire(ref.Name())
	if !names.Valid(name) || reflect.TypeFor[In]().Kind() != reflect.Struct {
		return input, errors.New("await signal requires a valid wire name and an input struct")
	}
	if names.Reserved(name) {
		return input, errors.New("signal name " + name + " is reserved by the workflow runtime")
	}
	err := workflowcontext.AwaitSignal(ctx.state(), name, &input, workflowcontext.Caller())
	return input, err
}
