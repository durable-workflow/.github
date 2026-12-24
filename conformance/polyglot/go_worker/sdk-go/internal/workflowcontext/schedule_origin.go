package workflowcontext

import "time"

// ScheduleOrigin is the schedule fire that started a run, read from the
// run's recorded ScheduleTriggered event.
type ScheduleOrigin struct {
	ScheduleID     string
	OccurrenceTime time.Time
	TriggerNumber  int64
}

type scheduleOriginKey struct{}

// WithScheduleOrigin records the run's schedule origin on its context.
func WithScheduleOrigin(ctx Context, origin ScheduleOrigin) Context {
	return WithValue(ctx, scheduleOriginKey{}, origin)
}

// ScheduleOriginOf returns the run's schedule origin, if a schedule started it.
func ScheduleOriginOf(ctx Context) (ScheduleOrigin, bool) {
	origin, ok := ctx.Value(scheduleOriginKey{}).(ScheduleOrigin)
	return origin, ok
}
