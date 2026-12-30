package main

import (
	"errors"
	"slices"
	"strconv"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../steps.py: steps stand before a local activity or the opening of a scope in the same task.

type stepsCase struct {
	Steps   []string `json:"steps"`
	Wakes   string   `json:"wakes"`
	Against string   `json:"against"`
	Next    string   `json:"next"`
	Idle    string   `json:"idle"`
	Failed  string   `json:"failed"`
}

var stepping = durableworkflow.Workflow[stepsCase, []string]("matrix.steps")

// takeStep takes a step. Go can't go on in the same task after one whose result comes from outside.
func takeStep(ctx workflow.Context, name string, nth int, race *workflow.Selection) error {
	var err error
	switch name {
	case "activity":
		_, err = workflow.CallActivity(ctx, step, labelled{"step"})
	case "timer":
		err = workflow.Sleep(ctx, time.Second)
	case "child", "child_start":
		_, err = workflow.CallChildWorkflow(ctx, child, empty{})
	case "external_signal":
		_ = workflow.SignalExternalWorkflow(ctx, "nobody", "", arrive, empty{})
	case "service_call":
		_, _ = workflow.CallServiceOperation(ctx, durableworkflow.ServiceOperation[empty, string]("nowhere", "matrix", "step"), empty{}, workflow.ServiceOperationOptions{})
	case "loser_cancel":
		err = race.CancelLosers()
	case "memo":
		err = workflow.UpsertMemo(ctx, map[string]any{"matrix": nth})
	case "search_attribute":
		err = workflow.UpsertSearchAttributes(ctx, workflow.SearchAttributeKeyword("MatrixStep", strconv.Itoa(nth)))
	case "side_effect":
		_, err = workflow.SideEffect(ctx, func() (string, error) { return "effect", nil })
	case "version":
		_, err = workflow.GetVersion(ctx, "matrix-"+strconv.Itoa(nth), 1, 1)
	case "stream":
		err = workflow.AppendStream(ctx, "matrix", workflow.StreamItem{Payload: nth})
	default:
		err = errors.New("no such step: " + name)
	}
	return err
}

// goOnAfterTheFailure goes on after a failed group, and cleans up when the run's cancellation comes.
func goOnAfterTheFailure(ctx workflow.Context, input stepsCase) ([]string, error) {
	_, err := workflow.Parallel(ctx, func(ctx workflow.Context) (string, error) {
		return workflow.CallActivityWithOptions(ctx, refuse, labelled{"member"}, workflow.ActivityOptions{RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1}})
	}, func(ctx workflow.Context) (string, error) {
		if input.Failed == "local" {
			return workflow.CallLocalActivity(ctx, local, labelled{"open"})
		}
		return workflow.CallActivityWithOptions(ctx, step, labelled{"open"}, workflow.ActivityOptions{TaskQueue: input.Idle, StartToCloseTimeout: 600 * time.Second})
	})
	var failed *durableworkflow.ActivityError
	var after string
	if err == nil || errors.As(err, &failed) {
		after, err = workflow.CallActivity(ctx, step, labelled{"after"})
	}
	var cancelled *workflow.CancellationError
	if errors.As(err, &cancelled) {
		if _, failed := workflow.CallActivity(ctx, cleanup, labelled{"tidy"}); failed != nil {
			return nil, failed
		}
	}
	return []string{after}, err
}

func steps(ctx workflow.Context, input stepsCase) ([]string, error) {
	if input.Failed != "" {
		return goOnAfterTheFailure(ctx, input)
	}
	said, state := []string{}, &checkpointState{}
	ctx = workflow.WithValue(ctx, checkpointKey{}, state)
	leftOpen := func(ctx workflow.Context) (workflow.Selection, error) {
		idle, err := workflow.PrepareActivityWithOptions(step, labelled{"idle"}, workflow.ActivityOptions{TaskQueue: input.Idle, StartToCloseTimeout: 600 * time.Second})
		if err != nil {
			return workflow.Selection{}, err
		}
		return workflow.Select(ctx, idle, workflow.PrepareTimer(time.Second))
	}
	if _, err := leftOpen(ctx); err != nil {
		return nil, err
	}
	race, err := leftOpen(ctx)
	if err != nil {
		return nil, err
	}
	isOpen, options := func() bool { return state.arrived }, workflow.ConditionOptions{Key: "go", Revision: "v1"}
	switch {
	case input.Wakes == "timer":
		err = workflow.Sleep(ctx, time.Second)
	case input.Against == "child":
		condition, failed := workflow.PrepareCondition(options, isOpen)
		open, other := workflow.PrepareChildWorkflow(sleeper, sleeping{3})
		if err := errors.Join(failed, other); err != nil {
			return nil, err
		}
		_, err = workflow.Select(ctx, condition, open)
	default:
		options.Timeout = 3 * time.Second
		_, err = workflow.AwaitCondition(ctx, options, isOpen)
	}
	if err != nil {
		return nil, err
	}
	if input.Wakes != "timer" {
		said = append(said, map[bool]string{true: "met", false: "late"}[state.arrived])
	}
	for nth, name := range input.Steps {
		if err := takeStep(ctx, name, nth, &race); err != nil {
			return nil, err
		}
		said = append(said, name)
	}
	var last string
	if input.Next == "local" {
		last, err = workflow.CallLocalActivity(ctx, local, labelled{"once"})
	} else {
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) (err error) {
			last, err = workflow.CallActivity(ctx, step, labelled{"inner"})
			return err
		})
	}
	if err != nil {
		return nil, err
	}
	done, err := workflow.CallActivity(ctx, step, labelled{"after"})
	return slices.Concat(said, []string{last, done}), err
}

func registerSteps(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, stepping, steps),
		worker.RegisterSignal(registry, stepping, durableworkflow.Signal[labelled]("go"), func(ctx workflow.Context, _ labelled) error {
			ctx.Value(checkpointKey{}).(*checkpointState).arrived = true
			return nil
		}),
		worker.RegisterUpdate(registry, stepping, stop, func(ctx workflow.Context, _ labelled) (string, error) {
			ctx.Value(checkpointKey{}).(*checkpointState).arrived = true
			return "asked", nil
		}),
	)
}
