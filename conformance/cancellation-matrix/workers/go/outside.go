package main

import (
	"errors"
	"strings"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../outside-v1.json: it awaits a step in a cancelled scope that the step wasn't started in.

type outsideCase struct {
	Run     string `json:"run"`
	Seconds int    `json:"seconds"`
	// The cases with another value don't run in Go, or it makes no difference here.
	Step   string `json:"step"`
	From   string `json:"from"`
	By     string `json:"by"`
	Within string `json:"within"`
}

var outside = durableworkflow.Workflow[outsideCase, empty]("matrix.outside")

// awaited is one run of the workflow.
type awaited struct {
	input outsideCase
	step  *workflow.Future[string]
	said  []string
}

func (a *awaited) start(ctx workflow.Context) error {
	child, err := workflow.PrepareChildWorkflow(sleeper, sleeping{a.input.Seconds})
	if err != nil {
		return err
	}
	a.step = child
	_, err = workflow.Select(ctx, a.step, workflow.PrepareTimer(time.Second))
	return err
}

func (a *awaited) see(ctx workflow.Context) error {
	_, err := a.step.Get(ctx)
	var cancelled *workflow.CancellationError
	switch {
	case err == nil:
		a.said = append(a.said, "ended")
	case errors.As(err, &cancelled):
		a.said = append(a.said, "cancelled")
	default:
		return err
	}
	return nil
}

func inShield(ctx workflow.Context, body func(workflow.Context) error) error {
	return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
		return body(ctx)
	})
}

func (a *awaited) only(ctx workflow.Context) error {
	return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
		parents.Store(ctx.RunID(), scope)
		if a.input.By == "workflow" {
			if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
				return err
			}
		}
		if err := a.see(ctx); err != nil {
			return err
		}
		return inShield(ctx, a.see)
	})
}

func (a *awaited) after(ctx workflow.Context) error {
	if err := a.see(ctx); err != nil {
		return err
	}
	_, err := workflow.CallActivity(ctx, step, labelled{strings.Join(a.said, ",")})
	return err
}

func pause(ctx workflow.Context) error { return workflow.Sleep(ctx, 3*time.Second) }

// inOrder calls the steps until one fails.
func inOrder(ctx workflow.Context, steps ...func(workflow.Context) error) error {
	for _, next := range steps {
		if err := next(ctx); err != nil {
			return err
		}
	}
	return nil
}

func (a *awaited) body(ctx workflow.Context) error {
	if a.input.Run == "" {
		return inOrder(ctx, a.start, a.only, a.after)
	}
	return inOrder(ctx, a.start, pause, a.only, a.after)
}

func awaitFromOutside(ctx workflow.Context, input outsideCase) (empty, error) {
	a := &awaited{input: input}
	shielded := func(body func(workflow.Context) error) func(workflow.Context) error {
		return func(ctx workflow.Context) error { return inShield(ctx, body) }
	}
	long := func(ctx workflow.Context) error { return workflow.Sleep(ctx, 600*time.Second) }
	switch input.Run {
	case "":
		return empty{}, a.body(ctx)
	case "first":
		return empty{}, inOrder(ctx, a.start, shielded(pause), a.only, shielded(a.after))
	case "held":
		return empty{}, inOrder(ctx, shielded(a.body), long)
	}
	stopped := long(ctx)
	var cancelled *workflow.CancellationError
	if errors.As(stopped, &cancelled) {
		if err := inShield(ctx, a.body); err != nil {
			return empty{}, err
		}
	}
	return empty{}, stopped
}

func registerOutside(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, outside, awaitFromOutside),
		worker.RegisterUpdate(registry, outside, stop, func(ctx workflow.Context, _ labelled) (string, error) {
			found, _ := parents.Load(ctx.RunID())
			scope, ok := found.(*workflow.CancellationScope)
			if !ok {
				return "", errors.New("no scope is open")
			}
			return scope.ID(), scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"})
		}),
	)
}
