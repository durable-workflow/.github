// Package otel adapts Durable Workflow SDK metrics to an OpenTelemetry meter.
package otel

import (
	"context"
	"errors"
	"fmt"
	"math"

	"go.durable-workflow.com/sdk/metrics"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/metric"
)

// Recorder reports the shared SDK instruments to an application-owned meter.
type Recorder struct {
	counters   map[string]metric.Int64Counter
	histograms map[string]metric.Float64Histogram
}

var _ metrics.Recorder = (*Recorder)(nil)

// NewRecorder registers the shared counters and seconds histograms.
func NewRecorder(meter metric.Meter) (*Recorder, error) {
	if meter == nil {
		return nil, errors.New("Durable Workflow metrics require an OpenTelemetry meter")
	}
	recorder := &Recorder{
		counters:   make(map[string]metric.Int64Counter),
		histograms: make(map[string]metric.Float64Histogram),
	}
	for _, name := range []string{
		metrics.ClientRequests, metrics.WorkerPolls, metrics.WorkerTasks,
	} {
		instrument, err := meter.Int64Counter(name, metric.WithUnit("1"))
		if err != nil {
			return nil, fmt.Errorf("register OpenTelemetry counter %s: %w", name, err)
		}
		recorder.counters[name] = instrument
	}
	for _, name := range []string{
		metrics.ClientRequestDurationSeconds, metrics.WorkerPollDurationSeconds,
		metrics.WorkerTaskDurationSeconds, metrics.WorkerTaskScheduleToStartSeconds,
	} {
		instrument, err := meter.Float64Histogram(name, metric.WithUnit("s"),
			metric.WithExplicitBucketBoundaries(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600))
		if err != nil {
			return nil, fmt.Errorf("register OpenTelemetry histogram %s: %w", name, err)
		}
		recorder.histograms[name] = instrument
	}
	return recorder, nil
}

// Increment adds a positive value to a shared monotonic counter.
func (r *Recorder) Increment(ctx context.Context, name string, count int64, tags ...metrics.Tag) {
	if instrument := r.counters[name]; instrument != nil && count > 0 && instrument.Enabled(ctx) {
		instrument.Add(ctx, count, metric.WithAttributeSet(attributes(tags)))
	}
}

// Record observes a finite, nonnegative duration in seconds.
func (r *Recorder) Record(ctx context.Context, name string, value float64, tags ...metrics.Tag) {
	if instrument := r.histograms[name]; instrument != nil && value >= 0 && !math.IsInf(value, 0) && instrument.Enabled(ctx) {
		instrument.Record(ctx, value, metric.WithAttributeSet(attributes(tags)))
	}
}

func attributes(tags []metrics.Tag) attribute.Set {
	values := make([]attribute.KeyValue, 0, len(tags))
	for _, tag := range tags {
		values = append(values, attribute.String(tag.Key, tag.Value))
	}
	return attribute.NewSet(values...)
}
