package main

// Binary type round-trips between Go and TypeScript. The Go workflow sends the
// shared type payload plus a native []byte field to the TypeScript echo
// activity, and the Go activity echoes the same record back to a TypeScript
// workflow. Both sides check that the bytes stay bytes, distinct from their
// UTF-8 text companion, and that the echoed record is unchanged.

import (
	"bytes"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"os"
	"reflect"
	"runtime/debug"
	"strings"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

const (
	goToTypescriptRoundtrip = "polyglot.go-to-typescript.binary-type-roundtrip"
	typescriptBinaryEcho    = "polyglot.to-typescript.binary-echo"
	typescriptToGoEcho      = "polyglot.typescript-to-go.binary-echo"
	goSDKModule             = "go.durable-workflow.com/sdk"
)

// typePayload is the shared type-matrix payload.
type typePayload struct {
	StringNonASCII string         `json:"string_non_ascii"`
	Integer        int64          `json:"integer"`
	Float          float64        `json:"float"`
	Boolean        bool           `json:"boolean"`
	NullValue      any            `json:"null_value"`
	MixedList      []any          `json:"mixed_list"`
	NestedMap      map[string]any `json:"nested_map"`
	Timestamp      string         `json:"timestamp"`
	BinaryBase64   string         `json:"binary_base64"`
	BinaryText     string         `json:"binary_text"`
}

// binaryPayload adds the native bytes that cross the activity boundary.
type binaryPayload struct {
	typePayload
	BinaryNative []byte `json:"binary_native"`
}

type binaryEcho struct {
	Runtime        string         `json:"runtime"`
	Value          binaryPayload  `json:"value"`
	Codec          map[string]any `json:"codec"`
	BinaryEvidence map[string]any `json:"binary_evidence"`
}

type echoOutput struct {
	Runtime        string         `json:"runtime"`
	Value          typePayload    `json:"value"`
	Codec          map[string]any `json:"codec"`
	BinaryEvidence map[string]any `json:"binary_evidence"`
}

type roundtripOutput struct {
	WorkflowRuntime string         `json:"workflow_runtime"`
	ActivityRuntime string         `json:"activity_runtime"`
	Input           typePayload    `json:"input"`
	Echo            echoOutput     `json:"echo"`
	ValueUnchanged  bool           `json:"value_unchanged"`
	BinaryEvidence  map[string]any `json:"binary_evidence"`
	Codec           map[string]any `json:"codec"`
}

func typescriptActivityQueue() string {
	if queue := strings.TrimSpace(os.Getenv("POLYGLOT_TO_TYPESCRIPT_TASK_QUEUE")); queue != "" {
		return queue
	}
	return "polyglot-to-typescript"
}

// goSDKVersion is the Go SDK version this binary was built with.
func goSDKVersion() string {
	if info, ok := debug.ReadBuildInfo(); ok {
		for _, dep := range info.Deps {
			if dep.Path == goSDKModule {
				return strings.TrimPrefix(dep.Version, "v")
			}
		}
	}
	return "unknown"
}

func goAvroObservation() map[string]any {
	return map[string]any{
		"codec":          "avro",
		"implementation": goSDKModule + "/avro",
		"package":        goSDKModule,
		"version":        goSDKVersion(),
		"schema":         "durable_workflow.protocol.Value",
		"fingerprint":    fmt.Sprintf("%x", avro.SchemaFingerprint[:]),
		"framing":        "single_object",
	}
}

func nativeBinaryPayload(payload typePayload) (binaryPayload, error) {
	decoded, err := base64.StdEncoding.Strict().DecodeString(payload.BinaryBase64)
	if err != nil {
		return binaryPayload{}, fmt.Errorf("binary_base64 must contain strict base64: %w", err)
	}
	if bytes.Equal(decoded, []byte(payload.BinaryText)) {
		return binaryPayload{}, errors.New("the binary fixture must be distinct from its UTF-8 text companion")
	}
	return binaryPayload{typePayload: payload, BinaryNative: decoded}, nil
}

func nativeBinaryEvidence(value binaryPayload, runtime string) (map[string]any, error) {
	if value.BinaryNative == nil {
		return nil, errors.New("native Go []byte is missing from the payload")
	}
	expected, err := base64.StdEncoding.Strict().DecodeString(value.BinaryBase64)
	if err != nil || !bytes.Equal(value.BinaryNative, expected) {
		return nil, errors.New("native Go bytes changed across the worker boundary")
	}
	if bytes.Equal(value.BinaryNative, []byte(value.BinaryText)) {
		return nil, errors.New("native Go bytes collapsed into the UTF-8 text value")
	}
	return map[string]any{
		"runtime":                 runtime,
		"native_type":             "[]byte",
		"base64":                  base64.StdEncoding.EncodeToString(value.BinaryNative),
		"byte_length":             int64(len(value.BinaryNative)),
		"matches_expected":        true,
		"text_type":               "string",
		"text_value":              value.BinaryText,
		"text_and_bytes_distinct": true,
	}, nil
}

func nonRetryable(kind string, err error) error {
	return &dw.ApplicationError{Type: kind, Message: err.Error(), NonRetryable: true}
}

// registerTypescriptRoundtrip registers the Go workflow that calls the
// TypeScript echo activity on its own queue.
func registerTypescriptRoundtrip(registry *worker.Registry) error {
	echo := dw.Activity[binaryPayload, binaryEcho](typescriptBinaryEcho)
	queue := typescriptActivityQueue()
	return worker.RegisterWorkflow(registry, dw.Workflow[typePayload, roundtripOutput](goToTypescriptRoundtrip),
		func(ctx workflow.Context, payload typePayload) (roundtripOutput, error) {
			wire, err := nativeBinaryPayload(payload)
			if err != nil {
				return roundtripOutput{}, nonRetryable("PolyglotBinaryFixture", err)
			}
			result, err := workflow.CallActivityWithOptions(ctx, echo, wire, workflow.ActivityOptions{TaskQueue: queue})
			if err != nil {
				return roundtripOutput{}, err
			}
			workflowEvidence, err := nativeBinaryEvidence(result.Value, "go")
			if err != nil {
				return roundtripOutput{}, nonRetryable("PolyglotBinaryEvidence", err)
			}
			if !reflect.DeepEqual(result.Value, wire) {
				return roundtripOutput{}, nonRetryable("PolyglotValueChanged",
					fmt.Errorf("the %s echo changed the value: %#v", result.Runtime, result.Value))
			}
			return roundtripOutput{
				WorkflowRuntime: "go",
				ActivityRuntime: result.Runtime,
				Input:           payload,
				Echo: echoOutput{
					Runtime: result.Runtime, Value: payload, Codec: result.Codec, BinaryEvidence: result.BinaryEvidence,
				},
				ValueUnchanged: true,
				BinaryEvidence: map[string]any{"activity": result.BinaryEvidence, "workflow": workflowEvidence},
				Codec:          goAvroObservation(),
			}, nil
		})
}

// registerGoBinaryEcho registers the Go echo activity TypeScript workflows call.
func registerGoBinaryEcho(registry *worker.Registry) error {
	return worker.RegisterActivity(registry, dw.Activity[binaryPayload, binaryEcho](typescriptToGoEcho),
		func(_ context.Context, value binaryPayload) (binaryEcho, error) {
			evidence, err := nativeBinaryEvidence(value, "go")
			if err != nil {
				return binaryEcho{}, nonRetryable("PolyglotBinaryEvidence", err)
			}
			return binaryEcho{Runtime: "go", Value: value, Codec: goAvroObservation(), BinaryEvidence: evidence}, nil
		})
}
