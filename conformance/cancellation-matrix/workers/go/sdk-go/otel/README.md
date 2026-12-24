# Durable Workflow OpenTelemetry adapter

Create a recorder from your application's OpenTelemetry `MeterProvider`.
Pass it to `client.Config.Metrics` and `worker.Config.Metrics`.

```go
recorder, err := dwotel.NewRecorder(provider.Meter("durable-workflow"))
if err != nil {
    return err
}
clientConfig.Metrics = recorder
workerConfig.Metrics = recorder
```

The example uses the import alias `dwotel` for
`go.durable-workflow.com/sdk/otel`. The application chooses its
exporter and configures the provider's lifecycle. The adapter preserves
the [shared instrument names and label keys](https://github.com/durable-workflow/.github/blob/3b27830994a501fff53439436ab40c8affdce6e4/sdk-metrics/contract.json).
Counters use unit `1` and all four histograms use seconds.
The histograms suggest boundaries from 5 milliseconds through 10 minutes.
An application can override the boundaries through an OpenTelemetry SDK View.

## Metric labels

| Instrument | Unit | Labels |
| --- | --- | --- |
| `durable_workflow_client_requests` | Count | `method`, `route`, `plane`, `status_code`, `outcome` |
| `durable_workflow_client_request_duration_seconds` | Seconds | `method`, `route`, `plane`, `status_code`, `outcome` |
| `durable_workflow_worker_polls` | Count | `task_kind`, `task_queue`, `outcome` |
| `durable_workflow_worker_poll_duration_seconds` | Seconds | `task_kind`, `task_queue`, `outcome` |
| `durable_workflow_worker_tasks` | Count | `task_kind`, `task_queue`, `outcome` |
| `durable_workflow_worker_task_duration_seconds` | Seconds | `task_kind`, `task_queue`, `outcome` |
| `durable_workflow_worker_task_schedule_to_start_seconds` | Seconds | `task_kind`, `task_queue` |

Changing an instrument's label names or set of labels is a breaking change
for dashboards and alert queries. The `route` label uses a route template.

Run `go test -race ./...` in this module to verify instrument registration
and context propagation. See the
[OpenTelemetry Go instrumentation guide](https://opentelemetry.io/docs/languages/go/instrumentation/).

## Tracing

`NewTracingInterceptor` starts a span for each workflow task and activity
attempt. Put it first in `worker.Config.Interceptors`, so its spans wrap any
other interceptors:

```go
tracing, err := dwotel.NewTracingInterceptor(tracerProvider.Tracer("durable-workflow"))
if err != nil {
    return err
}
workerConfig.Interceptors = []worker.Interceptor{tracing}
```

| Span | Wraps | Attributes |
| --- | --- | --- |
| `durable.workflow.task` | one workflow task: replay plus new workflow code | `namespace`, `worker_id`, `task_queue`, `workflow_run_id`, `task_id`, `workflow_type`, `workflow_task_attempt` |
| `durable.activity.attempt` | one activity attempt: argument decoding and the callback | `namespace`, `worker_id`, `task_queue`, `workflow_run_id`, `activity_id`, `task_id`, `activity_type`, `activity_attempt_id`, `activity_attempt_number` |

The span names and attributes match the PHP, Python and Rust SDKs.

- **Parent:** the run's W3C trace parent when the Server supplied one for the
  claim (`DW_OBSERVABILITY_CONTEXT_ENABLED` on Native). Otherwise each span
  starts a new trace; the worker's own polling context never parents durable
  work.
- **Activity callback context:** it carries the attempt span, so the
  callback's HTTP and database spans become its children.
- **Attributes:** identifiers only, never arguments, results or error
  messages. An empty identifier is left out.
- **Failures:** a failed task or attempt sets `error.type` to
  `durable.execution.failed` and an error status whose description is fixed
  text.

The application owns the tracer provider, sampling, propagators and exporter.

The adapter depends on the published Go SDK `v1.9.0`.
