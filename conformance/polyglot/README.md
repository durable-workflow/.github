# Polyglot Service Mode

This directory holds the cross-SDK conformance experiments: a standalone
Server topology, its Go, PHP, Python, and Rust workers, and the experiment
scripts. They moved here from the Sample App, which now holds only sample
applications. The primary example is `PolyglotWorkflow`: a PHP
workflow that calls a Python activity and then a Rust activity.

## Run the example

From `conformance/polyglot`:

```bash
scripts/polyglot.sh
```

The script prepares and verifies the pinned public central build source. Before
invoking a Compose build directly, run `scripts/prepare-apt-build-source.sh` once.

The command:

1. reads the stable artifact versions in `qualified-artifact-tuple.json`;
2. starts MySQL and the published native Durable Workflow Server 3.x image,
   which creates its schema and `default` namespace itself;
3. builds one worker image for each first-party SDK;
4. waits for the required workflow and activity registrations;
5. starts `polyglot.PolyglotWorkflow`; and
6. prints the completed result and the exact runtime versions.

The workflow uses these queues:

| Runtime | Handler | Task queue |
| --- | --- | --- |
| PHP | `polyglot.PolyglotWorkflow` | `polyglot-workflow` |
| Python | order calculation activity | `polyglot-php-to-python` |
| Rust | receipt activity | `polyglot-to-rust` |

The stack remains available after the run. Stop it with:

```bash
docker compose \
  -f docker-compose.yml \
  -p conformance-polyglot-demo \
  down --volumes --remove-orphans
```

Set `POLYGLOT_COMPOSE_PROJECT_NAME` before running the script when you need a
different isolated project name.

## Layout

| Path | Purpose |
| --- | --- |
| `php_worker/` | PHP SDK workflow and activity worker |
| `python_worker/` | Python SDK workers and runtime checks |
| `rust_worker/` | Rust SDK workflow and activity worker |
| [`child-workflows/`](child-workflows/README.md) | Sixteen Go/PHP/Python/Rust parent-child directions for completion, typed failure and cold recovery; cancellation and parent-close policies in the nine PHP/Python/Rust directions |
| [`sagas/`](sagas/README.md) | Sixteen Go/PHP/Python/Rust workflow/compensation directions: completion, compensation failure, restart and committed-effect recovery |
| [`schedules/`](schedules/README.md) | PHP- and Python-created automatic schedules dispatched to a Rust workflow worker |
| [`timers/`](timers/README.md) | Go/PHP/Python/Rust timer completion, worker SIGKILL and cold replay, Server restart and cooperative cancellation |
| [`updates/`](updates/README.md) | Sixteen Go/PHP/Python/Rust SDK client/update-handler directions, Rust replacement and duplicate requests |
| [`namespaces/`](namespaces/README.md) | Published Rust namespace-bound clients/workers, role credentials, denied cross-namespace operations and cold recovery |
| [`activities/`](activities/README.md) | All nine PHP/Python/Rust SDK directions with retry, activity worker SIGKILL, original deadlines, application progress heartbeats, stale claim refusal and downstream idempotency |
| `python_workflow/` | Python-authored workflow examples |
| `go_worker/` | Go SDK workers: `activity_recovery.go` for the activity-recovery case and `matrix/` for the child, saga, timer and update matrices. `go.mod` pins the released Go SDK, and the tuple's `sdk-go` names the same version |
| `waterline/` | Minimal Laravel host with its own Composer lock. It serves Waterline through the Server API and reports installed PHP artifact versions |
| `scripts/` | Experiment entry points, the tuple resolver and the pinned APT/pip build-source preparation |
| `docker/` | Python bootstrap trust files copied into the Python worker image |
| `docker-compose.yml` | Complete service-mode topology |
| `qualified-artifact-tuple.json` | Stable package and image versions used by the experiments |

The workflows that run these experiments are `polyglot-validation.yml` and
`sdk-*.yml` in this repository's `.github/workflows`.

## Go cells

The child, saga, timer and update matrices include Go with the published
module pinned in `go_worker/go.mod` (`go.durable-workflow.com/sdk`). To move
the pin, change that `require` line, run `go mod tidy` in `go_worker` and set
`sdk-go` in `qualified-artifact-tuple.json` to the same version; the runners
print the pinned version. Each matrix README lists its Go cells and
the cells that are not applicable to Go, with the reason. Two Go SDK rules
apply to all of them:

- A Go workflow, signal, update, query or activity handler takes exactly one
  input struct. Calls into Go pass one record, and Go calls into another
  runtime send one record that the peer fixture unwraps.
- A Go child workflow runs on its parent's task queue. Control-plane workflows
here may run only closed literal commands (see
[`qualification/README.md`](../../qualification/README.md)), so each workflow
step calls one fixed entry point in `scripts/ci.py`. That entry point runs the
same scripts documented below.

## PHP worker contracts

The PHP worker's unit contracts run against the published PHP SDK in a Docker
build stage. From the repository root:

```bash
while IFS= read -r assignment; do export "$assignment"; done \
  < <(conformance/polyglot/scripts/resolve-current-artifacts.sh)
docker build --target contracts --build-context polyglot=conformance/polyglot \
  --build-arg DURABLE_WORKFLOW_PHP_SDK_PIN --build-arg DURABLE_WORKFLOW_PHP_SDK_VERSION \
  conformance/polyglot/php_worker
```

## Full runtime matrix

The Compose topology also contains same-language and cross-language workers
used by the broader smoke driver. After exporting the stable tuple, run it in
an isolated project:

```bash
while IFS= read -r assignment; do export "$assignment"; done \
  < <(scripts/resolve-current-artifacts.sh)
scripts/prepare-apt-build-source.sh
export COMPOSE_PROJECT_NAME="conformance-polyglot-matrix-${USER:-user}"

docker compose \
  -f docker-compose.yml \
  up --detach --build --wait

docker compose \
  -f docker-compose.yml \
  run --rm --no-deps smoke
```

The matrix covers PHP, Python, and Rust workflow/activity directions, portable
Avro values, failures, replay, signals, queries, CLI control, and Waterline
rendering. It is a development diagnostic; the concise `scripts/polyglot.sh`
journey is the supported first-run path.

## Python workflow lifecycle

From `conformance/polyglot`, start the service-mode example and run the lifecycle
check in its published Server and Python SDK stack. The last command removes
the example stack when you finish.

```sh
scripts/polyglot.sh
scripts/polyglot.sh python-lifecycle
scripts/polyglot.sh down
```

The check follows one workflow ID through three runs and two cold Python worker
replacements. Each killed worker had finished a durable activity and reached
a condition wait. A signal accepted during each absence resumes the original
run. The successor histories link to their predecessors and retain the original
decisions, activity receipts and signal identities. A local downstream ledger
records one activity delivery and one effect per generation. The Python client
also checks the original open-run identity returned by `use-existing` and the
typed refusal for duplicate starts after the workflow closes. The command
checks typed cancellation, termination and deadline outcomes on three other
original runs. The deadline check compares the terminal event with the
recorded run and execution deadlines. The command emits the histories and
ledger receipts as JSON.

## Managed worker presence

From `conformance/polyglot` with Docker Compose available, run:

```sh
scripts/sdk-worker-presence.sh
```

The isolated stack uses the pinned published Server and all three SDKs.
It observes advancing heartbeat timestamps on one idle registration for
each normal managed worker. An interrupt lets the worker deregister. A
separate worker killed with SIGKILL becomes stale after the configured
nine-second window. Its replacement registers under a fresh ID and returns
the authored workflow and activity results. The command prints one JSON
receipt per SDK and removes its stack on exit.

## Artifact overrides

The checked-in tuple keeps the experiments reproducible. To test another stable
build, point the resolver at another tuple or override one version explicitly:

```bash
DURABLE_WORKFLOW_ARTIFACT_TUPLE_FILE=/path/to/tuple.json \
  scripts/polyglot.sh
```

Set `SAMPLE_APP_RUST_SDK_VERSION` to override the Rust crate (stable 2.x, 3.x
or 4.x). Set `SAMPLE_APP_SERVER_VERSION` or `SAMPLE_APP_SERVER_IMAGE` to select
another Server image; only native 3.x images are accepted, because the Compose
topology has no PHP bootstrap job, queue worker or scheduler. The resolver
prints every effective artifact before Compose starts.

To move the Rust SDK pin, run `scripts/pin-rust-sdk.sh <version>`. It updates
the tuple and the Rust worker's Cargo manifest and lock file together. The
Sample App keeps its own copy of the tuple for its apps; update both after a
release.
