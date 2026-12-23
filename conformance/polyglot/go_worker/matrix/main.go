// Command polyglot-go-worker runs the Go side of the shared child-workflow,
// timer, update and saga matrices with the published Go SDK pinned in
// ../go.mod.
//
// Go workflow, signal, update, query and activity handlers accept exactly one
// input struct. Every call into a Go handler therefore carries one record, and
// a Go call into another runtime sends one record that the peer fixture unwraps.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/client"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

var peerRuntimes = []string{"php", "python", "rust", "typescript"}

func required(name string) string {
	value := strings.TrimSpace(os.Getenv(name))
	if value == "" {
		log.Fatalf("Set %s before starting the Go worker.", name)
	}
	return value
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	var err error
	switch mode := os.Getenv("POLYGLOT_GO_MODE"); mode {
	case "", "workflow":
		err = runWorkflowWorkers(ctx)
	case "update-client":
		err = runUpdateClient(ctx, os.Args[1:])
	case "saga":
		err = runSagaWorker(ctx)
	default:
		err = fmt.Errorf("unknown POLYGLOT_GO_MODE %q", mode)
	}
	if err != nil && !errors.Is(err, context.Canceled) {
		log.Fatal(err)
	}
}

func workerConfig(queue, id string) worker.Config {
	return worker.Config{
		Endpoint: required("DURABLE_WORKFLOW_SERVER_URL"), Namespace: required("DURABLE_WORKFLOW_NAMESPACE"),
		Token: required("DURABLE_WORKFLOW_AUTH_TOKEN"), TaskQueue: queue, WorkerID: id,
		PollTimeout: 3 * time.Second,
	}
}

// runWorkflowWorkers serves polyglot-go and, for the child matrix, one Go
// parent on each peer queue. A Go child always runs on its parent's queue, so a
// Go parent of a PHP child shares polyglot-php with the PHP worker. The Go
// binary echo activity that TypeScript workflows call runs on polyglot-to-go.
func runWorkflowWorkers(ctx context.Context) error {
	host := os.Getenv("HOSTNAME")
	var main, echo worker.Registry
	if err := errors.Join(registerChildren(&main), registerTimers(&main), registerUpdates(&main), registerUpdateViews(&main),
		registerTypescriptRoundtrip(&main), registerGoBinaryEcho(&echo)); err != nil {
		return err
	}
	workers := map[string]*worker.Worker{
		"polyglot-go":    worker.New(&main, workerConfig("polyglot-go", "go-workflow-worker-"+host)),
		"polyglot-to-go": worker.New(&echo, workerConfig("polyglot-to-go", "go-activity-worker-"+host)),
	}
	for _, runtime := range peerRuntimes {
		var registry worker.Registry
		if err := registerChildParent(&registry, runtime); err != nil {
			return err
		}
		queue := "polyglot-" + runtime
		workers[queue] = worker.New(&registry, workerConfig(queue, "go-child-parent-"+runtime+"-"+host))
	}
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	var group sync.WaitGroup
	failures := make(chan error, len(workers))
	for queue, instance := range workers {
		group.Go(func() {
			if err := instance.Run(ctx); err != nil && !errors.Is(err, context.Canceled) {
				failures <- fmt.Errorf("%s: %w", queue, err)
				cancel()
			}
		})
	}
	group.Wait()
	close(failures)
	return errors.Join(slicesFrom(failures)...)
}

func slicesFrom(errs <-chan error) []error {
	var out []error
	for err := range errs {
		out = append(out, err)
	}
	return out
}

// ---- Child workflows -------------------------------------------------------

type childInput struct {
	Value    string `json:"value"`
	Behavior string `json:"behavior"`
}

type childOutput struct {
	Value   string `json:"value"`
	Runtime string `json:"runtime"`
}

type childFailure struct {
	Type      string `json:"type"`
	Message   string `json:"message"`
	ChildType string `json:"child_type"`
}

type parentOutput struct {
	ParentRuntime string        `json:"parent_runtime"`
	ChildResult   *childOutput  `json:"child_result,omitempty"`
	ChildFailure  *childFailure `json:"child_failure,omitempty"`
}

type waitState struct{ finished bool }
type waitKey struct{}

func finishWait(ctx workflow.Context, _ dw.Unit) error {
	state, ok := ctx.Value(waitKey{}).(*waitState)
	if !ok {
		return errors.New("the signal arrived before its workflow wait")
	}
	state.finished = true
	return nil
}

var goChild = dw.Workflow[childInput, childOutput]("sample-app.child-matrix.go.child")

func registerChildren(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, goChild, func(ctx workflow.Context, input childInput) (childOutput, error) {
			switch input.Behavior {
			case "complete":
			case "fail":
				return childOutput{}, &dw.ApplicationError{Type: "ChildProbeFailure", Message: "child-probe-failure: " + input.Value}
			case "wait":
				state := &waitState{}
				ctx = workflow.WithValue(ctx, waitKey{}, state)
				if _, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "child-finish", Revision: "v1"},
					func() bool { return state.finished }); err != nil {
					return childOutput{}, err
				}
			default:
				// Cooperative cleanup needs the committed cancellation context
				// and a cancellation shield, which the Go SDK does not expose.
				return childOutput{}, fmt.Errorf("unsupported Go child behavior %q", input.Behavior)
			}
			return childOutput{Value: input.Value, Runtime: "go"}, nil
		}),
		worker.RegisterSignal(registry, goChild, dw.Signal[dw.Unit]("child-finish"), finishWait),
		registerChildParent(registry, "go"),
	)
}

func registerChildParent(registry *worker.Registry, childRuntime string) error {
	childType := "sample-app.child-matrix." + childRuntime + ".child"
	child := dw.Workflow[childInput, childOutput](childType)
	return worker.RegisterWorkflow(registry, dw.Workflow[childInput, parentOutput]("sample-app.child-matrix.go.parent-"+childRuntime),
		func(ctx workflow.Context, input childInput) (parentOutput, error) {
			switch input.Behavior {
			case "complete", "fail", "wait":
			default:
				// Parent-close policies and child/signal selection are not in the Go SDK.
				return parentOutput{}, fmt.Errorf("unsupported Go parent behavior %q", input.Behavior)
			}
			result, err := workflow.CallChildWorkflow(ctx, child, input)
			var failure *dw.ChildWorkflowError
			if errors.As(err, &failure) && failure.Cause != nil {
				return parentOutput{ParentRuntime: "go", ChildFailure: &childFailure{
					Type: "ChildWorkflowFailed", Message: failure.Cause.Message, ChildType: failure.WorkflowType,
				}}, nil
			}
			if err != nil {
				return parentOutput{}, err
			}
			return parentOutput{ParentRuntime: "go", ChildResult: &result}, nil
		})
}

// ---- Timers ----------------------------------------------------------------

type requestInput struct {
	Request string `json:"request"`
}

type timerOutput struct {
	WorkflowRuntime string `json:"workflow_runtime"`
	Request         string `json:"request"`
	TimerSeconds    int64  `json:"timer_seconds"`
}

type concurrentTimerOutput struct {
	WorkflowRuntime string  `json:"workflow_runtime"`
	Request         string  `json:"request"`
	TimerSeconds    []int64 `json:"timer_seconds"`
}

func registerTimers(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, dw.Workflow[requestInput, timerOutput]("polyglot.go.timer"),
			func(ctx workflow.Context, input requestInput) (timerOutput, error) {
				// A cooperative cancellation returns *workflow.CancellationError,
				// which closes the run as cancelled.
				if err := workflow.Sleep(ctx, 30*time.Second); err != nil {
					return timerOutput{}, err
				}
				return timerOutput{WorkflowRuntime: "go", Request: input.Request, TimerSeconds: 30}, nil
			}),
		worker.RegisterWorkflow(registry, dw.Workflow[requestInput, concurrentTimerOutput]("polyglot.go.concurrent-timers"),
			func(ctx workflow.Context, input requestInput) (concurrentTimerOutput, error) {
				seconds := []int64{60, 30, 45}
				futures := make([]*workflow.Future[dw.Unit], len(seconds))
				for index, value := range seconds {
					futures[index] = workflow.PrepareTimer(time.Duration(value) * time.Second)
				}
				if _, err := workflow.All(ctx, futures...); err != nil {
					return concurrentTimerOutput{}, err
				}
				return concurrentTimerOutput{WorkflowRuntime: "go", Request: input.Request, TimerSeconds: seconds}, nil
			}),
	)
}

// ---- Updates ---------------------------------------------------------------

type nestedValue struct {
	Enabled bool  `json:"enabled"`
	Count   int64 `json:"count"`
}

type updateRequest struct {
	Caller    string      `json:"caller"`
	RequestID string      `json:"request_id"`
	Value     string      `json:"value"`
	Nested    nestedValue `json:"nested"`
	Delta     *int64      `json:"delta,omitempty"`
}

type counterState struct {
	Counter   int64    `json:"counter"`
	Mutations []string `json:"mutations"`
}

type echoResult struct {
	HandlerRuntime string        `json:"handler_runtime"`
	Request        updateRequest `json:"request"`
}

type incrementResult struct {
	HandlerRuntime string        `json:"handler_runtime"`
	Request        updateRequest `json:"request"`
	State          counterState  `json:"state"`
}

type updatesOutput struct {
	WorkflowRuntime string       `json:"workflow_runtime"`
	Request         string       `json:"request"`
	State           counterState `json:"state"`
}

type updatesState struct {
	finished bool
	counter  counterState
}

type updatesKey struct{}

func updatesOf(ctx workflow.Context) (*updatesState, error) {
	state, ok := ctx.Value(updatesKey{}).(*updatesState)
	if !ok {
		return nil, errors.New("the update workflow has not started its wait")
	}
	return state, nil
}

func cloneCounter(state counterState) counterState {
	return counterState{Counter: state.Counter, Mutations: append([]string{}, state.Mutations...)}
}

const validatorMessage = "The Go echo validator requires hello."

func registerUpdates(registry *worker.Registry) error {
	updates := dw.Workflow[requestInput, updatesOutput]("polyglot.go.updates")
	echo := func(ctx workflow.Context, request updateRequest) (echoResult, error) {
		return echoResult{HandlerRuntime: "go", Request: request}, nil
	}
	validated := dw.Update[updateRequest, echoResult]("validated-echo")
	return errors.Join(
		worker.RegisterWorkflow(registry, updates, func(ctx workflow.Context, input requestInput) (updatesOutput, error) {
			state := &updatesState{counter: counterState{Mutations: []string{}}}
			ctx = workflow.WithValue(ctx, updatesKey{}, state)
			if _, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "updates-finish", Revision: "v1"},
				func() bool { return state.finished }); err != nil {
				return updatesOutput{}, err
			}
			return updatesOutput{WorkflowRuntime: "go", Request: input.Request, State: cloneCounter(state.counter)}, nil
		}),
		worker.RegisterSignal(registry, updates, dw.Signal[dw.Unit]("updates-finish"), func(ctx workflow.Context, _ dw.Unit) error {
			state, err := updatesOf(ctx)
			if err == nil {
				state.finished = true
			}
			return err
		}),
		worker.RegisterUpdate(registry, updates, dw.Update[updateRequest, echoResult]("echo"), echo),
		worker.RegisterUpdate(registry, updates, validated, func(ctx workflow.Context, request updateRequest) (echoResult, error) {
			if request.Value != "hello" {
				// The runner fails if a refused request reaches this handler.
				log.Printf("Rejected update reached echo handler: %s", request.RequestID)
			}
			return echo(ctx, request)
		}),
		worker.RegisterUpdateValidator(registry, updates, validated, func(ctx workflow.ReadOnlyContext, request updateRequest) error {
			if request.Value != "hello" {
				return errors.New(validatorMessage)
			}
			// The runner reads this approval from the worker log.
			log.Printf("Echo validator approved %s", request.RequestID)
			return nil
		}),
		worker.RegisterUpdate(registry, updates, dw.Update[updateRequest, incrementResult]("increment"),
			func(ctx workflow.Context, request updateRequest) (incrementResult, error) {
				state, err := updatesOf(ctx)
				if err != nil {
					return incrementResult{}, err
				}
				if request.Delta == nil {
					return incrementResult{}, errors.New("increment requires a delta")
				}
				state.counter.Counter += *request.Delta
				state.counter.Mutations = append(state.counter.Mutations, request.RequestID)
				return incrementResult{HandlerRuntime: "go", Request: request, State: cloneCounter(state.counter)}, nil
			}),
		worker.RegisterQuery(registry, updates, dw.Query[dw.Unit, counterState]("counter"),
			func(ctx workflow.ReadOnlyContext, _ dw.Unit) (counterState, error) {
				state, ok := ctx.Value(updatesKey{}).(*updatesState)
				if !ok {
					return counterState{}, errors.New("the update workflow has not started its wait")
				}
				return cloneCounter(state.counter), nil
			}),
	)
}

// runUpdateClient submits one update through the published Go client:
// <workflow-id> <request-id> <update-name> [delta].
func runUpdateClient(ctx context.Context, args []string) error {
	if len(args) != 3 && len(args) != 4 {
		return errors.New("usage: <workflow-id> <request-id> <update-name> [delta]")
	}
	workflowID, requestID, name := args[0], args[1], args[2]
	request := updateRequest{Caller: "go", RequestID: requestID, Value: "hello", Nested: nestedValue{Enabled: true, Count: 42}}
	if len(args) == 4 {
		delta, err := strconv.ParseInt(args[3], 10, 64)
		if err != nil {
			// Validator refusals need the rejection message and update
			// identity, which the Go client's error does not expose.
			return fmt.Errorf("unsupported Go update client argument %q", args[3])
		}
		request.Delta = &delta
	}
	c, err := client.New(client.Config{
		Endpoint: required("DURABLE_WORKFLOW_SERVER_URL"), Namespace: required("DURABLE_WORKFLOW_NAMESPACE"),
		Token: required("DURABLE_WORKFLOW_AUTH_TOKEN"),
	})
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 90*time.Second)
	defer cancel()
	handle, err := client.SelectWorkflow[any](ctx, c, workflowID)
	if err != nil {
		return err
	}
	update, err := client.StartUpdate(ctx, handle, dw.Update[updateRequest, map[string]any](name), request,
		client.UpdateOptions{RequestID: requestID})
	if err != nil {
		return err
	}
	result, err := update.Result(ctx)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(map[string]any{"caller": "go", "request_id": requestID, "result": result})
}

// ---- Sagas -----------------------------------------------------------------

const sagaRestartSignal = "sample-app.saga.restart-continue"

type sagaInput struct {
	Marker   string `json:"marker"`
	Scenario string `json:"scenario,omitempty"`
}

type compensationInput struct {
	Marker        string `json:"marker"`
	RecoverEffect bool   `json:"recover_effect,omitempty"`
}

type stepOutput struct {
	Step    string `json:"step"`
	Marker  string `json:"marker"`
	Runtime string `json:"runtime"`
}

type sagaOutput struct {
	Status              string `json:"status"`
	WorkflowRuntime     string `json:"workflow_runtime"`
	CompensationRuntime string `json:"compensation_runtime"`
	Marker              string `json:"marker"`
	InitiatingFailure   string `json:"initiating_failure"`
}

type compensation struct {
	activity string
	input    compensationInput
	options  workflow.ActivityOptions
}

func runSagaWorker(ctx context.Context) error {
	var registry worker.Registry
	var errs []error
	for _, step := range []string{"first", "second"} {
		errs = append(errs, worker.RegisterActivity(&registry,
			dw.Activity[compensationInput, stepOutput]("sample-app.saga.go.undo-"+step),
			func(ctx context.Context, input compensationInput) (stepOutput, error) {
				return undo(ctx, step, input)
			}))
	}
	for _, runtime := range append([]string{"go"}, peerRuntimes...) {
		ref := dw.Workflow[sagaInput, sagaOutput]("sample-app.saga.go.compensate-" + runtime)
		restart := dw.Workflow[sagaInput, sagaOutput]("sample-app.saga.go.restart-compensate-" + runtime)
		errs = append(errs,
			worker.RegisterWorkflow(&registry, ref, func(ctx workflow.Context, input sagaInput) (sagaOutput, error) {
				return runSaga(ctx, input, runtime, false)
			}),
			worker.RegisterWorkflow(&registry, restart, func(ctx workflow.Context, input sagaInput) (sagaOutput, error) {
				return runSaga(ctx, input, runtime, true)
			}),
			worker.RegisterSignal(&registry, restart, dw.Signal[dw.Unit](sagaRestartSignal), finishWait),
		)
	}
	if err := errors.Join(errs...); err != nil {
		return err
	}
	queue := required("DURABLE_WORKFLOW_TASK_QUEUE")
	config := worker.Config{
		Endpoint: required("DURABLE_WORKFLOW_RUNTIME_URL"), Namespace: required("DURABLE_WORKFLOW_NAMESPACE"),
		Token: required("DURABLE_WORKFLOW_WORKER_TOKEN"), TaskQueue: queue,
		WorkerID: fmt.Sprintf("sample-saga-go-%s-%d", os.Getenv("HOSTNAME"), os.Getpid()), PollTimeout: 3 * time.Second,
	}
	return worker.New(&registry, config).Run(ctx)
}

// runSaga compensates by hand: the Go SDK has no Saga helper. Compensations
// run in reverse registration order and stop at the first failure.
func runSaga(ctx workflow.Context, input sagaInput, runtime string, waitForRestart bool) (sagaOutput, error) {
	once := workflow.ActivityOptions{RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1}}
	var compensations []compensation
	var initiating error
	for _, step := range []string{"first", "second"} {
		reserve := dw.Activity[sagaInput, map[string]any]("sample-app.saga.reserve-" + step)
		if _, err := workflow.CallActivity(ctx, reserve, sagaInput{Marker: input.Marker}); err != nil {
			initiating = err
			break
		}
		recoverStep := input.Scenario == "recover-effect" && step == "second"
		options := once
		if recoverStep {
			options = workflow.ActivityOptions{
				StartToCloseTimeout: 20 * time.Second,
				RetryPolicy:         &workflow.ActivityRetryPolicy{MaxAttempts: 2, Backoff: []time.Duration{time.Second}},
			}
		}
		compensations = append(compensations, compensation{
			activity: "sample-app.saga." + runtime + ".undo-" + step,
			input:    compensationInput{Marker: input.Marker, RecoverEffect: recoverStep},
			options:  options,
		})
		if waitForRestart && step == "first" {
			state := &waitState{}
			waitCtx := workflow.WithValue(ctx, waitKey{}, state)
			if _, err := workflow.AwaitCondition(waitCtx, workflow.ConditionOptions{Key: "saga-restart-continue", Revision: "v1"},
				func() bool { return state.finished }); err != nil {
				return sagaOutput{}, err
			}
		}
	}
	if initiating == nil {
		_, initiating = workflow.CallActivityWithOptions(ctx, dw.Activity[dw.Unit, dw.Unit]("sample-app.saga.decline"), dw.Unit{}, once)
		if initiating == nil {
			return sagaOutput{}, errors.New("the planned decline unexpectedly succeeded")
		}
	}
	var declined *dw.ActivityError
	if !errors.As(initiating, &declined) {
		return sagaOutput{}, initiating
	}
	for index := len(compensations) - 1; index >= 0; index-- {
		item := compensations[index]
		ref := dw.Activity[compensationInput, stepOutput](item.activity)
		if _, err := workflow.CallActivityWithOptions(ctx, ref, item.input, item.options); err != nil {
			var failed *dw.ActivityError
			if !errors.As(err, &failed) {
				return sagaOutput{}, err
			}
			return sagaOutput{}, &dw.ApplicationError{
				Type:         "SagaCompensationFailed",
				Message:      fmt.Sprintf("initiating failure: %s; compensation %s failed: %s", activityFailure(declined), item.activity, activityFailure(failed)),
				NonRetryable: true,
				Details: map[string]string{
					"initiating_failure_message": activityFailure(declined),
					"compensation_activity_type": item.activity,
				},
			}
		}
	}
	return sagaOutput{
		Status: "compensated", WorkflowRuntime: "go", CompensationRuntime: runtime,
		Marker: input.Marker, InitiatingFailure: activityFailure(declined),
	}, nil
}

// activityFailure names the failed activity and its recorded application
// failure message; ActivityError.Error() is a fixed string.
func activityFailure(err *dw.ActivityError) string {
	if err.Cause != nil && err.Cause.Message != "" {
		return err.ActivityType + ": " + err.Cause.Message
	}
	return err.ActivityType + ": " + err.Error()
}

func undo(ctx context.Context, step string, input compensationInput) (stepOutput, error) {
	if step == "second" && strings.HasPrefix(input.Marker, "saga-fail-compensation-") {
		return stepOutput{}, errors.New("planned undo-second compensation failure")
	}
	if step == "second" && input.RecoverEffect {
		if err := recoverEffect(ctx, input.Marker); err != nil {
			return stepOutput{}, err
		}
	}
	return stepOutput{Step: step, Marker: input.Marker, Runtime: "go"}, nil
}
