# Installed activity failure matrix

Run each producer and workflow reader in separate workers and task queues
on a disposable [Server 3.77.1](https://github.com/durable-workflow/server/releases/tag/3.77.1)
container. Each workflow schedules the foreign activity with one empty Avro
map and two allowed attempts. The activity throws the shared
`retryable_outer_classification_keeps_inner_stop` case. The runner checks
the committed type, message, non-retryable flag and exact Avro details frame,
the receiving workflow's decoded details, one activity attempt, and no retry.

All five SDKs can produce and catch the failure. The 20 directed pairs cover
each SDK as a producer and as a workflow receiver. The
[causes matrix](../causes/README.md) covers the causes below a failure.

## Prepare the adapters

Install from the public package sources. The runner verifies the exact archive
digests in `run.py` before it starts the container. Each cell observes both
adapters' installed identities. Go must report the public module version and
Go checksum without a replacement in `go version -m`. PHP reports its
Composer version, published ZIP reference, and archive checksum. Python reports
its version and requires a PyPI index install without direct URL metadata.
Rust reports the linked SDK version and the checksum embedded from its lockfile.
TypeScript reports its version and the digest of its installed files.
The runner also compares installed PHP `src/` and Python `durable_workflow/`
file paths and bytes to the pinned archives. The probes check that the runtime
loads the SDK from those directories. Generated Python bytecode is omitted.

| Adapter | Package and artifact | Command |
| --- | --- | --- |
| Go | `go.durable-workflow.com/sdk@v1.27.0`, public Go proxy ZIP | In the [Go fixture](https://github.com/durable-workflow/sdk-go/tree/v1.27.0/scripts/conformance/failure_envelope) from the v1.27.0 tag, run `go get go.durable-workflow.com/sdk@v1.27.0`. Then build it with `GOWORK=off go build`. Use the resulting executable. |
| PHP | `durable-workflow/sdk:3.70.0`, Composer dist ZIP from commit `c745ec37d219168f8385717b91b1f48c635f622a` | `php php.php <vendor/autoload.php>` with PHP CLI and pcntl. |
| Python | `durable-workflow==2.64.0`, PyPI wheel | Install with `pip install --index-url https://pypi.org/simple durable-workflow==2.64.0`. Use the virtualenv's Python with `-I` and the [Python adapter](https://github.com/durable-workflow/sdk-python/blob/2.64.0/scripts/conformance/activity_failure/adapter.py) from that tag. |
| Rust | `durable-workflow = "=6.17.0"`, crates.io archive | `cargo build --locked -j 2 --manifest-path rust/Cargo.toml`. Match the archive hash to `durable-workflow` in the lock before using the executable. |
| TypeScript | `@durable-workflow/sdk@0.7.0`, npm registry tarball | In a checkout of the `v0.7.0` tag, run `scripts/conformance/install.sh` with the tarball from `npm pack @durable-workflow/sdk@0.7.0`. Use Node.js 22.18 or later with the checkout's [`scripts/conformance/failure_envelope/adapter.ts`](https://github.com/durable-workflow/sdk-typescript/tree/v0.7.0/scripts/conformance/failure_envelope), because the adapter isn't part of the package. |

Create a local JSON object keyed by `go`, `php`, `python`, `rust` and
`typescript`. Each entry has `version`, the path to its `artifact`, and the
command as an `argv` array. Use absolute paths when referencing a local
adapter. The `typescript` entry also has the tag's 40-character commit as
`source_revision` and the checkout's absolute path as `source_checkout`. The
runner checks that the tarball's `src/` and `package.json`, and the checkout's
adapter scripts, equal that commit's.

The runner appends `worker activity <queue>`, `worker workflow <queue>`, or
`run <workflow_queue> <activity_queue> <workflow_id>`. The Rust command also
has `export <workflow_id> <run_id>` for the common readback. Worker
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
The [checked-in installed receipt](installed-native-3.77.1.json) records all 20
passing directions. Shared contract CI exercises the strict receipt validator.
