package main

import (
	"errors"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../overlaps-v1.json: a scope in a scope, and both are cancelled.

type overlapCase struct {
	By     string `json:"by"`
	Silent string `json:"silent"`
	Timer  bool   `json:"timer"`
}

var (
	overlapping = durableworkflow.Workflow[overlapCase, string]("matrix.overlap")
	// The scopes of each run, for the update.
	overlaps sync.Map
)

func overlap(ctx workflow.Context, input overlapCase) (string, error) {
	refunds := func(label string) error {
		return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := workflow.CallActivity(ctx, refund, refunding{label, 1})
			return err
		})
	}
	var cancelled *workflow.CancellationError
	err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, outer *workflow.CancellationScope) error {
		overlaps.Store(ctx.RunID()+" outer", outer)
		if input.By == "later" {
			if err := outer.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
				return err
			}
			if err := refunds("inner"); err != nil {
				return err
			}
		}
		err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, inner *workflow.CancellationScope) error {
			overlaps.Store(ctx.RunID()+" inner", inner)
			if input.Timer {
				if err := workflow.Sleep(ctx, 8*time.Second); err != nil {
					return err
				}
				return workflow.Sleep(ctx, 600*time.Second)
			}
			if input.By == "workflow" {
				if err := workflow.Sleep(ctx, 2*time.Second); err != nil {
					return err
				}
				for _, scope := range []*workflow.CancellationScope{inner, outer} {
					if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
						return err
					}
				}
				return workflow.Sleep(ctx, 600*time.Second)
			}
			policy := workflow.ActivityCancellationWaitForStop
			if input.By == "later" {
				policy = workflow.ActivityCancellationTryCancel
				if err := inner.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
					return err
				}
			}
			_, err := workflow.CallActivityWithOptions(ctx, silent, empty{}, workflow.ActivityOptions{
				TaskQueue: input.Silent, StartToCloseTimeout: 600 * time.Second, CancellationPolicy: policy,
				RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1},
			})
			return err
		})
		if err != nil {
			if !errors.As(err, &cancelled) || input.By == "later" {
				return err
			}
			if err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
				_, err := workflow.CallActivity(ctx, refund, refunding{"inner", 1})
				return err
			}); err != nil {
				return err
			}
			if input.By == "signal" {
				return cancelled
			}
		}
		return workflow.Sleep(ctx, 600*time.Second)
	})
	if err != nil {
		if !errors.As(err, &cancelled) {
			return "", err
		}
		if failed := refunds("outer"); failed != nil {
			return "", failed
		}
		if input.By == "client" || input.By == "signal" {
			return "", err
		}
	}
	return workflow.CallActivity(ctx, step, labelled{"after"})
}

func registerOverlaps(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, overlapping, overlap),
		worker.RegisterSignal(registry, overlapping, durableworkflow.Signal[labelled]("note"), func(workflow.Context, labelled) error { return nil }),
		worker.RegisterUpdate(registry, overlapping, stop, func(ctx workflow.Context, which labelled) (string, error) {
			found, _ := overlaps.Load(ctx.RunID() + " " + which.Label)
			scope, ok := found.(*workflow.CancellationScope)
			if !ok {
				return "", errors.New("no such scope is open")
			}
			return scope.ID(), scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"})
		}),
	)
}
