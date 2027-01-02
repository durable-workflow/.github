package main

import (
	"errors"
	"os"
	"slices"
	"strings"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../checkpoints-v1.json: one task records twice from the same step.

type checkpointCase struct {
	By    string `json:"by"`
	Step  string `json:"step"`
	Then  string `json:"then"`
	Wrong string `json:"wrong"`
	Early bool   `json:"early"`
}

type checkpointState struct {
	arrived bool
	scope   *workflow.CancellationScope
	inner   *workflow.CancellationScope
}

type checkpointKey struct{}

var (
	checkpointed = durableworkflow.Workflow[checkpointCase, []string]("matrix.checkpoints")
	noted        = durableworkflow.Update[labelled, string]("note")
	released     = durableworkflow.Signal[labelled]("release")
)

func checkpoints(ctx workflow.Context, input checkpointCase) ([]string, error) {
	said := []string{}
	state := &checkpointState{}
	ctx = workflow.WithValue(ctx, checkpointKey{}, state)
	if input.By == "own" {
		if err := workflow.Sleep(ctx, time.Second); err != nil {
			return nil, err
		}
	}
	arrived := func(ctx workflow.Context) (bool, error) {
		return true, workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "go", Revision: "v1"}, func() bool { return state.arrived })
	}
	if input.By == "killed" {
		if _, err := arrived(ctx); err != nil {
			return nil, err
		}
		return then(ctx, input, append(said, input.Step))
	}
	if input.By == "undeclared" {
		_, err := workflow.CallLocalActivity(ctx, local, labelled{"once"})
		if err != nil {
			return nil, err
		}
		if _, err := workflow.AwaitSignal(ctx, released); err != nil {
			return nil, err
		}
		return then(ctx, input, append(said, input.Step))
	}
	if input.By == "refused" {
		count := workflow.SearchAttributeInt("MatrixCount", 3)
		if os.Getenv("AFTER") != "" {
			count = map[string]workflow.SearchAttributeUpdate{
				"type":   workflow.SearchAttributeKeyword("MatrixCount", "many"),
				"length": workflow.SearchAttributeString("MatrixNote", strings.Repeat("x", 2049)),
				"name":   workflow.SearchAttributeInt("Matrix.Count", 3),
			}[input.Wrong]
		}
		steps := []func() error{
			func() error {
				held := func(label string) func(workflow.Context) (string, error) {
					return func(ctx workflow.Context) (string, error) {
						return workflow.CallLocalActivity(ctx, local, labelled{label})
					}
				}
				if input.Step == "locals" {
					_, err := workflow.Parallel(ctx, held("once"), held("again"))
					return err
				}
				if input.Step == "mixed" {
					timer := func(ctx workflow.Context) (string, error) { return "", workflow.Sleep(ctx, time.Second) }
					_, err := workflow.Parallel(ctx, timer, held("once"))
					return err
				}
				_, err := held("once")(ctx)
				return err
			},
			func() error { return workflow.UpsertSearchAttributes(ctx, count) },
		}
		if input.Early {
			slices.Reverse(steps)
		}
		if err := errors.Join(steps[0](), steps[1]()); err != nil {
			return nil, err
		}
		return then(ctx, input, append(said, input.Step))
	}
	err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
		state.scope = scope
		if input.By == "own" {
			if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"}); err != nil {
				return err
			}
		}
		if input.By == "asked" || input.By == "corrected" {
			if err := workflow.Sleep(ctx, 3*time.Second); err != nil {
				return err
			}
			return scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"})
		}
		if input.By == "each" {
			return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, inner *workflow.CancellationScope) error {
				if err := workflow.Sleep(ctx, 3*time.Second); err != nil {
					return err
				}
				return inner.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"})
			})
		}
		if input.By == "both" {
			return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, inner *workflow.CancellationScope) error {
				state.inner = inner
				return workflow.Sleep(ctx, 600*time.Second)
			})
		}
		if input.By == "signal" {
			if err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
				_, err := arrived(ctx)
				return err
			}); err != nil {
				return err
			}
			said = append(said, "met")
		}
		if input.By == "group" {
			if _, err := workflow.Parallel(ctx, arrived, func(ctx workflow.Context) (bool, error) { return false, workflow.Sleep(ctx, 600*time.Second) }); err != nil {
				return err
			}
		}
		return workflow.Sleep(ctx, 600*time.Second)
	})
	var cancelled *workflow.CancellationError
	if input.By == "asked" || input.By == "each" || input.By == "corrected" {
		if err != nil && !errors.As(err, &cancelled) {
			return nil, err
		}
		if input.By == "corrected" && os.Getenv("AFTER") == "" {
			_, err := workflow.CallActivity(ctx, step, labelled{"inner"})
			return append(said, input.Step, "inner"), err
		}
		return then(ctx, input, append(said, input.Step))
	}
	if !errors.As(err, &cancelled) {
		return nil, errors.Join(errors.New("the scope wasn't cancelled"), err)
	}
	said = append(said, "cancelled")
	switch input.Step {
	case "none":
		err = nil
	case "effect":
		_, err = workflow.SideEffect(ctx, func() (string, error) { return "effect", nil })
	case "condition":
		err = workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "already", Revision: "v1"}, func() bool { return true })
	default:
		_, err = workflow.CallLocalActivity(ctx, local, labelled{"once"})
	}
	if err != nil {
		return nil, err
	}
	return then(ctx, input, append(said, input.Step))
}

// then opens another scope with an activity in it.
func then(ctx workflow.Context, input checkpointCase, said []string) ([]string, error) {
	err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: input.Then == "shield"}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
		_, err := workflow.CallActivity(ctx, step, labelled{"inner"})
		return err
	})
	return append(said, "inner"), err
}

func registerCheckpoints(registry *worker.Registry) error {
	declare := func() error {
		if os.Getenv("AFTER") != "" {
			return nil
		}
		return worker.RegisterSignal(registry, checkpointed, released, func(workflow.Context, labelled) error { return nil })
	}
	return errors.Join(
		worker.RegisterWorkflow(registry, checkpointed, checkpoints),
		worker.RegisterSignal(registry, checkpointed, durableworkflow.Signal[labelled]("go"), func(ctx workflow.Context, _ labelled) error {
			ctx.Value(checkpointKey{}).(*checkpointState).arrived = true
			return nil
		}),
		declare(),
		worker.RegisterUpdate(registry, checkpointed, noted, func(workflow.Context, labelled) (string, error) { return "noted", nil }),
		worker.RegisterUpdate(registry, checkpointed, stop, func(ctx workflow.Context, _ labelled) (string, error) {
			state, why := ctx.Value(checkpointKey{}).(*checkpointState), workflow.ScopeCancelOptions{Reason: "stop"}
			if state.inner != nil {
				if err := state.inner.Cancel(ctx, why); err != nil {
					return "", err
				}
			}
			return "asked", state.scope.Cancel(ctx, why)
		}),
	)
}
