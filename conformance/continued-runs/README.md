# Runs that go on after an upgrade

A running workflow has to survive the step from one release to the next. These histories hold what
is hard to continue. Each one was recorded on the Server release before the current one, and stops
in the middle of the run. Every SDK must continue all of them.

| File | Recorded with | What is hard |
| --- | --- | --- |
| [`scope-after-signal.json`](scope-after-signal.json) | Server 3.76.0, TypeScript SDK 0.6.2 | The scope stands before the signal that led to it. |
| [`changed-options.json`](changed-options.json) | Server 3.76.0, Go SDK 1.26.1 | The workflow's code now has other options for every step. |

Each file is what `GET /api/workflows/{workflow}/runs/{run}/history/export` returned.

## `scope-after-signal`

The workflow `shared.scope-after-signal` has no argument. It

1. waits for the signal `go`,
2. opens a cancellation scope,
3. waits in that scope for a timer of 5 seconds, and
4. returns `"done"`.

The worker was stopped while the timer ran. Then the timer fired.

| Event | Type | Workflow sequence |
| --- | --- | --- |
| 1 | `StartAccepted` | |
| 2 | `WorkflowStarted` | |
| 3 | `SignalWaitOpened` | 1 |
| 4 | `SignalReceived` | |
| 5 | `CancellationScopeOpened` | 2 |
| 6 | `MessageCursorAdvanced` | |
| 7 | `SignalApplied` | 1 |
| 8 | `TimerScheduled` | 3 |
| 9 | `TimerFired` | 3 |

Up to Server 3.76.0, a scope is recorded when the worker opens it, and a signal when the task that
handled it completes. From 3.77.0 on, the signal is recorded when the task is handed out, so it always
stands first.

**An SDK passes if**

- it replays events 1 to 8, waits, and sends no command, and
- it replays all 9 events and completes the workflow with `"done"`.

The PHP SDK leaves this case out. It has no wait for a signal, only conditions that read signals, so
its runs never have this history.

## What has to match when the code has changed

People change a workflow's code while runs are open. On replay, **the type and the order of the
steps have to match the history. Options don't:** for a step that is already in the history, the
recorded ones apply, and the new ones apply from the next step on.

| Step | Has to match | Is an option |
| --- | --- | --- |
| Activity, local activity | Name and [arguments](../argument-comparison/README.md) | Task queue, timeouts, retry policy, cancellation policy, worker session |
| Child workflow | Type, arguments, and its own workflow ID if it has one | Task queue, timeouts, retry policy, cancellation policy, parent close policy |
| Timer | | Duration |
| Signal wait | Signal name | |
| Condition | Key and version of the condition | Time limit |
| Cancellation scope | The scope around it | Whether it is shielded |
| Group | Its members, and whether it waits for all of them or ends at the first failure | What a failure does to the other members |
| Race | Its members | |

Three things look like options and still have to match:

- **A child's own workflow ID.** The workflow may signal the child by this ID later. With another ID,
  it would reach nobody.
- **The version of a condition.** People change it to say that this is another condition.
- **Waiting for all members, or ending at the first failure.** The history of a group that ended
  early may lack the other results.

The recorded option also decides everything that follows: what a cancellation does to the activity,
when a condition's time is up, and which cancellation reaches a scope.

The price of the rule: replay doesn't notice two timers that have changed places, or two calls of the
same activity with equal arguments.

## `changed-options`

The workflow `shared.changed-options` has no argument. It takes these steps and returns `"done"`.

| Workflow sequence | Step | Recorded options | Options in the test |
| --- | --- | --- | --- |
| 1 | Activity `shared.changed-options-activity`, argument `{"n": 1}` | Queue `shared-options`, start to close 30 s, schedule to close 60 s, 2 attempts after 1 s, cancellation `wait_cancellation_completed` | Queue `another-queue`, 31 s, 120 s, 5 attempts after 1 s, `abandon` |
| 2 | Child workflow `shared.changed-options-child`, argument `{"n": 2}` | Queue `shared-options`, run timeout 200 s, parent close `terminate`, cancellation `try_cancel` | Queue `another-queue`, 300 s, `abandon`, `abandon` |
| 3 | Timer | 2 s | 1 hour |
| 4 | Cancellation scope | Shielded | Not shielded |
| 5 | Timer in this scope | 2 s | 1 hour |

**An SDK passes if**, with the options in the last column,

- it replays all 14 events and completes the workflow with `"done"`, and
- it replays the first 3, 6, 9 and 12 events, where a step is still open, waits, and sends no command.

Conditions, races and groups aren't in this file, because each SDK names its conditions in its own
way. Test their options in your SDK. If your SDK doesn't have one of the options, leave it out.

## Keep it up to date

Each SDK has a copy of the file and replays it in its own tests. Remove a history here and in the
SDKs once the Server that recorded it is older than the previous release.
