package main

import (
	"context"
	"errors"
	"os"
	"strconv"
	"strings"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflow of ../../misread-v1.json: it reads a recorded value, in the first worker with the wrong type.

type (
	misreadCase struct {
		Reads string `json:"reads"`
	}
	given[T any] struct {
		Value T `json:"value"`
	}
	misreadState struct {
		value string
		open  bool
	}
	misreadKey struct{}
)

const exact = 9007199254740993 // 2^53 + 1

var (
	misread   = durableworkflow.Workflow[misreadCase, string]("matrix.misread")
	theNumber = durableworkflow.Activity[empty, int64]("matrix.number")
	theText   = durableworkflow.Activity[empty, string]("matrix.text")
	numbered  = durableworkflow.Workflow[empty, int64]("matrix.misread.child")
)

func readValue[T any](ctx workflow.Context, reads string, show func(T) string) (string, error) {
	var value T
	var err error
	switch state := ctx.Value(misreadKey{}).(*misreadState); reads {
	case "activity":
		value, err = workflow.CallActivity(ctx, durableworkflow.Activity[empty, T](theNumber.Name()), empty{})
	case "child":
		value, err = workflow.CallChildWorkflow(ctx, durableworkflow.Workflow[empty, T](numbered.Name()), empty{})
	case "stored":
		stored, err := workflow.CallActivity(ctx, theText, empty{})
		return strconv.Itoa(len(stored)), err
	default:
		_, err = workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "go", Revision: "v1"}, func() bool { return state.open })
		return state.value, err
	}
	return show(value), err
}

func runMisread(ctx workflow.Context, input misreadCase) (string, error) {
	ctx = workflow.WithValue(ctx, misreadKey{}, &misreadState{})
	var value string
	var err error
	if os.Getenv("READS") == "wrong" {
		value, err = readValue(ctx, input.Reads, func(read string) string { return read })
	} else {
		value, err = readValue(ctx, input.Reads, func(read int64) string { return strconv.FormatInt(read, 10) })
	}
	if err != nil {
		return workflow.CallActivity(ctx, step, labelled{"fallback"})
	}
	return value, nil
}

func takeNumber[T any](registry *worker.Registry, show func(T) string) error {
	return worker.RegisterUpdate(registry, misread, durableworkflow.Update[given[T], string]("number"), func(ctx workflow.Context, input given[T]) (string, error) {
		ctx.Value(misreadKey{}).(*misreadState).value = show(input.Value)
		return show(input.Value), nil
	})
}

func registerMisread(registry *worker.Registry) error {
	take := func() error {
		if os.Getenv("READS") == "wrong" {
			return takeNumber(registry, func(read string) string { return read })
		}
		return takeNumber(registry, func(read int64) string { return strconv.FormatInt(read, 10) })
	}
	return errors.Join(
		worker.RegisterWorkflow(registry, misread, runMisread),
		worker.RegisterWorkflow(registry, numbered, func(workflow.Context, empty) (int64, error) { return exact, nil }),
		worker.RegisterActivity(registry, theNumber, func(context.Context, empty) (int64, error) { return exact, nil }),
		worker.RegisterActivity(registry, theText, func(context.Context, empty) (string, error) { return strings.Repeat("x", 5000), nil }),
		worker.RegisterSignal(registry, misread, durableworkflow.Signal[labelled]("go"), func(ctx workflow.Context, _ labelled) error {
			ctx.Value(misreadKey{}).(*misreadState).open = true
			return nil
		}),
		take(),
	)
}
