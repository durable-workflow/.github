package main

import (
	"errors"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../conflicts-v1.json: something changes between a worker's reading of the history and its answer.

type conflictCase struct {
	How  string `json:"how"`
	Idle string `json:"idle"`
}

var (
	conflicting     = durableworkflow.Workflow[conflictCase, []string]("matrix.conflicts")
	conflictArrives = durableworkflow.Signal[labelled]("arrive")
)

func conflicts(ctx workflow.Context, input conflictCase) ([]string, error) {
	said, state := []string{}, &checkpointState{}
	ctx = workflow.WithValue(ctx, checkpointKey{}, state)
	switch input.How {
	case "late_race", "late_limit":
		isOpen := func() bool { return state.arrived }
		if input.How == "late_race" {
			condition, err := workflow.PrepareCondition(workflow.ConditionOptions{Key: "go", Revision: "v1"}, isOpen)
			if err != nil {
				return nil, err
			}
			open, err := workflow.PrepareChildWorkflow(sleeper, sleeping{4})
			if err != nil {
				return nil, err
			}
			if _, err := workflow.Select(ctx, condition, open); err != nil {
				return nil, err
			}
		} else if _, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "go", Revision: "v1", Timeout: 4 * time.Second}, isOpen); err != nil {
			return nil, err
		}
		if state.arrived {
			said = append(said, "met")
		} else {
			said = append(said, "late")
		}
		done, err := workflow.CallLocalActivity(ctx, local, labelled{"once"})
		if err != nil {
			return nil, err
		}
		said = append(said, done)
	case "ready":
		stopped := func(err error) error {
			var cancelled *workflow.CancellationError
			if !errors.As(err, &cancelled) {
				return errors.Join(errors.New("the scope wasn't cancelled"), err)
			}
			said = append(said, "cancelled")
			return nil
		}
		err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
			if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
				return err
			}
			if err := stopped(workflow.Sleep(ctx, 600*time.Second)); err != nil {
				return err
			}
			if _, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "condition", Revision: "v1"}, func() bool { return state.arrived }); err != nil {
				return err
			}
			said = append(said, "condition")
			if _, err := workflow.AwaitSignal(ctx, conflictArrives); err != nil {
				return err
			}
			said = append(said, "signal")
			_, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "never", Revision: "v1"}, func() bool { return false })
			return stopped(err)
		})
		if err != nil {
			return nil, err
		}
	case "decided":
		err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
			if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
				return err
			}
			_, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "decided", Revision: "v1"}, func() bool { return true })
			return err
		})
		if err != nil {
			return nil, err
		}
		said = append(said, "went on")
	default:
		err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
			state.scope = scope
			_, err := workflow.CallActivityWithOptions(ctx, step, labelled{"idle"}, workflow.ActivityOptions{
				TaskQueue: input.Idle, StartToCloseTimeout: 600 * time.Second, CancellationPolicy: workflow.ActivityCancellationWaitForStop,
			})
			return err
		})
		var cancelled *workflow.CancellationError
		if !errors.As(err, &cancelled) {
			return nil, errors.Join(errors.New("the scope wasn't cancelled"), err)
		}
		said = append(said, "cancelled")
	}
	done, err := workflow.CallActivity(ctx, step, labelled{"after"})
	return append(said, done), err
}

func registerConflicts(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, conflicting, conflicts),
		worker.RegisterSignal(registry, conflicting, durableworkflow.Signal[labelled]("go"), func(ctx workflow.Context, _ labelled) error {
			ctx.Value(checkpointKey{}).(*checkpointState).arrived = true
			return nil
		}),
		worker.RegisterSignal(registry, conflicting, conflictArrives, nil),
		worker.RegisterUpdate(registry, conflicting, noted, func(workflow.Context, labelled) (string, error) { return "noted", nil }),
		worker.RegisterUpdate(registry, conflicting, stop, func(ctx workflow.Context, _ labelled) (string, error) {
			return "asked", ctx.Value(checkpointKey{}).(*checkpointState).scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"})
		}),
	)
}
