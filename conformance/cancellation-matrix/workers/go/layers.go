package main

import (
	"errors"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../layers-v1.json: a cancelled scope cleans up, and then the scope around it is cancelled.

type layerCase struct {
	By      string `json:"by"`
	Cleanup string `json:"cleanup"`
	Waits   string `json:"waits"`
	Shape   string `json:"shape"`
}

var layered = durableworkflow.Workflow[layerCase, []string]("matrix.layers")

// layer is one run of the workflow.
type layer struct {
	input layerCase
	said  []string
}

func (l *layer) held(ctx workflow.Context, label string) error {
	done, err := workflow.CallLocalActivityWithOptions(ctx, local, labelled{label}, workflow.LocalActivityOptions{
		RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1},
	})
	if err == nil {
		l.said = append(l.said, done)
	}
	return err
}

func (l *layer) tidy(ctx workflow.Context) error {
	switch l.input.Cleanup {
	case "activity":
		done, err := workflow.CallActivity(ctx, step, labelled{"1"})
		l.said = append(l.said, done)
		return err
	case "fails":
		if l.held(ctx, "fails") == nil {
			return errors.New("the activity should fail")
		}
		l.said = append(l.said, "failed")
		return nil
	case "two":
		return errors.Join(l.held(ctx, "1"), l.held(ctx, "2"))
	default:
		return l.held(ctx, "1")
	}
}

// stopped returns the cancellation that ends the wait, after a cleanup in a shield.
func (l *layer) stopped(ctx workflow.Context, wait error, cleanup func(workflow.Context) error) error {
	var cancelled *workflow.CancellationError
	if !errors.As(wait, &cancelled) {
		return errors.Join(errors.New("the scope wasn't cancelled"), wait)
	}
	if err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
		return cleanup(ctx)
	}); err != nil {
		return err
	}
	return wait
}

func (l *layer) inner(ctx workflow.Context, scope *workflow.CancellationScope) error {
	if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
		return err
	}
	var wait error
	if l.input.Waits == "condition" {
		_, wait = workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "never", Revision: "v1"}, func() bool { return false })
	} else {
		wait = workflow.Sleep(ctx, 600*time.Second)
	}
	return l.stopped(ctx, wait, l.tidy)
}

func (l *layer) middle(ctx workflow.Context, scope *workflow.CancellationScope) error {
	if err := l.caught(workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, l.inner), "inner"); err != nil {
		return err
	}
	if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
		return err
	}
	return l.stopped(ctx, workflow.Sleep(ctx, 600*time.Second), func(ctx workflow.Context) error { return l.held(ctx, "middle") })
}

func (l *layer) caught(err error, what string) error {
	var cancelled *workflow.CancellationError
	if errors.As(err, &cancelled) {
		l.said = append(l.said, what)
		return nil
	}
	return err
}

func (l *layer) outer(ctx workflow.Context, scope *workflow.CancellationScope) error {
	body := l.inner
	if l.input.Cleanup == "deep" {
		body = l.middle
	}
	if err := l.caught(workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, body), "cancelled"); err != nil {
		return err
	}
	if l.input.By == "workflow" {
		if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
			return err
		}
	}
	return l.stopped(ctx, workflow.Sleep(ctx, 600*time.Second), func(ctx workflow.Context) error { return l.held(ctx, "outer") })
}

// shape runs the cleanup in the only cancelled scope or in a shield without one, and waits for the run's cancellation.
func (l *layer) shape(ctx workflow.Context) error {
	var err error
	if l.input.Shape == "alone" {
		err = l.caught(workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, l.inner), "cancelled")
	} else {
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			return l.tidy(ctx)
		})
	}
	if err == nil {
		err = workflow.Sleep(ctx, 600*time.Second)
	}
	return l.stopped(ctx, err, func(ctx workflow.Context) error { return l.held(ctx, "after") })
}

func layers(ctx workflow.Context, input layerCase) ([]string, error) {
	l := &layer{input: input, said: []string{}}
	if err := l.held(ctx, "before"); err != nil {
		return nil, err
	}
	if input.Shape != "" {
		return nil, l.shape(ctx)
	}
	ended := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, l.outer)
	if input.By == "client" {
		return nil, l.stopped(ctx, ended, func(ctx workflow.Context) error { return l.held(ctx, "after") })
	}
	if err := l.caught(ended, "stopped"); err != nil {
		return nil, err
	}
	l.said = l.said[:len(l.said)-1]
	return l.said, l.held(ctx, "after")
}

func registerLayers(registry *worker.Registry) error {
	return worker.RegisterWorkflow(registry, layered, layers)
}
