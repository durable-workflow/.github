# Installed activity failure matrix

Run each producer and workflow reader in separate workers and task queues
on a disposable [Native 3.53.0](https://github.com/durable-workflow/server/releases/tag/3.53.0)
container. Each workflow schedules the foreign activity with one empty Avro
map and two allowed attempts. The activity throws the shared
`retryable_outer_classification_keeps_inner_stop` case. The runner checks
the committed type, message, non-retryable flag and exact Avro details frame,
the receiving workflow's decoded details, one activity attempt, and no retry.

All four SDKs can produce and catch the failure. The 12 directed pairs cover
each SDK as a producer and as a workflow receiver. The published envelope
classifies native wraps before reporting and carries no portable cause chain.
The remaining cause work is tracked in [Server #1477](https://github.com/durable-workflow/server/issues/1477).

## Prepare the adapters

Install from the public package sources. The runner verifies the exact archive
digests in `run.py` before it starts the container. Each cell observes both
adapters' installed identities. Go must report the public module version and
Go checksum without a replacement in `go version -m`. PHP reports its
Composer version, published ZIP reference, and archive checksum. Python reports
its version and requires a PyPI index install without direct URL metadata.
Rust reports the linked SDK version and the checksum embedded from its lockfile.
The runner also compares installed PHP `src/` and Python `durable_workflow/`
file paths and bytes to the pinned archives. The probes check that the runtime
loads the SDK from those directories. Generated Python bytecode is omitted.

| Adapter | Package and artifact | Command |
| --- | --- | --- |
| Go | `go.durable-workflow.com/sdk@v1.0.0`, public Go proxy ZIP | In the [Go fixture](https://github.com/durable-workflow/sdk-go/tree/7ed2afadba89ecb64dc1525d9a250f98811628ae/scripts/conformance/failure_envelope) from the v1.0.0 tag, run `go get go.durable-workflow.com/sdk@v1.0.0`, because its `go.mod` still requires v0.35.0. Then build it with `GOWORK=off go build`. Use the resulting executable. |
| PHP | `durable-workflow/sdk:3.52.0`, Composer dist ZIP from commit `bf3525f62559ba598afe6f486a6e450c543e80d1` | `php php.php <vendor/autoload.php>` with PHP CLI and pcntl. |
| Python | `durable-workflow==2.44.0`, PyPI wheel | Install with `pip install --index-url https://pypi.org/simple durable-workflow==2.44.0`. Use the virtualenv's Python with `-I` and the reviewed [Python adapter](https://github.com/durable-workflow/sdk-python/blob/fe3227d1781f2df6cd78e4372f10821573461a02/scripts/conformance/activity_failure/adapter.py). |
| Rust | `durable-workflow = "=5.12.1"`, crates.io archive | `cargo build --locked -j 2 --manifest-path rust/Cargo.toml`. Match the archive hash to `durable-workflow` in the lock before using the executable. |

Create a local JSON object keyed by `go`, `php`, `python` and `rust`. Each
entry has `version`, the path to its `artifact`, and the command as an
`argv` array. Use absolute paths when referencing a local adapter. The runner
appends `worker activity <queue>`, `worker workflow <queue>`, or
`run <workflow_queue> <activity_queue> <workflow_id>`. The Rust command also
has `export <workflow_id> <run_id>` for the common Native readback. Worker
processes stop on SIGTERM. Every command receives the loopback
`DW_REPLAY_ENDPOINT` and the path to a private `DW_REPLAY_TOKEN_FILE`.
The PHP identity command also receives the published ZIP path in
`DW_MATRIX_PACKAGE_ARCHIVE`.
Run with the Go CLI on `PATH` so the matrix can inspect the Go executable.

From this directory:

```sh
python3 -I run.py adapters.json --work "$WORK_DIR" \
  --container-prefix "$AGENT_NAME"
```

Use `--pair rust:php` to repeat an individual direction. A selected run writes a
partial receipt, which cannot qualify the full matrix. The runner keeps local
worker logs separate from the portable receipt and prints the receipt path.
The [checked-in installed receipt](installed-native-3.53.0.json) records all 12
passing directions and the open portable cause gap.

## TypeScript

The TypeScript SDK speaks worker protocol 1.20, so its directions run on
[Native 3.68.0](https://github.com/durable-workflow/server/releases/tag/3.68.0).
The other four adapters keep the pins above. TypeScript has no registry
release. Its adapter installs the tarball that `test/consumers/pack.sh` builds
from a pinned [sdk-typescript](https://github.com/durable-workflow/sdk-typescript)
commit, with the
[TypeScript adapter](https://github.com/durable-workflow/sdk-typescript/tree/main/scripts/conformance/failure_envelope)
from the same commit:

```sh
test/consumers/pack.sh
scripts/conformance/install.sh test/consumers/.pack/durable-workflow-sdk.tgz
```

Add a `typescript` entry to the adapter JSON with `version`, the tarball as
`artifact`, the 40-character `source_revision`, the absolute path of an
sdk-typescript checkout that contains that commit as `source_checkout`, and
`argv` set to Node.js 22.18 or later and the checkout's
`scripts/conformance/failure_envelope/adapter.ts`. Before it starts the
container, the runner checks the tarball's SHA-256, the digest of all its
files, and that its `src/` and `package.json` equal the pinned commit's. It
also checks that the checkout's adapter scripts equal the commit's. Each cell
compares the installed files' digest that the adapter reports with the
tarball's. The receipt records the commit in place of a published archive.

```sh
python3 -I run.py adapters.json --work "$WORK_DIR" \
  --container-prefix "$AGENT_NAME" --native 3.68.0 --typescript
```

`--typescript` runs the 8 directions with TypeScript as producer or reader and
writes a `typescript` receipt. Without it, `--native 3.68.0` runs all 20
directions of the five adapters. The
[TypeScript receipt](installed-native-3.68.0-typescript.json) records the 8
passing directions, and the [full receipt](installed-native-3.68.0.json) all 20.
Shared contract CI exercises the strict receipt validator.
