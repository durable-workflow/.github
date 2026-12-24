package worker

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/metrics"
)

func (r *Registration) recordPoll(ctx context.Context, kind string, start time.Time, delivered bool, err error) {
	if r.metrics == nil {
		return
	}
	outcome := "empty"
	if err != nil {
		outcome = "error"
		var request *transport.Error
		if errors.As(err, &request) &&
			((request.StatusCode == http.StatusTooManyRequests && request.Code == "long_poll_capacity_exhausted") ||
				(request.StatusCode == http.StatusServiceUnavailable && request.Code == "backend_lock_pressure")) {
			outcome = "backpressure"
		}
	} else if delivered {
		outcome = "task"
	}
	tags := r.taskMetricTags(kind, outcome)
	r.metrics.Increment(ctx, metrics.WorkerPolls, 1, tags...)
	r.metrics.Record(ctx, metrics.WorkerPollDurationSeconds, time.Since(start).Seconds(), tags...)
}

func (r *Registration) taskMetricTags(kind, outcome string) []metrics.Tag {
	return []metrics.Tag{
		{Key: "task_kind", Value: kind},
		{Key: "task_queue", Value: r.taskQueue},
		{Key: "outcome", Value: outcome},
	}
}

func (r *Registration) recordTask(ctx context.Context, kind string, start time.Time, outcome string, err error) {
	if r.metrics == nil {
		return
	}
	if err != nil {
		outcome = "failed"
	}
	tags := r.taskMetricTags(kind, outcome)
	r.metrics.Increment(ctx, metrics.WorkerTasks, 1, tags...)
	r.metrics.Record(ctx, metrics.WorkerTaskDurationSeconds, time.Since(start).Seconds(), tags...)
}

func (r *Registration) recordReadyAge(ctx context.Context, kind string, raw json.RawMessage) {
	if r.metrics == nil || len(raw) == 0 || string(raw) == "null" {
		return
	}
	age, err := strconv.ParseUint(string(raw), 10, 64)
	if err != nil || age > 9007199254740991 {
		r.logger.WarnContext(ctx, "Invalid claimed task ready age", "task_kind", kind)
		return
	}
	r.metrics.Record(ctx, metrics.WorkerTaskScheduleToStartSeconds, float64(age)/1000,
		metrics.Tag{Key: "task_kind", Value: kind}, metrics.Tag{Key: "task_queue", Value: r.taskQueue})
}
