package otel

import (
	"context"
	"errors"
	"strconv"

	"go.durable-workflow.com/sdk/worker"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
)

// Span names shared with the PHP, Python and Rust SDKs.
const (
	WorkflowTaskSpan    = "durable.workflow.task"
	ActivityAttemptSpan = "durable.activity.attempt"
)

// TracingInterceptor starts a span for each workflow task and activity
// attempt. Pass it in worker.Config.Interceptors, usually first so its spans
// wrap the other interceptors.
type TracingInterceptor struct {
	worker.InterceptorBase
	tracer trace.Tracer
}

var _ worker.Interceptor = (*TracingInterceptor)(nil)

// NewTracingInterceptor reports spans to an application-owned tracer. The
// application configures the provider, sampling and exporter.
//
// A span's parent is the run's W3C trace parent when the Server supplied one
// for the claim. Otherwise the span starts a new trace: the worker's own
// polling context never parents durable work. Attributes are identifiers
// only, never arguments, results or error messages. A failed task or attempt
// sets error.type to durable.execution.failed and an error status.
func NewTracingInterceptor(tracer trace.Tracer) (*TracingInterceptor, error) {
	if tracer == nil {
		return nil, errors.New("Durable Workflow tracing requires an OpenTelemetry tracer")
	}
	return &TracingInterceptor{tracer: tracer}, nil
}

// ExecuteWorkflowTask wraps one workflow task in a durable.workflow.task span.
func (t *TracingInterceptor) ExecuteWorkflowTask(ctx context.Context, info worker.WorkflowTaskInfo, next func() error) error {
	_, span := t.start(ctx, WorkflowTaskSpan, info.TraceParent,
		attribute.String("namespace", info.Namespace),
		attribute.String("worker_id", info.WorkerID),
		attribute.String("task_queue", info.TaskQueue),
		attribute.String("workflow_run_id", info.RunID),
		attribute.String("task_id", info.TaskID),
		attribute.String("workflow_type", info.WorkflowType),
		attribute.String("workflow_task_attempt", attempt(info.Attempt)),
	)
	err := next()
	finish(span, err)
	return err
}

// ExecuteActivity wraps one activity attempt in a durable.activity.attempt
// span. The callback's context carries the span, so its own HTTP and
// database spans are children of the attempt.
func (t *TracingInterceptor) ExecuteActivity(ctx context.Context, info worker.ActivityAttemptInfo, next func(context.Context) error) error {
	ctx, span := t.start(ctx, ActivityAttemptSpan, info.TraceParent,
		attribute.String("namespace", info.Namespace),
		attribute.String("worker_id", info.WorkerID),
		attribute.String("task_queue", info.TaskQueue),
		attribute.String("workflow_run_id", info.RunID),
		attribute.String("activity_id", info.ExecutionID),
		attribute.String("task_id", info.TaskID),
		attribute.String("activity_type", info.ActivityType),
		attribute.String("activity_attempt_id", info.AttemptID),
		attribute.String("activity_attempt_number", attempt(info.AttemptNumber)),
	)
	err := next(ctx)
	finish(span, err)
	return err
}

func (t *TracingInterceptor) start(ctx context.Context, name, parent string, attributes ...attribute.KeyValue) (context.Context, trace.Span) {
	kept := attributes[:0]
	for _, value := range attributes {
		if value.Value.AsString() != "" {
			kept = append(kept, value)
		}
	}
	options := []trace.SpanStartOption{trace.WithAttributes(kept...)}
	remote := trace.SpanContextFromContext(propagation.TraceContext{}.Extract(context.Background(),
		propagation.MapCarrier{"traceparent": parent}))
	if remote.IsValid() {
		ctx = trace.ContextWithRemoteSpanContext(ctx, remote)
	} else {
		options = append(options, trace.WithNewRoot())
	}
	return t.tracer.Start(ctx, name, options...)
}

func finish(span trace.Span, err error) {
	if err != nil {
		span.SetAttributes(attribute.String("error.type", "durable.execution.failed"))
		span.SetStatus(codes.Error, "durable execution failed")
	}
	span.End()
}

func attempt(number int) string {
	if number < 1 {
		return ""
	}
	return strconv.Itoa(number)
}
