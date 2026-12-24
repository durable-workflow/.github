# Changelog

All notable changes to the Durable Workflow Go SDK are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

**This release needs Server 3.77.0. Stop all workers, update the Server, then start the workers
with this release.** Open runs wait in between, keep their history, and go on with the new
workers. The updated Server refuses workers with an older SDK. A worker
of this release doesn't start with an older Server and says which version it found:

```text
this SDK needs Durable Workflow Server 3.77.0 or later, and the Server at http://localhost:8080 is 3.76.0
```

With the Laravel integration, update both modules in one step. Its version 0.14.0 doesn't compile
with this release:

```sh
go get go.durable-workflow.com/sdk@v1.27.0 go.durable-workflow.com/sdk/integrations/laravel@v0.15.0
```

**`Cancel` now lets the workflow clean up.** Until now it closed the run at once, and its code never
got the chance to refund a payment; `Terminate` still does that. A cancelled workflow gets a
`*workflow.CancellationError` from the call that it waits in and closes as cancelled when it has
returned. It has ten minutes, or what you set as `CleanupTimeout`. Programs that cancel workflows
are updated together with the workers, because Server 3.77.0 answers `Cancel` differently and no
longer has the route of `RequestCancellation`.

**After `WithCancellationScope`, run the cleanup in a second scope with `Shielded: true`,** also
`Saga.Compensate`. If the workflow is cancelled inside the first scope, the next step after it gets
the cancellation a second time. Without the shield, that is the first step of the cleanup, and it
never starts. The example of `WithCancellationScope` shows how.

**Names that are gone:**

| Name | Instead |
| --- | --- |
| `workflow.ServiceOperationsUnavailableError`, `workflow.CancellationScopePolicyNotSupported`, `workflow.CancellationScopeActivityAbandonNotSupported` | Nothing. The worker reported them for Servers that it no longer starts with. Remove the code that handles them |
| `Handle.RequestCancellation`, `client.CancellationOptions`, `client.CancellationReceipt` | `Handle.Cancel`, `client.CancelOptions`, `client.CancelReceipt`, with the same fields |
| `client.CancelReceipt.CommandID` | `RequestID` |
| `workflow.ParentCloseRequestCancel` | `workflow.ParentCloseRequestCancellation`, or `workflow.ParentCloseTerminate` to close the child at once. Runs that are open can keep going with either |
| `client.Client.SupportsCommandRequestKeys` | Nothing. Every Server from 3.77.0 on supports request IDs |
| `worker.UnsupportedConditionClockError` | Nothing. No history of a Server from 3.76.0 on causes it |
| `dwlaravel.SignalURLsSupported` | Nothing. Every Server from 3.77.0 on supports signal URLs |

### Added

- **A cleanup that fails is visible.** Until now, a cancelled run looked the same whether its refund
  went through or not. The run stays cancelled, and its closed reason is `ClosedReasonCleanupFailed`
  when the workflow returns another error than the cancellation, also when it joins the two. History,
  `dw`, Waterline and the error of `Result` have the type and message of that error, and `Result`
  now names the reason that a run was cancelled or terminated for. A cleanup that took too long
  has `ClosedReasonCleanupTimedOut`. The parent finds both in `ChildWorkflowError.ClosedReason`.
- `Handle.Archive` keeps a closed run when the retention time of its namespace ends.
- `Client.ListWorkers`, `DescribeWorker`, `ListTaskQueues` and `DescribeTaskQueue` show which
  workers are registered and how many tasks wait.

### Changed

- **An activity without a retry policy now runs until it succeeds**, with waits of one second,
  doubled up to 100. Server 3.77.0 does this. A step that must not run twice needs
  `RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1}`. An activity whose error is final
  returns an `ApplicationError` with `NonRetryable`; without one of the two, the workflow never
  sees the error, and a saga doesn't compensate.
  - `ActivityRetryPolicy` without `MaxAttempts` has no limit, where it meant one attempt. Without
    `Backoff` it uses the waits above, where it retried at once; an empty list still does.
    A local activity and a child workflow keep one attempt.
  - `RunWorkflowInProcess` retries in the same way. A fake that fails 100 times in a row ends
    the test with an error that says what to set.
  - The worker's log says when a failed activity runs again.
- **A condition is checked by the worker with everything that has arrived.** One workflow task
  brings a step's result and all signals and updates before it. The worker runs their handlers in
  order, answers each update, and goes on with the workflow in the same task.
  - Conditions can stand beside update handlers in `Select` and `Parallel`.
  - A signal's handler runs as soon as the workflow goes on, where it waited for the next
    condition. `AwaitSignal` still returns a signal that came while the workflow waited for
    something else.
  - A condition that is already true is recorded in history.
- **You can change the options of a step while runs are open.** Replay compares the type and the order
  of the steps, their names and arguments, a child's own workflow ID, and a condition's key and
  revision. It no longer notices two swapped timers, or two swapped calls of the same activity with
  equal arguments. `AllSettled` in place of `All` is still another step. `ShapeMismatch.Reason` no
  longer has the value `timer_delay_mismatch`.
- A worker checks the Server's version once, when it starts. Before, it asked for each
  feature separately, and a workflow could fail in the middle of a run because the Server
  lacked one. A Server built from source, version `0.0.0`, passes the check.
- The client no longer asks the Server for its features before `StartNamed` with
  `TimeoutCleanup`, `SignalWithRequestID`, `SignalWithStart`, `AppendMessage`,
  `WorkflowVersionUsage` and an update's `Result`. Each of them saves a request.
- **The cleanup of a cancelled run can use every step.** It can also open a cancellation scope, for
  example to give up on a slow step, signal another workflow and call a Nexus operation. Until now
  these three returned an error in a cleanup. Continue-as-new is the exception: it closes the run
  as cancelled and starts no new one.
- **With a payload `Protector`, a workflow that runs a local activity, signals another workflow, calls
  a Nexus operation, or uses a workflow or message stream now fails at once.** The error names the
  step and says that payload protection doesn't cover it. Until now the worker tried the workflow
  task again without end. The workflow can't handle the error, so compensation for its earlier steps
  doesn't run.
- With a payload `Protector`, an activity or a workflow that fails with `Details`, or an activity that
  panics, is now reported, without the details. Until now nothing was reported: the activity ran
  again and again, and the workflow never ended. A heartbeat with `Details` returned an error; now
  it's sent without them, and a later attempt finds none. The worker logs both once.
- With `AllowPlainRead`, a run that did such a step before you turned protection on goes on. The same
  is true for a recorded failure with details. Until now, both stopped the run.
- When the Server refuses a worker because its SDK is too old, the error now says which release it
  asks for.
- With a payload `Protector`, the reason that a workflow gives to `CancellationScope.Cancel` stays in
  the worker, because it would be readable on the Server. The `*workflow.CancellationError` then has
  no reason, and the worker logs that once. Releases since 1.7.0 sent the reason readable, and what
  the Server has stored stays readable. The reason of a client's `Handle.Cancel` is still sent and
  isn't encrypted: operators see it in Waterline and `dw`.

### Fixed

These faults stopped open runs: every new workflow task failed, and the log showed the error. A run
that stands still because of one of them goes on once the Server and the worker are updated. It needs
no repair.

- **You changed an option of a step that is already in the history,** such as a timeout, a task queue,
  a policy, the duration of a timer or the time limit of a condition. The log said `shape_mismatch`
  with "workflow changed the activity type or options", "workflow changed delay" or a similar text.
  Now the step keeps its recorded options, and the new ones apply from the next call on.
- **A workflow opened a cancellation scope directly after a signal it had waited for.** The log said
  "cancellation scope opening is outside sequential replay order". This also happened after a condition
  that a signal had made true. A run that already stands still behind such a condition doesn't go on;
  terminate it.
- **You cancelled a run with `RequestCancellation` that had passed a race** with a condition, a signal
  or a child workflow, or a `Parallel` of conditions. The log said "without cancellation delivery".
  If the cleanup time is over, such a run has closed without its cleanup.
- **You cancelled a run just after a race was decided,** for example an activity that finished before
  its timer. The log said "workflow cancellation skipped an earlier pending operation", and the
  cleanup never ran.
- **You cancelled a run while its worker was busy with a signal.** The cancellation went to the wait
  that the workflow had already left, and the log said "workflow cancellation does not follow the
  recorded command order". A run that already stands still like this doesn't go on; terminate it.
- **Somebody sent a signal without an argument** to a workflow that waits for a
  `Signal[durableworkflow.Unit]`. The log said "Go signals require exactly one input argument".

Also fixed:

- **A cleanup that waits for a signal or a stream message gets it,** also if it arrives at the same
  moment as the cancellation. It could get lost, and the cleanup waited until its time was over.
- **Two signals of one name could arrive in the wrong order** if a race of two signals had just been
  decided and the first of them came before the workflow waited again.
- A run that is cancelled while it waits in a `Select` or `Parallel` for a condition, a signal or a
  child workflow runs its cleanup.
- A workflow that opens a scope while its run is being cancelled can cancel that scope itself.
- **A local activity that ends after its run was cancelled keeps its outcome.** The worker used to
  throw it away: the workflow got the cancellation there, and nothing in the history said that the
  activity had run. Now the workflow gets the outcome, and the cancellation goes to its next call.
  A local activity that stops because its context is cancelled still counts as cancelled.
- **A local activity ran a second time when the Server couldn't answer for a moment.** The worker
  stopped it at the first lease renewal that failed. Now it goes on while the lease lasts, and the
  worker sends its outcome again.
- **A worker stayed idle for good after a computer slept or the Server was away for a minute.** If
  the Server had given one of its tasks to another worker meanwhile, it got no more tasks, and only
  the warning `Go worker heartbeat failed` with `worker_registration_superseded` showed it. Now it
  finishes its running tasks and registers again. Restart workers of earlier releases that log this.
- **Two worker processes with the same `WorkerID` kept most runs waiting.** The one that registered
  first went on taking workflow tasks, but the Server refused their results
  (`lease_credential_mismatch` in the log), and each task waited a minute for the other process.
  Now the first one stops, and `Run` returns a `*WorkerIDInUseError`. Give each process an ID of
  its own, also each replica of a deployment: `"orders-" + rand.Text()`.
- With a payload `Protector`, a query of a run that started before any worker had registered was
  always refused with `query_rejected`. It is answered now.
- `worker.ReplayExport` refused the history of a cancelled run whose cleanup used a race, left an
  activity of a group behind, or continued as new.
- A query on a run whose code no longer fits its history answers with the step, the line and what to
  do, as the worker's log does. With encrypted payloads, it answers without details.
- When a workflow returns an error, the worker logs "Go workflow ended with an error" as a warning. It
  used to log an error that said "the run waits and the Server sends the task again", although the run
  had ended.

### Removed

- Replay of histories that the PHP workflow package exported from its own database. The
  worker replays the exports of a Server.

## [1.26.1] - 2026-12-23

**Exported history files with an empty map are accepted.** Since 3.0, the Server computes a wrong
checksum for them, so the SDK refused them, although nobody had changed them.

- **Who is affected:** anyone who downloads a history with `ExportPortableHistory` or replays one
  with `ReplayExport`, `ReplayContinuation` or the replay test. It happens with the files of every
  Server from 3.0 to 3.76.0, if they hold an empty map (`{}`), for example in an argument or in a
  memo.
- **How to recognize it:** the error says "portable workflow history checksum verification
  failed".
- **What to do:** update the SDK and use the same file again. It needs no new export. Workers and
  runs aren't affected.

### Fixed

- Servers 3.0 to 3.76.0 compute the checksum as if an empty map were `[]`. Server 3.77.0 computes
  it over the file as it is. The SDK accepts both. A changed file still fails.

## [1.26.0] - 2026-12-23

**The release to roll back to when a later one moves the clock to a signal.** It changes
nothing else for your workflows.

### Changed

- The worker understands condition waits that a later release will open. After such a wait,
  `ctx.Now()` shows when the signal or update arrived that made the condition true. The waits
  of this release still leave the clock at the time before the wait. If you roll back from
  that later release, go back to this one or a newer one
  ([.github#957](https://github.com/durable-workflow/.github/issues/957)).
- `ctx.Now()` says in its documentation what it shows after `workflow.AwaitCondition`, and
  how to record the current time.

## [analyzer 0.3.0] - 2026-12-23

These entries ship in `go.durable-workflow.com/sdk/analyzer` v0.3.0, tagged
`analyzer/v0.3.0`.

### Added

- `workflowcheck` reports a step whose error nothing reads, as in
  `workflow.Sleep(ctx, time.Hour)` on a line of its own. The workflow goes on if that step
  fails, and completes. It also reports a prepared step that nothing awaits, because such a
  step never runs. Assign the results to `_` if that is on purpose
  ([.github#959](https://github.com/durable-workflow/.github/issues/959)).

## [1.25.0] - 2026-12-23

**A worker survives a Server that restarts or was replaced, and a computer that slept.**

### Changed

- A worker registers again if the Server no longer knows it, for example because the
  Server has started with an empty database, or because the computer slept for more than a
  day. Before, `Worker.Run` ended with `worker_not_registered`. A running activity goes on,
  and its result is offered to the Server. The sticky cache starts empty. If the Server
  forgets the worker again within 3 minutes, the worker waits longer each time, up to a
  minute. If the Server refuses the new registration, `Run` returns that error
  ([.github#954](https://github.com/durable-workflow/.github/issues/954)).
- The same happens if the Server says so while the worker finishes a workflow task, which
  Servers from 3.76.0 on do. The worker drops the task, and the run waits until the Server
  sends it again.
- A worker whose registration the Server doesn't accept any more asks for queries once a
  second. It used to ask again at once.
- While the Server doesn't answer, each poller waits longer after every attempt, up to 4
  seconds. It used to ask four times a second. The worker logs one line when it loses the
  Server and one when the Server answers again.

### Fixed

- `Worker.Run` ended with `HTTP 200 (response_read_failed)` when the connection broke in the
  middle of an answer to a poll, for example because the Server or a proxy in front of it
  restarted. Now the worker asks again. A refusal such as 401 stays one, even if its text
  broke off ([#557](https://github.com/durable-workflow/sdk-go/issues/557)).
- A worker asks for the admission of an activity again if the answer to it broke off. It
  used to give up the activity.

## [workflowtest 1.19.22] - 2026-12-23

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.22,
tagged `workflowtest/v1.19.22`.

### Changed

- `StartDevServer` runs CLI 2.41.0 with Native Server 3.75.1 (was CLI 2.40.0 with
  Native 3.75.0).
- `workflowtest` requires Go SDK v1.24.0 (was v1.23.0).

## [1.24.0] - 2026-12-23

**`worker.RunWorkflowInProcess` tests every ordinary workflow without a Server.** Until
now it refused signals, `Select`, `Parallel`, conditions, child workflows and more.

### Added

- `worker.RunWorkflowInProcess` tests more workflows without a Server
  ([#550](https://github.com/durable-workflow/sdk-go/issues/550)):
  - Activities may have deadlines, a retry policy, a task queue, a cancellation
    policy or a worker session.
  - If a fake returns an error, it runs again as the retry policy says, and the
    waiting time passes on the virtual clock. The last error reaches the workflow
    as a `*durableworkflow.ActivityError`, so a test can check how the workflow
    handles it. Before, the first error ended the test.
  - `SideEffect`, `UpsertMemo` and `UpsertSearchAttributes` work.
  - Child workflows, signals, `Select`, `Parallel`, conditions, continue-as-new,
    signals to other workflows and the cancellation of a run work. Options say
    what happens while the workflow runs: `InProcessChild`, `InProcessSignal`,
    `InProcessCancellation`, `InProcessNeverFinishes` and
    `InProcessExternalSignal`. The result lists the `SentSignals`.
  - If nothing in the test ends a wait, the error says what the workflow waits
    for.
- Runnable examples for `Parallel`, `Select`, `AwaitCondition`,
  `CallChildWorkflow`, `Saga`, `CancellationError`, `WithCancellationScope` and
  `ContinueAsNew`.
- The package pages of `workflow` and `client` begin with an overview.

## [1.23.2] - 2026-12-23

**A race between a timer and a condition no longer blocks the run if the condition is
already true.**

- **Who is affected:** v1.17.0 to v1.23.1, if a workflow calls `workflow.Select` with
  `PrepareTimer` and `PrepareCondition`, the condition is already true at that moment, and
  the workflow takes another step after the race. For example, an approval arrives during
  the activity before the race.
- **How to recognize it:** the run stays open. Its workflow tasks fail with "workflow
  selection of a timer and a condition requires a Server that lists the pair in
  selection_member_pairs", although your Server is 3.67.0 or later.
- **What to do:** upgrade the workers. A blocked run goes on by itself within a minute.

### Fixed

- Such a race ends at once, and replay finds its place in the history again. The Server
  records nothing of it, so replay took the step after the race for a refused one
  ([.github#942](https://github.com/durable-workflow/.github/issues/942)).

## [1.23.1] - 2026-12-23

**A race that is already decided when it begins ends at once, and no longer blocks
the run.**

- **Who is affected:** every release with `workflow.Select`, if the signal for the race
  arrives before the race begins, for example during the activity before it.
- **How to recognize it:**
  - A race with `PrepareSignal` waits until the child ends, although the signal has
    arrived.
  - After a race that a condition had already decided, the next race blocks the run: its
    workflow tasks fail with `condition_wait_predicate_mismatch`, although you didn't
    change the code.
  - The workflow fails with "the selection resolved before its other member started",
    because it returns the error of `CancelLosers`.
- **What to do:** upgrade the workers. If the tasks of a run fail with
  `condition_wait_predicate_mismatch`, then run `dw workflow:repair <workflow-id>`. A run
  that waits for the child goes on when the child ends.

### Fixed

- If a signal of `workflow.Select` has arrived before the race begins, it wins at once,
  the first one in the list if there are two. The race starts nothing, as with a condition
  that is already true. That also holds for a signal that the Server hasn't delivered
  yet, for example after `SignalWithStart`. The worker records which signal won,
  as a side effect in the run's history. A race that an earlier release started replays
  as it was recorded
  ([.github#942](https://github.com/durable-workflow/.github/issues/942)).
- A race that follows a decided one with the same members is replayed as its own.
- `CancelLosers` returns no error if the race was decided when it began and the loser is a
  timer or an activity.

## [workflowtest 1.19.21] - 2026-12-22

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.21,
tagged `workflowtest/v1.19.21`.

### Changed

- `StartDevServer` runs CLI 2.40.0 with Native Server 3.75.0 (was CLI 2.39.0 with
  Native 3.74.0). This development Server offers workers the same capabilities as
  the published one. Before, a worker could pass every test and fail in production.
- `workflowtest` requires Go SDK v1.23.0 (was v1.22.1).

## [1.23.0] - 2026-12-22

**A worker that stops now returns an error if the result of a finished activity is
lost.**

- **Who is affected:** every release, when a worker is stopped while the Server is
  slow or away.
- **How to recognize it:** the activity finished, but its history says
  `ActivityFailed` with the reason `worker_deregistered` or `lease_expired`. The
  worker logged `Go worker gave up on a task report`, and `Run` and `Stop` returned
  as after an ordinary stop.
- **What to do:** upgrade the workers. An affected activity ran again if its retry
  policy allowed it. If not, check whether its work is done before you start a new
  run.

**A run no longer blocks when an argument has the same meaning, and the error now
says which argument changed.**

- **You were affected** if a workflow task failed with `activity_identity_mismatch`
  after a number changed its type, for example from `int` to `float64`, or after
  an input got a new field that is null. Upgrade the workers and repair the run.

### Added

- `ReplayOptions.AcceptChangedArguments` names activities and signals whose
  arguments may differ from the recorded ones, for a change that you made on
  purpose. `ReplayOptions.ArgumentsNotCompared` is called for each step whose
  recorded arguments can't be read. Such a step failed the replay
  ([.github#879](https://github.com/durable-workflow/.github/issues/879)).
- `Config.ChangedArguments` can be `ChangedArgumentsWarn` or `ChangedArgumentsOff`.
  The default blocks the run, as before.

### Fixed

- `Worker.Run` and `Worker.Stop` return an error that names each finished activity
  whose result the Server never took. The error isn't `context.Canceled`, so a
  program that ignores an ordinary stop still sees it. While the worker stops, a
  request without an answer is repeated after 10 seconds instead of 30
  ([.github#933](https://github.com/durable-workflow/.github/issues/933)).

### Changed

- Arguments are compared by the rules that all SDKs share: `2` equals `2.0`, and a
  null field equals a missing one. The order of map keys never mattered.
- The error for changed arguments names the step and each place that differs, such
  as `[0].amount`. An offline replay also shows the recorded and the new value. A
  change of the activity's type or options has its own text.
- A further attempt of a local activity gets the recorded arguments.
- The README is short: what the SDK is, the first workflow and a worker that runs for
  good. Its other subjects are in the
  [Go guide](https://durable-workflow.com/docs/polyglot/go/) and in the
  [API reference](https://go.durable-workflow.com/). Package `worker` now describes
  outages, shutdown and replay tests.

## [workflowtest 1.19.20] - 2026-12-22

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.20,
tagged `workflowtest/v1.19.20`.

### Changed

- `workflowtest` requires Go SDK v1.22.1 (was v1.21.5). With v1.22.0,
  `workflow.Patched` runs the new code for new runs, so a test that covers such a
  place may need a fake for an activity that the new code calls. A step that the
  worker refuses fails the workflow task and doesn't reach the workflow. It still
  downloads CLI 2.39.0 (Native 3.74.0).

## [1.22.1] - 2026-12-22

**A short outage of the Server no longer ends a waiting client or costs a cancelled
run its cleanup.** Upgrade clients and workers. Nothing changes for running
workflows.

- **Your clients were affected** if `Handle.Result` or `UpdateHandle.Result`
  returned an error such as `request_failed` or HTTP 503 although the workflow went
  on.
- **Your workers were affected** if a cancelled run closed only at the end of its cleanup
  time, without having cleaned up, and the worker logged a failed
  `acknowledge activity cancellation` at the time of the cancellation.

### Fixed

- A cancelled activity repeats the confirmation that it has stopped until the
  run's cleanup time is over. It was tried once, for up to 5 seconds. This is for
  workflows that wait for the activity to stop (`wait_cancellation_completed`)
  ([.github#924](https://github.com/durable-workflow/.github/issues/924)).
- `Handle.Result` and `UpdateHandle.Result` repeat a read that the Server doesn't
  answer, or answers with 429, 502, 503 or 504, until the context ends. Without a
  deadline they give up once the Server has been away for 5 minutes. The error then
  says how long it was away. One warning says when the repeating starts
  ([.github#928](https://github.com/durable-workflow/.github/issues/928)).

### Changed

- The README shows a worker that finishes its running tasks on SIGTERM and Ctrl+C.

## [1.22.0] - 2026-12-22

**`workflow.Patched` now runs your new code.** In every earlier release it
returned false, even for new runs, unless the worker listed the change ID in
`SupportedPatchIDs`. The new code never ran, and nothing said so. Now it works as
in the PHP, Python, Rust and TypeScript SDKs: a run that reaches the place for the
first time records a version marker and takes the new code. A run that had already
passed the place keeps the old code.

**Check your `Patched` calls before you upgrade.** With an ID that isn't in
`SupportedPatchIDs`, the new code runs for the first time after the upgrade, for
new runs and for open runs that haven't reached the place.

- **Tests with `RunWorkflowInProcess`** take the new code as well, so they may need
  a fake for an activity that it calls.
- **You used `GetVersion` instead:** nothing changes, and you can keep it. It
  records the same marker.
- **You listed the ID in `SupportedPatchIDs`:** nothing changes. Such a staged
  change still waits until the Server activates it.
- **While old and new workers run side by side,** the marker decides in both. A new
  run that an old worker takes first still gets the old code.

`DeprecatePatch` now records the marker for new runs too.

**A step that the worker can't run is no longer an error in your workflow.** This
is for workflows that use cancellation scopes.

- **Before,** the workflow got a `*workflow.CancellationScopeError`, for example
  when it opened a scope with a Server that doesn't support scopes, or called a
  local activity in a scope on a worker without local activities. Code that
  handles errors took that for a failure: a saga compensated steps that had
  succeeded. Later the run could get stuck, because its next replay expected the
  refused step and stopped with `recorded_command_mismatch`.
- **Now,** the workflow task fails, the worker logs the reason, and the Server
  retries the task. A worker that can run the step goes on with the run.
- **If you caught the error on purpose,** for example to go on without a scope,
  remove that code. The run now waits at this step until a suitable worker or
  changed workflow code takes over. The workflow still gets the error when the
  options of `Cancel` are invalid, and when it opens a scope after the run's
  cancellation was delivered.

**Before you upgrade,** finish or terminate the open runs that use cancellation
scopes. Workflows without scopes need nothing: their histories replay the same
way.

**Runs that already went on after such an error can't be replayed any more,** with
this release or an earlier one. You recognize them by the reason
`recorded_command_mismatch` in the worker's log. They don't go on by themselves
or after a repair, so terminate them and start them again if you still need them.

**The first start is easier.** The README's first workflow now has an activity,
runs a Server from one Docker command and works on every further run. Workers and
clients say what they are doing and what went wrong.

### Added

- A worker logs that it started, with its Server, namespace, task queue,
  workflows and activities.
- The worker's log has the text of a failure in the attribute `error`, and every
  failed activity attempt is logged with its number. **Check this if your failure
  texts hold sensitive data:** earlier releases logged only a code. Texts from a
  payload decoder stay out, because they can quote the payload.

- `Result` says when no worker can take the run's next task, for example
  `no worker on the task queue "hello" runs the workflow type "greter" yet; its
  workers run "greeter"`. A mistyped workflow type, activity type or task queue
  looked like a slow run. The warning is logged after 5 and 30 seconds, and the
  error at the context's deadline repeats it. With no `Logger` in the client's
  `Config`, the warning goes to `slog.Default()`.

### Changed

- Failed workflow tasks are logged as errors, with what happens next.
- `Result` first reads after 50 milliseconds and slows down to twice a second,
  instead of four times a second throughout. Short runs return sooner.
- While the Server refuses the token, one poller per kind of task asks, instead of
  all of them.
- `Result` returns the message that the workflow failed with.
- An error from the client says what to do when the Server can't be reached, when
  the token is missing or wrong, and when the workflow ID is already used.
- A worker that can't reach the Server when it starts logs a warning and tries
  again, instead of stopping.
- A signal that doesn't fit its Go type is named in the error, with its position
  in the history.
- A step that the worker refuses in a cancellation scope, or a scope that it
  can't open, fails the workflow task instead of returning a
  `*workflow.CancellationScopeError`
  ([.github#917](https://github.com/durable-workflow/.github/issues/917)).

### Fixed

- `Patched` returns true for new runs, and `RunWorkflowInProcess` supports
  `Patched`, `DeprecatePatch` and `GetVersion`.
- Starting an activity survives a slow Server. The worker gave up after two tries
  of 3 seconds, and the attempt was lost although the activity never ran. It now
  waits 10 seconds per try and repeats the request until the reservation ends.
- A new step in a cancelled scope returns the scope's cancellation at once.
  Before, the Server refused the step when the code went on in the scope, for
  example because an activity had completed just before the cancellation, and the
  run got stuck without its cleanup. A shielded scope can now open inside a
  cancelled one. A workflow that starts more than 1,000 steps in a cancelled scope
  fails its task with an error that names the scope
  ([.github#916](https://github.com/durable-workflow/.github/issues/916)).

## [1.21.6] - 2026-12-22

A patch release for queries and update validators that fail or see the wrong
state, and for workers whose token is refused for a moment.

**Who is affected:** workers from v1.7.0 to v1.21.5 whose workflows use
cancellation scopes and answer queries or validate updates. Their runs go on
correctly, but the answers can be wrong:

- A query can return the state of the workflow's error path, although nothing
  failed.
- **An update validator that reads that state can refuse an update that is
  fine.**
- A query can fail with `query_rejected`.

This happens when the query or the update arrives just before the workflow opens
a scope or takes its first step in one, and while a cancelled activity in a scope
is still stopping. Two more fixes concern workers without
scopes: runs that lose their cleanup, and workers that stop when their token is
refused.

**How to recognize an affected answer:** a query returns a state that the run
never reached, for example "compensating" in a run that completes normally. The
run's history shows no trace of it. A refused update returns your validator's
message to its caller.

Queries also fail with `query_rejected`, with or without scopes and in every
earlier version, once an update was sent to a run that had already closed.

**What to do:** upgrade the workers. Runs need no repair. Send an update again
that was refused by mistake.

### Changed

- A running worker no longer stops at the first poll that the Server refuses
  with 401 or 403. It logs an error and tries again, and stops when one kind of
  request has been refused for 5 minutes. `Run` then returns the new
  `TokenRefusedError`, which names the route and the status. This also covers
  heartbeats, which a worker could lose for good without stopping. Claimed work
  goes on meanwhile: a refused token no longer cancels running activities, and a
  refused result or completion is sent again while the lease lasts. The new
  `Config.RefusedTokenTimeout` changes the time
  (durable-workflow/.github#911).

### Fixed

- A closed run can be queried after an update was sent to it too late, and after
  it was archived. Before, one late update was enough to make every later query
  fail with `query_rejected`, and `worker.ReplayExport` refused such a history
  ([#532](https://github.com/durable-workflow/sdk-go/issues/532)).
- A query or an update check that arrives when the workflow is about to open a
  cancellation scope, or to take its first step in one, sees the workflow's state
  at that point. Before, the workflow got an error there that its own task
  doesn't return, such as `cancellation_scope_execution_not_supported`. The query
  then answered with the state of the failure path, and a validator could refuse
  an update ([#528](https://github.com/durable-workflow/sdk-go/issues/528)).
- Queries and update checks work while a cancelled activity in a cancellation
  scope is still stopping. Before, each one failed with `query_rejected` until
  the activity had stopped. After a cancelled child, a query no longer sees the
  state after a failed child for a moment
  ([#530](https://github.com/durable-workflow/sdk-go/issues/530)).
- A cancelled run lost its cleanup when an activity with the policy
  `wait_cancellation_completed` ended in the moment before its worker noticed
  the cancellation. The Server refused the activity's outcome, and the worker
  never said that the activity had stopped, so the run waited until its cleanup
  time was over. The worker now acknowledges the stop
  ([#526](https://github.com/durable-workflow/sdk-go/issues/526)).

## [workflowtest 1.19.19] - 2026-12-22

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.19,
tagged `workflowtest/v1.19.19`.

### Changed

- `workflowtest` requires Go SDK v1.21.5 (was v1.21.4). A run that is cancelled
  at a local activity now cleans up
  ([#520](https://github.com/durable-workflow/sdk-go/issues/520)), and a closed
  run whose workflow returned an error can be queried
  ([#522](https://github.com/durable-workflow/sdk-go/issues/522)). It still
  downloads CLI 2.39.0 (Native 3.74.0).

## [1.21.5] - 2026-12-22

A patch release for local activities. They never finish on the published Server
image, and a run cancelled at one never cleans up.

**Who is affected:** every worker from v1.10.0 to v1.21.4 that sets
`worker.Config.LocalActivities` and calls `workflow.CallLocalActivity` outside a
cancellation scope, with the Docker image of Durable Workflow Server 3.37.0 or
later. No Server setting avoids it. The development server of the CLI up to
2.39.0 isn't affected, so tests against it pass.

**How to recognize an affected run:** the run stays `pending` or `waiting` at the
local activity, and the worker logs `Go worker task failed` with
`failure_reason=unsupported_protocol_version` for it again and again. The local
activity itself hasn't run.

**What to do:** upgrade the workers. Affected runs then go on by themselves,
without a repair. A run that was cancelled does its cleanup, unless the time for
it is over. If you can't upgrade yet, a worker from v1.13.0 can run the
local activity in a cancellation scope or in `workflow.Parallel`. Add that only
to new runs, or behind `workflow.GetVersion`.

### Fixed

- A worker renews the lease of a workflow task with worker protocol 1.20. It
  sent 1.24 when it had negotiated turn history, and the Server refuses that
  version for a task's heartbeat. A worker sends this heartbeat before, during
  and after each local activity, so none could finish
  ([#519](https://github.com/durable-workflow/sdk-go/issues/519)).
- A run cleans up when it is cancelled while a local activity runs, or before the
  workflow reaches one. The worker asked for the delivery at the local activity
  and then didn't accept it, so every further task of the run failed with
  `workflow cancellation has an unsupported operation boundary`
  ([#520](https://github.com/durable-workflow/sdk-go/issues/520)).
- The same for local activities that run in `workflow.Parallel` when the run is
  cancelled. There the error was `activity stop does not match the pending
  attempt`. The cleanup starts as soon as they have stopped.
- A closed run can be queried when its workflow returned an error: a failed run,
  or a cancelled run that returned its `CancellationError` after the cleanup.
  Before, the query was refused with `query_rejected`
  ([#522](https://github.com/durable-workflow/sdk-go/issues/522)).

### Tests

- CI runs the worker of every commit against the published Server image, with its
  default settings, in addition to the CLI's development server.

## [workflowtest 1.19.18] - 2026-12-22

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.18,
tagged `workflowtest/v1.19.18`.

### Changed

- `workflowtest` requires Go SDK v1.21.4 (was v1.21.3). A cancelled run no
  longer gets stuck when the child workflow or the `abandon` activity it waited
  for finishes during the cleanup
  ([#515](https://github.com/durable-workflow/sdk-go/issues/515)). It still
  downloads CLI 2.39.0 (Native 3.74.0).

## [1.21.4] - 2026-12-22

A patch release for cancelled runs that leave a child workflow or an activity
behind.

**Who is affected:** every worker up to v1.21.3 whose workflows handle
`CancellationError` to clean up. A run gets stuck when it is cancelled, or times
out with `TimeoutCleanup`, while it waits for

- a child workflow with the cancellation policy `abandon`, **which is the
  default**, or `try_cancel`, and the child finishes, is retried or continues as
  new before the cleanup is over;
- an activity with the policy `abandon`, and the activity finishes or is retried
  before the cleanup is over.

When only a cancellation scope is cancelled, a run gets stuck if the child in it
is retried or continues as new afterwards.

**How to recognize an affected run:** the worker logs `Go worker task failed` for
the same run again and again, the run stays `waiting`, and its history has a
child or activity event after `CooperativeCancellationDelivered` or
`CancellationScopeDelivered`. At the end of its cleanup time the run is closed
without the rest of its cleanup.

**What to do:** upgrade every worker. A run that is stuck continues its cleanup
on the new worker if its cleanup time isn't over. The default is 600 seconds. No
repair is needed. A run that is closed stays closed: do the rest of its cleanup
by hand.

Histories that replay on v1.21.3 replay the same way.

### Fixed

- A cancelled run no longer gets stuck when the child workflow or the `abandon`
  activity it waited for records another event during the cleanup. The wait
  still returns the cancellation
  ([#515](https://github.com/durable-workflow/sdk-go/issues/515),
  [#514](https://github.com/durable-workflow/sdk-go/issues/514)).
- A run no longer gets stuck when the child in a cancelled scope is retried or
  continues as new.
- A run can be queried after its cancellation was requested, during its cleanup
  and after it closed. Before, the query was refused with `query_rejected`
  ([#516](https://github.com/durable-workflow/sdk-go/issues/516)).
- `ReplayExport` replays a run whose `abandon` activity finished after the run
  had closed.

## [workflowtest 1.19.17] - 2026-12-22

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.17,
tagged `workflowtest/v1.19.17`.

### Changed

- `workflowtest` requires Go SDK v1.21.3 (was v1.21.2). A run that is cancelled
  while one of its workflow tasks runs now starts its cleanup within seconds
  ([#509](https://github.com/durable-workflow/sdk-go/issues/509)). It still
  downloads CLI 2.39.0 (Native 3.74.0).

## [1.21.3] - 2026-12-22

A patch release for runs that are cancelled or time out while a workflow task
is running.

**Who is affected:** every worker up to v1.21.2 that handles `CancellationError`
to clean up, when

1. the cancellation is requested while a workflow task is running, and that task
   ends in a wait for a child workflow, `Parallel`, `Select`, `AwaitCondition`
   or `AwaitSignal`. The cleanup starts up to 60 seconds late. If its cleanup
   time is shorter than that, it never runs. The default is 600 seconds. A
   workflow with `TimeoutCleanup` is affected in the same way.
2. the workflow opens a cancellation scope after the cancellation was requested
   and before it is delivered. The run closes without its cleanup. **You also
   need Server 3.75.0.** With an earlier Server this doesn't change.

**How to recognize an affected run:** it has a `CooperativeCancellationRequested`
event. In the first case, `CooperativeCancellationDelivered` comes about a
minute later or is missing, and the worker logged `Go worker task failed`. In
the second case, the run closed as cancelled and the log names
`cancellation_scope_run_not_active`.

**What to do:** upgrade every worker. A run whose cleanup hasn't started yet gets
its cleanup from the new worker, if the cleanup time isn't over. No repair is
needed. A run that is closed stays closed: look for closed runs with
`CooperativeCancellationRequested` and without `CooperativeCancellationDelivered`,
and do their cleanup by hand.

Histories that replay on v1.21.2 replay the same way.

### Fixed

- A cancelled run keeps its cleanup when the cancellation is requested while a
  workflow task is running and that task ends in a child workflow, `Parallel`,
  `Select`, `AwaitCondition` or `AwaitSignal`. The Server refuses such a task's
  result. The worker now reports the task as failed, with the reason
  `workflow_task_completion_refused`, and the Server hands it out again within
  seconds. Before, the worker only logged the refusal, and the Server waited up
  to 60 seconds: the cleanup started late, or never when the cleanup time was
  shorter. The same applies to `timeout_cleanup_seconds` and to every other
  refused result
  ([#509](https://github.com/durable-workflow/sdk-go/issues/509)).
- `WithCancellationScope` opens a scope after the run's cancellation was
  requested and before it is delivered. The scope takes the run's cancellation
  at the first wait inside it, unless it is shielded. **This needs Server
  3.75.0.** With an earlier Server it still returns a `*CancellationScopeError`
  with the reason `cancellation_scope_run_not_active`, and a workflow that
  returns this error closes without its cleanup
  ([#510](https://github.com/durable-workflow/sdk-go/issues/510)).
- A run can be queried and replayed after it closed while a child with
  `ParentCloseRequestCancellation` was still open. Before, the query was
  refused with `query_rejected`
  ([#505](https://github.com/durable-workflow/sdk-go/issues/505)).

## [1.21.2] - 2026-12-22

A patch release. A worker lost the result of an activity that ended while the
Server couldn't be reached
([#496](https://github.com/durable-workflow/sdk-go/issues/496)).

**Who is affected:** every Go worker up to v1.21.1. There is no minimum outage
length. The connection only has to be down at the moment when an activity ends,
for example during a Server restart or a short network fault. Answers of 503 did
the same when they lasted longer than one quick repeat.

**What happened to such an activity:** it did its work, but the Server never got
the result. The Server waited for the activity's lease to end, up to 5 minutes.
Then the activity ran a second time if its retry policy allowed another attempt.
If not, it failed.

**How to recognize an affected run:** an activity attempt expired although the
worker was running and the activity had finished, and the Server was unreachable
at that time.

**What to do:** upgrade every worker. If you have activities that must not run
twice, check those that ended during an outage.

### Fixed

- The worker repeats a result, a failure and a workflow task's completion after
  a lost connection or a transient Server error, until the Server answers or the
  claim ends. It waits up to 4 seconds between requests, or as long as the
  Server asks.
- A result whose answer was lost is recorded once, and the repeated request
  counts as delivered.
- A task whose poll answer was lost starts at once. It used to wait until its
  lease ended: 5 minutes for an activity, 1 minute for a workflow task. Polls
  now carry a `poll_request_id` and repeat it after a lost answer.
- A worker polls again after its connection goes silent. With an HTTP client
  that has no timeout, which is the default, a poll could wait for as long as
  the connection stayed open. A poll now ends 30 seconds after the wait it asked
  the Server for. A timeout that you set on `HTTPClient` still applies.
- A stopping worker keeps trying until `ShutdownTimeout`. `RunOneActivity` and
  `RunOneWorkflow` can now take until the claim ends to return while the Server
  is unreachable. Cancel their context to stop them within 5 seconds.

Histories that replayed on v1.21.1 replay the same way.

## [1.21.1] - 2026-12-22

A patch release. It fixes three ways in which a `Parallel` group left a run
stuck. No run got a wrong result.

**Who is affected:** workflows that use `workflow.AwaitCondition` with
`workflow.Parallel`, when

1. the workflow awaits a condition right before a group of condition waits, and
   that condition was already true or a signal satisfied it;
2. a signal is applied after every wait in the group has timed out, for example
   because the worker was away or busy; or
3. the run is cancelled while it waits for a group that recorded only one
   operation, such as a timer beside a condition that was already true. A group
   with a single branch is affected too.

**How to recognize an affected run:** it makes no progress, and the worker logs
`Go worker task failed` for it. In the first case the failure is
`recorded_command_mismatch` with the message `workflow authored condition wait
but history has parallel condition`, and the Server blocks the run.

**What to do:** upgrade every worker. Runs that the Server still retries then
continue on their own. Repair the runs that it blocked. The Server refuses a
repair while a timer is pending, such as the timeout of an open wait. In that
case, send the run a signal that it handles.

### Fixed

- A condition wait that holds no longer refuses a recorded `Parallel` group of
  condition waits as the next step
  ([#495](https://github.com/durable-workflow/sdk-go/issues/495)). A wait that
  would have to open there is still a mismatch.
- A signal that arrives when every wait of a condition group has timed out is
  delivered like any signal that no open wait can take
  ([#497](https://github.com/durable-workflow/sdk-go/issues/497)).
- A cancellation delivered at a group with one recorded operation is read
  correctly. History leaves out the group's size when it is 1
  ([#499](https://github.com/durable-workflow/sdk-go/issues/499)).

Histories that replayed on v1.21.0 replay the same way.

## [1.21.0] - 2026-12-21

A minor release. The client administers namespaces, reads a run's history page
by page, and reads the Server's discovery document. Workers and histories are
unchanged. The release passed cross-release replay against v1.20.1 in both
directions before tagging.

### Added

- Namespace administration
  ([.github#836](https://github.com/durable-workflow/.github/issues/836)):
  - `Client.ListNamespaces` and `Client.DescribeNamespace` read a namespace's
    retention, activity timeout default, workflow timeout maxima and external
    payload storage policy.
  - `Client.CreateNamespace` and `Client.UpdateNamespace` set them, and
    `Client.SetNamespaceExternalStorage` replaces the storage policy.
  - `Client.DeleteNamespace` deletes a namespace with everything in it. It
    returns the deleted counts and the stored payloads still to delete.
- `Handle.History` reads one page of a run's history, and
  `Handle.HistoryEvents` iterates over every page
  ([#454](https://github.com/durable-workflow/sdk-go/issues/454)). Each
  `HistoryEvent` holds the event's sequence, type, time, principal, raw
  payload, and activity failure type and timeout kind.
- `Client.ClusterInfo` reads the Server's discovery document: its version,
  protocol versions, capabilities, and whether the client's namespace exists
  ([#454](https://github.com/durable-workflow/sdk-go/issues/454)).
  `ClusterInfo.HasCapability` tests a capability, and
  `ClusterInfo.Capabilities` keeps each one as raw JSON, because some are
  objects or lists.
- The `route` label of the client request metrics names the history and
  namespace routes.

## [1.20.1] - 2026-12-21

A patch release. A worker that receives a capabilities digest it cannot
resolve now reads the object that digest names from cluster info, instead of
the Server's full capabilities set. Worker behaviour on a Server before Native
3.72.0, and histories, are unchanged. The release passed cross-release replay
against v1.20.0 in both directions before tagging.

### Fixed

- When a worker answer names a capabilities digest the transport cannot
  resolve, the worker now puts `worker_protocol.answer_capabilities` from
  `GET /api/cluster/info` in its place, the object a digest names (Native
  3.72.0 and later). It used `worker_protocol.server_capabilities`, the full
  set, which can also hold members a worker only gets by negotiating them,
  such as workflow task turns. On a Server that does not publish
  `answer_capabilities`, the worker still uses `server_capabilities`. When
  `answer_capabilities_digest` equals the digest that could not be resolved,
  the worker holds that pair, so the next request sends that digest instead
  of `none` ([#473](https://github.com/durable-workflow/sdk-go/issues/473)).
- After registration, a worker adopts the capabilities it read from
  discovery when an answer names their digest as current. It now reads
  `answer_capabilities` there too, so the adoption also works on a Server
  whose full set differs from the answer capabilities.

## [1.20.0] - 2026-12-20

Go now has the features from the SDK parity round that the PHP, Python,
Rust and TypeScript SDKs share
([#449](https://github.com/durable-workflow/sdk-go/issues/449) to
[#453](https://github.com/durable-workflow/sdk-go/issues/453)):

- client repair and immediate cancel;
- memo and search attribute upserts;
- ranged version markers;
- continue-as-new options and the history budget;
- timeout cleanup;
- child workflow options;
- parallel failure policies;
- heartbeat resume;
- inbound message streams.

The features that need Server support are gated on what Native advertises
(Native 3.71.0). Replay also accepts the exports of runs that were closed by
the Server, that timed out, or that ended with message stream records.
Histories recorded by v1.19.0 replay unchanged. The release passed
cross-release replay against v1.19.0 in both directions before tagging.

### Added

- `Handle.Repair` asks the Server to repair the selected run
  ([#453](https://github.com/durable-workflow/sdk-go/issues/453)). It sends
  `POST /api/workflows/{id}/runs/{runId}/repair` and returns a
  `RepairReceipt` with the command ID and the outcome, `RepairDispatched` or
  `RepairNotNeeded`. The Server's refusals keep their codes, such as
  `run_not_active` for a closed run and `historical_run_command_rejected`
  for a run that is no longer current. The PHP, Python and Rust SDKs have
  the same call.
- Workflow code updates its run's memo with `workflow.UpsertMemo` and its
  search attributes with `workflow.UpsertSearchAttributes`
  ([#450](https://github.com/durable-workflow/sdk-go/issues/450)). Typed
  constructors such as `workflow.SearchAttributeKeyword` and
  `workflow.SearchAttributeDatetime` name each attribute's type, and
  `workflow.RemoveSearchAttribute` and a `nil` memo value remove a key. The
  upserts join the workflow task's completion as `upsert_memo` and
  `upsert_search_attributes`, and replay compares them with the recorded
  `MemoUpserted` and `SearchAttributesUpserted` events, failing with the
  Server's `memo_update_mismatch`, `search_attribute_value_mismatch` or
  `search_attribute_type_mismatch`. The worker registers `memo_upserts` and
  `typed_search_attributes` where the Server advertises them. The PHP,
  Python, Rust and TypeScript SDKs record the same commands. Earlier
  releases can't replay a history with these events.
- `client.Description.Memo` and `SearchAttributes` return the run's current
  memo and search attributes.
- `Handle.Cancel` closes the selected run at once with status `cancelled`
  ([#449](https://github.com/durable-workflow/sdk-go/issues/449)). It sends
  `POST /api/workflows/{id}/runs/{runId}/cancel` with an optional reason in
  `client.CancelOptions`, and the Server records `CancelRequested` and
  `WorkflowCancelled` without running workflow cleanup, as `Terminate`
  does. Its refusals match `Terminate`'s. `RequestCancellation` still asks
  the workflow to cancel cooperatively. The PHP, Python, Rust and
  TypeScript SDKs have the same call.
- `workflow.GetVersion` selects a version of a change point between a
  minimum and a maximum
  ([#449](https://github.com/durable-workflow/sdk-go/issues/449)). A first
  decision records the maximum with `record_version_marker`, replay returns
  the recorded version, and a run that passed the point before the marker
  existed gets `workflow.DefaultVersion`. It shares `Patched`'s replay rules
  and fails replay with the Server's `version_marker_incompatible_range`,
  `version_change_id_mismatch`, `version_change_id_invalid` or
  `version_range_invalid`. A marker's range is written out even when it is
  zero. The PHP, Python, Rust and TypeScript SDKs record the same marker.
- `client.StartOptions.TimeoutCleanup` reserves cleanup time before a run's
  hard timeout ([#449](https://github.com/durable-workflow/sdk-go/issues/449)).
  `Start` and `SignalWithStart` send it as `timeout_cleanup_seconds` where
  the Server advertises `timeout_cleanup`, and refuse it with
  `timeout_cleanup_unavailable` otherwise. Workers that negotiate
  cooperative workflow cancellation declare `timeout_cleanup` version 1, so
  the Server admits such starts on their queue. At the work deadline the
  workflow's wait returns a `*workflow.CancellationError` whose new `Cause`
  field is `workflow.CancellationTimeout`; other cancellations report
  `workflow.CancellationRequested`. The PHP, Python and Rust workers declare
  the same capability.
- `worker.LastActivityHeartbeat` returns the last heartbeat details that
  an earlier attempt of the activity recorded, with the time the Server
  recorded them, so a retry can resume
  ([#452](https://github.com/durable-workflow/sdk-go/issues/452)). Activity
  workers declare `activity_heartbeat_resume` where the Server advertises
  it. A claim with an inconsistent checkpoint is refused before the callback
  runs, and outside such a claim the call returns
  `worker.ErrActivityHeartbeatResumeUnavailable`. The PHP, Python and Rust
  SDKs read the same checkpoint.
- `workflow.ContinueAsNewWithOptions` continues a run as another workflow
  type, on another task queue, or on the queue's promoted or inherited
  build ([#449](https://github.com/durable-workflow/sdk-go/issues/449)).
  Workflow workers offer `continue_as_new_target_build` at registration, and
  a target build is sent only when Native acknowledges it, in a completion
  at protocol 1.21. A completion that Native refuses with
  `promoted_build_unavailable` fails the workflow task with that reason, so
  Native offers it again. `worker.ReplayContinuation` accepts a successor of
  another workflow type and compares the command's type, queue and target
  build with the recorded successor and build resolution. The PHP, Python
  and Rust SDKs take the same options, and TypeScript takes the type and
  queue.
- `workflow.GetHistoryBudget` reads the Server's history budget for the
  run: the event count, size and fan-out from the workflow task, whether the
  Server recommends continuing as new, the pressure and its measures
  ([#449](https://github.com/durable-workflow/sdk-go/issues/449)). Each
  reading is recorded as a side effect and replayed, so a loop continues as
  new at the same point on replay. A recorded side effect that is not a
  reading fails replay with `history_budget_record_mismatch`. The PHP SDK
  records the same reading.
- Workflow code receives inbound message streams with
  `workflow.ReceiveMessages` and `workflow.ReceiveMessage`, and producers
  append with `client.AppendMessage`, both named by a typed
  `dw.MessageStream` reference
  ([#451](https://github.com/durable-workflow/sdk-go/issues/451)). A
  receive waits for the first message the workflow hasn't received and
  returns up to 100 in position order. Workflow task completions report
  `message_stream_cursors` and `message_stream_waits`, so positions and
  unreceived messages carry over to the run a continue-as-new starts.
  Workflow workers offer `message_streams` where the Server advertises it
  (Native 3.71.0) and the worker has no payload Protector. Replay drops the
  cursor advances and signal rejections Native records after a run's
  outcome. The runtime signal `__durable_workflow_message_stream` can't be
  declared, awaited or sent as a signal.
- `workflow.ChildWorkflowOptions` takes the child's `WorkflowID`,
  `TaskQueue`, `RetryPolicy` (a new `workflow.ChildWorkflowRetryPolicy`),
  `ExecutionTimeout`, `RunTimeout` and `TimeoutCleanup`
  ([#452](https://github.com/durable-workflow/sdk-go/issues/452)). They are
  checked as the Server checks them and sent on `start_child_workflow`. A
  workflow ID needs a Server that advertises `child_workflow_explicit_id`,
  and timeout cleanup one that advertises `timeout_cleanup`; otherwise the
  workflow task fails with `child_workflow_explicit_id_unavailable` or
  `timeout_cleanup_unavailable` before anything is sent. Replay compares the
  ID with the recorded `requested_child_id`, where earlier releases refused
  any recorded ID. The PHP, Python and Rust SDKs take the same options.
- `workflow.ParallelWithOptions` and `workflow.AllWithOptions` take a
  `workflow.ParallelOptions{FailurePolicy}` of `workflow.ParallelPropagate`
  or `workflow.ParallelCancelRemaining`, and `workflow.ParallelSettled` and
  `workflow.AllSettled` run a group under `workflow.ParallelSettle` and
  return a `workflow.ParallelOutcome` per member
  ([#452](https://github.com/durable-workflow/sdk-go/issues/452)). Under
  `cancel_remaining` the Server cancels the open activities and timers at
  the first failure, and under `settle` the group waits for every outcome.
  Workflow workers register each policy the Server advertises in
  `parallel_group_policies`, and a policy the worker didn't register fails
  the workflow task with `parallel_group_policy_unavailable`. Every frame of
  a group's path records the policy, and replay checks it and the sibling
  cancellations that name the group's first failure. The PHP, Python, Rust
  and TypeScript SDKs take the same policies.

### Fixed

- `worker.ReplayExport` replays the export of a run that `Cancel` or
  `Terminate` closed. The Server records the request and the terminal event
  in one step that workflow code didn't author, so replay checks the history
  before the request, as a query does. Earlier releases refused a cancelled
  export as missing its cooperative cancellation delivery, and a terminated
  one as an unsupported run outcome.
- `worker.ReplayExport` replays the export of a run that timed out. A run
  that the workflow closed during timeout cleanup is compared with the
  recorded cleanup outcome, completed or failed. For a hard timeout, or
  cleanup that the hard deadline cut short, replay checks the history before
  the Server's close. Earlier releases refused every timed-out export as an
  unsupported run outcome.
- A `workflow.Parallel` group that mixes kinds of member, such as
  activities and timers, resumes with workflow task turns at the next
  history cut, since Native records no group wake for it. Earlier releases
  withheld the outcome, and the run waited forever. `worker.ReplayExport`
  also replays a run that closed while such a group's timer was still open,
  which earlier releases refused at the Server's `TimerCancelled`.

## [1.19.0] - 2026-12-20

Workflow code reads its workflow ID and run ID, and activities read the
workflow ID that scheduled them (sdk-go#447). `client.StartOptions` sets the
Server's duplicate policy, workflow execution and run timeouts, memo and
search attributes (sdk-go#448). Replay now skips the `StartRejected` event
of a refused duplicate start. Histories recorded by v1.18.0 replay
unchanged. The release passed cross-release replay against v1.18.0 in both
directions before tagging.

### Added

- Workflow code reads the workflow ID and run ID of the run it executes
  with `workflow.Context.WorkflowID` and `RunID`, and query and update
  handlers read them with the same methods on `workflow.ReadOnlyContext`
  ([#447](https://github.com/durable-workflow/sdk-go/issues/447)). The IDs
  come from the Server's task for the run, so every replay sees the same
  values. A continue-as-new successor has a new run ID and the same workflow
  ID. Offline replay reads both IDs from the export, and
  `worker.RunWorkflowInProcess` uses its export's synthetic ID for both, so
  workflow code that reads them replays. The PHP, Python, Rust and TypeScript
  SDKs expose the same identity.
- `worker.ActivityInfo.WorkflowID` names the workflow instance that
  scheduled a remote or local activity, next to the existing `RunID`. It is
  empty when the Server omits it.
- `client.StartOptions` sets the duplicate policy, the workflow execution
  and run timeouts, the memo and the search attributes of a start, with the
  Server's start API fields `duplicate_policy`, `execution_timeout_seconds`,
  `run_timeout_seconds`, `memo` and `search_attributes`
  ([#448](https://github.com/durable-workflow/sdk-go/issues/448)). Each is
  sent only when set. `DuplicatePolicyUseExisting` returns the workflow's
  open run instead of refusing the start with `instance_already_started`, so
  a caller can make an idempotent "start or join" request; the Server's
  default, `DuplicatePolicyFail`, is unchanged. Timeouts are whole seconds
  from 1 to 3153600000, checked before the request. `Handle.StartOutcome`
  reports `started_new` or `returned_existing_active`. `SignalWithStart` takes
  the same options for the run it starts; a set `DuplicatePolicy` there must
  agree with `OpenRunPolicy`. The PHP, Python and TypeScript SDKs set all of
  these options, and the Rust SDK sets the duplicate policy and timeouts.

### Fixed

- Replay skips the `StartRejected` event that Native records on a run when
  it refuses a duplicate start, whether the run is open or has closed. A
  duplicate start against an open Go workflow, from any client and under
  either duplicate policy, failed every later workflow task of the run with
  `workflow history event "StartRejected" is unsupported by sequential
  replay`, so the run stopped. Exports of a closed run that refused a later
  start replay too. A Native 3.70.1 export and the
  `duplicate-start-refusals` replay fixture come with the fix.

## [Laravel Go integration 0.14.0] - 2026-12-19

These entries ship in `go.durable-workflow.com/sdk/integrations/laravel`
v0.14.0, tagged `integrations/laravel/v0.14.0`.

### Changed

- The module requires Laravel Go v0.4.0 (`go.laravel.com`, was v0.3.0), the
  newest release on the module proxy. The integration's API is unchanged, and
  its tests, including the dev-server tests, and its examples pass on v0.4.0.
  Laravel Go v0.4.0 changes some application APIs, such as renaming
  `r.OnFinish` to `r.AfterResponse` and generating lowercase ULIDs. Follow its
  [upgrade guide](https://github.com/laravel/go-framework/blob/v0.4.0/docs/upgrade.md)
  when you move an application to this release. The daily Laravel Go canary
  found the release (#444).

## [1.18.0] - 2026-12-19

Go workers read the turn input that Native 3.65.0 and later record when a
service call or an external signal resumes a run (sdk-go#415), and the
payload codec refuses blobs with line breaks
([.github issue 824](https://github.com/durable-workflow/.github/issues/824)).
Histories recorded by v1.17.1 replay unchanged. The release passed
cross-release replay against v1.17.1 in both directions before tagging.

### Added

- With workflow turns, a worker negotiates `command_outcome_turn_inputs`
  when the Server advertises it (Native 3.65.0 and later), and replay reads
  the turn input Native then records when a service call or an external
  signal resumes the run: `ServiceCallStarted`, `ServiceCallCompleted`,
  `ServiceCallFailed`, `ServiceCallCancelled`, `ExternalSignalDelivered` or
  `ExternalSignalFailed`, committed or pending on the claim
  ([#415](https://github.com/durable-workflow/sdk-go/issues/415),
  durable-workflow/server#1906). The input names the turn replay already
  infers, the first turn that starts at or after the outcome, and replay
  refuses one on any other turn. Histories without it, such as those from
  Native 3.64.0 or from earlier Go workers, replay through the inferred turn
  as before. Native 3.67.0 exports of each service-operation case and of
  external signals come with replay, claim and changed-history tests.

### Fixed

- A payload blob with a line break, such as a trailing `\n`, is refused with
  `invalid_payload_framing`. Go's strict base64 decoder skips `\r` and `\n`,
  so the codec accepted those blobs while the Python, Rust and TypeScript
  SDKs refused them
  ([.github issue 824](https://github.com/durable-workflow/.github/issues/824)).
  The tests decode the shared framing vectors.

## [1.17.1] - 2026-12-19

Fixes a scoped timer, condition timeout, child or signal-wait outcome that
lands between an update's scope cancellation request and its delivery, which
failed replay on every attempt and left the run stuck (sdk-go#426). Histories
recorded by v1.17.0 replay unchanged. The release passed cross-release replay
against v1.17.0 in both directions before tagging.

### Fixed

- Replay reads a scoped timer's firing, a scoped condition wait's timeout,
  a scoped child's outcome, and a signal received for a scoped signal
  wait, when history records it after a scope cancellation request that an
  update handler made while the operation was open, and before the scope's
  delivery ([#426](https://github.com/durable-workflow/sdk-go/issues/426)).
  Each was refused as having no matching schedule or wait, so every
  attempt of the run's workflow task failed and the run stopped. The await
  returns the scope's `*workflow.CancellationError`, as the delivery
  recorded. v1.17.0 fixed the same gap for activities. Native 3.67.0
  exports of each case come with replay, claim and changed-history tests.

## [1.17.0] - 2026-12-18

Go workflows can race a child or a group of children against a timer, and a
timer against a condition, and can use `abandon` activities inside a
cancellation scope, on Native 3.67.0 and later (sdk-go#424). Histories
recorded by v1.16.1 replay unchanged. The release passed cross-release replay
against v1.16.1 in both directions before tagging.

### Added

- `workflow.Select` takes a child workflow or a child group with a timer,
  and a timer with a condition, when the Server lists the pair in
  `server_capabilities.selection_member_pairs` (Native 3.67.0)
  ([#424](https://github.com/durable-workflow/sdk-go/issues/424)). The
  worker reads the list from discovery and from its registration reply; a
  Server without it admits only the original six pairs, and `Select` over
  a new pair then returns an error before anything starts, as before. A
  timer that loses to a child, a group or a condition keeps running until
  `CancelLosers` cancels it. `Select` is still refused inside a
  cancellation scope.
- An activity in a cancellation scope can use `ActivityCancellationAbandon`
  when the Server lists `abandon` in
  `cancellation_scopes.activity_cancellation_policies` (Native 3.67.0)
  ([#424](https://github.com/durable-workflow/sdk-go/issues/424)). The
  scope's delivery leaves the activity running until its schedule-to-close
  timeout. Awaiting it returns its outcome when history records the outcome
  before the scope's `CancellationScopeDelivered`, and the scope's
  `*workflow.CancellationError` otherwise; an outcome recorded later is
  read but doesn't change that. With an older Server the activity is still
  refused with `cancellation_scope_activity_abandon_not_supported`.
- Native 3.67.0 exports of each new selection pair, and of scoped abandon
  activities that finish before and after the delivery or are still
  running when the run closes, with replay tests that refuse changed
  workflows and histories.

### Fixed

- Replay reads an activity's outcome that history records after a scope
  cancellation request an update handler made while the activity ran, and
  before the scope's delivery. It was refused as having no matching
  schedule ([#424](https://github.com/durable-workflow/sdk-go/issues/424)).

## [1.16.1] - 2026-12-18

Go workers now ask the Server for its capabilities digest instead of the
~19 KB capabilities object on every answer, as the PHP, Python and Rust SDKs
already do (sdk-go#416). Worker behaviour and histories are unchanged. The
release passed cross-release replay against v1.16.0 in both directions
before tagging.

### Performance

- Workers send `X-Durable-Workflow-Server-Capabilities-Digest` on
  worker-plane requests, as the PHP, Python and Rust SDKs do
  ([#416](https://github.com/durable-workflow/sdk-go/issues/416)). A Server
  that supports it (Native 3.17.0 and later) then replaces the ~19 KB
  `server_capabilities` object in each answer, including the copies inside
  carried polls, with its 71-byte digest. The transport puts the object back
  before anything decodes the answer, so the worker behaves as before. On
  the pinned dev server, one workflow with one activity read 168 KB of worker
  answers after registration without the header and 17 KB with it.
  The worker sends `none` until a full copy tagged with a `digest` member
  arrives, and learns each new digest from such a copy. Each answer is
  resolved against the digest its request was sent with, so overlapping
  requests during a rolling deploy stay correct. If an answer names a digest
  the worker cannot resolve, the worker keeps the answer, reads the
  capabilities from `GET /api/cluster/info` instead, and sends `none` again.
  It never repeats the request. Older Servers ignore the header.

## [1.16.0] - 2026-12-18

Hardens binary Avro decoding against payloads that expand into millions of
allocations (sdk-go#400), with limits shared by every Durable Workflow SDK.
Legitimate payloads and recorded histories decode unchanged. The release
passed cross-release replay against v1.15.0 in both directions before
tagging.

### Security

- The binary Avro decoder limits the values one payload decodes to
  1,048,576 by default, the same in every Durable Workflow SDK
  ([#400](https://github.com/durable-workflow/sdk-go/issues/400)). Each
  `Value` counts once, and so does each map key. A frame over the limit is
  refused with the new `avro_value_limit_exceeded` code
  (`avro.CodeValueLimitExceeded`), before a compact frame of cheap items can
  expand into millions of heap allocations.
- An array or map block whose count is larger than the bytes left in the
  frame is refused with the new `avro_block_count_exceeds_input` code
  (`avro.CodeBlockCountExceedsInput`) before anything is allocated. Such a
  frame was refused as `invalid_payload_framing` before.

### Added

- `avro.DecodeOptions` sets the value limit (`MaxValues`) and lowers the
  nesting limit (`MaxDepth`, still 1,024 by default; 64 matches the Server's
  Avro JSON bound) for one decode, with `DecodeValue`, `DecodeBlob` and
  `Unmarshal` methods. `payload.Codec.DecodeOptions` applies the limits to
  everything a client, worker or offline replay decodes. The zero value keeps
  the defaults, so histories recorded by v1.15.0 replay unchanged unless a
  payload holds more than 1,048,576 values. See
  [Decode limits](https://go.durable-workflow.com/sdk/avro/).

## [1.15.0] - 2026-12-18

Go workflows can call cross-namespace service operations (Nexus) on Native
3.64.0 and later, which completes the Go v1.x parity list (sdk-go#296).
Additive. Histories recorded by v1.14.1 replay unchanged. The release passed
cross-release replay against v1.14.1 in both directions before tagging.

### Added

- `workflow.CallServiceOperation` calls a service operation (Nexus) from
  workflow code, usually one in another namespace
  ([#295](https://github.com/durable-workflow/sdk-go/issues/295)).
  `durableworkflow.ServiceOperation` names the catalog endpoint, service and
  operation with typed request and result. The call sends Native's
  `start_service_operation` command and returns a
  `workflow.ServiceOperationResult` with the durable call ID and the result,
  or a `*workflow.ServiceOperationError` for a recorded `ServiceCallFailed`
  or `ServiceCallCancelled`, including Native's typed reasons
  `invocable_carrier_unavailable`, `issued_activity_unavailable` and
  `external_request_payload_unsupported`. `ServiceOperationOptions` sets the
  target namespace, `WaitFor` (completed, the default, or accepted), an
  idempotency key, the target workflow of a signal, update or query
  operation, the start options of a `start_workflow` operation, a wait
  timeout and call metadata. `workflow.PrepareServiceOperation` returns a
  future for `Get`; `All` and `Select` refuse it, as a scope refuses the
  call, because Native runs a service call only as a sequential root
  operation.
- Replay reads `ServiceCallStarted` and the terminal event at the command's
  sequence and never calls again, so a worker that replaces one killed
  mid-call resumes from history. A changed endpoint, service, operation,
  request, target namespace or `WaitFor` is a
  `recorded_command_detail_mismatch`. A call resolves on the first workflow
  turn at or after its outcome, since Native records no input application
  for it.
- A worker uses the command only when the Server lists
  `start_service_operation` in its supported workflow-task commands (Native
  3.64.0 and later). Otherwise the call returns a
  `*workflow.ServiceOperationsUnavailableError` and the task fails before
  anything is sent. Payload protection refuses the command.
- Cooperative cancellation of a caller waiting on a call: a workflow worker
  that negotiates cooperative cancellation also declares
  `nexus_cooperative_cancellation` when the Server advertises it. It delivers
  the cancellation at the call (`call_kind: service_operation`), waits while
  the Server cancels the workflow the call started, and then returns a
  `*workflow.CancellationError` from the call.

## [1.14.1] - 2026-12-17

Fixes where a signal received just before its scoped wait's cancellation goes
(sdk-go#402). Histories recorded by v1.14.0 replay unchanged, except a run in
which a later `AwaitSignal` took such a kept signal, which needed Native 3.63.1
or later to record. The release passed cross-release replay against v1.14.0
in both directions before tagging.

### Fixed

- A signal received just before a scope's cancellation reached its signal
  wait now stays that wait's, as Native 3.63.1 and later record it
  (durable-workflow/server#1883, sdk-go#402). The wait still returns the
  scope's `*workflow.CancellationError`. v1.14.0 handed the signal to the
  next `AwaitSignal` of its name once Native applied it, so a later wait
  returned it again instead of waiting for the next signal. Now each later
  wait opens and takes a later signal, as in Native's history. A v1.14.0
  history in which a later `AwaitSignal` took the kept signal no longer
  replays.

## [1.14.0] - 2026-12-17

Adds worker sessions (sdk-go#294), and lets signal and condition waits join
cancellation scopes on Native 3.63.0 (sdk-go#393). Both are additive.
Histories recorded by v1.13.0 replay unchanged. The release passed
cross-release replay against v1.13.0 in both directions before tagging.
Native 3.63.0 can strand a signal received just before its scoped wait's
cancellation; durable-workflow/server#1882 tracks the Native fix.

### Added

- Signal and condition waits join cancellation scopes when the Server lists
  `signal_wait` and `condition_wait` as scope members (Native 3.63.0,
  sdk-go#393). `workflow.AwaitSignal`, `workflow.AwaitCondition`, and the
  `Get` of a prepared signal or condition inside a scope record the scope
  with the wait, and a condition's timeout joins it too.
  - The scope's cancellation cancels an open wait and its pending timeout,
    and the wait returns the scope's `*workflow.CancellationError`. A wait
    that returned first keeps its result. A signal that arrives after the
    cancellation is buffered for the next `AwaitSignal` of its name.
  - A signal received just before the cancellation reached its wait still
    makes the wait return the `*workflow.CancellationError`. The worker
    then applies the signal for the next `AwaitSignal` of its name when the
    Server offers it.
  - Update handlers don't settle a scoped condition wait, since Native
    refuses that settlement.
  - The worker checks the delivery's `wait_cancellations` receipts against
    history. Replay checks each preparation's `wait_members`, including
    their descriptor hashes, and the scope of each wait, its timeout and its
    cancellation.
  - With an older Server, a wait that would open in a scope still returns a
    `*workflow.CancellationScopeError` with reason
    `cancellation_scope_member_not_supported`, and recorded refusals replay
    as before.

- Worker sessions route a series of activities to one worker (sdk-go#294).
  Set `workflow.ActivityOptions.WorkerSession` to a
  `*workflow.WorkerSessionOptions` on each activity that must run on the
  session's holder, and set `worker.Config.WorkerSessions` on the workflow
  worker and the activity workers. Registration fails when the Server
  doesn't advertise `worker_sessions` (Native 3.62.0 and later).
  - The first admitted activity creates the session for the worker that
    polls it. That worker renews the session's lease at half its length,
    between activities too, until the session is closed, its TTL passes, or
    the Server refuses a renewal. `worker.Config.MaxConcurrentWorkerSessions`
    caps the sessions a worker holds, 10 by default, and
    `worker.Config.SessionCapabilities` lists what it offers sessions'
    `Requirements`. Worker heartbeats report the free session slots.
  - `worker.CloseWorkerSession` closes the activity's session when the
    activity returns, before its outcome is reported. A worker that stops
    closes the sessions it holds before it deregisters.
  - When the holder is lost, Native expires or orphans the session, and
    another worker takes it over for the next activity unless
    `NoReacquire` is set. An activity in a closed session, or one that can't
    be taken over, is never started and ends at its schedule-to-start or
    schedule-to-close timeout. A running activity whose session is lost
    stops with a cause matching `worker.ErrActivityWorkerLost` and
    `worker.ErrWorkerSessionLost`.
  - Replay compares each activity's session with the one Native recorded in
    `ActivityScheduled`, and refuses a changed or removed session with
    `activity_identity_mismatch`. History without a recorded session still
    replays.
  - `worker.ActivityInfo.WorkerSessionID` names the activity's session.

## [workflowtest 1.19.16] - 2026-12-22

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.16,
tagged `workflowtest/v1.19.16`.

### Changed

- `workflowtest` downloads
  [CLI 2.39.0](https://github.com/durable-workflow/cli/releases/tag/2.39.0),
  whose development server embeds Native 3.74.0 (was CLI 2.38.0 with Native
  3.73.0). It still requires Go SDK v1.21.2.

## [workflowtest 1.19.15] - 2026-12-22

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.15,
tagged `workflowtest/v1.19.15`.

### Changed

- `workflowtest` requires Go SDK v1.21.2 (was v1.21.0). Its workers keep the
  result of an activity that ends while the Server can't be reached
  ([#496](https://github.com/durable-workflow/sdk-go/issues/496)), and runs no
  longer get stuck around `AwaitCondition` beside a `Parallel` group
  ([#495](https://github.com/durable-workflow/sdk-go/issues/495),
  [#497](https://github.com/durable-workflow/sdk-go/issues/497),
  [#499](https://github.com/durable-workflow/sdk-go/issues/499)). It still
  downloads CLI 2.38.0 (Native 3.73.0).

## [workflowtest 1.19.14] - 2026-12-21

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.14,
tagged `workflowtest/v1.19.14`.

### Changed

- `workflowtest` requires Go SDK v1.21.0 (was v1.20.1), whose client
  administers namespaces
  ([.github#836](https://github.com/durable-workflow/.github/issues/836)) and
  reads run history and Server discovery
  ([#454](https://github.com/durable-workflow/sdk-go/issues/454)). The live
  tests cover both. It still downloads CLI 2.38.0 (Native 3.73.0).

## [workflowtest 1.19.13] - 2026-12-21

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.13,
tagged `workflowtest/v1.19.13`.

### Changed

- `workflowtest` downloads CLI 2.38.0 (was 2.37.0), whose development server
  embeds Native Server 3.73.0 (was 3.72.0). Native 3.73.0 backs off a
  promoted continue-as-new refusal until a promotion wakes it
  (durable-workflow/server#2016) and merges per-step reads on the
  workflow-task path (durable-workflow/server#1683).

  `workflowtest` still requires Go SDK v1.20.1.

## [workflowtest 1.19.12] - 2026-12-21

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.12,
tagged `workflowtest/v1.19.12`.

### Changed

- `workflowtest` requires Go SDK v1.20.1 (was v1.20.0), whose workers read
  `worker_protocol.answer_capabilities` from cluster info for a capabilities
  digest they cannot resolve
  ([#473](https://github.com/durable-workflow/sdk-go/issues/473)). It still
  downloads CLI 2.37.0 (Native 3.72.0).

## [workflowtest 1.19.11] - 2026-12-21

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.11,
tagged `workflowtest/v1.19.11`.

### Changed

- `workflowtest` downloads CLI 2.37.0 (was 2.36.0), whose development server
  embeds Native Server 3.72.0 (was 3.71.0). Cluster info publishes
  `worker_protocol.answer_capabilities`, the capabilities object a worker
  answer's digest names, and its digest (durable-workflow/server#2017). The
  history event payload schema is protocol catalog 20, which lists every
  event type a Native history can hold.

  `workflowtest` still requires Go SDK v1.20.0.

## [workflowtest 1.19.10] - 2026-12-20

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.10,
tagged `workflowtest/v1.19.10`.

### Added

- `DevServer.Restart` stops the dev server and starts it again on the same
  address, with the same data directory and credential. A test can use it
  to check what survives a Server restart, such as a message stream's cursor
  and open receive.

### Changed

- `workflowtest` requires Go SDK v1.20.0 (was v1.19.0). Its dev-server tests
  cover the v1.20.0 features against Native 3.71.0:
  - repair and immediate cancel;
  - memo and search attribute upserts;
  - ranged versions;
  - continue-as-new options and the history budget;
  - timeout cleanup and child workflow options;
  - parallel failure policies and heartbeat resume;
  - the five message stream scenarios of the Server's conformance manifest.

## [workflowtest 1.19.9] - 2026-12-20

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.9,
tagged `workflowtest/v1.19.9`.

### Changed

- `workflowtest` downloads CLI 2.36.0 (was 2.35.1), whose development server
  embeds Native Server 3.71.0 (was 3.70.1). Schedules created in a test accept
  search attributes and seed them on the runs they start
  (durable-workflow/server#1978). A message stream append over a structural
  limit answers `structural_limit_exceeded` with the limit
  (durable-workflow/server#1979), and run diagnostics name why no live worker
  can take an accepted update (durable-workflow/server#1977).

  `workflowtest` still requires Go SDK v1.19.0.

## [workflowtest 1.19.8] - 2026-12-20

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.8,
tagged `workflowtest/v1.19.8`.

### Changed

- `workflowtest` requires Go SDK v1.19.0 (was v1.18.0). Workflow code in
  its tests reads `ctx.WorkflowID()` and `ctx.RunID()`, activities read
  `worker.ActivityInfo.WorkflowID` (sdk-go#447), and `client.StartOptions`
  sets the duplicate policy, workflow timeouts, memo and search attributes
  (sdk-go#448). A duplicate start against an open run no longer stops the
  run's workflow tasks. Two dev-server tests cover both features against
  the pinned CLI 2.35.1 (Native 3.70.1).

## [workflowtest 1.19.7] - 2026-12-20

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.7,
tagged `workflowtest/v1.19.7`.

### Changed

- `workflowtest` downloads CLI 2.35.1 (was 2.35.0), whose development server
  embeds Native Server 3.70.1 (was 3.70.0). In a cancellation scope whose
  `wait_cancellation_completed` activity holds the scope's delivery, a stop
  acknowledged while the delivering workflow task is leased now wakes the
  delivery (durable-workflow/server#1990), and an activity result in place of
  the acknowledgement now releases it (durable-workflow/server#1991). Before,
  either case left the test's run waiting.

  `workflowtest` still requires Go SDK v1.18.0.

## [workflowtest 1.19.6] - 2026-12-20

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.6,
tagged `workflowtest/v1.19.6`.

### Changed

- `workflowtest` downloads CLI 2.35.0 (was 2.34.0). Its development server
  still embeds Native Server 3.70.0. CLI 2.35.0's storage commands accept only
  the `local` external payload storage driver, the one the Server stores with
  (durable-workflow/cli#218).

  `workflowtest` still requires Go SDK v1.18.0.

## [workflowtest 1.19.5] - 2026-12-20

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.5,
tagged `workflowtest/v1.19.5`.

### Changed

- `workflowtest` downloads CLI 2.34.0 (was 2.33.0). Its development server
  embeds [Native Server 3.70.0](https://github.com/durable-workflow/server/blob/3.70.0/docs/releases/3.70.0.md):
  - a signal the worker declared wakes its run even when the worker named a
    query or update without a handler contract;
  - a workflow task resumed by an activity completion, failure or timeout
    carries its resume context, and every leased workflow task carries all
    documented resume fields, `null` when they don't apply;
  - `GET /api/cluster/info` lists sdk-typescript (`>=0.1.1,<1.0.0`) in
    `client_compatibility.clients`.

  `workflowtest` still requires Go SDK v1.18.0.

## [workflowtest 1.19.4] - 2026-12-19

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.4,
tagged `workflowtest/v1.19.4`.

### Changed

- `workflowtest` requires Go SDK v1.18.0 (was v1.17.1). Its workers negotiate
  `command_outcome_turn_inputs` with the pinned development server's Native
  3.69.0 and read the turn input it records when a service call or an
  external signal resumes a run (sdk-go#415), and their payload codec refuses
  blobs with line breaks
  ([.github issue 824](https://github.com/durable-workflow/.github/issues/824)).

## [workflowtest 1.19.3] - 2026-12-19

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.3,
tagged `workflowtest/v1.19.3`.

### Changed

- `workflowtest` downloads CLI 2.33.0 (was 2.32.0). Its development server
  embeds [Native Server 3.69.0](https://github.com/durable-workflow/server/blob/3.69.0/docs/releases/3.69.0.md):
  - a stop acknowledgement that arrives after the workflow task that
    prepared a held cancellation-scope delivery has ended now wakes the run,
    which used to stay `waiting` until another event arrived;
  - a run started before any worker registered its workflow type uses the
    signal contract bound at registration, so a declared signal gets its
    own workflow task;
  - `GET /api/cluster/info` lists sdk-go (`>=1.0.0,<2.0.0`) in
    `client_compatibility.clients`.

  `workflowtest` still requires Go SDK v1.17.1.

## [workflowtest 1.19.2] - 2026-12-19

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.2,
tagged `workflowtest/v1.19.2`.

### Changed

- `workflowtest` downloads CLI 2.32.0 (was 2.31.0). Its development server
  embeds Native Server 3.68.0:
  - a service call bound to an invocable carrier (`invocable_http`) is sent
    to a carrier configured with `DW_INVOCABLE_CARRIERS_PATH`; without the
    setting, such a call still fails with `invocable_carrier_unavailable`
    (durable-workflow/server#1746, durable-workflow/server#1932);
  - a service call whose request payload is stored by reference runs,
    where it used to fail with `external_request_payload_unsupported`
    (durable-workflow/server#1746, durable-workflow/server#1934);
  - claiming a workflow task makes fewer database round trips
    (durable-workflow/server#1683, durable-workflow/server#1933).

  `workflowtest` still requires Go SDK v1.17.1.

## [workflowtest 1.19.1] - 2026-12-19

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.1,
tagged `workflowtest/v1.19.1`.

### Changed

- `workflowtest` requires Go SDK v1.17.1 (was v1.17.0). Its workers replay a
  scoped timer's firing, a condition wait's timeout, a child's outcome or a
  signal-wait's signal that history records between an update handler's
  scope cancellation request and the delivery, instead of failing every
  attempt and leaving the run stuck (sdk-go#426, sdk-go#431).

## [workflowtest 1.19.0] - 2026-12-19

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.19.0,
tagged `workflowtest/v1.19.0`.

### Changed

- `workflowtest` requires Go SDK v1.17.0 (was v1.16.1), which uses the
  selection pairs and scoped `abandon` activities of the pinned development
  server's Native 3.67.0 (sdk-go#424, sdk-go#425). New live tests against
  the published development server (CLI 2.31.0):
  - `Select` races a child workflow and a timer, a child group and a timer,
    and a timer and a condition, in both orders and with each winner.
    `CancelLosers` cancels a losing timer and refuses any other loser, and
    a false condition wake reopens the condition while its timer keeps
    running.
  - An `abandon` activity in a cancellation scope returns its result when
    the scope isn't cancelled. When an update handler cancels the scope
    while it runs, the await returns the scope's cancellation and the
    activity keeps running: a later result is recorded without changing
    that, and when the run completes first, Native cancels the activity
    with `run_closed`.

  The scope refusal test no longer expects
  `cancellation_scope_activity_abandon_not_supported`, because Native 3.67.0
  lists `abandon`.

## [workflowtest 1.18.4] - 2026-12-18

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.18.4,
tagged `workflowtest/v1.18.4`.

### Changed

- `workflowtest` downloads CLI 2.31.0 (was 2.30.0). Its development server
  embeds Native Server 3.67.0:
  - a selection can race a child workflow or a group of child workflows
    against a timer, and a timer against a condition wait, and the server
    lists the pairs it admits in `server_capabilities.selection_member_pairs`
    (durable-workflow/server#1808, durable-workflow/server#1927);
  - an activity inside a cancellation scope can use the `abandon`
    cancellation policy, which
    `cancellation_scopes.activity_cancellation_policies` now lists
    (durable-workflow/server#1808, durable-workflow/server#1927).

  `workflowtest` still requires Go SDK v1.16.1, which doesn't use these
  features yet.

## [workflowtest 1.18.3] - 2026-12-18

### Changed

- `workflowtest` downloads CLI 2.30.0 (was 2.29.0). Its development server
  embeds Native Server 3.66.0:
  - `GET /api/workflows` lists runs pinned to a build instead of refusing the
    whole page with `409 unqualified_build_visibility`
    (durable-workflow/server#1791, durable-workflow/server#1919);
  - query tasks, update-validation tasks and activity continuations give
    every history event its `namespace`, and query and update-validation
    history add a `SignalReceived` event's late `workflow_sequence` once the
    delivered history applies that signal (durable-workflow/server#1920,
    durable-workflow/server#1921, durable-workflow/server#1922,
    durable-workflow/server#1923);
  - worker answers cost about 5 to 10 times less to build, with unchanged
    bytes (durable-workflow/server#1915, durable-workflow/server#1916,
    durable-workflow/server#1918).

## [workflowtest 1.18.2] - 2026-12-18

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.18.2,
tagged `workflowtest/v1.18.2`.

### Changed

- `workflowtest` requires Go SDK v1.16.1 (was v1.15.0). Its workers send the
  server-capabilities digest header (sdk-go#416, sdk-go#417), so the live
  test of the digest against the published development server now runs
  instead of skipping: after registration, worker answers no longer carry
  the server-capabilities object.

## [workflowtest 1.18.1] - 2026-12-18

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.18.1,
tagged `workflowtest/v1.18.1`.

### Changed

- `workflowtest` downloads CLI 2.29.0 (was 2.28.0). Its development server
  embeds Native Server 3.65.0:
  - history import accepts `ExternalSignalRequested`,
    `ExternalSignalDelivered`, `ExternalSignalFailed`, `ChildWorkflowAwaited`,
    `ScopeCancellationRequested` and `SelectionCandidateReady`, and the
    embedded v2 import refuses event types it can't carry instead of dropping
    them (durable-workflow/server#1908, durable-workflow/server#1909,
    durable-workflow/server#1910, durable-workflow/server#1911);
  - Native can record a turn input when a service call or an external signal
    resumes a run, for workers that negotiate `command_outcome_turn_inputs`
    (durable-workflow/server#1906, durable-workflow/server#1907). The
    development server leaves turn enrollment off, so its histories are
    unchanged.

## [workflowtest 1.18.0] - 2026-12-18

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.18.0,
tagged `workflowtest/v1.18.0`.

### Added

- The published development server runs Go SDK v1.15.0's service operations
  (Nexus, sdk-go#295). A Go workflow calls operations that a second
  namespace publishes in its service catalog: a started workflow's result,
  an update and a signal on a running workflow, an activity, the typed
  failures (the target's own exception type, `invocable_carrier_unavailable`
  and `unknown_target`), an accepted call that returns before the result,
  cooperative cancellation of the caller, which cancels the workflow the
  call started, and a caller worker replaced while its call is open. The
  test creates the namespace and publishes the catalog service itself.

### Changed

- `workflowtest` requires Go SDK v1.15.0 (was v1.14.1).

## [workflowtest 1.17.3] - 2026-12-18

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.17.3,
tagged `workflowtest/v1.17.3`.

### Changed

- `workflowtest` downloads CLI 2.28.0 (was 2.27.1). Its development server
  embeds Native Server 3.64.0:
  - a signal used by a scope-cancelled condition wait gets its own workflow
    task before the run can close, also when the run has no recorded signal
    contract (durable-workflow/server#1895, durable-workflow/server#1901);
  - database errors no longer reach HTTP reports and logs
    (durable-workflow/server#1894);
  - workflow code can call services in other namespaces (Nexus,
    durable-workflow/server#1746), as Go SDK v1.15.0's
    `workflow.CallServiceOperation` does (sdk-go#295);
  - failed authentication is rate-limited per client IP
    (durable-workflow/server#1888).

## [workflowtest 1.17.2] - 2026-12-17

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.17.2,
tagged `workflowtest/v1.17.2`.

### Added

- The published development server covers Go SDK v1.14.1's fix
  (sdk-go#402): a signal received just before a scope's cancellation reached
  its `AwaitSignal` stays that wait's. The wait returns the scope's
  `*workflow.CancellationError`, Native applies the kept signal to it on its
  own task, and each later wait of its name takes a later signal. The case
  replays the run's exported history with `worker.ReplayExport`.

### Changed

- `workflowtest` requires Go SDK v1.14.1 (was v1.14.0).

## [workflowtest 1.17.1] - 2026-12-17

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.17.1,
tagged `workflowtest/v1.17.1`.

### Changed

- `workflowtest` downloads CLI 2.27.1 (was 2.27.0). Its development server
  embeds Native Server 3.63.2:
  - a signal that a scope's cancellation kept on its wait is applied on its
    own workflow task (durable-workflow/server#1882);
  - only workers that opted in to worker sessions hold a session
    (durable-workflow/server#1880);
  - a waiting acknowledgement under a pending run cancellation is accepted
    (durable-workflow/server#1807), so a shielded-scope run moves on without
    waiting out a lease (sdk-go#399).

## [workflowtest 1.17.0] - 2026-12-17

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.17.0,
tagged `workflowtest/v1.17.0`.

### Added

- The published development server now covers Go SDK v1.14.0's features.
  - Worker sessions (sdk-go#294), in four cases:
    - three activities in one session run on the worker that holds it,
      while a second capable worker polls;
    - an activity closes its session with `worker.CloseWorkerSession`, and
      the next activity in it times out before it starts;
    - a holder lost with `NoReacquire` leaves the session expired, and the
      next activity times out before it starts;
    - a holder lost with the default settings: Native orphans the session
      when the holder's registration goes stale, about 30 seconds later,
      and another worker takes it over.
  - Signal and condition waits in cancellation scopes (sdk-go#393), in five
    cases:
    - a cancelled scope ends its `AwaitSignal` with the scope's
      `*workflow.CancellationError`;
    - a cancelled scope ends its timed `AwaitCondition`, and cancels the
      timeout's timer with it;
    - a wait that returned before the cancellation keeps its result;
    - a signal sent after the cancellation is buffered for the next
      `AwaitSignal` of its name;
    - a cancelled scope ends a prepared condition future.
- Each case replays the run's exported history with `worker.ReplayExport`.

### Changed

- `workflowtest` requires Go SDK v1.14.0 (was v1.13.0).
- The cancellation scope test checks that a scope refuses a parallel group,
  in place of a signal wait, which a scope now holds.
- `workflowtest` downloads CLI 2.27.0 (was 2.26.0). Its development server
  embeds Native Server 3.63.0. That release fences a signal task behind a
  selection another member already won (durable-workflow/server#1875), and
  lets signal and condition waits join cancellation scopes
  (durable-workflow/server#1808). A cached 2.26.0 executable is left alone,
  and 2.27.0 caches separately.

## [workflowtest 1.16.0] - 2026-12-17

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.16.0,
tagged `workflowtest/v1.16.0`.

### Added

- The published development server now covers Go SDK v1.13.0's features.
  - Local activities on Native's prepared path (sdk-go#290), in six cases:
    - a scoped local activity that heartbeats, retries and completes;
    - a scope cancelled while one runs, under `try_cancel` and under
      `wait_cancellation_completed`;
    - local and remote activities in one `workflow.Parallel` group;
    - recovery after a worker is killed mid-attempt, and after one is
      deregistered.
  - Sticky execution (sdk-go#293). A sticky worker gets history suffixes
    after its first claim and returns the same results as a cold worker. A
    second worker that takes over the run replays it cold first.

### Changed

- `workflowtest` requires Go SDK v1.13.0 (was v1.12.0).

## [1.13.0] - 2026-12-17

Local activities now run inside cancellation scopes and `workflow.Parallel`,
which completes sdk-go#290. Workers can also keep each run's history between
workflow tasks with sticky execution (sdk-go#293). Both are additive.
Histories recorded by v1.12.0 replay unchanged. The release passed
cross-release replay against v1.12.0 in both directions before tagging.

### Added

- Local activities run inside a cancellation scope and inside
  `workflow.Parallel`, on Native's prepared path (sdk-go#290). A worker with
  `LocalActivities` and cooperative cancellation registers
  `prepared_local_activities`, `prepared_local_activity_groups` and
  `prepared_local_activity_cancellation_policies` when the Server
  advertises them (Native 3.61.0 and later).
  - The Server admits each attempt before its callback runs and records
    its heartbeats and outcome as they happen. A retry ends the workflow
    task, and the retry's task runs the next attempt after its backoff. An
    attempt that a stopped or lost worker left running is recorded as
    interrupted by the next task once its lease runs out, and retried if
    attempts remain. Replay reads the recorded outcome without running the
    activity again.
  - `workflow.LocalActivityOptions.CancellationPolicy` sets what a scope's
    cancellation does to a running local activity:
    `ActivityCancellationTryCancel` (the default) cancels the callback's
    context and doesn't wait, and `ActivityCancellationWaitForStop` delivers
    the scope's cancellation after the callback returns.
  - In `workflow.Parallel`, Native admits a group's local members with its
    other members. The worker runs the local members together, and a group
    may mix them with remote activities and timers.
  - Local activities at the root, outside every scope and group, keep the
    `record_local_activity` path. A scope opening, a scoped local activity or
    a group with local members that follows one in the same workflow task
    fails the task, because Native can't commit that command before the task
    completes. Local activities still can't run in a `workflow.Select`.
- Sticky execution with a bounded history cache (sdk-go#293). Set
  `worker.Config.StickyExecution` to keep each run's history in memory
  between workflow tasks. When the Server advertises `sticky_execution` and
  `sticky_history_suffix` version 1 (Native 3.62.0 and later), the worker
  registers both, reports the last sequence it replayed with each
  completion, and gets only the newer events with the run's next task. It
  still replays the whole history from the start, so replay results don't
  change.
  - The worker reads the whole history again when the cached events don't
    end exactly where the new ones start, when the Server replays the run
    cold, and after the run's entry was evicted.
  - `worker.Config.StickyCacheSize` bounds the cache by runs, 100 by
    default, least recently used first out. The cache also keeps at most
    16 MiB of history in total, and entries expire after 300 seconds. A
    run's entry is dropped when the run closes, when a task doesn't
    complete, and when the worker stops.
  - `metrics.WorkerStickyCache` counts hits, misses, evictions and forced
    cold replays on the worker's recorder. Completions report the same
    counts to the Server.
  - On a dev server run of five activities, a timer and a signal, the
    sticky worker received 23 history events (31 KB) across eight claims,
    against 96 events (128 KB) for a cold worker.

### Changed

- A cancellation history refresh accepts a `SignalReceived` event whose
  later read adds `workflow_sequence`. Native adds that member once the
  signal is applied, so a cached copy can lack it. The worker doesn't read
  it.

### Fixed

- A run cancellation delivered before a local activity now names the
  `local_activity` call kind, which Native accepts, instead of
  `local activity`.

## [workflowtest 1.15.0] - 2026-12-17

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.15.0,
tagged `workflowtest/v1.15.0`.

### Added

- The published development server now covers `Select` over a condition and
  a child workflow or child group, and over a child group and a signal
  (sdk-go#292). The eight cases cover each winner, a false condition wake
  that reopens the member, a condition timeout, and a group that wins at a
  child failure. Each run's exported history replays.

### Changed

- `workflowtest` requires Go SDK v1.12.0 (was v1.11.0).

## [1.12.0] - 2026-12-17

Widens `workflow.Select` to conditions and child groups, completing
sdk-go#292, and fixes signal claims for `Select` members on servers with
workflow turn enrollment. Histories recorded by v1.11.0 replay unchanged. It
passed cross-release replay against v1.11.0 in both directions before
tagging. Native 3.62.0 can still record a signal win after a child already
won the same selection, when the child finishes while the signal's task is
leased; durable-workflow/server#1875 tracks the Native fix.

### Added

- `workflow.Select` accepts a child workflow or a child group with a
  condition, and a child group with a signal, in either order (sdk-go#292).
  - `workflow.PrepareCondition(options, predicate)` returns a condition
    future. Its `Get` works as `AwaitCondition` does. In a selection, a
    signal that leaves the predicate false reopens the same wait with the
    rest of its timeout. An already-true predicate wins at once, and the
    other member doesn't start. A losing condition isn't evaluated again,
    and later signals still run their handlers.
  - `workflow.PrepareChildGroup(futures...)` groups child workflow futures
    into one member. It wins when its last child completes, or at its first
    child failure. Its `Get` returns the results in order, as `All` does,
    and each child future returns its own outcome. The children of a losing
    group keep running under their parent-close policy.
  - Replay consumes the recorded winner, including histories from servers
    with `DW_WORKFLOW_TURN_ENROLLMENT=true`. `CancelLosers` returns an error
    for these selections, and `All` doesn't take condition or child group
    futures.

### Fixed

- On a server with workflow turn enrollment, a workflow task that claimed a
  signal for a `Select` member failed on every attempt, so the run never
  continued. This affected a signal member that wins, and a claim that
  arrives after Native resolved the selection for a child workflow
  (sdk-go#292).

## [workflowtest 1.14.0] - 2026-12-17

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.14.0,
tagged `workflowtest/v1.14.0`.

### Added

- The published development server now covers Go SDK v1.11.0's features
  (sdk-go#291, sdk-go#292). The group, child and `Select` cases also replay
  the run's exported history.
  - Workflow streams: a workflow appends, closes and fails streams that a
    client reads with a long poll, while an external producer appends and a
    retried append is deduplicated. The client alone appends with
    idempotency keys, reads with a long poll, closes, errors and lists a
    run's streams.
  - Parallel groups that mix activities and timers, including cancellation
    of a mixed group, groups of child workflows alone and with activities
    and timers, and nested groups.
  - Child workflow futures: one alone with `Get`, then two in an `All`
    group.
  - `Select` over a child and a signal, in both orders and with each
    winner, a losing signal applied after the race, and two signals.

### Changed

- `workflowtest` requires Go SDK v1.11.0 (was v1.10.0).
- `workflowtest` downloads CLI 2.26.0 (was 2.25.0). Its development server
  embeds Native Server 3.62.0, which applies workflow stream items, closes
  and errors emitted from workflow code (durable-workflow/server#1870) and
  advertises `workflow_stream_directives`. A cached 2.25.0 executable is
  left alone, and 2.26.0 caches separately.

## [1.11.0] - 2026-12-17

Adds workflow streams, from workflow code and from clients; parallel groups
that mix activities, timers and child workflows, and nested groups; child
workflow futures; `Select` over child workflows and signals; and local
activities in `RunWorkflowInProcess`. Emitting a stream from workflow code
needs Native 3.62.0 or later. Histories recorded by v1.10.0 replay
unchanged. It passed cross-release replay against v1.10.0 in both
directions before tagging.

### Added

- `worker.RunWorkflowInProcess` runs local activities (sdk-go#290). The
  fake runs inline once, and the history records the local activity as
  Native does, so `ReplayExport` replays it without the fake.
- A workflow streams client (sdk-go#291), as the PHP, Python and Rust SDKs
  have. `Client.WorkflowStream` returns a handle that describes, reads with
  an optional long poll, appends with idempotency keys and a backlog limit,
  closes and fails one of a run's output streams, and
  `Client.ListWorkflowStreams` lists them.
- Workflow code emits to the run's streams with `workflow.AppendStream`,
  `AppendStreamWithOptions`, `CloseStream` and `FailStream` (sdk-go#291).
  Each call is recorded with the workflow task and not emitted again on
  replay. It needs a Server that advertises `workflow_stream_directives`
  (Native 3.62.0); on an earlier Server, which dropped the directive
  (server#1870), the call fails the task with
  `workflow_stream_directives_unavailable`.
- `workflow.Parallel` and `workflow.All` accept a group that mixes
  activities and timers (sdk-go#292), as the PHP, Python and Rust SDKs do.
  The worker records it as one `parallel-calls` group of kind `mixed`. A
  failed activity resumes the group at once, and otherwise it waits for
  every member. Cancellation and updates reach it as they reach a
  single-kind group.
- A `workflow.Parallel` group can hold child workflows
  (sdk-go#292), alone (`parallel-children`) or with activities and timers
  (`parallel-calls`). A failed child resumes the group at once with its
  `*dw.ChildWorkflowError`. Updates run at the group. Native refuses
  cancellation delivery at a group that holds a child, so the worker fails
  that workflow task, and a grouped child takes no explicit cancellation
  policy.
- A `workflow.Parallel` branch can call `workflow.Parallel` once to nest a
  group (sdk-go#292). Its leaves join the enclosing barrier, each with its
  full `parallel_group_path`, outermost frame first, as the PHP, Python and
  Rust SDKs record them, and its results return to the branch. A nested
  group can't hold condition waits.
- `workflow.PrepareChildWorkflow` and `PrepareChildWorkflowWithOptions`
  return a child workflow future (sdk-go#292). `Get` starts the child and
  waits for it, and `workflow.All` starts children together with
  activities and timers.
- `workflow.PrepareSignal` returns a signal future, and `workflow.Select`
  accepts a child workflow and a signal, two signals with different names,
  or an activity and a timer in either order (sdk-go#292). A losing child
  keeps running under its parent-close policy, and a losing signal wait
  stays open: the next `AwaitSignal` of its name receives the next input,
  including one the Server applied to the losing wait. `CancelLosers`
  returns an error for child and signal selections, which the Server
  doesn't cancel.

## [workflowtest 1.13.0] - 2026-12-17

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.13.0,
tagged `workflowtest/v1.13.0`.

### Added

- The published development server now covers schedules (sdk-go#289).
  - It creates a paused schedule, then describes, lists, updates and resumes
    it.
  - It triggers a run that reads its `ScheduleOriginOf`, and backfills two
    fires.
  - It pauses and deletes the schedule and pages its audit history.
- The published development server now covers local activities
  (sdk-go#290). A local activity fails once, heartbeats and then completes.
  A second fails non-retryably with details, and the workflow catches it.
  The next task replays both without running them again, and history marks
  every activity event local.

### Changed

- `workflowtest` requires Go SDK v1.10.0 (was v1.8.0).

## [1.10.0] - 2026-12-17

Adds a schedules client, the schedule origin of a run, and local
activities, and fixes replay of runs a schedule started. Histories recorded
by v1.9.0 replay unchanged. It passed cross-release replay against v1.9.0
in both directions before tagging.

### Added

- A schedules client (sdk-go#289), as the PHP and Python SDKs have.
  `Client.CreateSchedule`, `Client.ListSchedules` and `Client.Schedule`
  return a `ScheduleHandle` that can describe, update, pause, resume,
  trigger, backfill and delete a schedule, and page its audit history. Action
  input is encoded at the workflow input boundary, so payload protection
  applies to the runs a schedule starts.
- `workflow.ScheduleOriginOf` returns the schedule fire that started a run:
  its schedule ID, occurrence time and trigger number, read from the run's
  recorded `ScheduleTriggered` event, as the PHP, Python and Rust SDKs
  report it.
- Local activities (sdk-go#290). `workflow.CallLocalActivity` and
  `CallLocalActivityWithOptions` run a registered activity inline in the
  workflow task on a worker with `worker.Config.LocalActivities` set. The
  worker retries attempts by the call's policy, renews the task's lease while
  they run, and records the outcome with its attempts and heartbeats through
  Native's `record_local_activity` command. Replay returns the recorded
  outcome without running the activity, and refuses a local call where
  history has a remote activity, and the reverse.

### Fixed

- The worker replays a run that a schedule started. Native records the
  schedule's `ScheduleTriggered` event in the run's history, which the
  worker refused as unsupported, so every scheduled run of a Go workflow
  retried its first workflow task without completing.

## [otel 0.4.0] - 2026-12-16

These entries ship in `go.durable-workflow.com/sdk/otel` v0.4.0, tagged
`otel/v0.4.0`.

### Added

- `NewTracingInterceptor` reports the shared `durable.workflow.task` and
  `durable.activity.attempt` spans through a `worker.Interceptor`
  (sdk-go#288). A span's parent is the run's W3C trace parent when the Server
  supplied one, and a new root otherwise. Attributes are identifiers only.
  Failures set `error.type` to `durable.execution.failed`.

### Changed

- The module requires Go SDK v1.9.0 (was v1.0.0), which adds
  `worker.Config.Interceptors`.

## [1.9.0] - 2026-12-16

Adds worker interceptors around workflow tasks and activity attempts, the
base for the OpenTelemetry spans the PHP, Python and Rust SDKs have. The
`otel` module's tracing interceptor follows on this release. Histories
recorded by v1.8.0 replay unchanged. It passed cross-release replay against
v1.8.0 in both directions before tagging.

### Added

- Worker interceptors (sdk-go#288). `worker.Config.Interceptors` wraps each
  workflow task and activity attempt, outermost first, through
  `worker.Interceptor` (embed `worker.InterceptorBase` for passthrough hooks).
  `WorkflowTaskInfo` and `ActivityAttemptInfo` carry identifiers and the trace
  parent only. A workflow-task interceptor can't change what the workflow
  records: an error after `next`, or a skipped `next`, fails the task. An
  activity interceptor can fail an attempt but can't hide a callback failure.
  `ErrInterceptorSkippedNext` reports a skipped `next`. The OpenTelemetry
  spans that build on this ship in the `otel` module after this release.

## [workflowtest 1.12.0] - 2026-12-17

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.12.0,
tagged `workflowtest/v1.12.0`.

### Added

- The published development server now covers cancellation scopes
  (sdk-go#337): an update handler cancels a scope holding an activity, a
  timer and a child while the parent continues; cancelling an outer scope
  reaches a nested scope, and a shielded scope then runs cleanup; run
  cancellation leaves a shielded scope's timer running; and the worker
  refuses a signal wait or an abandoned activity inside a scope.

## [workflowtest 1.11.0] - 2026-12-17

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.11.0,
tagged `workflowtest/v1.11.0`.

### Changed

- `workflowtest` downloads CLI 2.25.0 (was 2.24.0). Its development server
  embeds Native Server 3.61.0, which serves groups of prepared local
  activities and no longer drops the connection on a list query with some
  non-ASCII text. A cached 2.24.0 executable is left alone, and 2.25.0
  caches separately.

## [workflowtest 1.10.0] - 2026-12-16

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.10.0,
tagged `workflowtest/v1.10.0`.

### Changed

- `workflowtest` downloads CLI 2.24.0 (was 2.23.0). Its development server
  embeds Native Server 3.60.1. A child workflow awaited in a mixed `all()`
  group with an activity or timer now runs, and the server serves prepared
  local activities. A cached 2.23.0 executable is left alone, and 2.24.0
  caches separately.

## [Laravel Go integration 0.13.1] - 2026-12-16

These entries ship in `go.durable-workflow.com/sdk/integrations/laravel`
v0.13.1, tagged `integrations/laravel/v0.13.1`.

### Security

- The module requires `golang.org/x/net` 0.64.0 (was 0.62.0), which fixes
  GO-2026-7051, excessive CPU in IDNA processing. govulncheck found it
  reachable from `worker.Worker.Run`. `golang.org/x/crypto` follows to 0.60.0.
  The integration's API is unchanged.

## [workflowtest 1.9.0] - 2026-12-16

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.9.0,
tagged `workflowtest/v1.9.0`.

### Changed

- `workflowtest` downloads CLI 2.23.0 (was 2.22.1). Its development server
  embeds Native Server 3.59.0. A closed run now settles its open update
  validations, and PHP cooperative cancellation cleanup may use local
  activities. A cached 2.22.1 executable is left alone, and 2.23.0 caches
  separately.

## [workflowtest 1.8.0] - 2026-12-15

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.8.0,
tagged `workflowtest/v1.8.0`.

### Changed

- `workflowtest` downloads CLI 2.22.1 (was 2.22.0). Its development server
  reports its embedded Native release, 3.58.0, instead of `0.0.0`
  ([cli#202](https://github.com/durable-workflow/cli/issues/202)), so a
  worker with `OffloadLargePayloads` stores large update and side-effect
  results by reference there.
- Readiness waits for `/api/ready` to report `"status": "ready"`. CLI 2.22.1
  reports `"development": false`, which the old check required to be true.
- The live dev-server test for
  [#343](https://github.com/durable-workflow/sdk-go/issues/343) no longer
  skips: it fails if the dev server reports a version below Native 3.58.0.
  It now reads only the export's `history_events`, because the timeline
  repeats each event's type without its payload.

## [workflowtest 1.7.0] - 2026-12-15

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.7.0,
tagged `workflowtest/v1.7.0`.

### Changed

- `workflowtest` requires Go SDK v1.8.0 (was v1.6.0).

### Added

- A live dev-server test, run with `DW_TEST_DEV_SERVER=1`, that a worker with
  `OffloadLargePayloads` stores a large update result and a large side-effect
  result by reference, and that the history replays offline with the stored
  objects ([#343](https://github.com/durable-workflow/sdk-go/issues/343)). It
  skips while the dev server reports a version below Native 3.58.0. The CLI
  2.22.0 dev server reports `0.0.0`
  ([cli#202](https://github.com/durable-workflow/cli/issues/202)).

## [1.8.0] - 2026-12-15

Offloads large update and side-effect results on Native 3.58.0 and later
when `OffloadLargePayloads` is set, as the PHP, Python and Rust SDKs do. It
also fixes queries and update validators on a run that a terminate or an
immediate cancel closed. Histories recorded by v1.7.0 replay unchanged. It
passed cross-release replay against v1.7.0 in both directions before
tagging.

### Changed

- With `worker.Config{OffloadLargePayloads: true}`, the worker now offloads a
  large update result or side-effect result on a Server that reports Native
  3.58.0 or later, as it already does for activity and workflow results
  ([#343](https://github.com/durable-workflow/sdk-go/issues/343)). Native
  3.58.0 stores an unprotected reference on `complete_update` and
  `record_side_effect`
  ([server#1805](https://github.com/durable-workflow/server/pull/1805)). On
  older servers those results stay inline, as before. The PHP, Python and Rust
  SDKs already offload them.

### Fixed

- A query or update validation on a run that a terminate or an immediate
  cancel closed no longer fails with `workflow history event
  "TerminateRequested" is unsupported by sequential replay`
  ([#341](https://github.com/durable-workflow/sdk-go/issues/341)). The Server
  closes the run in one transaction: the request, the stops of the run's open
  work, and the terminal event, all bound to one workflow command. The
  observation now reads the workflow state before that request, as the Python
  and Rust SDKs do.

## [1.7.0] - 2026-12-15

Adds cancellation scopes on Native 3.58.0 and later, which advertise
`cancellation_scopes` version 1. It also fixes two ways a query or update
validator could fail on a running workflow: under workflow turn enrollment,
and when the run's snapshot ends at a wake that no workflow task has
processed. Histories recorded by v1.6.0 replay unchanged. It passed
cross-release replay against v1.6.0 in both directions before tagging.

A v1.6.0 or earlier worker can't replay a history that opened a
cancellation scope, so finish a rolling upgrade before rolling back.

### Added

- Cancellation scopes ([#284](https://github.com/durable-workflow/sdk-go/issues/284)).
  `workflow.WithCancellationScope` runs a body in a scope that can be
  cancelled on its own, without cancelling the run.
  `(*workflow.CancellationScope).Cancel` requests it from the body or from an
  update handler, which finds the scope of the wait with
  `workflow.CurrentCancellationScope`. Activities, timers and child workflows
  in the scope stop, and the open wait returns a `*workflow.CancellationError`
  whose new `ScopeID` names the scope. The workflow catches it and continues.
  Scopes nest, and `CancellationScopeOptions.Shielded` keeps a scope out of
  its parent's cancellation and the run's. Run cancellation reaches
  unshielded scopes first and then the next wait outside every scope; no new
  scope opens after it (`cancellation_scope_run_not_active`). Scopes
  need a Server that advertises `cancellation_scopes` version 1 to a worker
  that negotiated cooperative workflow cancellation. With an older Server,
  opening a new scope returns a `*workflow.CancellationScopeError` with reason
  `cancellation_scope_execution_not_supported`. Signal waits, condition waits,
  `workflow.Parallel`, `workflow.All`, `workflow.Select` and activities with
  `ActivityCancellationAbandon` are refused inside a scope with their own
  reasons. Recorded scopes replay offline.

### Fixed

- Queries and update validators work on runs that Native enrolled in logical
  turns (`DW_WORKFLOW_TURN_ENROLLMENT=true`)
  ([#334](https://github.com/durable-workflow/sdk-go/issues/334)). Native
  adds the run's turns to every query and validation task once the run has
  recorded a turn. The worker refused those tasks
  (`query_rejected`, or a failed validation) unless the history used staged
  patches, plain child inputs, SDK behavior flags or parallel waits. It now
  replays such a history without a turn plan, as its workflow tasks do.
- Queries and update validators no longer fail with
  `side_effect_result_missing` when the run's snapshot ends at a wake that no
  workflow task has processed yet
  ([#339](https://github.com/durable-workflow/sdk-go/issues/339)), for
  example a `TimerFired` followed by `workflow.SideEffect`. Their replay now
  stops at a side effect past the recorded history, as it does at a new timer
  or activity, and reads the state from that point without running the
  callback. Replay of an exported history still reports
  `side_effect_result_missing`.

## [workflowtest 1.6.0] - 2026-12-15

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.6.0,
tagged `workflowtest/v1.6.0`.

### Changed

- `StartDevServer` runs [CLI 2.22.0](https://github.com/durable-workflow/cli/releases/tag/2.22.0)
  (was 2.21.0), whose development server embeds
  [Native Server 3.58.0](https://github.com/durable-workflow/server/releases/tag/3.58.0)
  (was 3.57.0). Each platform's size and SHA-256 come from the release
  `SHA256SUMS`. 3.58.0 advertises `cancellation_scopes` version 1, no longer
  records an update after a wait its worker never saw
  (`409 update_queued_behind_wake`), and accepts offloaded update and
  side-effect results without payload protection. The API is unchanged.

## [workflowtest 1.5.0] - 2026-12-14

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.5.0,
tagged `workflowtest/v1.5.0`.

### Changed

- `workflowtest` requires Go SDK v1.6.0 (was v1.5.0).

### Added

- Live dev-server tests, run with `DW_TEST_DEV_SERVER=1`, for an update
  applied while a `workflow.Parallel` group waits, and for
  `OffloadLargePayloads` on the client and the worker. The offload test
  enables local external payload storage on the dev server, checks that the
  start input, activity result and workflow result are stored by reference,
  and replays the history offline with the stored objects.

## [1.6.0] - 2026-12-14

Lets `workflow.Parallel`, `workflow.All` and `workflow.Select` over
activities and timers run in workflows with update handlers, and adds
automatic external payload storage behind `client.Config` and
`worker.Config` `OffloadLargePayloads`, off unless configured. Histories
recorded by v1.5.0 replay unchanged. It passed cross-release replay against
v1.5.0 in both directions before tagging.

A v1.5.0 or earlier worker can't replay a history in which an update was
applied at a group, so finish a rolling upgrade before rolling back.

### Added

- Automatic external payload storage, off unless configured
  ([#287](https://github.com/durable-workflow/sdk-go/issues/287)).
  - `client.Config.OffloadLargePayloads` stores the inputs of `Start`,
    `StartNamed`, `Signal`, `SignalWithRequestID`, `SignalWithStart`,
    `Query` and updates by reference when they are larger than the
    namespace's `threshold_bytes`, or when the request would exceed the
    Server's payload limit. The thresholds, the order and the refusals
    (`external_payload_oversized`, `payload_too_large`,
    `external_payload_unavailable`) are the PHP, Python and Rust clients'.
    Nothing falls back to inline.
  - `worker.Config.OffloadLargePayloads` does the same for unprotected
    activity and workflow results, as a `Protector` already did for
    protected ones. Update and side-effect results stay inline until Native
    accepts unprotected references there
    ([server#1802](https://github.com/durable-workflow/server/issues/1802)).
  - `client.Query` reads a result that a worker stored by reference.
- `workflow.Parallel`, `workflow.All` and `workflow.Select` over activities
  and timers work in workflows with update handlers
  ([#325](https://github.com/durable-workflow/sdk-go/issues/325)).
  - An update that Native applies while the group waits runs at the group.
    The handler sees the workflow state from before the group returns.
  - Replay binds each such update to the whole group, even after a member
    has resolved, so a later update sees the earlier ones.
  - With `DW_WORKFLOW_TURN_ENROLLMENT=true`, each update applies on its own
    turn before the group's wake or cancellation.
  - Groups of condition waits still refuse update handlers.

## [workflowtest 1.4.0] - 2026-12-14

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.4.0,
tagged `workflowtest/v1.4.0`.

### Changed

- `workflowtest` requires Go SDK v1.5.0 (was v1.0.0).

### Added

- Live dev-server tests, run with `DW_TEST_DEV_SERVER=1`, for
  `workflow.Saga` compensation (v1.2.0), `Handle.Redrive` (a successor that
  reuses the completed activity and replays offline),
  `Client.WorkflowVersionUsage`, and cooperative cancellation delivered at a
  `workflow.Parallel` group and a `workflow.Select` selection.

## [1.5.0] - 2026-12-14

Adds `Handle.Redrive` and `Client.WorkflowVersionUsage`, and delivers
cooperative cancellation at `workflow.Parallel`, `workflow.All` and
`workflow.Select` groups. A workflow that returns an activity failure now
names the failed step, so Native can redrive the run. It also fixes the
workflow task failure when a declared signal arrives while the workflow waits
on something else. Histories recorded by v1.4.0 replay unchanged. It passed
cross-release replay against v1.4.0 in both directions before tagging.

### Added

- `Handle.Redrive` continues a failed run in a new run that reuses its
  completed activity results, and returns a handle to the new run
  ([#286](https://github.com/durable-workflow/sdk-go/issues/286)). A
  workflow that returns an activity failure now names the failed step on its
  `fail_workflow` command, so Native records it and can redrive the run. The
  workflow needs a registered `Revision`.
- `Client.WorkflowVersionUsage` reads Native's open-run version usage report
  for one workflow type and change ID
  ([#286](https://github.com/durable-workflow/sdk-go/issues/286)).
- Cooperative cancellation reaches `workflow.Parallel`, `workflow.All` and
  `workflow.Select` ([#285](https://github.com/durable-workflow/sdk-go/issues/285)).
  When a run receives a cancellation request while a group of activities or
  timers waits, the worker asks Native to deliver it at the whole group
  (`call_kind` `parallel`). Native cancels each open member under the
  request, and the group returns the `*workflow.CancellationError`. A group
  that finished before the request returns its results, and the
  cancellation reaches the next wait. Before, any workflow that used a group
  failed every workflow task once it received a cancellation request, even
  for a group that had finished earlier. Groups of condition waits still
  can't take cancellation delivery, and groups still need a workflow without
  update handlers.

### Fixed

- A declared signal that arrives while the workflow waits on an activity,
  timer or child no longer fails a workflow task
  ([#306](https://github.com/durable-workflow/sdk-go/issues/306)). Native
  offers such a signal on its own workflow task and records its application
  when the task completes. Go now completes that task and keeps the signal
  until the next `workflow.AwaitCondition`, which runs its handler before it
  first checks the predicate, or the next `workflow.AwaitSignal` for its name,
  which returns it without opening a wait. Before, the worker reported
  `signal claim does not match the received input for its wait`, and the task
  failed again on each retry until the activity, timer or child finished.
- A worker replays the run that a Native redrive starts. Before, it refused
  the redrive's copy of each completed activity, which has no schedule
  event, with `workflow event has no matching schedule`, and the new run
  never progressed.
- A condition wait whose signal claim arrived after an update was applied in
  the same wait no longer fails its workflow task on every attempt. The claim
  closed the wait at the signal's receipt, so the update seemed to belong to
  no open wait (`workflow update application does not belong to an open
  durable wait`), and the run never closed.

Histories recorded before this release replay unchanged. A v1.4.0 or earlier
worker can't replay a history in which Native delivered a signal without a
wait, delivered cancellation at a group, or started a redrive successor, so
finish a rolling upgrade before rolling back.

## [1.4.0] - 2026-12-14

Adds provisional activity delivery, on by default where the Server offers it
(Native 3.39.0 and later), and Avro JSON activity arguments for Avro JSON
workers. A stopping worker now gives back an activity it has yet to start
instead of leaving it to deregistration, so the next worker runs it as attempt
1 with no retry. Histories recorded by v1.3.0 replay unchanged. It passed
cross-release replay against v1.3.0 in both directions before tagging.

### Added

- Provisional activity delivery
  ([sdk-go#318](https://github.com/durable-workflow/sdk-go/issues/318)). A
  worker with activities registers `activity_delivery_release_v1` when the
  Server advertises it (Native 3.39.0 and later). Once the registration reply
  confirms it, each activity is reserved for the worker and admitted before its
  callback runs. A worker that is stopping releases the delivery instead, and a
  reservation that expires goes back to the queue. Neither records an attempt
  or a retry. Polls from registrations without the flag keep the earlier
  protocol, so it is on by default. `RunOneActivity` returns an error wrapping
  the new `ErrActivityDeliveryAbandoned` when it gives a delivery back.
- Avro JSON activity arguments. An Avro JSON worker (`worker.Config.AvroJSON`)
  that negotiated provisional delivery registers
  `avro_json_activity_arguments_v2` when advertised (Native 3.57.0 and later),
  or else `_v1`, and converts the arguments back to the stored binary frame in
  member order. Activities see the same values as on a binary worker.

## [1.3.0] - 2026-12-14

Opts Avro JSON workers into the version 2 workflow-task responses of Native
3.57.0
([server#1794](https://github.com/durable-workflow/server/issues/1794)) and
converts Avro JSON answers back to the stored binary, keeping each map's
member order. Nothing changes for workers with `AvroJSON` off, and histories
recorded by v1.2.0 replay unchanged. It passed cross-release replay against
v1.2.0 in both directions before tagging.

### Changed

- An Avro JSON worker (`worker.Config.AvroJSON`) registers
  `avro_json_workflow_task_responses_v2` when the Server advertises it with
  version 2 (Native 3.57.0 and later,
  [server#1794](https://github.com/durable-workflow/server/issues/1794)), and
  `avro_json_workflow_task_responses_v1` only when a Server advertises version
  1 alone. It keeps the registration token only when the reply confirms the
  flag it offered with the same version. Go writes every map in UTF-8 key
  order, so the older Servers' sorting of Avro JSON input never changed a Go
  value, and the fallback is kept.

### Fixed

- Avro JSON answers convert back to binary with each map's entries in the
  order they arrive, which is the stored order, instead of UTF-8 key order.
  A map that a PHP or Python writer stored out of key order now reaches the
  worker with the same blob bytes as with Avro JSON off, so byte comparisons
  between a poll and a history page, such as a claimed signal's arguments,
  agree whichever encoding each answer used. Payloads the Go SDK sends as
  Avro JSON keep their frame's entry order too. The codec is checked byte for
  byte against the Server's v2 vectors (`avro-json-value-v2.json`, vendored
  next to v1).

## [1.2.0] - 2026-12-13

Adds the saga compensation helper from the
[v1.x parity plan](https://github.com/durable-workflow/sdk-go/issues/296) and
fixes the replay of a closed run whose activity acknowledged cancellation
late. Nothing changes for existing code, and histories recorded by v1.1.0
replay unchanged. It passed cross-release replay against v1.1.0 in both
directions before tagging.

### Added

- `workflow.Saga` registers compensations with `AddCompensation(name, func(Context) error)`
  and `Compensate(ctx, cause)` runs them in reverse registration order
  ([#282](https://github.com/durable-workflow/sdk-go/issues/282)). It stops at
  the first failed compensation unless `SagaOptions.ContinueOnError` is set,
  and reports failures as a `*workflow.SagaCompensationError` with each
  compensation's name, registration order and error. The error unwraps to the
  initiating failure, so the run keeps its `ApplicationError` type. A
  cancellation delivered at a compensation's wait still closes the run as
  cancelled. Compensations are ordinary workflow operations, so the saga adds
  no history or command and replays the Rust SDK's recorded compensation
  history.

### Fixed

- Replay of a closed run no longer refuses the history when an activity's
  worker acknowledged a cancellation only after the run closed
  ([#309](https://github.com/durable-workflow/sdk-go/issues/309)). Native then
  records `ActivityCancellationAcknowledged` after the run's outcome, and
  `ReplayExport` reported `workflow history export has an unsupported run
  outcome`. Replay now ends at the outcome, as it does for the parent-close
  records. In an open run the acknowledgement is still an activity stop.

## [1.1.0] - 2026-12-13

A minor release of additive features from the
[v1.x parity plan](https://github.com/durable-workflow/sdk-go/issues/296)
and optional Avro JSON payloads. Nothing changes for existing code: every new
option defaults to the v1.0.0 behaviour, and histories recorded by v1.0.0
replay unchanged. It passed cross-release replay against v1.0.0 in both
directions before tagging.

### Added

- Optional Avro JSON payloads
  ([server#1598](https://github.com/durable-workflow/server/issues/1598)).
  `client.Config.AvroJSON` and `worker.Config.AvroJSON`, both off by default,
  send a payload as `{"codec":"avro-json","value":…}` only on routes whose
  Server switch `GET /api/cluster/info` advertises: keyed signals, the signal
  input of `SignalWithStart`, updates, activity results, failure details and
  binary heartbeat details envelopes, workflow-task completion commands and
  query results. Start input, query arguments, unkeyed signals, protected
  payloads and external references stay binary. Discovery is read at most
  once a minute. A `422 unsupported_payload_codec` from an instance with the
  switch off is resent once as binary under the same key or lease, and that
  route stays binary until the next discovery read. A worker with workflows
  registers `avro_json_workflow_task_responses_v1` when the Server advertises
  it and sends its registration token on polls, history pages and
  completions. Every Avro JSON payload in an answer is converted to canonical
  binary before the SDK reads it, so history and replay stay binary. Strict
  JSON-only mode is not exposed: SDK workers use the negotiated mode with
  binary fallback. Activity arguments stay binary until the SDK implements
  provisional activity delivery.

- `workflow.ChildWorkflowOptions.ParentClosePolicy` chooses what happens to a
  child that is still open when its parent closes
  ([#281](https://github.com/durable-workflow/sdk-go/issues/281)):
  `ParentCloseAbandon` (the default, as before), `ParentCloseRequestCancel`,
  `ParentCloseRequestCancellation` (cooperative, which needs a worker that
  negotiated cooperative cancellation) or `ParentCloseTerminate`. Replay
  compares the recorded policy with the authored one, and ignores the
  `ParentClosePolicyApplied` and `ParentClosePolicyFailed` events that Native
  appends after the parent's outcome. A child with no policy sends none, so
  recorded histories replay unchanged.
- `workflow.SignalExternalWorkflow` signals another workflow in the same
  namespace from workflow code
  ([#283](https://github.com/durable-workflow/sdk-go/issues/283)). It sends
  Native's `signal_external_workflow` command and returns once the outcome is
  recorded: nil when the target admitted the signal, or a
  `*workflow.ExternalSignalError` with the recorded outcome
  (`target_not_found`, `target_closed` or `rejected`), reason and message.
  Replay reads `ExternalSignalRequested` and its outcome and never sends
  again; a changed target, run, signal name or input is a
  `recorded_command_detail_mismatch`. A worker uses it only when the Server
  advertises the command, and refuses it with payload protection, since
  Native admits its arguments only as plain Avro.
- Worker registration reports the SDK as `sdk_version`, for example
  `durable-workflow-go/1.1.0`, read from the binary's module information
  ([#277](https://github.com/durable-workflow/sdk-go/issues/277)). The Server
  shows it in the task-queue build-ID view and worker listings. A development
  build of the SDK reports `durable-workflow-go/0.0.0+unknown`.
- `worker.Config.BuildID` registers the worker with a build ID (#277). When the
  live workers for a workflow type on the task queue report exactly one build
  ID, the Server pins each new run of that type to it, and only workers with
  that build ID claim the run's workflow tasks. An empty build ID registers an
  unversioned worker, as before. Native 3.56.0 refuses the whole workflow list
  page when it contains a build-pinned run
  ([server#1791](https://github.com/durable-workflow/server/issues/1791)).
- `client.UpdateRejectedError` reports an update that was never delivered to
  the workflow ([#278](https://github.com/durable-workflow/sdk-go/issues/278)):
  its validator rejected it, or the Server rejected it as `unknown_update`,
  `run_not_active` or `invalid_update_arguments`. It carries `WorkflowID`,
  `RunID`, the `UpdateID` recorded in history, `Reason`, the validator's
  `Message` and any `ValidationErrors`. `StartUpdate`, `PreparedUpdate.Submit`
  and `UpdateHandle.Result` return it. It sits inside the existing
  `*UpdateRequestError` and wraps the existing `*Error`, so code that matches
  either type and its `Code` keeps working. Like `UpdateFailedError`, its
  `Error` text doesn't include the application message.
- `client.SignalWithStart` starts a workflow, or reuses its open run, and
  admits one signal on that run in a single Server transaction
  ([#279](https://github.com/durable-workflow/sdk-go/issues/279)).
  `SignalWithStartOptions` selects the open-run policy (`OpenRunUseExisting`,
  the default, or `OpenRunFail`), the closed-run policy (`ClosedRunReject`,
  the default, or `ClosedRunStartNew`) and an optional request key. The
  returned `SignalWithStartReceipt` reports the start outcome, a retained
  retry and the closed run that a new run replaced. It needs the Server's
  `signal_with_start` capability (Native 3.56.0 or later) and otherwise
  refuses with `signal_with_start_unavailable` before sending anything.
- `Client.ListWorkflows` reads one page of the namespace's runs, newest
  first, and `Client.Workflows` returns an `iter.Seq2` that follows every
  `next_page_token` ([#280](https://github.com/durable-workflow/sdk-go/issues/280)).
  `ListOptions` filters by `WorkflowType`, by `Status` as a `StatusBucket`
  (`running`, `completed` or `failed`) and with a visibility `Query`, and
  takes a `PageSize` from 1 to 200 and a `NextPageToken`. Each
  `WorkflowSummary` carries the workflow and run IDs, type, business key,
  task queue, typed `Status`, `StatusBucket`, `Closed`, `BuildID` and start
  and close times, and binds to a handle with `SelectRun`. `Client.ListRuns`
  and `Client.Runs` list the runs of one workflow, oldest first or newest
  first, with each `RunNumber` and the `CurrentRun` flag. A response whose
  entries, count or token don't agree returns an `*Error` with Code
  `invalid_workflow_list` or `invalid_run_list`, and a repeated page token
  ends the iterator with `repeated_page_token`. Native 3.56.0 refuses a whole
  list page that would contain a build-pinned run with an `*Error` whose Code
  is `unqualified_build_visibility` (HTTP 409)
  ([server#1791](https://github.com/durable-workflow/server/issues/1791));
  `ListRuns` still lists those runs and reports their `BuildID`.
### Fixed

- Cancellation-delivery history refresh compares an event's payload with its
  earlier copy by value, so an equal map recorded in another key order, or
  one page read as Avro JSON and the next as binary, no longer refuses the
  claim. Replay also matches recorded activity arguments by decoded value when
  their bytes differ.
- A workflow no longer fails every workflow task when a signal reaches the
  run before the workflow awaits it
  ([#299](https://github.com/durable-workflow/sdk-go/issues/299)). Native
  buffers such a signal with a `signal-command:` wait identity, and the wait
  that later takes that identity now receives it, for `AwaitSignal` and for
  `AwaitCondition` handlers. This happened when a client signalled right
  after `Start`, while the workflow was in a timer or activity, or through
  signal-with-start. The resumed workflow's clock is the wait's opening time,
  never earlier than the work before it. Histories that v1.0.0 replayed are
  unaffected: it refused every history with a buffered signal.
- Replay accepts the `StartAccepted` event, with outcome
  `returned_existing_active`, that signal-with-start records on an open run
  it reuses (#299).

## [workflowtest 1.3.0] - 2026-12-14

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.3.0,
tagged `workflowtest/v1.3.0`.

### Changed

- `StartDevServer` runs [CLI 2.21.0](https://github.com/durable-workflow/cli/releases/tag/2.21.0)
  (was 2.20.0), whose development server embeds
  [Native Server 3.57.0](https://github.com/durable-workflow/server/releases/tag/3.57.0)
  (was 3.56.0). Each platform's size and SHA-256 come from the release
  `SHA256SUMS`. 3.57.0 keeps the writer's map order for Avro JSON input and
  turns on SDK behavior flag authoring in release builds; Avro JSON stays off
  by default, and the API is unchanged.

## [workflowtest 1.2.0] - 2026-12-13

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.2.0,
tagged `workflowtest/v1.2.0`.

### Changed

- `StartDevServer` runs [CLI 2.20.0](https://github.com/durable-workflow/cli/releases/tag/2.20.0)
  (was 2.19.0), whose development server embeds
  [Native Server 3.56.0](https://github.com/durable-workflow/server/releases/tag/3.56.0)
  (was 3.55.0). Each platform's size and SHA-256 come from the release
  `SHA256SUMS`. The new Native settings, Avro JSON input on the update and
  message-stream routes, are off by default, and the API is unchanged. Native
  now reports `capabilities.nexus: false`; the Go SDK has no service-operation
  call, so nothing here reads it.

## [workflowtest 1.1.0] - 2026-12-13

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.1.0,
tagged `workflowtest/v1.1.0`.

### Changed

- `StartDevServer` runs [CLI 2.19.0](https://github.com/durable-workflow/cli/releases/tag/2.19.0)
  (was 2.18.0), whose development server embeds
  [Native Server 3.55.0](https://github.com/durable-workflow/server/releases/tag/3.55.0)
  (was 3.54.0). Each platform's size and SHA-256 come from the release
  `SHA256SUMS`. The new Native settings, Avro JSON for workers, are off by
  default, and the API is unchanged.

## [Laravel Go integration 0.13.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/integrations/laravel`
v0.13.0, tagged `integrations/laravel/v0.13.0`.

### Changed

- The module requires Go SDK v1.0.0 (was v0.35.0) and `workflowtest` v1.0.0
  (was v0.3.0), so its dev-server tests run on CLI 2.18.0 and Native Server
  3.54.0. The integration's API is unchanged, and it stays on v0 while
  Laravel Go is pre-1.0
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [workflowtest 1.0.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v1.0.0,
tagged `workflowtest/v1.0.0`. The module now follows the core module's v1
compatibility promise.

### Changed

- The module requires Go SDK v1.0.0 (was v0.35.0). `StartDevServer`, its
  options and the pinned CLI 2.18.0 are unchanged from v0.4.0
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [payloadcrypto 0.3.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/payloadcrypto` v0.3.0,
tagged `payloadcrypto/v0.3.0`.

### Changed

- The module requires Go SDK v1.0.0 (was v0.35.0). The keyring API and the
  protected payload format are unchanged, and the README uses `worker.Config`
  and `ReplayExportWithOptions`
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [otel 0.3.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/otel` v0.3.0, tagged
`otel/v0.3.0`.

### Changed

- The module requires Go SDK v1.0.0 (was v0.35.0). The metric names and
  attributes are unchanged, and the README uses `worker.Config.Metrics`
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [workflowtest 0.4.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v0.4.0,
tagged `workflowtest/v0.4.0`.

### Changed

- `StartDevServer` runs [CLI 2.18.0](https://github.com/durable-workflow/cli/releases/tag/2.18.0),
  whose development server is Native Server 3.54.0 (was 3.53.0). The first
  use downloads and verifies the new executable, and the 2.17.1 cache is not
  reused. Native 3.54.0 has the same schema as 3.53.0; its activity failure
  causes stay off by default
  ([server#1477](https://github.com/durable-workflow/server/issues/1477),
  [#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [1.0.0] - 2026-12-12

The first stable release. The API frozen in v0.34.0 and extended in v0.35.0
and here is covered by semantic versioning: within v1, exported identifiers
keep their meaning, and only identifiers documented as `Experimental:` can
change in a minor release. See [Upgrading to v1](docs/upgrading-to-v1.md) for
the changes since v0.33.

This commit was first tagged `v1.0.0-rc.2` and passed the release gates as
that candidate: cross-release replay against v0.35.0 in both directions, the
shared decode-recovery matrix and the installed worker lifecycle matrix.
`v1.0.0-rc.1` was tagged before the portable activity failure causes merged
and was not published.

### Changed

- The README, package documentation, site, SECURITY.md and contributor guide
  describe a stable v1 module instead of a preview
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).
- The `payloadcrypto` and `otel` READMEs use `worker.Config` and
  `ReplayExportWithOptions` from the frozen API
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

### Fixed

- Update validators now run on a workflow that also declares a query. Workers
  sent query contracts only when a payload protector was configured, and
  Native Server admits updates without their validators when a declared query
  has no contract, so a refused input reached the update handler. Workers now
  send a contract for every query. An unprotected query's contract passes the
  caller's arguments through unchanged, so queries behave as before
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

### Added

- Portable activity failure causes
  ([Server #1477](https://github.com/durable-workflow/server/issues/1477)).
  - `durableworkflow.FailureCause` is a portable cause to chain below the
    `ApplicationError` an activity returns, immediate cause first. Activity
    workers send the consecutive `*FailureCause` links as `failure.causes` only
    when the registration response advertises the v1
    `activity_failure_cause_chain` descriptor, and never with a payload
    protector. The list stops at the first other link, including any
    multiple unwrap such as `errors.Join`, after the advertised count, at the
    first blank, invalid UTF-8, U+0000 or over-long type or message, and
    before the cause that would exceed the advertised encoded size. Causes
    never change the reported type, message, details or retry decision.
  - A 409 `activity_failure_causes_reader_unavailable` or 422
    `invalid_activity_failure_causes` refusal is logged without cause text,
    and the same failure is reported again without causes.
  - Workflow workers register `activity_failure_cause_chain_reader`. Live
    workers, like offline replay, present recorded causes in
    `ActivityError.Causes`. A history page refused with 409
    `activity_failure_causes_reader_required` fails the workflow task with
    that reason.
  - `client.Handle.ExportPortableHistory` requests the portable history
    envelope, verifies its members, revision, integrity, optional signature
    and run identity, and returns it for `worker.ReplayExport`.

## [workflowtest 0.3.1] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v0.3.1,
tagged `workflowtest/v0.3.1`.

### Changed

- `StartDevServer` runs [CLI 2.17.1](https://github.com/durable-workflow/cli/releases/tag/2.17.1).
  Its development server is still Native Server 3.53.0. CLI 2.17.1 fixes its
  `workflow-task`, `activity` and `query-task` commands, which in 2.17.0 could
  not send the worker registration token that Native 3.50.0 and later require
  ([cli#194](https://github.com/durable-workflow/cli/issues/194)). The first
  use downloads and verifies the new executable, and the 2.17.0 cache is not
  reused ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [1.0.0-rc.1] - 2026-12-12

Release candidate for v1.0.0. Its API is the one frozen in v0.34.0 and
extended in v0.35.0, with no code changes to the core module since v0.35.0.
It replays against v0.35.0 and runs the decode-recovery and installed worker
lifecycle gates before v1.0.0 is tagged.

### Changed

- Release process: `release.py`, the tag gate and the installed lifecycle
  workflow accept release candidate tags `vX.Y.Z-rc.N`. A candidate replays
  against the latest published final release and is published as a
  prerelease titled "release candidate". A final v1 or later release is
  published as the latest release instead of a preview prerelease
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).
- The decode-recovery harness requires `payloadcrypto` v0.2.0
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).
- The embedded and standalone replay harnesses pin published v0.35.0 and
  replay all their retained families against it, without the
  `replay_candidate` build tag. The release replay harness builds the v1 API
  by default ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).
- The README documents each module's version plan for v1 and states that
  raising the `go` directive when a Go release leaves upstream support is a
  minor release ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [Laravel Go integration 0.12.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/integrations/laravel`
v0.12.0, tagged `integrations/laravel/v0.12.0`.

### Changed

- The module requires Go SDK v0.35.0 (was v0.34.0) and `workflowtest` v0.3.0
  (was v0.1.1), so its dev-server tests run on CLI 2.17.0 and Native Server
  3.53.0 against the frozen v1 API. The integration's API is unchanged
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [workflowtest 0.3.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v0.3.0,
tagged `workflowtest/v0.3.0`.

### Changed

- The module requires Go SDK v0.35.0 (was v0.33.1), the frozen v1 API. Its
  live dev-server tests use `worker.Config`, `PrepareActivityWithOptions`,
  `PrepareTimer` and `Select` with `CancelLosers`. The helper API and the
  pinned CLI 2.17.0 are unchanged ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [payloadcrypto 0.2.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/payloadcrypto` v0.2.0,
tagged `payloadcrypto/v0.2.0`.

### Changed

- The module requires Go SDK v0.35.0 (was v0.26.0), whose `payload.Protector`
  interface is frozen for v1. The keyring API and the protected payload format
  are unchanged ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [otel 0.2.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/otel` v0.2.0, tagged
`otel/v0.2.0`.

### Changed

- The module requires Go SDK v0.35.0 (was v0.1.0), whose `metrics.Recorder`
  interface is frozen for v1. Instruments and labels are unchanged
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [analyzer 0.2.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/analyzer` v0.2.0, tagged
`analyzer/v0.2.0`.

### Changed

- `workflowcheck` reports `Select`, `Parallel` and
  `CallChildWorkflowWithOptions` in read-only handlers, condition predicates
  and `SideEffect` callbacks, like the other durable operations. Its fixture
  now uses the v1 API's defined `workflow.Context` and `ReadOnlyContext` types
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [0.35.0] - 2026-12-12

### Added

- `client.Handle.Terminate` closes the selected run immediately with status
  `terminated` and an optional reason of up to 1000 characters, through the
  Server's run-targeted terminate command. It returns the command ID. A closed
  or historical run is refused with a `*client.Error` whose `Code` is
  `run_not_active` or `historical_run_command_rejected`
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [workflowtest 0.2.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/workflowtest` v0.2.0,
tagged `workflowtest/v0.2.0`.

### Changed

- `StartDevServer` runs [CLI 2.17.0](https://github.com/durable-workflow/cli/releases/tag/2.17.0),
  whose development server embeds Native Server 3.53.0. CLI 2.16.0 embedded
  Native 3.35.0, so tests could not use `workflow.Select` (Native 3.49.0) or
  workflow cancellation (Native 3.42.0), and the dev server now requires the
  worker registration token that Native 3.50.0 introduced. The first use
  downloads and verifies the new executable; the 2.16.0 cache is not reused
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).
- The module requires Go SDK v0.33.1 (was v0.1.0), whose workers send the
  registration token.

## [Laravel Go integration 0.11.0] - 2026-12-12

These entries ship in `go.durable-workflow.com/sdk/integrations/laravel`
v0.11.0, tagged `integrations/laravel/v0.11.0`.

### Changed

- Laravel Go integration: requires Go SDK v0.34.0 and builds its worker with
  `worker.Config`. `durable-workflow:work --poll-timeout=0` still requests an
  immediate poll. Applications that use the integration can now upgrade the
  core module to v0.34.0, which v0.10.0 couldn't compile against
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

## [0.34.0] - 2026-12-12

This release freezes the API for v1. See
[Upgrading to v1](docs/upgrading-to-v1.md) for every change that needs
action.

### Added

- `worker.Config.MaxConcurrentWorkflowTasks` and `MaxConcurrentActivityTasks`
  run several workflow and activity tasks at once. The worker registers the
  limits with the Server, keeps one long poll open per task family, and
  reports free slots in its heartbeat. Shutdown waits for every running task
  within `ShutdownTimeout`, and a slot whose callback outlives shutdown is
  retired without stopping the others ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

### Changed

- **Breaking:** a worker now runs up to 10 workflow tasks and 10 activity
  tasks at once by default, matching the PHP, Python and Rust SDKs. Earlier
  releases ran one of each. **Upgrading:** handlers, metrics recorders,
  loggers and payload protectors must be safe for concurrent use. Set both
  limits to 1 to keep serial execution.

- **Breaking:** an error returned from a workflow now fails the run, as in the
  Python and Rust SDKs. Before, only a returned `*dw.ApplicationError` failed
  the run, and any other error failed the workflow task, which the Server
  retried. The innermost `ApplicationError` in the wrap chain still supplies
  the failure's type, message and Avro details, and a `NonRetryable` decision
  anywhere in the chain is kept. Any other error fails the run with type
  `GoWorkflowFailure` and the error text as its message. An unclassified
  activity timeout reports `ActivityTimedOut`, and a child workflow that closed
  without an application failure reports `ChildWorkflowFailed`,
  `ChildWorkflowCancelled`, `ChildWorkflowTerminated` or
  `ChildWorkflowTimedOut`. An `ApplicationError` with an empty type or
  message, or with details that can't be encoded, also fails the run as
  `GoWorkflowFailure` and keeps its retry decision. Panics, payload decode
  failures and replay drift (`ShapeMismatch`, `payload_type_mismatch`) are
  still recoverable task failures. `RunWorkflowInProcess` and the offline
  replayer use the same mapping
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).

  **Upgrading:** histories recorded by earlier releases still replay. A run
  whose workflow returned a plain error stayed open with a failing workflow
  task. When a worker on this release claims that task, it fails the run with
  `GoWorkflowFailure`. To keep the old retry-until-fixed behaviour for an
  error, panic instead of returning it, or fix the workflow before upgrading.
  See [Upgrading to v1](docs/upgrading-to-v1.md).

- **Breaking:** the API is frozen for v1. Each change below is a rename or a
  reshaped signature with the same behaviour. See
  [Upgrading to v1](docs/upgrading-to-v1.md#api-freeze) for a migration table
  ([#245](https://github.com/durable-workflow/sdk-go/issues/245)).
- **Breaking:** `worker.RegistrationConfig` is now `worker.Config`.
- **Breaking:** `worker.Config.PollTimeoutSeconds *int` is now
  `PollTimeout time.Duration`. Zero keeps the one-second default, a negative
  value requests an immediate poll, and other values must be whole seconds up
  to one minute. **Migration:** replace `PollTimeoutSeconds: &n` with
  `PollTimeout: n * time.Second`, and `&zero` with `-1`.
- **Breaking:** options are passed as one struct, never as a variadic list.
  `workflow.PrepareActivity(ref, input)` takes no options; use
  `PrepareActivityWithOptions(ref, input, options)`.
  `worker.RegisterWorkflow` and `worker.RegisterActivity` no longer take
  variadic aliases; use `RegisterWorkflowWithOptions` with
  `WorkflowRegistrationOptions{Aliases, Revision}` and
  `RegisterActivityWithOptions` with `ActivityRegistrationOptions{Aliases}`.
  `RegisterWorkflowWithRevision` is removed. `ReplayExport`,
  `ReplayDirectory` and `ReplayContinuation` no longer take variadic options;
  use `ReplayExportWithOptions`, `ReplayDirectoryWithOptions` and
  `ReplayContinuationWithOptions`.
- **Breaking:** `workflow.Select` takes prepared futures:
  `Select(ctx, futures ...Awaitable) (Selection, error)`. Prepare the
  activity with `PrepareActivity` and the timer with the new
  `workflow.PrepareTimer(d)`. `Selection.Index()` replaces `ActivityWon()`,
  `CancelLosers()` replaces `CancelLoser()`, and the winner's `Get(ctx)`
  replaces `Selection.Get()`. `Get` on a loser returns the new
  `ErrSelectionLost`, which replaces `ErrSelectionTimerWon`. This release
  still accepts one activity future followed by one timer future.
- `workflow.PrepareTimer` returns a timer future. `workflow.All` accepts a
  group of timer futures as well as a group of activity futures.
- **Breaking:** `workflow.Context` and `workflow.ReadOnlyContext` are defined
  types rather than aliases of internal types, so their methods appear on
  pkg.go.dev. `client.Error` is a defined struct with the same fields.
  `errors.As(err, &clientErr)` keeps matching errors from the client and the
  worker.
- **Breaking:** run status, close reason and timeout kind are typed strings:
  `dw.RunStatus`, `dw.ClosedReason` and `dw.TimeoutKind`, with constants such
  as `dw.RunStatusCompleted`, `dw.ClosedReasonTimedOut` and
  `dw.TimeoutStartToClose`. They type `client.Description.Status` and
  `ClosedReason`, `dw.ActivityError.TimeoutKind`,
  `dw.ChildWorkflowError.ClosedReason` and `worker.ActivityTimeoutError.Kind`.
  Comparisons with string literals keep compiling.
- **Breaking:** the offline replay adapters for histories from other SDKs
  moved to the experimental package `worker/interop`:
  `interop.ReplayActivity`, `interop.ReplayChildWorkflow`,
  `interop.RecordedVersion` and `interop.ConditionBinding` (was
  `worker.ReplayConditionBinding`).
- `metrics.Recorder` and `payload.Protector` won't gain methods in v1. New
  capabilities arrive as optional interfaces detected with a type assertion.
- Identifiers that can still change in a v1 minor release carry an
  `Experimental:` doc paragraph: package `worker/interop`,
  `workflow.ErrSelectionLost`, `worker.Config.StartWorkflowTrace` and
  `WorkflowTrace`, and `ShapeMismatch.ConformanceReport` with
  `ShapeMismatchReport`.

## [0.33.1] - 2026-12-11

### Fixed

- A query registered with `dw.Unit` input accepts an empty argument list, as
  workflow input and signals already did. Before, the worker refused it with
  `query_payload_decode_failed`, so a query sent with `{"input": []}` or with
  no input failed. A single `null` and more than one argument are still
  refused, as they are for a `dw.Unit` signal. A protected query keeps the
  single `input` argument its declared contract requires
  ([#238](https://github.com/durable-workflow/sdk-go/issues/238)).

## [Laravel Go integration 0.10.0] - 2026-12-11

These entries shipped in `go.durable-workflow.com/sdk/integrations/laravel`
v0.10.0, tagged `integrations/laravel/v0.10.0`. The core module still reads
no environment variables.

### Added

- Laravel Go integration: `DURABLE_WORKFLOW_SERVER_URL` and
  `DURABLE_WORKFLOW_AUTH_TOKEN` are read as the canonical server URL and shared
  token names that every Durable Workflow SDK uses
  ([durable-workflow/.github#621](https://github.com/durable-workflow/.github/issues/621)).
  `DURABLE_WORKFLOW_RUNTIME_URL`, `DURABLE_WORKFLOW_RUNTIME_NAMESPACE` and
  `DURABLE_WORKFLOW_TOKEN` keep working as aliases.
- Laravel Go integration: `Config.Env` returns the Laravel environment,
  including `.env`, so configuration functions passed to `dwlaravel.New` can
  read application variables. They run before Laravel exports `.env` into the
  process environment, so `os.Getenv` there doesn't see `.env` values.

### Changed

- Laravel Go integration: `DURABLE_WORKFLOW_SERVER_URL` now takes precedence
  over `DURABLE_WORKFLOW_RUNTIME_URL`. Before, `DURABLE_WORKFLOW_RUNTIME_URL`
  won. This only matters when both are set to different values. The client
  token resolves `DURABLE_WORKFLOW_CLIENT_TOKEN`, then
  `DURABLE_WORKFLOW_AUTH_TOKEN`, then `DURABLE_WORKFLOW_TOKEN`; the worker
  token does the same starting from `DURABLE_WORKFLOW_WORKER_TOKEN`.
- Laravel Go integration: the installer writes `DURABLE_WORKFLOW_SERVER_URL`
  and `DURABLE_WORKFLOW_AUTH_TOKEN` to `.env` and `.env.example`, commented out
  when an alias is already set. Error messages name the canonical variables.
- Laravel Go integration: the module requires Go SDK v0.33.0, `workflowtest`
  v0.1.1 and Laravel Go v0.3.0 or later
  ([#232](https://github.com/durable-workflow/sdk-go/issues/232)).

## [0.33.0] - 2026-12-10

### Added

- `client.SelectWorkflow` resolves a workflow's current run by its workflow ID
  with one request, so an application can signal, query, update or read the
  result of a workflow by the ID it chose at start, without storing the run ID.
  An unknown workflow returns `*client.Error` with `Code` `instance_not_found`.
- `Handle.Describe` reads a run's status, close reason, workflow type and task
  queue without waiting for the run to close.

## [0.32.0] - 2026-12-08

### Security

- Workers send their registration token with lease requests,
  continuation history and the fleet heartbeat when the Server
  advertises `lease_registration_token`. Native Server 3.50.0 requires the
  token from every worker by default, so upgrade workers before the Server.
  Against an older Server the worker sends no token and behaves as before.

## [0.31.0] - 2026-12-08

### Added

- `durableworkflow.IsApplicationErrorType` matches the exact application
  failure type through standard Go error wrapping, including workflow
  activity and child-workflow failures.

## [0.30.0] - 2026-12-08

### Fixed

- Client requests and external-payload transfers retain HTTP status, failure
  code, and retry hints in `client.Error`. Context cancellation and deadline
  errors remain available through `errors.Is`, and raw HTTP errors stay
  internal to the client transport.

## [0.29.0] - 2026-12-08

### Added

- Offline replay can open protected Avro frames using a caller-supplied
  payload codec and the exact namespace that owned the history.
- Go clients and workers can opt into protected Avro frames with a shared
  namespace and payload codec. Prepare protected updates and keyed signals
  before submission so retries keep their original ciphertext.

## [0.28.0] - 2026-12-08

### Added

- Prepared signals and updates can offload their original Avro input to
  Server-managed storage. Saving the returned reference preserves the request
  key and payload when another process submits the command.

### Fixed

- Replay verifies supplied payload references for signal history, scheduled
  activity inputs, update results, side effects, and workflow results before
  using the referenced values.

## [0.27.0] - 2026-12-08

### Added

- Prepared signal and update requests can be saved and retried from a new
  process with the original command key and Avro input.
- Workers verify runtime payload references for workflow, activity, query, and
  update arguments before decoding. Offline replay can read referenced
  workflow inputs from the supplied payload map.

### Fixed

- Replay applies earlier recorded updates while a signal wait is still open,
  even when the current claim has already received the signal.
- Failed reads of referenced activity and accepted update inputs leave the
  original work recoverable.

## [0.26.0] - 2026-12-08

### Added

- The `payload` package defines typed namespace and operation context for the
  shared Avro `ProtectedValue` v1 format. It exposes framing and provider hooks
  for separate payload-protection modules.

### Changed

- Workflow replay reads recorded payloads through their typed boundaries and
  preserves the original frames. The client, worker, and public replayer use
  ordinary Avro.

## [0.25.0] - 2026-12-08

### Added

- `workflow.PrepareActivity` prepares a typed activity future. Its first `Get`
  schedules the activity, and later reads preserve its recorded result.
- `workflow.All` waits for a group of prepared activities and returns results
  in input order. Repeated futures share one activity schedule.

### Fixed

- Offline replay preserves a caught activity-group failure when the Server
  stops the pending siblings as it completes the run.

## [0.24.0] - 2026-12-08

### Added

- `worker.RegisterUpdateValidator` gives an ordinary update a typed admission
  check with the workflow's read-only replay context. Native admits the update
  after the validator approves it.
- `workflow.RandomInt64` and `workflow.RandomUUID` record their values in
  history for replay. The workflow analyzer checks their use in read-only
  predicates and `SideEffect` callbacks.

## [0.23.0] - 2026-12-08

### Added

- `workflow.Parallel` runs sibling activities and returns typed results in
  authored order. The group wakes on final success or the first terminal
  failure. Retries leave the group waiting.
- `workflow.Select` races a typed activity against a durable timer. Native
  records the winner for live and offline replay, and `CancelLoser` targets the
  original losing operation. Live workers require Native's version 1
  `activity_timer_selection` capability.

## [0.22.0] - 2026-12-07

### Added

- `workflow.Parallel` runs sibling timers or sibling condition waits and
  returns typed results in authored order. Tracked replay keeps group wakes
  on their recorded turns and retains condition occurrence IDs across reopens.

### Fixed

- Workflow query handlers receive the scoped values from the replayed context
  at the query's history cut.

## [0.21.0] - 2026-12-07

### Fixed

- Activity callbacks receive the recorded timeout and deadline kind when the
  Server closes the attempt before the worker observes it.

### Qualification

- Cross-release replay covers retained version-marker and saga-compensation
  histories in both upgrade and rollback directions.

## [0.20.0] - 2026-12-07

### Added

- `metrics.NoopRecorder` provides an embeddable default for the experimental
  metrics recorder interface.
- `ActivityError.TimeoutMessage` exposes the diagnostic from the recorded
  activity timeout. Older histories without a diagnostic leave the field empty.

### Qualification

- Release replay includes retained ordinary, known-flag and unknown-flag
  histories. It checks restart, offline replay and recovery by a compatible
  worker after the unknown-flag reader releases the original task.

## [0.19.0] - 2026-12-07

### Added

- `worker.ReplayContinuation` compares the replayed continue-as-new command
  with the carried input in the linked successor's Native schema 3 export.
  Both exports are verified before running workflow code.
- `worker.ActivityInfoFromContext` exposes task, execution, and attempt
  identifiers to ordinary activity callbacks.
- The full workflow example covers a staged patch, side effects, activities,
  timers, updates, queries, signals, continue-as-new, and cancellation.

### Fixed

- Strict FIPS replay returns a signing-key validation error for short HMAC keys.

## [0.18.0] - 2026-12-07

### Added

- Go workers negotiate SDK behavior flag reader support through Server
  discovery and registration. Acknowledged readers can replay flag-bearing
  query snapshots at worker protocol 1.24.
- A worker that encounters an unsupported effective flag sends a recoverable
  report for the original task attempt and registration. An eligible worker
  can resume the same logical turn.

## [0.17.0] - 2026-12-07

### Added

- Replay understands the recorded `go.timer-ceil-v1` flag. When it is
  effective for a turn, `workflow.Sleep` rounds positive fractional delays up
  to whole seconds.

## [0.16.0] - 2026-12-07

### Added

- `worker.ActivityLogger(ctx)` includes the run's start trace context when the
  worker and Server negotiate activity trace origins.

## [0.15.0] - 2026-12-07

### Added

- Managed workers report available query slots in heartbeats when the Server
  advertises and confirms query-slot reporting.
- The worker records a debug diagnostic with activity claim identifiers after
  the Server acknowledges an activity failure marked retryable.

## [0.14.1] - 2026-12-07

### Fixed

- Offline replay of tracked legacy Native exports can recover a plain child
  result from the validated task that applied it. This lets compensation sagas
  replay when the export omits the explicit child application and retains
  the completed resume task and the following turn's command.

## [0.14.0] - 2026-12-07

### Added

- `worker.ReplayChildWorkflow` lets offline replay adapters supply a child
  workflow's positional arguments and consume its recorded outcome. The
  retained Python saga uses it to replay compensation after a child failure.

## [0.13.0] - 2026-12-07

### Added

- `worker.ReplayActivity` reads a recorded activity result or failure during
  offline replay using the activity's original positional arguments. An empty
  argument list is preserved for workflows that recorded a zero-argument call.

## [0.12.0] - 2026-12-07

### Added

- `worker.RecordedVersion` returns the original integer from a numeric
  version marker during untracked offline replay. Repeated calls with the
  same change ID reuse the recorded decision.

### Fixed

- The offline replayer handles embedded PHP revision 2 histories with a
  handled child failure, a condition timeout, or an admitted update. It
  validates the child outcome, preserves the embedded timeout clock, and
  checks the result of the recorded update.

## [0.11.0] - 2026-12-07

### Added

- Go workflow workers can deliver cooperative cancellation while waiting on a
  remote activity, child workflow, condition, or timer when Native Server
  advertises and confirms the cancellation-turn capability. Tracked replay
  applies the cancellation on its recorded workflow turn. Mixed workers also
  require remote-activity cancellation acknowledgement before opting in.
- Workflow claim traces can include the cancellation link for the current
  claim while preserving the run origin separately.

## [0.10.0] - 2026-12-07

### Added

- `worker.ReplayExport` and `worker.ReplayDirectory` can verify and replay
  revision-1 portable history exports. A configured signing key requires a
  valid signature before workflow execution. Recorded remote activity failures
  expose their ordered portable cause records through `ActivityError.Causes`.

## [0.9.0] - 2026-12-06

### Added

- Clients can forward an explicit W3C trace parent on supported workflow
  operations. Native workers can opt into run origins and command trace links
  on live workflow claims. Historical replay keeps its logging behavior.

## [0.8.1] - 2026-12-06

### Fixed

- Offline replay reads the Avro activity arguments, activity results, signal
  values, and completion output recorded by embedded PHP revision 2 exports.
  The reader verifies the original codec and compares the terminal result
  with the retained output.

## [0.8.0] - 2026-12-06

### Added

- A managed workflow can return an `ApplicationError` to record a terminal
  workflow failure with its type, message, retry decision and Avro details.
  Parents can resume after a failed child and run compensation. Offline
  replay verifies the classified outcome in ordinary and tracked histories.

## [0.7.0] - 2026-12-06

### Added

- Workflow, signal, and update callbacks can use `ctx.Logger()` to log with
  workflow run and task identity through the worker logger. The SDK suppresses
  historical replay records, including those from derived loggers.
- Managed workers report available workflow and activity slots at the Server's
  heartbeat interval. A long poll leaves its slot available until a claim arrives.

## [0.6.4] - 2026-12-06

### Added

- Go workers negotiate plain child workflow inputs when Native Server
  advertises support. Workers can use the recorded child input on workflow
  and query replay without opting into staged patches.

## [0.6.3] - 2026-12-06

### Fixed

- Live workers and offline replay can read the recorded terminal outcome of a
  plain child workflow on the turn that applies it. A history with this
  application requires a compatible reader. Native Server enables this
  producer only in its qualification fixture.

## [0.6.2] - 2026-12-06

### Fixed

- An in-process test that stops after workflow start returns its recorded
  history along with the error. The history is marked incomplete and keeps
  any recorded activity attempts for inspection.

## [0.6.1] - 2026-12-06

### Fixed

- `RunWorkflowInProcess` returns a portable history when a workflow returns a
  classified application error. Offline replay verifies the recorded failure
  type, message, retry decision, and details.

## [0.6.0] - 2026-12-06

### Added

- Offline replay can read historical `task_start_v1` condition waits. It uses
  the recorded resolution time after the predicate succeeds. Workflows ported
  to Go can use `worker.ReplayConditionBinding` to match a specific foreign
  predicate fingerprint and occurrence to its Go implementation.

### Fixed

- Offline replay accepts Native signal application markers for unit inputs
  and equivalent Avro result maps with different encoded key orders.

## [0.5.0] - 2026-12-05

### Added

- `worker.RunWorkflowInProcess` runs workflow tests with a typed result,
  activity fakes, virtual timers and a portable history for offline replay.

### Fixed

- Go binds a recorded SDK behavior flag activation to its workflow turn and
  reports unknown effective flags before invoking workflow code.

## [0.4.0] - 2026-12-05

### Added

- Workers can settle a workflow condition from a committed update when Native
  Server negotiates the capability. The worker records which update satisfied
  the condition before issuing the next durable command, and replay preserves
  that decision in ordinary and tracked histories.

## [0.3.1] - 2026-12-05

### Fixed

- The Go replayer preserves tracked workflow turns when a committed update
  settles a condition.

## [0.3.0] - 2026-12-05

### Added

- Workers can declare staged changes in `SupportedPatchIDs` and negotiate
  logical workflow turns with Native Server. Live workers and the offline
  replayer keep existing patch decisions, including unmarked historical calls.
- `workflow.CallChildWorkflow` starts a typed child and replays the recorded
  result or failure. The saga fixture exercises the compensation path and
  child continuation.
- Clients can send a signal with an explicit request key and resolve recorded
  external workflow results. Workers resolve external activity payloads when
  replaying history.

### Fixed

- A condition settled by an already committed update resumes at its recorded
  point during cold replay.

## [0.2.0] - 2026-12-03

### Added

- Workflows can catch terminal activity failures from recorded history, including their portable application error and decoded details.
- `workflow.CallActivityWithOptions` accepts per-call routing, deadlines, and retry policy, and returns recorded terminal timeouts as `ActivityError` with a timeout kind and no application error cause.

### Changed

- Workflow and activity types and aliases, signal, query and update names, task
  queues and worker IDs now trim surrounding characters the same way as the
  Server. Names that become empty are refused before sending. Workflow and
  command registration now accept names with surrounding whitespace when the
  trimmed name is valid.

## [0.1.1] - 2026-12-03

### Added

- Workers accept a 0–60 second per-poll timeout and can report confirmed registration with the advertised handler names.
- `client.SelectRun` reconnects a typed handle using a saved workflow ID and run ID.

### Fixed

- Explicit worker polls reserve five seconds for the response beyond the Server's wait. A registration callback panic triggers fenced cleanup.

## [0.1.0] - 2026-12-03

### Added

- Module `go.durable-workflow.com/sdk` as a pre-release prototype,
  supporting Go 1.26 and 1.27.
- Package `avro`: a hand-written, standard-library Avro `Value` codec with
  single-object framing. It reproduces the shared golden vectors and rejects
  the shared malformed frames byte for byte, and maps Go values to and from
  `Value` (see `docs/design/avro-value-mapping.md`). Typed nil `[]byte` values map
  to null. `time.Duration` requires explicit conversion.
- Typed references name workflows, activities, signals, queries, and updates.
- Package `worker` registers typed activities and refuses conflicting names or aliases.
- Package `worker` registers typed workflows and their signal, query, and update handlers.
- A workflow registration can include an authored replay revision that stays stable across equivalent builds.
- Go workers can register and release a fenced incarnation using Native worker protocol 1.20.
- Registered Go workers can execute a remote activity and record its fenced outcome.
- Go activity contexts observe server cancellation, and workers acknowledge a stopped callback under its original claim.
- Go workers renew an activity lease when the Server advertises support and retain the attempt's fixed execution deadline.
- Activity callbacks can report progress through a fenced heartbeat and observe the Server's stop response.
- Registered Go workers can cold-replay sequential timers and remote activities.
- Offline replay checks Native history exports using the live worker's command matcher.
- Workflows can continue as new with a fresh typed input on the same queue.
- Workflows can record the result of a side effect and reuse it during replay.
- Clients can signal a selected run. Workflows can wait for typed signal input.
- Clients can query a selected run. Workers serve typed queries against frozen history.
- Package `workflow` supplies replay-safe contexts with read-only query observations.
- Package `client` starts typed or named workflows and reads a selected run's result.
- The client can submit a typed update to a selected run and read its result using the retained update ID.
- A sequential Go worker can handle a typed update at a durable wait and reconstruct the recorded application during cold replay.
- The client and worker can share a structured logger for request diagnostics. Activity callbacks can add their task identity to logs.
- Worker task-failure logs carry the task identity and a typed failure code instead of the error text, which can quote payload values.
- A selected-run handle can request cooperative cancellation and return its admission receipt.
- `ApplicationError` maps wrapped activity errors to portable failure reports.
- The `workflowtest` module starts an isolated pinned dev server and exports selected-run history.

[Unreleased]: https://github.com/durable-workflow/sdk-go/compare/v1.26.0...HEAD
[1.26.0]: https://github.com/durable-workflow/sdk-go/compare/v1.25.0...v1.26.0
[analyzer 0.3.0]: https://github.com/durable-workflow/sdk-go/compare/analyzer/v0.2.0...analyzer/v0.3.0
[1.25.0]: https://github.com/durable-workflow/sdk-go/compare/v1.24.0...v1.25.0
[workflowtest 1.19.22]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.21...workflowtest/v1.19.22
[1.24.0]: https://github.com/durable-workflow/sdk-go/compare/v1.23.2...v1.24.0
[1.23.2]: https://github.com/durable-workflow/sdk-go/compare/v1.23.1...v1.23.2
[1.23.1]: https://github.com/durable-workflow/sdk-go/compare/v1.23.0...v1.23.1
[workflowtest 1.19.21]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.20...workflowtest/v1.19.21
[1.23.0]: https://github.com/durable-workflow/sdk-go/compare/v1.22.1...v1.23.0
[workflowtest 1.19.20]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.19...workflowtest/v1.19.20
[1.22.1]: https://github.com/durable-workflow/sdk-go/compare/v1.22.0...v1.22.1
[1.22.0]: https://github.com/durable-workflow/sdk-go/compare/v1.21.6...v1.22.0
[1.21.6]: https://github.com/durable-workflow/sdk-go/compare/v1.21.5...v1.21.6
[workflowtest 1.19.19]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.18...workflowtest/v1.19.19
[1.21.5]: https://github.com/durable-workflow/sdk-go/compare/v1.21.4...v1.21.5
[workflowtest 1.19.18]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.17...workflowtest/v1.19.18
[1.21.4]: https://github.com/durable-workflow/sdk-go/compare/v1.21.3...v1.21.4
[workflowtest 1.19.17]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.16...workflowtest/v1.19.17
[workflowtest 1.19.16]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.15...workflowtest/v1.19.16
[workflowtest 1.19.15]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.14...workflowtest/v1.19.15
[workflowtest 1.19.14]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.13...workflowtest/v1.19.14
[workflowtest 1.19.13]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.12...workflowtest/v1.19.13
[workflowtest 1.19.12]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.11...workflowtest/v1.19.12
[workflowtest 1.19.11]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.10...workflowtest/v1.19.11
[workflowtest 1.19.10]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.9...workflowtest/v1.19.10
[workflowtest 1.19.9]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.8...workflowtest/v1.19.9
[workflowtest 1.19.8]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.7...workflowtest/v1.19.8
[workflowtest 1.19.7]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.6...workflowtest/v1.19.7
[workflowtest 1.19.6]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.5...workflowtest/v1.19.6
[workflowtest 1.19.5]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.4...workflowtest/v1.19.5
[workflowtest 1.19.4]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.3...workflowtest/v1.19.4
[workflowtest 1.19.3]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.2...workflowtest/v1.19.3
[workflowtest 1.19.2]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.1...workflowtest/v1.19.2
[workflowtest 1.19.1]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.19.0...workflowtest/v1.19.1
[workflowtest 1.19.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.18.4...workflowtest/v1.19.0
[workflowtest 1.18.4]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.18.3...workflowtest/v1.18.4
[workflowtest 1.18.3]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.18.2...workflowtest/v1.18.3
[workflowtest 1.18.2]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.18.1...workflowtest/v1.18.2
[workflowtest 1.18.1]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.18.0...workflowtest/v1.18.1
[workflowtest 1.18.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.17.3...workflowtest/v1.18.0
[workflowtest 1.17.3]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.17.2...workflowtest/v1.17.3
[workflowtest 1.17.2]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.17.1...workflowtest/v1.17.2
[workflowtest 1.17.1]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.17.0...workflowtest/v1.17.1
[workflowtest 1.17.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.16.0...workflowtest/v1.17.0
[workflowtest 1.16.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.15.0...workflowtest/v1.16.0
[workflowtest 1.15.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.14.0...workflowtest/v1.15.0
[workflowtest 1.14.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.13.0...workflowtest/v1.14.0
[workflowtest 1.13.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.12.0...workflowtest/v1.13.0
[otel 0.4.0]: https://github.com/durable-workflow/sdk-go/compare/otel/v0.3.0...otel/v0.4.0
[workflowtest 1.12.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.11.0...workflowtest/v1.12.0
[workflowtest 1.11.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.10.0...workflowtest/v1.11.0
[workflowtest 1.10.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.9.0...workflowtest/v1.10.0
[workflowtest 1.9.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.8.0...workflowtest/v1.9.0
[workflowtest 1.8.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.7.0...workflowtest/v1.8.0
[workflowtest 1.7.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.6.0...workflowtest/v1.7.0
[workflowtest 1.6.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.5.0...workflowtest/v1.6.0
[workflowtest 1.5.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.4.0...workflowtest/v1.5.0
[workflowtest 1.4.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.3.0...workflowtest/v1.4.0
[workflowtest 1.3.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.2.0...workflowtest/v1.3.0
[workflowtest 1.2.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.1.0...workflowtest/v1.2.0
[workflowtest 1.1.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v1.0.0...workflowtest/v1.1.0
[1.21.3]: https://github.com/durable-workflow/sdk-go/compare/v1.21.2...v1.21.3
[1.21.2]: https://github.com/durable-workflow/sdk-go/compare/v1.21.1...v1.21.2
[1.21.1]: https://github.com/durable-workflow/sdk-go/compare/v1.21.0...v1.21.1
[1.21.0]: https://github.com/durable-workflow/sdk-go/compare/v1.20.1...v1.21.0
[1.20.1]: https://github.com/durable-workflow/sdk-go/compare/v1.20.0...v1.20.1
[1.20.0]: https://github.com/durable-workflow/sdk-go/compare/v1.19.0...v1.20.0
[1.19.0]: https://github.com/durable-workflow/sdk-go/compare/v1.18.0...v1.19.0
[1.18.0]: https://github.com/durable-workflow/sdk-go/compare/v1.17.1...v1.18.0
[1.17.1]: https://github.com/durable-workflow/sdk-go/compare/v1.17.0...v1.17.1
[1.17.0]: https://github.com/durable-workflow/sdk-go/compare/v1.16.1...v1.17.0
[1.16.1]: https://github.com/durable-workflow/sdk-go/compare/v1.16.0...v1.16.1
[1.16.0]: https://github.com/durable-workflow/sdk-go/compare/v1.15.0...v1.16.0
[1.15.0]: https://github.com/durable-workflow/sdk-go/compare/v1.14.1...v1.15.0
[1.14.1]: https://github.com/durable-workflow/sdk-go/compare/v1.14.0...v1.14.1
[1.14.0]: https://github.com/durable-workflow/sdk-go/compare/v1.13.0...v1.14.0
[1.13.0]: https://github.com/durable-workflow/sdk-go/compare/v1.12.0...v1.13.0
[1.12.0]: https://github.com/durable-workflow/sdk-go/compare/v1.11.0...v1.12.0
[1.11.0]: https://github.com/durable-workflow/sdk-go/compare/v1.10.0...v1.11.0
[1.10.0]: https://github.com/durable-workflow/sdk-go/compare/v1.9.0...v1.10.0
[1.9.0]: https://github.com/durable-workflow/sdk-go/compare/v1.8.0...v1.9.0
[1.8.0]: https://github.com/durable-workflow/sdk-go/compare/v1.7.0...v1.8.0
[1.7.0]: https://github.com/durable-workflow/sdk-go/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/durable-workflow/sdk-go/compare/v1.5.0...v1.6.0
[1.5.0]: https://github.com/durable-workflow/sdk-go/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/durable-workflow/sdk-go/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/durable-workflow/sdk-go/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/durable-workflow/sdk-go/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/durable-workflow/sdk-go/compare/v1.0.0...v1.1.0
[Laravel Go integration 0.14.0]: https://github.com/durable-workflow/sdk-go/compare/integrations/laravel/v0.13.1...integrations/laravel/v0.14.0
[Laravel Go integration 0.13.1]: https://github.com/durable-workflow/sdk-go/compare/integrations/laravel/v0.13.0...integrations/laravel/v0.13.1
[Laravel Go integration 0.13.0]: https://github.com/durable-workflow/sdk-go/compare/integrations/laravel/v0.12.0...integrations/laravel/v0.13.0
[workflowtest 1.0.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v0.4.0...workflowtest/v1.0.0
[payloadcrypto 0.3.0]: https://github.com/durable-workflow/sdk-go/compare/payloadcrypto/v0.2.0...payloadcrypto/v0.3.0
[otel 0.3.0]: https://github.com/durable-workflow/sdk-go/compare/otel/v0.2.0...otel/v0.3.0
[workflowtest 0.4.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v0.3.1...workflowtest/v0.4.0
[1.0.0]: https://github.com/durable-workflow/sdk-go/compare/v0.35.0...v1.0.0
[1.0.0-rc.1]: https://github.com/durable-workflow/sdk-go/compare/v0.35.0...v1.0.0-rc.1
[Laravel Go integration 0.12.0]: https://github.com/durable-workflow/sdk-go/compare/integrations/laravel/v0.11.0...integrations/laravel/v0.12.0
[workflowtest 0.3.1]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v0.3.0...workflowtest/v0.3.1
[workflowtest 0.3.0]: https://github.com/durable-workflow/sdk-go/compare/workflowtest/v0.2.0...workflowtest/v0.3.0
[payloadcrypto 0.2.0]: https://github.com/durable-workflow/sdk-go/compare/payloadcrypto/v0.1.0...payloadcrypto/v0.2.0
[otel 0.2.0]: https://github.com/durable-workflow/sdk-go/compare/otel/v0.1.0...otel/v0.2.0
[analyzer 0.2.0]: https://github.com/durable-workflow/sdk-go/compare/analyzer/v0.1.0...analyzer/v0.2.0
[0.35.0]: https://github.com/durable-workflow/sdk-go/compare/v0.34.0...v0.35.0
[Laravel Go integration 0.11.0]: https://github.com/durable-workflow/sdk-go/compare/integrations/laravel/v0.10.0...integrations/laravel/v0.11.0
[0.34.0]: https://github.com/durable-workflow/sdk-go/compare/v0.33.1...v0.34.0
[0.33.1]: https://github.com/durable-workflow/sdk-go/compare/v0.33.0...v0.33.1
[Laravel Go integration 0.10.0]: https://github.com/durable-workflow/sdk-go/compare/integrations/laravel/v0.9.0...integrations/laravel/v0.10.0
[0.33.0]: https://github.com/durable-workflow/sdk-go/compare/v0.32.0...v0.33.0
[0.32.0]: https://github.com/durable-workflow/sdk-go/compare/v0.31.0...v0.32.0
[0.31.0]: https://github.com/durable-workflow/sdk-go/compare/v0.30.0...v0.31.0
[0.30.0]: https://github.com/durable-workflow/sdk-go/compare/v0.29.0...v0.30.0
[0.29.0]: https://github.com/durable-workflow/sdk-go/compare/v0.28.0...v0.29.0
[0.28.0]: https://github.com/durable-workflow/sdk-go/compare/v0.27.0...v0.28.0
[0.27.0]: https://github.com/durable-workflow/sdk-go/compare/v0.26.0...v0.27.0
[0.26.0]: https://github.com/durable-workflow/sdk-go/compare/v0.25.0...v0.26.0
[0.25.0]: https://github.com/durable-workflow/sdk-go/compare/v0.24.0...v0.25.0
[0.24.0]: https://github.com/durable-workflow/sdk-go/compare/v0.23.0...v0.24.0
[0.23.0]: https://github.com/durable-workflow/sdk-go/compare/v0.22.0...v0.23.0
[0.22.0]: https://github.com/durable-workflow/sdk-go/compare/v0.21.0...v0.22.0
[0.21.0]: https://github.com/durable-workflow/sdk-go/compare/v0.20.0...v0.21.0
[0.20.0]: https://github.com/durable-workflow/sdk-go/compare/v0.19.0...v0.20.0
[0.19.0]: https://github.com/durable-workflow/sdk-go/compare/v0.18.0...v0.19.0
[0.18.0]: https://github.com/durable-workflow/sdk-go/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/durable-workflow/sdk-go/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/durable-workflow/sdk-go/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/durable-workflow/sdk-go/compare/v0.14.1...v0.15.0
[0.14.1]: https://github.com/durable-workflow/sdk-go/compare/v0.14.0...v0.14.1
[0.14.0]: https://github.com/durable-workflow/sdk-go/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/durable-workflow/sdk-go/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/durable-workflow/sdk-go/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/durable-workflow/sdk-go/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/durable-workflow/sdk-go/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/durable-workflow/sdk-go/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/durable-workflow/sdk-go/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/durable-workflow/sdk-go/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/durable-workflow/sdk-go/compare/v0.6.4...v0.7.0
[0.6.4]: https://github.com/durable-workflow/sdk-go/compare/v0.6.3...v0.6.4
[0.6.3]: https://github.com/durable-workflow/sdk-go/compare/v0.6.2...v0.6.3
[0.6.2]: https://github.com/durable-workflow/sdk-go/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/durable-workflow/sdk-go/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/durable-workflow/sdk-go/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/durable-workflow/sdk-go/releases/tag/v0.5.0
[0.4.0]: https://github.com/durable-workflow/sdk-go/releases/tag/v0.4.0
[0.3.1]: https://github.com/durable-workflow/sdk-go/releases/tag/v0.3.1
[0.3.0]: https://github.com/durable-workflow/sdk-go/releases/tag/v0.3.0
[0.2.0]: https://github.com/durable-workflow/sdk-go/releases/tag/v0.2.0
[0.1.1]: https://github.com/durable-workflow/sdk-go/releases/tag/v0.1.1
[0.1.0]: https://github.com/durable-workflow/sdk-go/releases/tag/v0.1.0
