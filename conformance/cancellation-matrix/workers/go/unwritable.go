package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"strings"
	"time"

	durableworkflow "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

// The workflow of ../../unwritable-v1.json: a value that no payload can hold.

type unwritableCase struct {
	Place   string `json:"place"`
	Catches bool   `json:"catches"`
	Local   bool   `json:"local"`
}

type anything struct {
	Label any `json:"label"`
}

var (
	unwritable = durableworkflow.Workflow[unwritableCase, any]("matrix.unwritable")
	give       = durableworkflow.Activity[empty, any]("matrix.value")
	beats      = durableworkflow.Activity[unwritableCase, string]("matrix.beats")
	takes      = durableworkflow.Activity[anything, string]("matrix.step")
	childOfAny = durableworkflow.Workflow[anything, string]("matrix.child")
	note       = durableworkflow.Signal[anything]("note")
	nothing    = durableworkflow.ServiceOperation[anything, any]("nowhere", "nothing", "none")
)

// value is what the case asks for, or a value that fits once the code is corrected.
func value() any {
	switch os.Getenv("FAULT") {
	case "foreign":
		return func() {}
	case "nan":
		return math.NaN()
	case "huge":
		return strings.Repeat("x", 3_000_000)
	case "seventeen", "thirty", "deep":
		var nested any
		for range map[string]int{"seventeen": 16, "thirty": 29, "deep": 1_100}[os.Getenv("FAULT")] {
			nested = []any{nested}
		}
		return nested
	case "wide":
		return make([]any, 1_100_000)
	}
	return "fine"
}

func giveValue(context.Context, empty) (any, error) { return value(), nil }

// beatOnce sends details that no JSON can hold as text that isn't JSON: the SDK takes details that are encoded already.
func beatOnce(ctx context.Context, input unwritableCase) (string, error) {
	if strings.HasSuffix(input.Place, "failure") {
		return "", &durableworkflow.ApplicationError{Type: "matrix.broken", Message: "it broke", NonRetryable: true, Details: []any{value()}}
	}
	if input.Place == "after" {
		fmt.Println("the local activity ran")
		return "beat", nil
	}
	good := json.RawMessage(`{"at":` + strings.Repeat("[", 15) + `"good"` + strings.Repeat("]", 15) + `}`)
	if input.Place == "heartbeat" {
		last, err := worker.LastActivityHeartbeat(ctx)
		if err != nil {
			return "", err
		}
		if last != nil && bytes.Equal(last.Details, good) {
			return "beat", nil
		}
	}
	if err := worker.RecordActivityHeartbeat(ctx, worker.ActivityProgress{Details: good}); err != nil {
		return "", err
	}
	details, err := json.Marshal([]any{value()})
	if err != nil {
		details = []byte("[NaN]")
	}
	if err := worker.RecordActivityHeartbeat(ctx, worker.ActivityProgress{Details: details}); err != nil {
		fmt.Printf("the activity caught %.200s\n", err)
		if !input.Catches {
			return "", err
		}
		if input.Place == "local_heartbeat" {
			return "beat", nil
		}
	}
	return "", errors.New("the next attempt reads the good details")
}

func writes(ctx workflow.Context, input unwritableCase) (any, error) {
	if err := workflow.Sleep(ctx, time.Second); err != nil {
		return nil, err
	}
	var err error
	switch input.Place {
	case "result":
		return value(), nil
	case "heartbeat", "failure":
		_, err = workflow.CallActivity(ctx, beats, input)
	case "local_heartbeat", "local_failure":
		_, err = workflow.CallLocalActivity(ctx, beats, input)
	case "argument":
		_, err = workflow.CallActivity(ctx, takes, anything{value()})
	case "side_effect":
		_, err = workflow.SideEffect(ctx, func() (any, error) { return value(), nil })
	case "child":
		_, err = workflow.CallChildWorkflow(ctx, childOfAny, anything{value()})
	case "stream":
		err = workflow.AppendStream(ctx, "output", workflow.StreamItem{Payload: value()})
	case "memo":
		err = workflow.UpsertMemo(ctx, map[string]any{"note": value()})
	case "activity":
		_, err = workflow.CallActivity(ctx, give, empty{})
	case "signal":
		err = workflow.SignalExternalWorkflow(ctx, "nobody", "", note, anything{value()})
	case "service":
		_, err = workflow.CallServiceOperation(ctx, nothing, anything{value()}, workflow.ServiceOperationOptions{})
	}
	if err != nil {
		fmt.Printf("caught %.200s\n", err)
		// Once the code is corrected, the signal and the service still have no receiver.
		if !input.Catches && (os.Getenv("FAULT") != "" || input.Place != "signal" && input.Place != "service") {
			return nil, fmt.Errorf("wrapped: %w", err)
		}
	}
	if input.Local {
		if _, err := workflow.CallLocalActivity(ctx, beats, unwritableCase{Place: "after"}); err != nil {
			return nil, err
		}
	}
	if _, err := workflow.CallActivity(ctx, takes, anything{"after"}); err != nil {
		return nil, err
	}
	return "done", nil
}
