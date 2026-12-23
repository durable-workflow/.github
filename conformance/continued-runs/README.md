# Runs that go on after an upgrade

A running workflow has to survive the step from one release to the next. These histories hold what
is hard to continue. Each one was recorded on the Server release before the current one, and stops
in the middle of the run. Every SDK must continue all of them.

| File | Recorded with | What is hard |
| --- | --- | --- |
| [`scope-after-signal.json`](scope-after-signal.json) | Server 3.76.0, TypeScript SDK 0.6.2 | The scope stands before the signal that led to it. |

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

## Keep it up to date

Each SDK has a copy of the file and replays it in its own tests. Remove a history here and in the
SDKs once the Server that recorded it is older than the previous release.
