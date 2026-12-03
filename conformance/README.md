# Conformance

This file is the Durable Workflow 2.0 release-critical experiment runbook. It
is deliberately a checklist, not an orchestration system.

Ordinary repository CI and release work runs in GitHub Actions. Experiments
that need Docker restarts, process loss, or private Cloud access run locally by
a maintainer from the published-artifact command below. Every result is recorded
as a concise update on the active release issue so the tuple, outcome, and next
action remain visible without creating a second backlog.

The [replay-safe clock v1 case](replay-clock/README.md) replays one history
and `WorkerReplayClock` carrier through the published Python, Rust and PHP
SDKs and the embedded worker-protocol runner, and requires identical clock
values at entry and after each durable step.

The [cross-release replay corpus](cross-release-replay/README.md) defines the
golden-history families, release artifact identities and immediate-predecessor
rollback window for SDK upgrades and rollback.

The [payload protection v1 contract](payload-protection/README.md) fixes the
portable protected envelope, authenticated context, deterministic vector and
initial supported/refused call-site inventory. It is an implementation contract,
not a runtime qualification or key-provider grant.

## Native Server qualification

Native Server is the continuing Server line. Use its
[publication and promotion runbook](https://github.com/durable-workflow/server/blob/main/docs/native-release-promotion.md)
for a native release. The PHP Server line is frozen; its published image remains
a comparison reference. The PHP image commands in the experiment table below
do not become native probes by changing `DW_SERVER_IMAGE`.

Qualify the exact published native image index from its immutable release tag.
The release runbook supplies the tag, image digest and dispatch inputs for two
separate checks:

- [Native image parity](https://github.com/durable-workflow/server/blob/main/.github/workflows/native-image-parity.yml)
  records the shared fixture corpus on SQLite against the published native
  image, frozen PHP reference and embedded PHP. A pull-request run builds its
  own candidate image; that source result does not qualify a published index.
- [Published Compose Smoke](https://github.com/durable-workflow/server/blob/main/.github/workflows/published-compose.yml)
  runs local and production profiles on both `linux/amd64` and `linux/arm64`.
  All four cells must finish, including cleanup and their promotion receipts.

The publication run, corpus run and Compose run are inputs to the existing
promotion evidence manifest. A passing body without a finalized receipt is
incomplete. Keep run attempts, image identities, cleanup results and any named
PHP/native divergences with the release evidence. These checks do not replace
the SDK worker experiments for the behavior being shipped.

For authored PHP/Python/Rust execution, use Server's
[published SDK direction profiles](https://github.com/durable-workflow/server/blob/main/scripts/conformance/server-parity/sdk-directions/README.md)
and the owning
[Shared Server fixtures workflow](https://github.com/durable-workflow/server/blob/main/.github/workflows/server-parity.yml).
The activity and child profiles exercise all nine directions; timer profiles
exercise each workflow language. Signal, selected-run signal, namespace signal,
query, update and update-failure profiles have their own actors and assertions.
Read the profile's pinned component manifest and actual scenario evidence before
claiming a language or failure mode. Embedded PHP is a separate comparison
surface, with SDK transport marked inapplicable.

These profiles require prepared, isolated backend databases and native servers,
installed SDK adapters, dedicated queues and the owning workflow's cleanup.
The current lane wrapper takes two native URLs, each backed by its own database:

```sh
bash scripts/conformance/server-parity/sdk-direction-lanes.sh \
  BACKEND NATIVE_URL SECOND_NATIVE_URL
```

This is a prepared-profile entry point, not a command that provisions the
databases or servers. Follow the owning workflow for `RESOURCE_SCOPE`, backend
images, adapter preparation, per-profile cleanup and final database/network
removal. Record the runner revision and component identities separately from
the native target. A source-built target or a profile's historical pinned tuple
does not establish acceptance of a newer published release tuple.

## Product experiment inventory

For each experiment, record the exact published versions and image digests
its runner uses. Keep the tuple fixed across the directions you compare.
Report results on different tuples separately, including the frozen Server
reference and Native Server.

Select the runner for the deployment mode being qualified. Server's PHP-hosted
probes below retain their frozen-reference and embedded scope; use the native
qualification path above and applicable SDK profiles for native Server.

The [SDK coverage inventory](sdk-coverage.md) identifies actual runtime
directions, language-specific boundaries and remaining executable gaps for
each public experiment.

| Experiment | Published-artifact runner |
| --- | --- |
| Activities | `durable-workflow/server`: `scripts/conformance/activities-published-artifacts.sh`; `durable-workflow/sample-app`: [`scripts/sdk-activity-recovery.sh`](https://github.com/durable-workflow/sample-app/blob/main/polyglot/activities/README.md) (all nine PHP/Python/Rust SDK directions with retry, worker loss, total deadline expiry, retry exhaustion, application progress heartbeat expiry and stale claim refusal); its separate `--external-effects` mode checks idempotent downstream recovery after activity-worker SIGKILL in all nine directions |
| Agent operability | `durable-workflow/server`: `scripts/conformance/agent-operability-published-artifacts.sh` ([recorded metadata or isolated MCP loop](sdk-coverage.md#run-the-mcp-operator-loop)) |
| Child workflows | `durable-workflow/server`: image-bundled `scripts/conformance/child-workflows-published-artifacts.sh` ([execution context](#run-the-server-child-workflow-probe)); `durable-workflow/sample-app`: [`scripts/sdk-children.sh`](#run-the-child-workflow-and-browser-cases) (all nine SDK directions for completion, typed failure, cold recovery, cooperative and direct cancellation, and all four normal parent-close policies) |
| Cloud | Private `durable-workflow/cloud`: `scripts/conformance/run-managed-runtime.sh` using an isolated conformance namespace |
| Heartbeats | `durable-workflow/server`: the PHP, Python, and Rust `heartbeats-*-published-artifacts.sh` runners |
| Migration | `durable-workflow/server`: `scripts/conformance/migration-published-artifacts.sh` composes host-run evidence or executes a supplied foundation command plan; [interpret its required evidence](sdk-coverage.md#interpret-replay-skew-and-migration-evidence) |
| Namespaces | `durable-workflow/server`: `scripts/conformance/namespaces-published-artifacts.sh`; `durable-workflow/sample-app`: [`scripts/sdk-namespaces.sh`](https://github.com/durable-workflow/sample-app/blob/main/polyglot/namespaces/README.md) (Rust namespace-bound clients/workers, denied cross-namespace operations and cold recovery) |
| Nexus | `durable-workflow/server`: `scripts/conformance/nexus-published-artifacts.sh`; [published caller workflow](sdk-coverage.md#run-the-published-nexus-caller-cases) (PHP/Python terminal results, handled and uncaught typed failure, target/caller cancellation, cold/backend recovery, external payloads and authored authorization refusals); [Rust SDK profiles and installed-release evidence](sdk-coverage.md#run-and-interpret-rust-nexus-cases) with a separate tuple; separate embedded and API/browser/CLI consumers |
| Polyglot | `durable-workflow/sample-app`: `scripts/polyglot.sh` |
| Principal attribution | `durable-workflow/server`: `scripts/conformance/principal-attribution-published-artifacts.sh`; `durable-workflow/sample-app`: [`scripts/sdk-namespaces.sh`](https://github.com/durable-workflow/sample-app/blob/main/polyglot/namespaces/README.md) (Rust namespace-bound actors, runtime credential rotation, start/signal/completion/query/failure/terminal-cancellation attribution, unauthenticated refusal, cold recovery, CLI JSON/human history and Waterline remote selected-run API); [`scripts/sdk-children.sh`](https://github.com/durable-workflow/sample-app/blob/main/polyglot/child-workflows/README.md) (legacy- and runtime-token cooperative requests through PHP/Python/Rust clients, duplicate identity and actor preservation, access refusals and cold cleanup replay) |
| Replay | `durable-workflow/server`: `scripts/conformance/replay-published-artifacts.sh`; [distinguish fixture replay from worker replacement](sdk-coverage.md#interpret-replay-skew-and-migration-evidence) |
| Sagas | `durable-workflow/server`: `scripts/conformance/sagas-published-artifacts.sh` (PHP/Python matrix); `durable-workflow/sample-app`: [`polyglot/sagas/`](https://github.com/durable-workflow/sample-app/blob/main/polyglot/sagas/README.md) (nine workflow/compensation directions with failure and cold replay) |
| Schedules | `durable-workflow/server`: `scripts/conformance/schedules-published-artifacts.sh` (includes PHP/Python protocol-client matrix); `durable-workflow/sample-app`: [`polyglot/schedules/`](https://github.com/durable-workflow/sample-app/blob/main/polyglot/schedules/README.md) (PHP and Python creators with authored workers in all three SDKs) |
| SDK matrix | `durable-workflow/server`: `scripts/conformance/php-sdk-published-artifacts.sh` and `scripts/conformance/python-published-artifacts.sh` ([prerequisites and result contracts](sdk-coverage.md#run-the-sdk-parity-entry-points)); `durable-workflow/sample-app`: `scripts/playground rust` (one caller-owned workflow/activity journey) |
| Search attributes | `durable-workflow/server`: `scripts/conformance/search-attributes-published-artifacts.sh`; `durable-workflow/sample-app`: [`scripts/sdk-search-attributes.sh`](https://github.com/durable-workflow/sample-app/blob/main/polyglot/search-attributes/README.md) (Rust typed authoring, PHP/Python visibility observers and cold worker replay) |
| Signals and queries | `durable-workflow/server`: `scripts/conformance/signals-queries-published-artifacts.sh`; [read its full and focused result records](sdk-coverage.md#read-signals-and-queries-outcomes) before claiming a passing matrix |
| Single-region failover | `durable-workflow/server`: `scripts/conformance/single-region-failover-published-artifacts.sh` ([Docker host prerequisites and HTTP-driver scope](sdk-coverage.md#run-the-backend-failover-rehearsal)) |
| Timers | `durable-workflow/server`: `scripts/conformance/timers-published-artifacts.sh` (embedded PHP); `durable-workflow/sample-app`: `scripts/sdk-timers.sh` (PHP/Python/Rust SDK workers) |
| Worker versioning | `durable-workflow/server`: `scripts/conformance/worker-versioning-published-artifacts.sh` with `DW_RUST_SDK_VERSION` for the managed Rust shard, or [`worker-versioning-rust-host-published-artifacts.sh`](https://github.com/durable-workflow/server/blob/main/scripts/conformance/worker-versioning.md) for its focused isolated stack and four Rust/PHP and Rust/Python build-cohort directions |
| Workflow lifecycle | `durable-workflow/server`: `scripts/conformance/workflow-lifecycle-host-published-artifacts.sh` (Docker host wrapper for the published-image result runner); `durable-workflow/sample-app`: [`scripts/polyglot.sh python-lifecycle`](https://github.com/durable-workflow/sample-app/blob/main/polyglot/README.md#python-workflow-lifecycle) (installed Python worker and cold replay) |
| Workflow updates | `durable-workflow/server`: `scripts/conformance/workflow-updates-published-artifacts.sh`; `durable-workflow/sample-app`: [`scripts/sdk-updates.sh --validators`](https://github.com/durable-workflow/sample-app/blob/main/polyglot/updates/README.md) (nine SDK client/handler directions with ordinary updates, authored validator approval and typed pre-acceptance rejection) |

Review each runner's exact-version environment variables and result filename
in `--help`, together with its execution context below or in the owning
instructions. Use a unique result directory and an unused Docker project for
each stack.

Sample App commands resolve their exact tuple with
`scripts/resolve-current-artifacts.sh`. That resolver requires Node.js in
addition to the Docker Compose and command-specific tools listed in each example.

For workflow lifecycle, run the host wrapper from the Server checkout with
Bash, Docker and Node.js. Set `DW_SERVER_VERSION`, `DW_RUST_SDK_VERSION`,
`DW_CLI_VERSION`, `DW_PYTHON_SDK_VERSION`, `DW_PHP_SDK_VERSION`,
`DW_WORKFLOW_PHP_VERSION` and `DW_WATERLINE_VERSION` from the selected exact
tuple. Set `DW_SERVER_IMAGE` to its immutable image digest. The wrapper starts
the isolated backend, HTTP and scheduler processes, builds the registry Rust
probe, and invokes `workflow-lifecycle-published-artifacts.sh` inside the
published Server image. Calling that inner script from a source checkout does
not execute its focused published-image runtime probes.

```sh
result_dir="$(mktemp -d "${TMPDIR:-/tmp}/dw-lifecycle.XXXXXX")"
bash scripts/conformance/workflow-lifecycle-host-published-artifacts.sh \
  --result-dir "$result_dir"
```

The current wrapper removes its owned containers, anonymous volumes and
network on normal exit or a handled interrupt. The cleanup preserves unrelated
containers and shared named volumes. Retain the result directory until you
record the sanitized outcome on the owning issue.
[Lifecycle cleanup qualification](https://github.com/durable-workflow/server/pull/1318)

The Sample App lifecycle case runs in the published service-mode example stack.
From that checkout, run `scripts/polyglot.sh`, then
`scripts/polyglot.sh python-lifecycle`. The command records three linked runs,
two cold Python worker replacements, the original signals and decisions, and
one downstream activity delivery and effect per generation. It also checks
duplicate starts, cancellation, termination and a run deadline. Run
`scripts/polyglot.sh down` when you finish with the sample stack.

## Operator experience

The [self-hosted operator diagnosis drill](operator-diagnosis.md) covers absent
workers, queue mismatches, expired leases, failed activities, backend interruption
and storage pressure. It records what an operator can observe and which recovery
actions work. Report its scope separately from the stable protocol experiments.

## Evidence scope

Command-admission retry experiments under #216 can reuse the
[committed-response-loss fixture](command-keys/README.md). Its socket control
proves response loss after upstream success; the installed SDK/CLI adapter and
producer-owned legacy fixtures supply the remaining admission/retention proof.

A pinned or successfully installed SDK is not evidence that its worker executed
an experiment. For each claimed language or cross-language direction, check the
scenario-level result for the actual caller/parent and worker/child runtime,
outcome, and history. A tuple-wide `pass` does not fill in an unexecuted cell.

In particular, the current
[child-workflow scenario manifest](https://github.com/durable-workflow/server/blob/main/static/platform-conformance/child-workflow-runtime-scenarios.json)
requires four parent-child directions between the PHP Workflow package and the
Python SDK. Its PHP actor uses `WorkflowFiberRunner`, rather than the PHP
service SDK Worker. Its Rust crate pin verifies artifact resolution, not Rust
child execution. Do not report that runner as a three-service-SDK matrix. The separate
[Sample App child-workflow matrix](https://github.com/durable-workflow/sample-app/blob/main/polyglot/child-workflows/README.md)
starts all nine PHP/Python/Rust parent-child directions against a published
local Server and checks completion, typed child failure, and cold recovery for
each pair. After all three workers exit from SIGKILL, the command records the
accepted completion signal for each child. Three replacement containers must
resolve those exact signals against the original waits and complete the
original parent and child runs once. SDK results must match the durable
histories and original relationship identities. All nine directions exercise
cooperative child propagation and wait for child cleanup. Workers are killed
during a recorded child cleanup timer. Replacement must retain the original delivery,
timer, lineage and duplicate request identity, finish both runs as Cancelled
within the original 30-second budget, and produce matching complete API/CLI
cascade views. Record these scenarios with their exact tuple.
The child command runs all nine cancellation directions in the
legacy-token and runtime-token modes using PHP, Python and Rust clients.
Runtime operator requests retain their original actor when an administrator
repeats the request.
Worker-role cancellation is refused with HTTP 403. Missing authentication is
refused with HTTP 401, including Python's discovery wrapper around that response.
Both modes preserve the original request identity, deadline and cleanup
history through SIGKILL and cold replacement. They require both original runs
to reach Cancelled within the initial shared 30-second budget. The same command
checks CLI and selected-run API inspection, then opens the published Waterline
image in Chromium after each cancellation batch converges. Its 54 connected
views cover parent desktop/mobile and child desktop for all nine directions
through legacy-token and runtime-token access. The actual HTTP
responses and rendered request, requester, deadline, delivery, recovery and
completed cleanup must match the original SDK/Server evidence. Browser checks
reject unhandled errors and horizontal overflow. Browser time is outside the
original cleanup budget. The auth-disabled batch belongs to the historical
PHP Server fixture.

The same sample exercises direct `TRY_CANCEL` and `ABANDON` for all nine
directions. With `TRY_CANCEL`, the original parent cancels while the child's
cleanup timer is still open. The child finishes that same timer and cancels
under the original request deadline. With `ABANDON`, the child stays at its
original wait and completes independently after a signal. In another 36 cases,
the parent completes normally while its child is waiting. Each direction
checks that `abandon` leaves the original child running, `request_cancel`
cancels it immediately, `request_cancellation` runs cooperative cleanup
linked to the completed parent, and `terminate` ends the child. Every case
checks the original relationship and the child's terminal history, and
verifies that a late child outcome leaves the closed parent history unchanged.

The current
[saga scenario manifest](https://github.com/durable-workflow/server/blob/main/static/platform-conformance/saga-runtime-scenarios.json)
and published-artifact runner exercise PHP and Python workflow/compensation
directions. The
[Sample App saga experiment](https://github.com/durable-workflow/sample-app/blob/main/polyglot/sagas/README.md)
executes all nine PHP, Python, and Rust workflow/compensation pairs. Each pair
checks reverse-order compensation, persisted activity order, and compensation
outputs. Its failure mode checks that a failed `undo-second` produces typed
`SagaCompensationFailed`, preserves both activity failures, and schedules no
`undo-first` activity. The stop/signal/restart check interrupts the workflow
after the first reservation and verifies the original run after replacement.
Report each outcome with its exact tuple. Duplicate delivery, external-effect
recovery, and process loss during compensation require separate scenarios.

The Server's
[schedule scenario manifest](https://github.com/durable-workflow/server/blob/main/static/platform-conformance/schedules-runtime-scenarios.json)
includes PHP and Python schedule creators and worker-protocol clients in its
cross-language cases. The separate
[Sample App schedule experiments](https://github.com/durable-workflow/sample-app/blob/main/polyglot/schedules/README.md)
create automatic interval schedules with the published PHP and Python SDKs,
then check the authored PHP, Python, and Rust worker results, linked schedule
audit events, and workflow histories. Report all six directions against the
exact installed tuple. The Rust SDK participates as a worker in this matrix.
Cadence, restart, overlap, backfill, and failure recovery need separate results.

The current
[timer scenario manifest](https://github.com/durable-workflow/server/blob/main/static/platform-conformance/timer-runtime-scenarios.json)
and published-artifact runner use PHP-hosted protocol probes and the package's
timer queue jobs inside the Server image. The concurrent-deadline probe submits
timer commands directly, sorts their recorded deadlines, then drives each timer
job in that order before polling its continuation. It checks those controlled
transitions, rather than independently observing ordinary scheduler ordering or
SDK-authored concurrent waits. The Python SDK artifact pin does not mean a Python
worker ran these scenarios; the runner does not require the PHP or Rust SDK
artifacts. The separate
[Sample App SDK timer experiment](https://github.com/durable-workflow/sample-app/blob/main/polyglot/timers/README.md)
executes actual PHP, Python and Rust timer workflows. It checks completion,
worker SIGKILL with timer fire during absence and cold replay, Server restart
across the deadline, cooperative cancellation followed beyond the original
timer due time, and three concurrent deadlines in each SDK's original run.
The interruption and cancellation cases run with both single timers and
concurrent groups. It also replaces compatible business helpers while single/group
timers are pending, then checks fresh version-two runs in every SDK. Python has
four additional class-identity originals for refusal, restoration and fresh
replacement. Report the forty outcomes separately: PHP twelve, Python sixteen
and Rust twelve.

The concurrent cells use ordinary SDK all/parallel barriers and the Server's
queue worker. They preserve every scheduled identity/deadline and the common
barrier metadata through actual firing, reject early or duplicate fires, and
require one workflow completion after all three members resolve. Firing order
is recorded; a separate parent resume for each barrier member is not required.
The existing single-timer cases retain their own outcomes. Concurrent recovery
requires every member to fire while workers are absent, then one cold-replayed
completion. Concurrent Server restart crosses all original deadlines before
any fire. Concurrent cancellation requires three matching cancellations and
no fire or completion beyond the last original deadline. Resolved members keep
the original barrier metadata and scalar types, including nested group paths.
Application revision one records a version-one decision and the original timer
durations. Fresh replacement workers register revision two, which must replay
that same original decision, complete history prefix and timers before one
completion. Fresh runs then select version two and use the changed durations.
Both authored helpers ship in the scenario workers; the command chooses the
helper before process startup while keeping the registered wrapper unchanged.
The runner stops the old processes, retires only captured owned registrations
with zero lease recovery, and waits for the actual new roster before admission.
Python's separate class cases require a worker-sourced definition fingerprint:
the different class leaves the original unclaimed after its timers fire, then
a cold original-class worker completes it without rebinding history. Fresh runs
use the new class. This preserves the published definition fence, rather than
authorizing incompatible class adoption. SDK package upgrades, build-ID rollouts
and other class-evolution mechanisms need separate qualification. These forty
cases start from code that already records its version marker.

Use the separate [version-introduction command](https://github.com/durable-workflow/sample-app/blob/main/polyglot/timers/README.md#introduce-versioning-into-an-existing-history)
to cover an existing unversioned history:

```bash
SDK_TIMERS_COMPOSE_PROJECT_NAME=sample-app-unversioned-timers \
  scripts/sdk-timers.sh --unversioned-upgrades
```

Run it from the same prepared Sample App checkout with its resolved published
tuple. Report its twelve originals separately: old and fresh single/concurrent
runs in PHP, Python and Rust. Revision one schedules timers without a version
command. Cold revision-two workers introduce `getVersion(change, -1, 2)` or the
language equivalent under the same registered wrapper. Old runs must resolve
legacy `-1` without inserting a marker or rebasing their original command
sequences. Fresh runs must record version `2`, minimum `-1` and maximum `2`
before scheduling the new timer branch. Preserve the complete original prefix,
every timer/barrier identity and deadline, typed results and one completion.
Registration ownership, readiness and automatic cleanup follow the main timer
recipe. SDK package upgrades, other durable operations, further application
changes and nested cancellation scopes remain separate qualifications.

Use the separate [SDK-package command](https://github.com/durable-workflow/sample-app/blob/main/polyglot/timers/README.md#upgrade-sdk-packages-with-pending-timers)
to test pending timer histories across selected published package versions:

```bash
SDK_TIMERS_COMPOSE_PROJECT_NAME=sample-app-sdk-package-timers \
  scripts/sdk-timers.sh --sdk-upgrades
```

Report its twelve originals separately from both commands above: six old-package
single/concurrent originals replayed by cold current-package workers, plus six
fresh current-package controls across PHP, Python and Rust. Previous versions
come from the recipe's baseline manifest and targets from the existing qualified
tuple. Build both generations before admission and check installed package
identities plus the actual registered SDK versions. Application source and
registered types stay unchanged. Every original timer must fire while the old
workers are absent, then complete once with its original prefix, run, timer and
barrier identities, sequences, deadlines and typed result. Preserve Python's
recorded class binding. Do not introduce a version marker. Record actual old/new
package versions; a relabelled current image is not an upgrade. Other operations,
combined application/package changes, build routing and incompatible class
adoption remain separate qualifications.

Use the separate [combined SDK and application command](https://github.com/durable-workflow/sample-app/blob/main/polyglot/timers/README.md#upgrade-sdk-packages-and-application-logic-together)
to change the selected SDK package and versioned timer helper together:

```bash
SDK_TIMERS_COMPOSE_PROJECT_NAME=sample-app-sdk-application-timers \
  scripts/sdk-timers.sh --sdk-application-upgrades
```

Report another twelve originals separately: six old-package single/concurrent
runs and six fresh controls across PHP, Python and Rust. Revision one records
version `1` with bounds `1..1`. After its timers fire during worker absence,
cold current-package workers run the revision-two helper against the same
originals. Require the original marker and bounds, complete history prefix,
timer/barrier identities, command sequences, deadlines and one completion.
Fresh current-package runs must select version `2` with bounds `1..2` and the
new timer durations. Check actual installed packages and worker identities for
both generations, plus typed results and Python's recorded definition binding.
Both helpers are bundled under unchanged registered wrappers and selected
before startup. This qualifies the selected package pairs and helper changes;
other durable operations, build routing and incompatible class adoption need
their own cases.

Use the separate [pending activity SDK/application command](https://github.com/durable-workflow/sample-app/blob/main/polyglot/activities/README.md#pending-activities-across-sdk-and-application-upgrades)
for work scheduled before both package and business-helper replacement:

```bash
SDK_ACTIVITY_UPGRADES_COMPOSE_PROJECT_NAME=sample-app-activity-upgrades \
  scripts/sdk-activity-upgrades.sh
```

Run from the prepared Sample App checkout with its published tuple resolved.
Report eighteen originals separately: nine previous-package workflows with a
genuinely unstarted activity, then nine fresh current-package controls covering
every PHP/Python/Rust workflow/activity direction. Build and verify both package
generations before admission. Old helpers record version `1` with bounds `1..1`
and the original activity policy; cold current workers use revision-two helpers
and execute that same pending work. Fresh controls select version `2`, bounds
`1..2` and the new policy.

Require the complete original history prefix, original run and activity/attempt
identities, command sequences, full retry list/timeouts and exact typed activity
and workflow results. Activities execute once on the selected current package,
after worker replacement and inside the original total budget. Python's
registered wrapper and recorded definition remain unchanged. Keep the command's
pending/result observer bounds and automatic project/image cleanup. This covers
the selected pending-activity package/helper pairs; incompatible class adoption,
build routing, other durable operations and application side-effect recovery
retain their separate gates. Record the actual packages, runner SHA, Server
digest and all eighteen outcomes in the owning audit.

The [Sample App Rust search-attribute experiment](https://github.com/durable-workflow/sample-app/blob/main/polyglot/search-attributes/README.md)
authors all seven types through the published Rust workflow API. PHP and Python
clients verify selected-run values and server-side equality, integer/float
range, boolean, list membership and datetime queries. Values include the
Server boundary's UTF-8 byte limits, an integer beyond JavaScript's exact range
and microsecond datetime precision. After physical SIGKILL of the parked Rust
worker, a signal is acknowledged during its absence. A distinct replacement
must preserve the original run, typed upsert and signal-wait history, mutate
and delete once, remove obsolete visibility matches and complete once. The
recorded Sample App cohort uses Rust 4.1.0 and PHP/Python metadata observers.
Published Rust 4.6.0 separately adds a visibility-filter list API and lazy
history/list iteration, with its own Server 2.11.0 receipt. See the
[client API and evidence scope](sdk-coverage.md#read-complete-histories-and-lists).
Dedicated schema-administration and start-time metadata APIs remain absent in
4.6.0. Those client results do not retroactively qualify the Sample App tuple.
This separate command does not add a Rust shard to Server's runner
or qualify Waterline, namespace isolation, load latency, continuation
inheritance or application-code upgrades.

The [Sample App SDK update experiment](https://github.com/durable-workflow/sample-app/blob/main/polyglot/updates/README.md)
executes all nine PHP/Python/Rust client-to-handler directions, including
increments whose returned intermediate state matches persisted update history.
Queries inspect accumulated state without adding workflow history. After
SIGKILL of all three workers, updates accepted during their absence must apply
once in fresh processes, preserve their original identities and recover the
prior state. Repeated completed requests must return their original results,
while queries and final workflow results retain the latest accumulated state.
The command also checks Rust workflow input and committed signal snapshots,
typed failure diagnostics and validator capability refusal. PHP and Rust
handlers reconstruct prior applied updates and apply the current request before
Server commits its completion. Python uses bound instance methods. Report the
actual outcomes with the frozen published tuple. Handler external effects and
additional update ordering races require their own scenarios.

From the prepared Sample App checkout, run the same published validator
matrix as CI:

```sh
scripts/sdk-updates.sh --validators
```

The runner resolves the published tuple and prints the SDK versions and Server
digest. Require nine approved requests with their original durable completions
and nine typed rejections against the original runs. Each rejected request
records one `UpdateRejected` audit event and reaches no handler. The run also
exercises ordinary admission while workers are offline and recovery after they
restart. Its exit trap removes the disposable stack.
[Runner and prerequisites](https://github.com/durable-workflow/sample-app/blob/main/polyglot/updates/README.md)

The focused Server worker-versioning Action runs seven Rust routing/recovery cases
and all four mixed Rust/PHP and Rust/Python build-cohort directions. For the
Docker host command, select exact Server/Rust versions and an immutable image,
then set `DW_WV_MIXED_COHORTS=1`, `DW_PHP_SDK_VERSION` and
`DW_PYTHON_SDK_VERSION`. Follow the linked Server instructions for prerequisites,
observations and cleanup. The mixed cases hold the compatible worker while its
incompatible peer polls, then complete both original runs after promotion.
Each must retain its build, recorded result and single durable completion.
The Rust drain case also checks queued work while its build is drained, normal
SDK loop exit, visible worker absence after resume and a fresh compatible worker
recovering the original signal and recorded result. Resume permits routing again,
but an exited worker still needs to be restarted.

The Rust definition-registration case embeds the actual original and changed
handler sources using the SDK. It checks precise rejection of changed or missing
source identity under an active worker ID, preservation of the original
registration, and public conflict visibility when a new worker ID advertises
changed code under the same build. That peer must leave the original queued task
and history untouched. An unchanged cold replacement recovers the original run
after SIGKILL, while a positive control executes the changed waits and result
under its own build. Upgrading the Rust crate within a running cohort still needs
separate qualification through the same focused command: set
`DW_RUST_SDK_PREVIOUS_VERSION` to an exact distinct registry version. The focused
Action selects this eighth Rust case by default. Identical application source
must compile against both registry crates, with checksums and distinct executable
hashes. The older SDK starts an unversioned run. After worker SIGKILL and a signal
queued during absence, a fresh newer-SDK worker retains the original source
identity and run. A second SIGKILL and cold replacement completes it, and the
older SDK client reads the original result. History prefixes, both signal
deliveries, one recorded effect and one completion must survive. Qualification
applies to the selected SDK pair and these durable operations. Application changes
and adding build IDs to existing histories need separate cases.

## Run the Server child workflow probe

The Server child runner is an image-bundled probe. Its
[execution guard](https://github.com/durable-workflow/server/blob/c36710e860a44c5d51f016eadabd49f5b85c451e/scripts/conformance/child-workflows-published-artifacts.sh#L137-L146)
requires source-free `/app` with PHP, `vendor/autoload.php` and `artisan`.
Running the script from a Server checkout skips the full runtime matrix.

Use the selected published image's bundled script and probes. Record the
immutable image digest and the actual bundled probe identity, since a current
checkout does not establish which implementation an older image contains.
Select the exact artifact versions listed in its `--help`.
`DW_WORKFLOW_PHP_VERSION` must match the image's installed Workflow package.
The artifact probe checks that version in `vendor/composer/installed.json`;
it does not replace the bundled package. It installs the selected Python SDK
and CLI, and checks the remaining artifact references. The runtime probe creates
its own SQLite scratch database and drives the bundled Server through PHP
Workflow-package and Python SDK adapters. This does not qualify external
backend recovery or PHP service-SDK Worker execution.

Inspect `child-workflows-result.json` and its `outcome`, `runtime_matrix`,
`scenario_results`, artifact-install and full-matrix evidence. A passing result
requires the artifact checks and every required scenario. A skipped probe or
successful shell exit is insufficient. The separate Sample App host command
below exercises service SDK workers and browser views.

## Run the child workflow and browser cases

Use a prepared Sample App checkout with Docker Compose, Node.js 24, npm and the
command's shell tools. Review `scripts/sdk-children.sh --help` and the linked
[child-workflow instructions](https://github.com/durable-workflow/sample-app/blob/main/polyglot/child-workflows/README.md).
From its repository root, install the locked browser tooling as the owning
[CI workflow](https://github.com/durable-workflow/sample-app/blob/main/.github/workflows/sdk-children.yml)
does:

```bash
npm ci --ignore-scripts
./node_modules/.bin/playwright install --with-deps chromium
scripts/playground doctor
while IFS= read -r assignment; do export "$assignment"; done \
  < <(scripts/resolve-current-artifacts.sh)
SDK_CHILDREN_COMPOSE_PROJECT_NAME=sample-app-sdk-children \
  SDK_CHILDREN_RESULT_DIR=/path/to/disposable/results \
  scripts/sdk-children.sh
```

Choose an unused project name and a disposable result directory. The command
refuses a project with existing containers. It records the runner revision,
published tuple, image identities, original histories, request receipts,
worker-loss evidence and browser responses, screenshots and rendered text.
Require nine parent/child directions for each of completion, typed failure and
cold recovery. For each of the legacy-token and runtime-token cancellation
batches, require nine original pairs and 27 browser views: parent desktop,
parent mobile and child desktop for every pair. Require another 18 pairs for
direct `TRY_CANCEL` and `ABANDON`, and 36 pairs for the four normal parent-close
policies. Report browser views separately from workflow pairs.
The exit trap removes the task stack, volumes, fixture images and temporary
proof directory on success or failure. The selected result directory remains
for review. Record sanitized findings in the owning issue, then remove those
results. Hosted runs retain them for 30 days. After an external interruption,
follow the owning instructions to remove only the same project and its printed
proof directory.

Use the [activity external-effects case](https://github.com/durable-workflow/sample-app/blob/main/polyglot/activities/README.md)
to test loss after a downstream effect commits. Child cancellation here covers
durable cleanup and the original parent and child outcomes.

## Report a run

Add one comment to the active stable-release issue and update its fixed-tier
checklist. Include:

- the experiment and outcome;
- the exact seven-component tuple;
- the runner repository and full commit SHA;
- UTC start and finish timestamps;
- the command with secrets removed; and
- a concise scenario pass/fail summary and links to any product defects or
  runner corrections found by the run.

Do not commit per-run result payloads, logs, screenshots, or generated evidence
directories to this repository. The active release issue is the durable release
record. GitHub Actions may retain bounded-lifetime artifacts when raw output is
useful for diagnosis; locally executed runs keep raw output only until the issue
summary has been verified. Stable-release authority depends on the exact tuple,
runner revision, scenario outcomes, findings, and linked fixes, not permanent
storage of every raw execution detail.

Do not open and immediately close a separate issue for each run. Open a product
issue only when the experiment finds an actual product defect. Open a runner
issue only when the runner itself needs a durable code change.

Use one of four outcomes: `pass`, `product-fail`, `runner-blocked`, or
`out-of-scope`. A runner failure is not a product failure, but missing, stale,
partial, and runner-blocked evidence cannot authorize stable 2.0.

When an experiment finds a defect, link the product issue, fix PR, regression
fixture, replacement published artifact, and confirming run. Historical
aggregate pass rate is never release authority.
