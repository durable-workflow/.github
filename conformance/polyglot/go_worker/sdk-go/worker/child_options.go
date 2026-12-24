package worker

import (
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// childTimeouts are a start_child_workflow command's timeouts, in seconds.
type childTimeouts struct {
	ExecutionTimeoutSeconds int64 `json:"execution_timeout_seconds,omitempty"`
	RunTimeoutSeconds       int64 `json:"run_timeout_seconds,omitempty"`
	TimeoutCleanupSeconds   int64 `json:"timeout_cleanup_seconds,omitempty"`
}

// childWorkflowCommand is the start_child_workflow command for a child call.
func childWorkflowCommand(name, arguments string, options workflowcontext.ChildWorkflowOptions, source workflowcontext.Source) workflowCommand {
	return workflowCommand{
		Type: "start_child_workflow", WorkflowType: name, Arguments: &avroEnvelope{Codec: "avro", Blob: arguments},
		CancellationPolicy: options.CancellationPolicy, ParentClosePolicy: options.ParentClosePolicy,
		TargetWorkflowID: options.WorkflowID, TaskQueue: options.TaskQueue, RetryPolicy: options.RetryPolicy,
		childTimeouts: childTimeouts{
			ExecutionTimeoutSeconds: options.ExecutionTimeoutSeconds, RunTimeoutSeconds: options.RunTimeoutSeconds,
			TimeoutCleanupSeconds: options.TimeoutCleanupSeconds,
		},
		source: source,
	}
}
