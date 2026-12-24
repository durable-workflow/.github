package workflow

import (
	"time"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// ScheduleOrigin is the schedule fire that started a run, as the PHP,
// Python and Rust SDKs report it.
type ScheduleOrigin struct {
	// ScheduleID names the schedule in the run's namespace.
	ScheduleID string
	// OccurrenceTime is the time the scheduler evaluated: the jittered fire
	// time of a tick, or the enumerated time of a backfill. It is not the
	// run's start time. It is zero for a fire recorded without one, such as
	// a manual trigger.
	OccurrenceTime time.Time
	// TriggerNumber counts the schedule's fires. It is zero when the Server
	// recorded none.
	TriggerNumber int64
}

// ScheduleOriginOf returns the schedule fire that started the run. It
// reports false for a run that no schedule started. The value comes from the
// run's recorded history, so replay sees the same origin.
func ScheduleOriginOf(ctx Context) (ScheduleOrigin, bool) {
	origin, ok := workflowcontext.ScheduleOriginOf(ctx.state())
	return ScheduleOrigin(origin), ok
}
