package main

import (
	"errors"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../children-v1.json: it waits for a child and is cancelled.

type (
	childrenCase struct {
		Place   string `json:"place"`
		Step    string `json:"step"`
		Policy  string `json:"policy"`
		Seconds int    `json:"seconds"`
		// Of a mixed group, and the queue of its activities.
		Members []string `json:"members"`
		Idle    string   `json:"idle"`
		// Its child runs on that queue, too, and nobody says when it has stopped.
		Alone bool `json:"alone"`
	}
	sleeping struct {
		Seconds int `json:"seconds"`
	}
)

var (
	parent  = durableworkflow.Workflow[childrenCase, string]("matrix.children")
	sleeper = durableworkflow.Workflow[sleeping, string]("matrix.sleeper")
	// The scope of each run, for the update.
	parents sync.Map
)

// tidyUp runs a step that no cancellation reaches.
func tidyUp(ctx workflow.Context, label string) error {
	return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
		_, err := workflow.CallActivity(ctx, step, labelled{label})
		return err
	})
}

func sleep(ctx workflow.Context, input sleeping) (string, error) {
	err := workflow.Sleep(ctx, time.Duration(input.Seconds)*time.Second)
	var cancelled *workflow.CancellationError
	if errors.As(err, &cancelled) {
		if failed := tidyUp(ctx, "tidy"); failed != nil {
			return "", failed
		}
	}
	return "slept", err
}

func waitForChild(ctx workflow.Context, input childrenCase) (string, error) {
	options := workflow.ChildWorkflowOptions{CancellationPolicy: workflow.ChildCancellationPolicy(input.Policy)}
	if input.Alone {
		options.TaskQueue = input.Idle
	}
	held := func(ctx workflow.Context) (string, error) {
		return workflow.CallActivityWithOptions(ctx, step, labelled{"idle"}, workflow.ActivityOptions{
			TaskQueue: input.Idle, HeartbeatTimeout: 5 * time.Second, CancellationPolicy: workflow.ActivityCancellationPolicy(input.Policy),
		})
	}
	call := func(ctx workflow.Context) (string, error) {
		return workflow.CallChildWorkflowWithOptions(ctx, sleeper, sleeping{input.Seconds}, options)
	}
	body := func(ctx workflow.Context, scope *workflow.CancellationScope) error {
		if scope != nil {
			parents.Store(ctx.RunID(), scope)
		}
		switch input.Step {
		case "child":
			_, err := call(ctx)
			return err
		case "held":
			_, err := held(ctx)
			return err
		case "group":
			_, err := workflow.Parallel(ctx, call, call)
			return err
		case "mixed":
			kinds := map[string]func(workflow.Context) (string, error){
				"child": call,
				"timer": func(ctx workflow.Context) (string, error) { return "", workflow.Sleep(ctx, 600*time.Second) },
				"activity": func(ctx workflow.Context) (string, error) {
					return workflow.CallActivityWithOptions(ctx, step, labelled{"idle"}, workflow.ActivityOptions{TaskQueue: input.Idle})
				},
			}
			var members []func(workflow.Context) (string, error)
			for _, member := range input.Members {
				members = append(members, kinds[member])
			}
			_, err := workflow.Parallel(ctx, members...)
			return err
		case "settled":
			failing := func(ctx workflow.Context) (string, error) {
				return workflow.CallActivityWithOptions(ctx, refuse, labelled{"member"}, workflow.ActivityOptions{RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1}})
			}
			_, err := workflow.ParallelSettled(ctx, failing, func(ctx workflow.Context) (string, error) {
				return workflow.CallActivityWithOptions(ctx, step, labelled{"idle"}, workflow.ActivityOptions{TaskQueue: input.Idle})
			})
			return err
		case "race":
			one, err := workflow.PrepareChildWorkflowWithOptions(sleeper, sleeping{input.Seconds}, options)
			if err != nil {
				return err
			}
			_, err = workflow.Select(ctx, one, workflow.PrepareTimer(600*time.Second))
			return err
		case "fails":
			failing := func(ctx workflow.Context) (string, error) { return workflow.CallChildWorkflow(ctx, refusing, empty{}) }
			_, err := workflow.ParallelWithOptions(ctx, workflow.ParallelOptions{FailurePolicy: workflow.ParallelCancelRemaining}, call, failing)
			var failed *durableworkflow.ChildWorkflowError
			if errors.As(err, &failed) {
				return nil
			}
			return err
		}
		return errors.New("no step " + input.Step)
	}
	err := error(nil)
	if input.Place == "run" {
		err = body(ctx, nil)
	} else {
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: input.Place == "shielded"}, body)
	}
	if err != nil {
		var cancelled *workflow.CancellationError
		if !errors.As(err, &cancelled) {
			return "", err
		}
		if input.Step == "mixed" || input.Step == "settled" || input.Alone {
			if _, failed := workflow.CallActivity(ctx, step, labelled{"cleanup"}); failed != nil {
				return "", failed
			}
			if failed := workflow.Sleep(ctx, time.Second); failed != nil {
				return "", failed
			}
			if _, failed := workflow.CallActivity(ctx, step, labelled{"cleanup"}); failed != nil {
				return "", failed
			}
		} else if failed := tidyUp(ctx, "cleanup"); failed != nil {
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

func registerChildren(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, parent, waitForChild),
		worker.RegisterWorkflow(registry, sleeper, sleep),
		worker.RegisterUpdate(registry, parent, stop, func(ctx workflow.Context, _ labelled) (string, error) {
			found, _ := parents.Load(ctx.RunID())
			scope, ok := found.(*workflow.CancellationScope)
			if !ok {
				return "", errors.New("no scope is open")
			}
			return scope.ID(), scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"})
		}),
	)
}
