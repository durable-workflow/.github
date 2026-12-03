# Worker lifecycle fixtures

The [v1 fixture](worker-lifecycle-v1.json) defines the cases and expected
outcomes for [worker lifecycle qualification](https://github.com/durable-workflow/.github/issues/536).
The [schema](worker-lifecycle-v1.schema.json) defines the fixture document.
Run each case against the published Server and installed SDK from one
artifact tuple. Use a fresh task queue or namespace and preserve the run's
history, worker reports, and exit status for the assertions.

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
