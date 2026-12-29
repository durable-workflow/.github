package main

import (
	"errors"
	"time"

	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../kept-v1.json: the run is cancelled while an activity runs, and the activity then ends normally.

type keptCase struct {
	First   string `json:"first"`
	Between string `json:"between"`
	Then    string `json:"then"`
}

var kept = durableworkflow.Workflow[keptCase, string]("matrix.kept")

func keep(ctx workflow.Context, input keptCase) (string, error) {
	var err error
	if input.First == "loser" || input.First == "decided" {
		open, failed := workflow.PrepareChildWorkflow(sleeper, sleeping{600})
		if failed != nil {
			return "", failed
		}
		var quick workflow.Awaitable = workflow.PrepareTimer(time.Second)
		if input.First == "decided" {
			quick, failed = workflow.PrepareCondition(workflow.ConditionOptions{Key: "already", Revision: "v1"}, func() bool { return true })
			if failed != nil {
				return "", failed
			}
		}
		_, err = workflow.Select(ctx, open, quick)
	}
	if input.First == "beside" {
		_, err = workflow.Parallel(ctx,
			func(ctx workflow.Context) (string, error) {
				_, err := workflow.CallLocalActivity(ctx, local, labelled{"kept"})
				return "", err
			},
			func(ctx workflow.Context) (string, error) { return "", workflow.Sleep(ctx, time.Second) })
	} else if err == nil && input.First != "abandon" {
		_, err = workflow.CallLocalActivity(ctx, local, labelled{"kept"})
	}
	if err == nil {
		switch input.Between {
		case "again":
			_, err = workflow.CallLocalActivity(ctx, local, labelled{"again"})
		case "fails":
			if _, failed := workflow.CallLocalActivity(ctx, local, labelled{"fails"}); failed == nil {
				err = errors.New("the activity didn't fail")
			} else if cancelled := (*workflow.CancellationError)(nil); errors.As(failed, &cancelled) {
				err = failed
			}
		case "value":
			_, err = workflow.SideEffect(ctx, func() (string, error) { return "between", nil })
		case "marker":
			_, err = workflow.GetVersion(ctx, "between", 1, 1)
		}
	}
	if err == nil && (input.Then == "nested" || input.Then == "inside") {
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			if input.Then == "inside" {
				if _, err := workflow.CallLocalActivity(ctx, local, labelled{"inside"}); err != nil {
					return err
				}
			}
			return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
				_, err := workflow.CallActivity(ctx, step, labelled{"in the scope"})
				return err
			})
		})
	}
	if err == nil && input.Then == "scope" {
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := workflow.CallActivity(ctx, step, labelled{"in the scope"})
			return err
		})
	}
	if err == nil && input.Then == "child" {
		_, err = workflow.CallChildWorkflow(ctx, sleeper, sleeping{600})
	}
	if err == nil {
		err = workflow.Sleep(ctx, 10*time.Minute)
	}
	var cancelled *workflow.CancellationError
	if !errors.As(err, &cancelled) {
		return "", err
	}
	if input.First == "abandon" {
		options := workflow.ActivityOptions{CancellationPolicy: workflow.ActivityCancellationAbandon, ScheduleToCloseTimeout: 5 * time.Minute}
		if _, failed := workflow.CallActivityWithOptions(ctx, local, labelled{"kept"}, options); failed != nil {
			return "", failed
		}
	} else if _, failed := workflow.CallActivity(ctx, step, labelled{"tidy"}); failed != nil {
		return "", failed
	}
	return "", err
}
