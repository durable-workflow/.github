package main

import (
	"errors"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../handles-v1.json: it makes a call that leaves no place in history, and is cancelled at the next step.

type handleCase struct {
	Place  string `json:"place"`
	Handle string `json:"handle"`
	Next   string `json:"next"`
	Idle   string `json:"idle"`
}

var (
	handling = durableworkflow.Workflow[handleCase, string]("matrix.handle")
	// The scope of each run, for the update.
	handleScopes sync.Map
)

func handle(ctx workflow.Context, input handleCase) (string, error) {
	idle := workflow.ActivityOptions{TaskQueue: input.Idle}
	at := "start"
	before := func(ctx workflow.Context) error {
		switch input.Handle {
		case "cancelled":
			member, err := workflow.PrepareActivityWithOptions(step, labelled{"idle"}, idle)
			if err != nil {
				return err
			}
			race, err := workflow.Select(ctx, member, workflow.PrepareTimer(time.Second))
			if err != nil {
				return err
			}
			return race.CancelLosers()
		case "version":
			if _, err := workflow.GetVersion(ctx, "again", 1, 1); err != nil {
				return err
			}
			if err := workflow.Sleep(ctx, time.Second); err != nil {
				return err
			}
			_, err := workflow.GetVersion(ctx, "again", 1, 1)
			return err
		}
		seconds := 3
		if input.Handle == "open_shield" {
			seconds = 6
		}
		return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := workflow.CallActivity(ctx, refund, refunding{"1", seconds})
			return err
		})
	}
	body := func(ctx workflow.Context, scope *workflow.CancellationScope) error {
		if scope != nil {
			handleScopes.Store(ctx.RunID(), scope)
		}
		if err := before(ctx); err != nil {
			return err
		}
		at = "next"
		held := func(ctx workflow.Context) (string, error) {
			return workflow.CallActivityWithOptions(ctx, step, labelled{"idle"}, idle)
		}
		var err error
		switch input.Next {
		case "timer":
			err = workflow.Sleep(ctx, 600*time.Second)
		case "activity":
			_, err = held(ctx)
		case "child":
			_, err = workflow.CallChildWorkflow(ctx, sleeper, sleeping{600})
		case "group":
			_, err = workflow.Parallel(ctx, held, func(ctx workflow.Context) (string, error) { return "", workflow.Sleep(ctx, 600*time.Second) })
		case "condition":
			_, err = workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "never", Revision: "v1"}, func() bool { return false })
		default:
			err = errors.New("no step " + input.Next)
		}
		return err
	}
	var err error
	if input.Place == "run" {
		err = body(ctx, nil)
	} else {
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, body)
	}
	if err != nil {
		var cancelled *workflow.CancellationError
		if !errors.As(err, &cancelled) {
			return "", err
		}
		if _, failed := workflow.CallActivity(ctx, step, labelled{"cleanup " + at}); failed != nil {
			return "", failed
		}
		if failed := workflow.Sleep(ctx, time.Second); failed != nil {
			return "", failed
		}
		if _, failed := workflow.CallActivity(ctx, step, labelled{"cleanup " + at}); failed != nil {
			return "", failed
		}
		if input.Place != "scope" {
			return "", err
		}
	}
	if _, err := workflow.CallActivity(ctx, step, labelled{"after"}); err != nil {
		return "", err
	}
	return "went on", nil
}

func registerHandles(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, handling, handle),
		worker.RegisterUpdate(registry, handling, stop, func(ctx workflow.Context, _ labelled) (string, error) {
			found, _ := handleScopes.Load(ctx.RunID())
			scope, ok := found.(*workflow.CancellationScope)
			if !ok {
				return "", errors.New("no scope is open")
			}
			return scope.ID(), scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"})
		}),
	)
}
