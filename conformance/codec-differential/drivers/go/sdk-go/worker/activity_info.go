package worker

import "context"

type activityInfoKey struct{}

// ActivityInfo identifies the task and attempt assigned to an activity callback.
// ExecutionID is shared by retries. TaskID and AttemptID identify one delivery.
type ActivityInfo struct {
	TaskID      string
	ExecutionID string
	AttemptID   string
	// WorkflowID names the workflow instance that scheduled the activity. It
	// is empty when the Server omits it.
	WorkflowID string
	// RunID names the workflow run that scheduled the activity.
	RunID    string
	WorkerID string
	// AttemptNumber starts at one. Zero means the Server omitted it.
	AttemptNumber int
	// WorkerSessionID names the worker session the attempt runs in, or is
	// empty outside one (see workflow.WorkerSessionOptions).
	WorkerSessionID string
}

// ActivityInfoFromContext returns a snapshot of the callback's claim and
// whether the context belongs to a worker activity callback.
func ActivityInfoFromContext(ctx context.Context) (ActivityInfo, bool) {
	info, ok := ctx.Value(activityInfoKey{}).(ActivityInfo)
	return info, ok
}
