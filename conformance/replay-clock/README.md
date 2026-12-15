# Replay-safe clock, version 1

Cross-SDK conformance case for [issue 215](https://github.com/durable-workflow/.github/issues/215).
The same history and the same `replay_clock` carrier
([`WorkerReplayClock` v1](https://github.com/durable-workflow/server/blob/main/docs/contracts/worker-replay-entry-clock.md))
must give the same replay-safe clock values in every binding:

| Binding | Clock | Replayed through |
| --- | --- | --- |
| `php` | `WorkflowContext::replayNow()` | `WorkerTestHarness::runWorkflow(..., task: ['replay_clock' => ...])` |
| `python` | `ctx.replay_now()` | `durable_workflow.testing.replay_history(..., replay_clock_entry=...)` |
| `rust` | `WorkflowContext::replay_now()` | `WorkflowHistory::replay_clock(...)` and `WorkflowEnvironment::replay` |
| `embedded-worker-protocol` | `Workflow::now()` for entry and scalar reads, `WorkflowFiberContext::replayClockV1()` for grouped reads | `WorkflowFiberRunner::forClass(..., replayClock: ...)` |

[`vectors-v1.json`](vectors-v1.json) holds:
- one history containing a start, an activity and two durable timers. Its `WorkflowStarted` insertion time differs from the run's start;
- the cases;
- the expected observations.

[`vectors-grouped-child-v1.json`](vectors-grouped-child-v1.json) (`--case grouped-child`) holds:
- one shared grouped-child completion history with two ordinary parallel child groups (`parallel-children:1:2` and `parallel-children:3:2`):
  - the first group completes with distinct millisecond timestamps in reversed physical order (`2026-11-01T00:00:04.250000Z` and `2026-11-01T00:00:02.100000Z`), expecting the latest member (`2026-11-01T00:00:04.250000Z`);
  - the second group completes in reversed physical order with a canonical-millisecond tie (`2026-11-01T00:00:06.123400Z` for member 1, `2026-11-01T00:00:06.123100Z` for member 0), expecting the first authored member with its full recorded precision (`2026-11-01T00:00:06.123100Z`) and `1873100` elapsed microseconds between groups;
- `carrier` and `no-carrier` cases.

[`vectors-mixed-group-v1.json`](vectors-mixed-group-v1.json) (`--case mixed-group`)
uses the recorded Activity/Timer group also used by the Rust and Workflow replay
corpora. Both terminal instants share the same canonical millisecond. The
portable clock returns the first authored member's full instant
(`2026-01-01T00:00:05.123100Z`) on both reads. The embedded worker-protocol runner
also reports the legacy `Workflow::now()` value (`2026-01-01T00:00:05.123400Z`).

[`vectors-selection-v1.json`](vectors-selection-v1.json) (`--case selection`)
uses the selection history shared by the PHP SDK, Python, Rust and Workflow
replay corpora. Two activities race in a durable selection. The first one
completes, its `SelectionResolved` decision is recorded at
`2026-11-01T00:00:04.123456Z`, and the losing activity completes later at
`2026-11-01T00:00:05.000000Z`. Every binding must return winner `first` and the
decision's full-precision time on both reads after `select()`, not the losing
member's later time. The embedded worker-protocol runner reports the same value
for its legacy `Workflow::now()`. The vector adds a recorded result to both
`ActivityCompleted` events, because the Rust offline history builder refuses a
missing result.

[`vectors-condition-v1.json`](vectors-condition-v1.json) (`--case condition`)
follows the same selection prefix with five scalar condition waits. It pins the
[decision on issue 215](https://github.com/durable-workflow/.github/issues/215).
An external worker's Server records `ConditionWaitSatisfied` only when the
resuming workflow task completes, after the code that follows the wait has run,
so no binding can read that time on the first execution:

- a satisfied wait keeps the previous value (`2026-11-01T00:00:04.123456Z`),
  although its resolution is recorded at `…06.654321Z`;
- a Native timeout recorded only as a condition-timeout `TimerFired` reads that
  fire (`…11.812345Z`);
- a Core timeout whose `ConditionWaitTimedOut` carries the fire's instant reads
  it (`…16.250000Z`);
- a timeout whose `ConditionWaitTimedOut` was recorded at another instant
  (`…21.475000Z`, fire `…21.400000Z`) keeps the previous value (`…16.250000Z`);
- a second satisfied wait keeps that value.

The embedded worker-protocol runner reports its versioned clock for these
reads. Its legacy `Workflow::now()` values stay as before and are pinned in
`binding_overrides`; that clock moves to each resolution's recorded time. The
Rust runner adds its own occurrence IDs and predicate identity to the wait rows
(`binding_identity`), because Rust validates both exactly. Times and order stay
shared.

[`vectors-signal-v1.json`](vectors-signal-v1.json) (`--case signal`) follows
the same selection prefix with two durable signal waits. The Server writes each
`SignalApplied` (`…06.654321Z`, `…07.250000Z`) when the resuming workflow task
completes, after the code that follows the wait has run. Rust therefore keeps
the previous value (`…04.123456Z`) after each satisfied signal wait, on the first
execution and on replay. The case lists its `bindings`: the Python and PHP SDKs
have no durable signal-wait primitive (their signals feed condition waits, which
`--case condition` covers) and are reported as `not_applicable`. The embedded
worker-protocol runner's versioned clock also keeps the previous value; its
legacy `Workflow::now()` moves to the `SignalApplied` time, which
`binding_overrides` pins.

[`vectors-condition-resolution-v1.json`](vectors-condition-resolution-v1.json)
(`--case condition-resolution`) covers the
[condition wait resolution clock](https://github.com/durable-workflow/server/blob/main/docs/contracts/condition-wait-resolution-clock.md)
(`condition_wait_resolution_clock` v1) for
[issue 525](https://github.com/durable-workflow/.github/issues/525). A marked
wait carries `condition_wait_resolution_clock_policy: "task_start_v1"` on its
opening. When its `ConditionWaitSatisfied` carries a valid v1 object, the read
after the wait is that object's `resolved_at`. Without the object, the read
keeps the previous value. Invalid evidence makes the clock unavailable.

Replay requires resolution-clock support when a `ConditionWaitOpened` carries
a resolution-clock policy (currently `task_start_v1`) or a
`ConditionWaitSatisfied` carries the `condition_wait_resolution_clock` field
with a non-null value, including when the opening has no policy. A v1 Server's
routing fence normally reserves these tasks for capable workers. On pre-v1
Servers, in mixed fleets, and during offline replay, a worker without clock
support falls back to refusing before invoking workflow code.
On a live task, it reports `condition_wait_resolution_clock_unsupported` in
`failure.reason` under the original task fence and sets `failure.sequence` to
that event's history sequence. The refusal leaves the run open for a
compatible worker. Offline replay reports the compatibility failure at the
same history sequence.

Each case names the workflow it replays and the bindings that can author it.
The shared histories carry `condition_wait_occurrence_ordinal` in place of an
occurrence ID. Each runner writes its own `<occurrence_prefix><ordinal>` from
`binding_identity`, and Rust adds its predicate fingerprint. The recorded cases
are:

| Case | Workflow | History | Read after the wait |
| --- | --- | --- | --- |
| `marked-signal` | `signal` | Native export: a signal satisfies the marked wait | `resolved_at` |
| `false-wake` | `signal` | Native export: a `noise` signal leaves the predicate false, then `approve` | the `approve` task's `resolved_at` |
| `timed-false-wake` | `timed-signal` | The same false wake on a wait with a 600-second timeout | the `approve` task's `resolved_at` |
| `fired-then-live` | `fired-then-live` | Native export: a marked wait times out, then a second marked wait is satisfied | the fire's time, then the live wait's `resolved_at` |
| `bare-confirmation` | `bare` | Native export: the wake has no new commands while a selection's loser timer runs | `resolved_at` |
| `ordered-update` | `ordered-update` | Native export: an update resolves a receipt-ordered marked wait | `resolved_at` |
| `legacy-unmarked` | `signal` | `marked-signal` without the policy or the clock | the previous value |
| `timer-task-confirms` | `bare` | The loser timer's task runs past the wait first and confirms it with no clock; a later signal records nothing | the previous value |
| `invalid-schema`, `invalid-instant` | `signal` | `marked-signal` with an unknown schema version, or a `resolved_at` that is not canonical | unavailable (`null`) |
| `timer-pass` (Rust) | `timer-pass` | Native export: a timer in a concurrent branch passes the marked wait, which confirms with no clock; a later signal records nothing | the timer's fire, which the wait keeps |

The embedded worker-protocol runner settles each wait from its recorded
outcome, and its versioned clock covers groups, selections and condition
waits. After a scalar activity, its read before the wait is `null`, and a wait
without a v1 clock keeps that `null`. `binding_overrides` pins those reads.
`ordered-update` is Native's receipt-ordered resolution, so it runs on the
three service SDKs only.

The case also has live scenarios (`--live`). `run.py` starts a disposable
Native Server, using SQLite in tmpfs, for each `native_profile`. The `ordered`
profile sets `DW_ORDERED_CONDITION_WAIT_AUTHORING=1`. Each runner container
joins the Server's network namespace, so no port is published. For each
scenario the runner does the following:

1. A first Worker starts the run and stops once every scenario wait is open.
2. The scenario's signals or update are sent.
3. A fresh replacement Worker takes the resuming task and runs past the wait.
   It persists its first-execution read through the echo activity. The echo
   runs on a separate activity queue whose worker is stopped, so the
   replacement stops while the echo is still scheduled.
4. A cold Worker and a new activity worker replay the passed wait and complete
   the run. The run's result holds the cold replacement's read.
5. The runner replays the exported history offline with the same workflow code.

`run.py` checks every live result against the run's own export. The first
execution's read, the cold replacement's read and the offline replay must all
equal the value the recorded `ConditionWaitSatisfied` implies. The check also
covers the contract evidence for each scenario:

| Scenario | Profile | Checked in the export |
| --- | --- | --- |
| `marked-signal` | default | The opening is marked; `resolved_at` lies between the approving `SignalReceived` and `ConditionWaitSatisfied` |
| `false-wake`, `timed-false-wake` | default | The false wake records no satisfaction. If the SDK reopens the wait instead of settling the signal with no commands, the reopen keeps the occurrence, key and fingerprint, and a timed reopen reports `timeout_seconds` from 0 through the original. `result.json` records which path the SDK took |
| `fired-then-live` | default | The fired wait reads its condition-timeout fire. The live wait still gets a candidate because a fired wait no longer counts as open |
| `bare-confirmation` | default | The satisfaction, with its clock, precedes the loser timer's fire |
| `timer-pass` (Rust) | default | A timer in a concurrent branch passes the wait. The satisfaction has no clock, and the later approving signal records no second satisfaction |
| `two-waits` (Rust) | default | With two marked waits open, the first satisfaction has no clock. The wait left open alone then gets its candidate |
| `ordered-update` | ordered | The opening is `durable_receipt_order`, and the update's resolution carries the clock |

Python authors durable steps only from `run()`, and the PHP SDK has no
concurrent workflow branch. Neither can author `timer-pass` or `two-waits`,
so those scenarios run on Rust only.

### Artifact tuple

[`condition-resolution-artifacts.json`](condition-resolution-artifacts.json)
pins the Native Server and each binding. `--artifacts` checks out each pinned
commit and builds Native from its `Dockerfile.native`:

```sh
python3 conformance/replay-clock/run.py --case condition-resolution \
  --artifacts conformance/replay-clock/condition-resolution-artifacts.json
python3 conformance/replay-clock/run.py --case condition-resolution --live \
  --only python,rust,php \
  --artifacts conformance/replay-clock/condition-resolution-artifacts.json
```

An entry that has not published yet pins a reviewed source commit, and its
results are source evidence only. To switch an entry
to its published artifact, replace it with `{"version": "X.Y.Z"}`. For Native,
use `{"image": "ghcr.io/durable-workflow/server@sha256:..."}`. The
[workflow](../../.github/workflows/replay-clock-condition-resolution.yml) runs
whatever the file pins.

The scalar and grouped-child cases read the clock at entry (twice) and after each durable step (twice after each child group in `grouped-child`). Times are UTC RFC 3339 with six fractional digits and `Z`, and an unavailable read is `null`. The orchestrator computes the elapsed time between the two durable steps from the observed values.

## What the cases pin

- `carrier` initializes the clock from the run's canonical `started_at`. After the activity, the workflow repeats a two-second durable timer until its replay clock reaches the deadline. The first timer fires before the deadline and the second crosses it. The workflow reports both recorded instants, the elapsed time from the activity, and whether repeated reads stayed equal at each step.
- `no-carrier`: without a carrier the service SDKs report entry as unavailable, and later reads are unchanged.
- `carrier-for-another-run`, `carrier-low-precision` and `redrive-source-on-ordinary-history`: an unproved carrier is absent. No other time is substituted. The Rust offline history builder refuses the other-run and low-precision carriers up front, and the runner replays those cases without a carrier. It accepts the redrive-source carrier, and replay then leaves entry unavailable because the history is ordinary.

The embedded engine itself reads the run row's `started_at`, the column the carrier is built from, so its entry already equals the carrier.

`embedded-worker-protocol` covers `WorkflowFiberRunner`, the runner used by external PHP workers. It keeps the `WorkflowStarted` time when it gets no proved carrier, so runs already in flight replay unchanged. `binding_overrides` records that difference.

For `grouped-child`, the same runner checks the versioned group context and records the legacy `Workflow::now()` instant separately. The versioned context returns the first authored member on the canonical millisecond tie. The legacy clock continues to return the raw latest timestamp. Releases without the group context report `null` for the grouped reads and fail the case.

Applications should still order emitted events by stream offset, outbox sequence or a workflow-local counter rather than by timestamp.

## Run against published releases

The runner needs Python 3, Docker and network access to PyPI, crates.io and Packagist. Set each exact version from the selected release tuple:

```sh
DW_PYTHON_SDK_VERSION=... DW_RUST_SDK_VERSION=... \
DW_PHP_SDK_VERSION=... DW_WORKFLOW_PHP_VERSION=... \
python3 conformance/replay-clock/run.py --result-dir "$(mktemp -d)"
```

What the runner does:
- It installs each release in a throwaway `--rm` container (`python:3.12-slim`, `rust:1.86.0`, `composer:2.10.3` and `php:8.4-cli`), runs the binding's runner and compares every observation with the vectors.
- `--case` selects the conformance vector suite (`scalar` default, `grouped-child`, `mixed-group`, `selection`, `condition`, `signal`, or `condition-resolution`).
- `--live` runs the `condition-resolution` live scenarios against `--native-image` (or `$DW_NATIVE_IMAGE`, or the `native` entry of `--artifacts`).
- `--only` selects bindings.
- Each container runs as the invoking user with a private `--tmpfs /scratch` (mode 0700) holding the venv, source copy, `HOME`, `CARGO_HOME` and `COMPOSER_HOME`.
- A binding whose container fails or prints no observations is recorded as `"status": "error"` and the other bindings still run.
- The exit status is non-zero on any mismatch or error.
- `--container-prefix` sets the container name prefix (default `dw-replay-clock`).
- `requires_newer_than` names the last release of each binding that lacks the entry carrier. A release at or below it is reported as `not_yet_released` rather than failed, so the case can be run before the release round.

`--source BINDING=PATH` replays an unreleased checkout. It is for development only and is not release evidence.

Record the exact tuple and the per-binding `result.json` statuses on the release issue. `not_yet_released` is not a pass.
