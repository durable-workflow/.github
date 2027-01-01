# Polyglot Service Mode

This directory holds the cross-SDK conformance experiments: a standalone
Server topology, its Go, PHP, Python, Rust, and TypeScript workers, and the
experiment scripts. They moved here from the Sample App, which now holds only sample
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
| [`child-workflows/`](child-workflows/README.md) | Twenty-five Go/PHP/Python/Rust/TypeScript parent-child directions for completion, typed failure and cold recovery; cancellation in the nine PHP/Python/Rust directions; parent-close policies in those and the TypeScript directions |
| [`sagas/`](sagas/README.md) | Twenty-five Go/PHP/Python/Rust/TypeScript workflow/compensation directions: completion, compensation failure, restart and committed-effect recovery |
| [`schedules/`](schedules/README.md) | PHP- and Python-created automatic schedules dispatched to a Rust workflow worker |
| [`timers/`](timers/README.md) | Go/PHP/Python/Rust/TypeScript timer completion, worker SIGKILL and cold replay, Server restart and cooperative cancellation |
| [`updates/`](updates/README.md) | Twenty-five Go/PHP/Python/Rust/TypeScript SDK client/update-handler directions, Rust replacement and duplicate requests |
| [`namespaces/`](namespaces/README.md) | Published Rust namespace-bound clients/workers, role credentials, denied cross-namespace operations and cold recovery |
| [`activities/`](activities/README.md) | All nine PHP/Python/Rust SDK directions with retry, activity worker SIGKILL, original deadlines, application progress heartbeats, stale claim refusal and downstream idempotency; separate [Go](activities/README.md#go-activity-recovery) and [TypeScript](activities/README.md#typescript-activity-recovery) suites |
| `python_workflow/` | Python-authored workflow examples |
| `go_worker/` | Go SDK workers: `activity_recovery.go` for the activity-recovery case and `matrix/` for the child, saga, timer, update and TypeScript scenarios. `go.mod` pins the released Go SDK, and the tuple's `sdk-go` names the same version |
| `typescript_worker/` | TypeScript SDK workers and client for the [TypeScript scenario](#typescript-scenario). `package.json` and `package-lock.json` pin the npm release of `@durable-workflow/sdk`, and the tuple's `sdk-typescript` names the same version |
| `waterline/` | Minimal Laravel host with its own Composer lock. It serves Waterline through the Server API and reports installed PHP artifact versions |
| `scripts/` | Experiment entry points, the tuple resolver and the pinned APT/pip build-source preparation |
| `docker/` | Python bootstrap trust files copied into the Python worker image |
| `docker-compose.yml` | Complete service-mode topology |
| `docker-compose.typescript.yml` | TypeScript workers and client, used with `docker-compose.yml` |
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

## TypeScript scenario

`scripts/sdk-typescript.sh` runs the published TypeScript SDK against the
published Native Server and the published Go, PHP, Python and Rust SDKs. From
`conformance/polyglot`:

```bash
scripts/sdk-typescript.sh
```

The script resolves the tuple, builds one image at a time, starts MySQL, the
tuple's Server and the workers below, and runs the Python client and then the
TypeScript client. The TypeScript client prints one JSON result with every
direction and exits non-zero if any direction fails. The script then removes
the Compose project with its volumes and images. `SDK_TYPESCRIPT_COMPOSE_PROJECT_NAME`
selects the project name. On a shared host, `CARGO_BUILD_JOBS` and `GOFLAGS`
(for example `-p=4`) cap the Rust and Go builds. CI runs the same script in
`sdk-typescript-polyglot.yml`.

| Runtime | Handlers | Task queue |
| --- | --- | --- |
| Go | `polyglot.go-to-typescript.binary-type-roundtrip` | `polyglot-go` |
| Go | `polyglot.typescript-to-go.binary-echo` | `polyglot-to-go` |
| PHP | `polyglot.PolyglotWorkflow`, `polyglot.php-to-typescript.binary-type-roundtrip` | `polyglot-workflow` |
| PHP | `polyglot.typescript-to-php.binary-echo` | `polyglot-python-to-php` |
| Python | `polyglot.python-to-typescript.binary-type-roundtrip` | `polyglot-python` |
| Python | order calculation (tally), `polyglot.typescript-to-python.binary-echo` | `polyglot-php-to-python` |
| Rust | `polyglot.rust-to-typescript.binary-type-roundtrip` | `polyglot-rust` |
| Rust | receipt, `polyglot.typescript-to-rust.binary-echo` | `polyglot-to-rust` |
| TypeScript | `polyglot.typescript.PolyglotWorkflow`, `polyglot.typescript-to-<runtime>.binary-type-roundtrip` | `polyglot-typescript` |
| TypeScript | `polyglot.to-typescript.binary-echo` | `polyglot-to-typescript` |

The directions:

| Direction | Client | Workflow | Activities |
| --- | --- | --- | --- |
| PHP `PolyglotWorkflow` | TypeScript | PHP | Python tally, Rust receipt |
| TypeScript `PolyglotWorkflow` | TypeScript | TypeScript | Python tally, Rust receipt |
| TypeScript `PolyglotWorkflow` | Python | TypeScript | Python tally, Rust receipt |
| TypeScript to Go, PHP, Python, Rust and TypeScript | TypeScript | TypeScript | Each runtime's binary echo |
| Go, PHP, Python and Rust to TypeScript | TypeScript | Each runtime | TypeScript binary echo |

Both `PolyglotWorkflow` results get the checks that
`python_worker/scripts/polyglot_workflow_smoke.py` applies to the PHP
workflow, with the workflow runtime and queue of the run. Each binary
round-trip starts with the type-matrix payload; the workflow adds
`binary_native`, the fixture's 18 bytes in its runtime's native bytes type,
and sends the record to the echo activity. The TypeScript client requires:

- the workflow input and the echoed value to come back unchanged;
- the expected workflow and activity runtimes;
- the activity's Avro codec observation: its Avro package, the
  `durable_workflow.protocol.Value` schema, fingerprint `e2a33dff55802237` and
  single-object framing;
- native bytes evidence at both boundaries, distinct from the UTF-8 text
  companion: Go `[]byte`, PHP `AvroBinaryValue`, Python `bytes`, Rust
  `AvroValue::Bytes` and TypeScript `Uint8Array`.

The Go and TypeScript workflows also compare the echoed record, bytes
included, with the record they sent. A TypeScript `number` that is a safe
integer encodes as an Avro long, so a whole-number double from another runtime
comes back as a long; the type-matrix payload has no whole-number doubles.

Before it starts any workflow, the TypeScript client checks each worker's registration
and advertised SDK version against the tuple, and the Go version against
`go_worker/go.mod`. The TypeScript workers advertise
`durable-workflow-typescript/<version>`, and every TypeScript echo also
reports the installed version and the registry integrity from
`package-lock.json`.

### TypeScript SDK pin

`typescript_worker/package.json` pins `@durable-workflow/sdk` to one exact
npm version, and `qualified-artifact-tuple.json` names the same version as
`sdk-typescript`. `package-lock.json` records the registry tarball and its
SHA-512 integrity, and the image installs it with `npm ci`, which refuses any
other bytes. The image also checks that the installed package is the pinned
version, and runs the TypeScript sources in `typescript_worker/src` with
Node.js 24 type stripping. To move the pin, set the new version in
`package.json` and the tuple, then run
`npm install --package-lock-only --ignore-scripts` in `typescript_worker`.

## PHP worker contracts

The PHP worker's unit contracts run against the published PHP SDK in a Docker
build stage. From the repository root:

```bash
while IFS= read -r assignment; do export "$assignment"; done \
  < <(conformance/polyglot/scripts/resolve-current-artifacts.sh)
docker build --target contracts --build-context polyglot=conformance/polyglot \
  --build-arg DURABLE_WORKFLOW_PHP_SDK_VERSION \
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

Set `SAMPLE_APP_SERVER_VERSION` or `SAMPLE_APP_SERVER_IMAGE` to select
another Server image; only native 3.x images are accepted, because the Compose
topology has no PHP bootstrap job, queue worker or scheduler. The resolver
prints every effective artifact before Compose starts.

To test another version of an SDK, run `python3 -I conformance/use_sdk.py <sdk> <source>`
at the repository's root. The source is a commit, the package of a
release-candidate run, or a published version, and the same command moves the
pin after a release. It updates the tuple and every manifest and lock file
together. The Sample App keeps its own copy of the tuple for its apps; update
both after a release.
