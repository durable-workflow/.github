package workflow

import (
	"errors"
	"reflect"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// ContinueAsNew closes the current run and starts a fresh run of the same
// workflow type on the same queue with input. Return the error from the
// workflow callback so the worker can join it before recording the command.
func ContinueAsNew[In any](ctx Context, input In) error {
	defer workflowcontext.Pause(ctx.state())()
	return continueAsNew(ctx, ContinueAsNewOptions{}, input, workflowcontext.Caller())
}

// ContinueAsNewTargetBuild selects the build of a continue-as-new successor.
type ContinueAsNewTargetBuild string

const (
	// ContinueAsNewTargetBuildInherited keeps the build the current run
	// uses, as a continuation without a target does.
	ContinueAsNewTargetBuildInherited ContinueAsNewTargetBuild = "inherited"
	// ContinueAsNewTargetBuildPromoted starts the successor on the task
	// queue's promoted build.
	ContinueAsNewTargetBuildPromoted ContinueAsNewTargetBuild = "promoted"
)

// ContinueAsNewOptions configures the successor of ContinueAsNewWithOptions.
// The zero value continues as ContinueAsNew does.
type ContinueAsNewOptions struct {
	// WorkflowType names the successor's workflow type. Empty keeps the
	// current type. The successor keeps the workflow ID and the memo.
	WorkflowType string
	// TaskQueue routes the successor. Empty keeps the current run's queue.
	TaskQueue string
	// TargetBuild selects the successor's build. Empty sends no target,
	// and the Server keeps the current build.
	TargetBuild ContinueAsNewTargetBuild
}

// ContinueAsNewWithOptions closes the current run and starts a successor
// with input, as ContinueAsNew does, on the workflow type, task queue and
// build that options select. input must be the successor type's input
// struct. Return the error from the workflow callback.
//
// A target build needs a worker registration that the Server acknowledged
// with continue_as_new_target_build (worker protocol 1.21). On a
// registration without it, the workflow task fails before anything is sent.
// When the queue has no promoted build, the Server refuses a promoted
// target with promoted_build_unavailable. The worker then fails the workflow
// task with that reason, and the Server retries it later.
//
// Replay compares the command's type and queue with the recorded successor
// and fails with "recorded_command_detail_mismatch" when they differ.
func ContinueAsNewWithOptions[In any](ctx Context, options ContinueAsNewOptions, input In) error {
	defer workflowcontext.Pause(ctx.state())()
	return continueAsNew(ctx, options, input, workflowcontext.Caller())
}

func continueAsNew[In any](ctx Context, options ContinueAsNewOptions, input In, source workflowcontext.Source) error {
	if reflect.TypeFor[In]().Kind() != reflect.Struct {
		return errors.New("continue-as-new requires one input struct")
	}
	prepared := workflowcontext.ContinuationOptions{
		WorkflowType: names.TrimWire(options.WorkflowType), Queue: names.TrimWire(options.TaskQueue),
		TargetBuild: string(options.TargetBuild),
	}
	if options.WorkflowType != "" && !names.Valid(prepared.WorkflowType) {
		return errors.New("continue-as-new workflow type must be 1–255 bytes of UTF-8")
	}
	if options.TaskQueue != "" && !names.Valid(prepared.Queue) {
		return errors.New("continue-as-new task queue must be 1–255 bytes of UTF-8")
	}
	switch options.TargetBuild {
	case "", ContinueAsNewTargetBuildInherited, ContinueAsNewTargetBuildPromoted:
	default:
		return errors.New("continue-as-new target build must be inherited or promoted")
	}
	args, err := avro.ValueOf([]any{input})
	if err != nil {
		return err
	}
	blob, err := avro.EncodeBlob(args)
	if err != nil {
		return err
	}
	return workflowcontext.ContinueAsNew(ctx.state(), blob, prepared, source)
}
