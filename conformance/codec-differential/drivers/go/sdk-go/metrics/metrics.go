// Package metrics defines the shared Durable Workflow SDK instruments.
package metrics

import "context"

const (
	ClientRequests                   = "durable_workflow_client_requests"
	ClientRequestDurationSeconds     = "durable_workflow_client_request_duration_seconds"
	WorkerPolls                      = "durable_workflow_worker_polls"
	WorkerPollDurationSeconds        = "durable_workflow_worker_poll_duration_seconds"
	WorkerTasks                      = "durable_workflow_worker_tasks"
	WorkerTaskDurationSeconds        = "durable_workflow_worker_task_duration_seconds"
	WorkerTaskScheduleToStartSeconds = "durable_workflow_worker_task_schedule_to_start_seconds"
)

// WorkerStickyCache counts the sticky history cache's observations on a
// worker with worker.Config.StickyExecution. Its labels are task_queue and
// outcome: hit, miss, eviction or forced_cold_replay. It is a Go SDK
// counter, not part of the shared SDK contract.
const WorkerStickyCache = "durable_workflow_worker_sticky_cache"

// Tag is a string-valued metric label from the shared SDK contract.
type Tag struct {
	Key   string
	Value string
}

// Recorder receives counters and seconds histograms. Implementations must
// support concurrent calls and should return promptly. Embed NoopRecorder to
// implement only the instruments your application uses.
//
// Recorder won't gain methods in a v1 release. A later instrument kind, such
// as a gauge, will be a separate optional interface that a Recorder can also
// implement. The SDK detects it with a type assertion, so existing recorders
// keep compiling and simply don't receive the new observations.
type Recorder interface {
	Increment(ctx context.Context, name string, count int64, tags ...Tag)
	Record(ctx context.Context, name string, value float64, tags ...Tag)
}

// NoopRecorder discards metric observations. Embed it to supply the default
// methods while overriding selected Recorder methods.
type NoopRecorder struct{}

var _ Recorder = NoopRecorder{}

// Increment discards a counter observation.
func (NoopRecorder) Increment(context.Context, string, int64, ...Tag) {
	// An embedded recorder can leave counters disabled.
}

// Record discards a histogram observation.
func (NoopRecorder) Record(context.Context, string, float64, ...Tag) {
	// An embedded recorder can leave histograms disabled.
}
