# Published SDK durable timers

Run Go, PHP, Python, Rust and TypeScript timer workflows against the published Server with:

```bash
while IFS= read -r assignment; do export "$assignment"; done \
  < <(scripts/resolve-current-artifacts.sh)
SDK_TIMERS_COMPOSE_PROJECT_NAME=conformance-sdk-timers scripts/sdk-timers.sh
```

Run it from `conformance/polyglot` with Docker Compose and Node.js. The
checked-in artifact tuple selects exact published packages and images. The
experiment builds workers from those packages, starts a disposable MySQL and native
Server stack, and checks fifty-nine originals: seven for Go, twelve each for
PHP, Rust and TypeScript, and sixteen for Python. The shared cases cover:

- Normal completion after the original 30-second deadline, with exactly one
  scheduled timer, matching fire and completed result.
- Three concurrent timers in one original workflow, authored in the order
  60, 30 and 45 seconds through each SDK's ordinary parallel barrier. All
  three must be scheduled before the first fire, retain distinct original
  identities and deadlines, never fire early, and resolve before the one
  workflow completion. Scheduled and fired members must retain the same
  three-member all/parallel barrier. The runner records actual firing order without
  requiring a separate parent resume for every member of the barrier.
- Worker `SIGKILL` while waiting, with either one timer or the three-member
  concurrent group. Every original timer must fire while all SDK workers are
  absent, then cold replay in replacement processes must complete once without
  rescheduling or changing any member or barrier metadata.
- Native Server restart (timers fire in-process) across the deadline for both single timers and
  the concurrent group. The group case keeps them stopped for 62 seconds,
  crossing all three original deadlines. Every fire must follow restart and
  preserve the original timer and run identities before one completion.
- Cooperative cancellation while waiting, duplicate requests preserving the
  original request identity and cleanup deadline, one delivered cancellation
  and cancelled timer, and no fire or completion after the timer's original
  due time has passed. Repeat for the concurrent group, requiring all three
  matching cancellations and no fire or completion beyond its last original
  deadline.
- Replace compatible business helpers in fresh worker processes,
  with both one timer and the concurrent group pending. Revision one records
  version `1` for `sample-timer-application`. Revision two accepts that
  original decision while adding a new version `2` branch. The old runs must
  finish once on revision two with their original complete history prefix,
  version marker, timer identities/deadlines and result branch unchanged.
- Start fresh single/concurrent runs on revision two. They must record version
  `2`, use 45 seconds or `[75, 45, 60]`, and finish with that new branch.

Both authored helper implementations ship in the scenario workers. The command
selects the helper before each worker starts and uses `SIGKILL` plus replacement
processes between revisions. Their registered wrappers remain the same, including
Python's worker-advertised class fingerprints. The version marker protects the
original commands while the new helper executes the retained branch. This uses
one published SDK tuple; worker-build routing and the step to a new Server
require separate qualification.

Python additionally runs four class-identity cases: single/concurrent originals
and fresh replacements. The original records its worker-sourced definition
fingerprint. A genuinely different class must refuse it after every original
timer fires, with no history beyond those fires. The Server tries the refused
task again by itself, so a cold process using the original class must then
complete the same original with revision one and without a repair, while fresh runs use the new class and
version-two branch. This qualifies refusal and safe original-class restoration;
it does not authorize adopting an incompatible class into an existing run.

Before each replacement, stop the experiment's worker processes and retire only
their captured registration identities. Retirement must recover zero leased
tasks. The command waits for the actual replacement roster before admitting a
new original, avoiding admission against the preceding definition. Other
namespaces and queues are excluded. Replacements use new worker identities;
the existing interruption cases retain their normal IDs.

Qualification outcomes and remaining SDK coverage are recorded in
[the SDK coverage audit](https://github.com/durable-workflow/.github/issues/122).
The two Python class revisions advertise different definition fingerprints. Those cases
require one worker-sourced fingerprint in the original `WorkflowStarted` event;
an unbound run cannot qualify the definition fence. Server requires that recorded
definition for task delivery. A passing version-marker replay alone does not
establish compatible class deployment. The original definition and history stay
intact through refusal and restoration.
Revision one already records its version marker. Introducing versioning into
an unversioned history uses the separate command below.

The new concurrent interruption/cancellation cases use a 90-second observation
window for absent-worker firing and cancelled-history checks, and the existing
120-second result timeout. The single-timer cases keep their original windows.
Observation does not renew timer deadlines or the cancellation cleanup deadline.

### Go cases

Go runs seven of the shared cases with the SDK pinned in `go_worker/go.mod`:
completion, the concurrent group, worker SIGKILL and Server restart for both
the single timer and the concurrent group, and single-timer cooperative
cancellation. `polyglot.go.timer` calls `workflow.Sleep`, and
`polyglot.go.concurrent-timers` waits on three `workflow.PrepareTimer` futures
with `workflow.All`, authored in the order 60, 30 and 45 seconds. A Go workflow
handler takes one input struct, so the runner starts both with one
`{"request": <workflow ID>}` record. A cancelled `workflow.Sleep` returns
`*workflow.CancellationError`, and returning it closes the run as cancelled.

The remaining cases are not applicable to Go:

| Case | Why Go is not applicable |
| --- | --- |
| Concurrent-group cancellation | A Go parallel group cannot receive cooperative cancellation delivery (`workflow.Parallel` and `workflow.All`). |
| Application upgrade, version introduction and Server/application upgrade | Go's `workflow.Patched` records a patched-or-legacy decision. It has no numbered version or supported range for `sample-timer-application` versions 1 and 2. |
| Class replacement | This is a Python definition-fingerprint case. |

### TypeScript cases

TypeScript runs all eight shared interruption and cancellation cases and the
four application-upgrade cases with the SDK pinned in
`typescript_worker/package.json`. `polyglot.typescript.timer` awaits
`ctx.sleep`, and `polyglot.typescript.concurrent-timers` awaits three sleeps
with `ctx.all`, authored in the order 60, 30 and 45 seconds. A cancelled sleep
or group throws `CancelledError`, and letting it escape closes the run as
cancelled. The upgrade workflows call `ctx.getVersion` with
`sample-timer-application` and the range 1..1 in revision one, 1..2 in revision
two. The TypeScript worker is replaced with the others, including during the
Python class cases.

The remaining cases are not applicable to TypeScript:

| Case | Why TypeScript is not applicable |
| --- | --- |
| Class replacement | This is a Python definition-fingerprint case. |
| Version introduction and Server/application upgrades | These separate commands select PHP, Python and Rust only. |

Every start also checks the public API's `waiting` status. The Python SDK is the
observer and control client. Go, PHP, Python, Rust and TypeScript author and execute their own
timer workflows. Timers have no remote activity or cross-language timer-worker
direction to multiply into a workflow/activity matrix.

The long-running Rust workflow worker uses
`recover_transient_outages(true)` to remain alive during the Server
restart with capped retry backoff. Its startup and permanent errors still require
operator attention or a process supervisor.

The runner prints the exact tuple, Server digest, timestamps, per-language
results and persisted timer events. Record the command, runner commit,
UTC interval and fifty-nine scenario outcomes in the owning GitHub issue. Its exit
trap removes the isolated Compose stack, volumes and task worker images on
success or failure. Shared published base images are preserved.
If interrupted externally, repeat the removal with the same project name:

```bash
COMPOSE_PROJECT_NAME=conformance-sdk-timers COMPOSE_PROFILES=timers \
  docker compose -f docker-compose.yml down --volumes --remove-orphans
```

This is focused SDK timer coverage. Nested cancellation scopes and changes
outside the selected two application definitions need separate qualification.

## Introduce versioning into an existing history

Run the same published tuple with:

```bash
SDK_TIMERS_COMPOSE_PROJECT_NAME=conformance-unversioned-timers \
  scripts/sdk-timers.sh --unversioned-upgrades
```

This command runs twelve separate originals: old and fresh single/concurrent
workflows in each SDK. Revision one schedules its timers without calling a
version helper. While those timers are pending, replacement processes run
revision two with `getVersion("sample-timer-application", -1, 2)` or its
language equivalent. Both helpers ship under unchanged registered wrappers.

The same old runs must resolve the legacy decision `-1`, retain no version
marker, and complete with their original 30-second or `[60, 30, 45]` timers.
Their timer sequences still begin at 1. Replay must preserve the complete old
history prefix and every timer/barrier identity and deadline. It must not insert
a marker or make room for one by rebasing the original commands.

Fresh revision-two runs must record exactly one version 2 marker with authored
range -1..2 before their timers, then use 45 seconds or `[75, 45, 60]`. All old and
fresh results preserve scalar types and complete once. Registration ownership,
replacement readiness, cleanup, the pending window of 20 seconds and result
observations of 120 seconds follow the main command. This mode has its own ordinary
CI job and does not extend the main fifty-nine-original experiment.

Report these twelve outcomes separately from the fifty-nine above in
[the SDK audit](https://github.com/durable-workflow/.github/issues/122).
Include the exact runner commit, artifact tuple and original outcomes. Keep
observer source tests distinct from actual installed-package replay. Build-ID
rollouts and incompatible class adoption remain separate cases. The step to a new
Server uses its own command below.

## Upgrade the Server and application logic together

With the same prepared checkout and resolved published tuple, run:

```bash
SDK_TIMERS_COMPOSE_PROJECT_NAME=conformance-sdk-application-timers \
  scripts/sdk-timers.sh --sdk-application-upgrades
```

This separate twelve-original experiment uses Python 3 from the prepared image. It replaces the tuple's
`previousServerImage` with the current Server on the same database, and the versioned application helper with its second
revision. The SDKs are the tuple's, the same before and after. Before an original starts, each installed package is
verified: PHP reports Composer's installed version and reference, Python uses installed package metadata, and Rust
reports the SDK identity compiled into the executable. The worker roster must name that exact language and version.

PHP, Python and Rust each start single and concurrent timers on the previous Server and
application revision one. That helper records version 1 with authored range
1..1. All workers are killed and the original timers must fire during absence.
The current Server then takes over the database, and cold workers use the revision-two helper, whose authored
range is 1..2. They must complete those same original runs using version 1,
with the stored marker, full history prefix, timer/barrier identities,
sequences and original deadlines unchanged. The result must identify revision
two while preserving the old branch and typed values.

Fresh controls on the current Server must select version 2/range 1..2 and the new
timer durations. Python's registered workflow wrappers remain unchanged and
their recorded definition must match the replacement; this does not qualify
incompatible class adoption. Wrong package identities, rebound definitions,
changed marker bounds or history prefixes, scalar substitutions and timers
firing outside worker absence refuse qualification.

Two updates before the replacement and one after it must each count once.


Record the six combined upgrades and six fresh controls separately in
[the SDK audit](https://github.com/durable-workflow/.github/issues/122), with
both Servers, the packages, original run/worker identities and version
markers. Existing pending, absent-worker and result budgets stay unchanged.
Cleanup removes the images and the isolated stack. Constructed
observer tests are not actual package replay; use the owning run's outcome.
Other durable operations and build routing retain their separate coverage gaps.

## Single Rust restart example

This focused service-mode experiment runs a timer authored with the published
Rust SDK against a published Server image. The Python SDK client observes one
pending `TimerScheduled` event, stops the Rust worker, lets the Server queue
worker fire the timer, then restarts the Rust worker. Verification requires one
matching `TimerFired` event during the stopped window, no early fire, and one
completed Rust result after cold replay. It covers this one direction and
restart; it does not cover cancellation, Server restart, or PHP/Python SDK
timer workflows.

Run from `conformance/polyglot` with Docker Compose and Node.js. Use a disposable Compose project and the checked-in published
artifact tuple:

```bash
while IFS= read -r assignment; do export "$assignment"; done \
  < <(scripts/resolve-current-artifacts.sh)
export COMPOSE_FILE=docker-compose.yml
export COMPOSE_PROJECT_NAME=conformance-rust-timer
export DURABLE_WORKFLOW_TIMER_ID="rust-timer-$(date -u +%Y%m%d%H%M%S)"

docker compose build smoke rust-workflow-worker
docker compose up -d --wait mysql server rust-workflow-worker
docker compose run --rm --no-deps \
  -e DURABLE_WORKFLOW_RUNTIME_URL=http://server:8080 \
  -e DURABLE_WORKFLOW_CLIENT_TOKEN=test-token \
  -e DURABLE_WORKFLOW_TASK_QUEUE=polyglot-rust \
  -e DURABLE_WORKFLOW_TIMER_ID \
  smoke python /app/scripts/rust_timer_restart.py start

docker compose stop rust-workflow-worker
export DURABLE_WORKFLOW_WORKER_STOPPED_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
sleep 32
export DURABLE_WORKFLOW_WORKER_RESTART_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
docker compose start rust-workflow-worker
docker compose run --rm --no-deps \
  -e DURABLE_WORKFLOW_RUNTIME_URL=http://server:8080 \
  -e DURABLE_WORKFLOW_CLIENT_TOKEN=test-token \
  -e DURABLE_WORKFLOW_TIMER_ID \
  -e DURABLE_WORKFLOW_WORKER_STOPPED_AT \
  -e DURABLE_WORKFLOW_WORKER_RESTART_AT \
  smoke python /app/scripts/rust_timer_restart.py verify
```

Native Server fires timers in its own process; no queue worker is needed.
Record the exact Server digest, SDK versions, runner commit,
UTC start/finish, stopped/restart timestamps, result and history on the owning
GitHub issue. Stop and remove the disposable stack after the run, including
on failure:

```bash
docker compose down --volumes --remove-orphans
```
