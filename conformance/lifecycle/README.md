# Worker lifecycle fixtures

The [v1 fixture](worker-lifecycle-v1.json) defines the cases and expected
outcomes for [worker lifecycle qualification](https://github.com/durable-workflow/.github/issues/536).
The [schema](worker-lifecycle-v1.schema.json) defines the fixture document.
Run each case against the published Server and installed SDK from one
artifact tuple. Use a fresh task queue or namespace and preserve the run's
history, worker reports, and exit status for the assertions.

## Recorded evidence

Each SDK runner should preserve its sanitized observations as a JSON artifact and
validate that artifact before CI passes. The verifier reads the existing fixture
and the referenced terminal failure. It can run without the runtime or an
installed SDK.

```sh
python conformance/lifecycle/check_receipts.py worker-lifecycle-receipt.json
```

The receipt's `schema` is `durable-workflow.worker-lifecycle-receipts/v1`.
Its `sdk` and `runtime` entries each specify `name`, `version`, and the
lowercase hexadecimal `sha256` for the exact installed artifact. In the embedded
lane, record the Laravel queue backend as the runtime and identify the backend
artifact. Link the run's source revision, runtime configuration and test command
with the CI artifact so the observations can be reproduced.

The base matrix has seven cells. A worker that negotiates activity delivery
admission (`activity_delivery_release_v1`) never starts an attempt for a held
delivery, so its matrix replaces `shutdown_deregistration` and `shutdown_expiry`
with `shutdown_provisional_delivery` and `shutdown_provisional_expiry`. Validate
that matrix with `--provisional-matrix`. Each cell has
a fresh `run_id`, an `activity_id`, an `original_attempt` and a `terminal_outcomes`
array derived from runtime records. An attempt has its fence `id`, worker
`owner`, attempt `number`, and observed `callbacks` count. Each durable
outcome has `run_id`, `activity_id`, `attempt_id`, and `kind` (`completed`,
`failed`, or `cancelled`). Collect those outcomes across the activity's full
history in the case, including after the replacement exits. Keep callback
observations independent of the durable history count. Use synthetic
identities and exclude credentials and payload content from the receipt.

| Cell | Additional fields |
| --- | --- |
| `sigterm_drain` | `exit_status`, `new_polls_after_drain_starts`, and `timeline_ms` with `callback_started`, `sigterm`, `drain_started`, `outcome_recorded`, and `exit` |
| `shutdown_deregistration` | `replacement_attempt`, `retry`, and `timeline_ms` with `claim`, `sigterm`, `reply_released`, `deregistered`, and `retry` |
| `shutdown_expiry` | `replacement_attempt`, `retry`, and `timeline_ms` with `claim`, `process_stopped`, `lease_expired`, and `retry` |
| `shutdown_provisional_delivery` | `replacement_attempt`, `release` with the acknowledged `attempt_id`, `owner` and `outcome`, `max_attempts`, `activity_starts`, `scheduled_retries`, `exit_status`, and `timeline_ms` with `claim`, `sigterm`, `drain_started`, `reply_released`, `release_acknowledged`, `exit`, `replacement_started` and `outcome_recorded` |
| `shutdown_provisional_expiry` | `replacement_attempt`, `max_attempts`, `activity_starts`, `scheduled_retries`, and `timeline_ms` with `claim`, `process_stopped`, `replacement_started` and `outcome_recorded`. It has no `release` and no `retry`. |
| `fenced_worker_release` | `replacement_attempt` and `retry` including `recorded: true` from the accepted SDK report |
| `stale_report` | `replacement_attempt`, `retry`, and `stale_report` with the original `attempt_id` and `recorded: false` |
| `terminal_report` | `retry_policy`, `scheduled_retries`, and `timeline_ms` with `outcome_selected`, `sigterm`, `report_released`, and `outcome_recorded`. The recorded failure includes `exception_type` and `non_retryable`. |
| `cancellation_latency` | Canonical `observation`, declared `budget_ms`, and `timeline_ms` with `callback_started`, `request_accepted`, `canonical_delivery`, and `callback_stopped` |

`retry` carries the runtime's original `attempt_id`, `activity_id`, and
`reason`. Use elapsed integer milliseconds from one monotonic observer per
cell. For cancellation delivery, capture the first observation that the
workflow applied cancellation, with the activity status and callback stop
observed separately. Record the SDK's configured observation interval,
request timeout and callback cleanup budget in `budget_ms` before running
the case. Their sum bounds the time from canonical delivery to callback
stop. Report acceptance-to-delivery separately without applying that
worker-side limit. `--case`
validates a focused artifact. Run the base matrix without that option, and
the negotiated matrix with `--provisional-matrix`.

## Fixture steps

- **SIGTERM drain.** Wait until an activity has started, then send SIGTERM to
  the worker process with the callback still running. Let the callback finish
  while the worker drains. Count new poll requests after the worker enters
  drain, require its original attempt's single durable completion, and
  measure process exit from the signal sent by the runner. The default grace
  period is 30 seconds.
- **Delivery during shutdown.** Hold an in-flight poll response after the
  Server assigns its activity attempt. Start drain, then release the held
  reply. Run the fenced deregistration and lease expiry paths separately.
  Start a replacement worker after the retry is recorded and assert attempt
  two and a single durable terminal outcome for the same activity identity.
  Record callback invocations separately. A claimed attempt may have started
  work before losing its lease.
- **Provisional delivery during shutdown.** Use an activity with one allowed
  application attempt. Hold the poll response after the Server reserves the
  activity. Send SIGTERM, observe drain, and release the held response. Observe
  the successful release receipt before worker exit and check that the original
  worker ran zero callbacks. Start a replacement after the original exits.
  Verify one callback at attempt one, one `ActivityStarted`, and one successful
  outcome for the original activity on the same run. Count retries from that
  activity's history.
- **Unadmitted delivery expiry.** Use an activity with one allowed application
  attempt. Hold the poll response after the Server reserves the activity, then
  kill the worker with the response still held, so it neither admits nor
  releases the delivery. Start a replacement. When the reservation expires,
  the Server returns the delivery to the queue without recording a retry.
  Verify one callback at attempt one, one `ActivityStarted`, no
  `ActivityRetryScheduled`, and one successful outcome for the original
  activity on the same run.
- **Worker lease loss.** In one control, let an SDK release its attempt as
  `worker_lost` while its report still has a valid fence. In a second run,
  lose the fence before an old report reaches the Server. Require refusal of
  the stale report and check that the replacement attempt reaches the single
  durable outcome. Server-owned expiry and deregistration use their own
  reasons from the delivery case.
- **Terminal report.** Resolve the named shutdown case in the [failure
  fixture](../failures/failure-envelope-v1.json). Use two allowed attempts
  and an empty configured non-retryable type list so the worker's flag
  determines whether the failure is retried. Hold the reporting path after
  the handler selects its application failure, send SIGTERM, and release
  the report while the attempt still owns its fence. Compare the recorded
  type and non-retryable flag to the referenced classification, and check
  that no cancellation or retry replaced it.
- **Cancellation latency.** Record request acceptance, canonical workflow
  delivery, and activity callback stop separately using one observer's
  monotonic clock. Check the Server observation after canonical delivery.
  Declare the SDK's observation interval, bounded request budget, and
  callback cleanup budget before the run. From canonical delivery to
  callback stop, allow the sum of those budgets. Record request acceptance
  to delivery separately, and keep both measurements separate from SIGTERM
  drain time.

Server 3.33.2 provides source controls for [fenced worker
registration](https://github.com/durable-workflow/server/blob/3.33.2/scripts/conformance/server-parity/worker-fencing-profile.sh)
and [activity lease recovery](https://github.com/durable-workflow/server/blob/3.33.2/rust/tests/execution/activity_lease_expiry.rs#L135-L196).
See the [activity observation contract](https://github.com/durable-workflow/server/blob/3.33.2/docs/worker-activity-observation.md)
for the cancellation delivery boundary. Installed SDK runs and their latency
evidence are tracked on #536.
