# Replay-safe clock, version 1

Cross-SDK conformance case for [issue 215](https://github.com/durable-workflow/.github/issues/215).
The same history and the same `replay_clock` carrier
([`WorkerReplayClock` v1](https://github.com/durable-workflow/server/blob/main/docs/contracts/worker-replay-entry-clock.md))
must give the same replay-safe clock values in every binding:

| Binding | Clock | Replayed through |
| --- | --- | --- |
| `python` | `ctx.replay_now()` | `durable_workflow.testing.replay_history(..., replay_clock_entry=...)` |
| `rust` | `WorkflowContext::replay_now()` | `WorkflowHistory::replay_clock(...)` and `WorkflowEnvironment::replay` |
| `php` | `WorkflowContext::replayNow()` | `WorkerTestHarness::runWorkflow(..., task: ['replay_clock' => ...])` |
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
uses the selection history shared by the Python, Rust, PHP SDK and Workflow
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
worker-protocol runner's versioned clock reports a signal wait as unavailable
on both paths, and its legacy `Workflow::now()` moves to the `SignalApplied`
time; `binding_overrides` pins both.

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
- `--case` selects the conformance vector suite (`scalar` default, `grouped-child`, `mixed-group`, `selection`, `condition`, or `signal`).
- `--only` selects bindings.
- Each container runs as the invoking user with a private `--tmpfs /scratch` (mode 0700) holding the venv, source copy, `HOME`, `CARGO_HOME` and `COMPOSER_HOME`.
- A binding whose container fails or prints no observations is recorded as `"status": "error"` and the other bindings still run.
- The exit status is non-zero on any mismatch or error.
- `--container-prefix` sets the container name prefix (default `dw-replay-clock`).
- `requires_newer_than` names the last release of each binding that lacks the entry carrier. A release at or below it is reported as `not_yet_released` rather than failed, so the case can be run before the release round.

`--source BINDING=PATH` replays an unreleased checkout. It is for development only and is not release evidence.

Record the exact tuple and the per-binding `result.json` statuses on the release issue. `not_yet_released` is not a pass.
