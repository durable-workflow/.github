// Package interop replays histories that another Durable Workflow SDK
// recorded, such as a PHP, Python or Rust run being ported to Go.
//
// Call these functions from a Go workflow registered only for offline
// replay with worker.ReplayExport or worker.ReplayDirectory. New Go
// workflows use the typed operations in the workflow package instead.
//
// Experimental: this package follows the cross-SDK replay corpus and may
// change in a v1 minor release.
package interop

import (
	"errors"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/workflow"
)

// ReplayActivity matches an activity by name and its positional Avro
// arguments during offline replay. It returns the recorded result or failure.
// Pass no arguments for an activity recorded with an empty argument list.
func ReplayActivity(ctx workflow.Context, name string, arguments ...avro.Value) (avro.Value, error) {
	state := workflowcontext.Context(ctx)
	defer workflowcontext.Pause(state)()
	name = names.TrimWire(name)
	if !names.Valid(name) {
		return avro.Null(), errors.New("activity replay requires a valid activity name")
	}
	blob, err := avro.EncodeBlob(avro.Array(arguments...))
	if err != nil {
		return avro.Null(), err
	}
	var result avro.Value
	err = workflowcontext.ReplayActivity(state, name, blob, &result, workflowcontext.Caller())
	return result, err
}

// ReplayChildWorkflow supplies positional arguments for a child call with
// the default cancellation policy during offline replay. Like
// [workflow.CallChildWorkflow], it reads the child identity and outcome
// from parent history. The child run's export retains its input arguments.
func ReplayChildWorkflow(ctx workflow.Context, name string, arguments ...avro.Value) (avro.Value, error) {
	state := workflowcontext.Context(ctx)
	defer workflowcontext.Pause(state)()
	name = names.TrimWire(name)
	if !names.Valid(name) || len(name) > 191 {
		return avro.Null(), errors.New("child replay requires a valid workflow name of at most 191 bytes")
	}
	blob, err := avro.EncodeBlob(avro.Array(arguments...))
	if err != nil {
		return avro.Null(), err
	}
	var result avro.Value
	err = workflowcontext.ReplayChildWorkflow(state, name, blob, &result, workflowcontext.Caller())
	return result, err
}

// RecordedVersion returns the exact numeric version from an untracked offline
// replay. Call it from a replay workflow at the original marker position.
// Repeated calls reuse the recorded decision. For workflow authoring, use
// [workflow.Patched].
func RecordedVersion(ctx workflow.Context, changeID string) (int, error) {
	state := workflowcontext.Context(ctx)
	defer workflowcontext.Pause(state)()
	return workflowcontext.RecordedVersion(state, changeID, workflowcontext.Caller())
}

// ConditionBinding identifies the same condition in two workflow
// implementations. Pass bindings in worker.ReplayOptions.ConditionBindings.
// GoOccurrence is the zero-based ordinal of the call to
// [workflow.AwaitCondition], including calls that resolve immediately.
// GoRevision is the revision passed to workflow.AwaitCondition.
type ConditionBinding struct {
	WorkflowType        string
	Key                 string
	GoRevision          string
	GoOccurrence        uint64
	RecordedFingerprint string
	RecordedOccurrence  string
}
