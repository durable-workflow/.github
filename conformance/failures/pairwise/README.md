# Installed activity failure matrix

Run each producer and workflow reader in separate workers and task queues
on a disposable [Native 3.35.0](https://github.com/durable-workflow/server/releases/tag/3.35.0)
container. Each workflow schedules the foreign activity with one empty Avro
map and two allowed attempts. The activity throws the shared
`retryable_outer_classification_keeps_inner_stop` case. The runner checks
the committed type, message, non-retryable flag and exact Avro details frame,
the receiving workflow's decoded details, one activity attempt, and no retry.

Go v0.1.0 can produce the failure. Its workflow dispatcher cannot expose a
catchable terminal activity failure, so the three Go receiver cells are
recorded as unqualified. The published envelope classifies native wraps before
reporting and carries no portable cause chain. The remaining cause work is
tracked in [Server #1477](https://github.com/durable-workflow/server/issues/1477).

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
| Go | `go.durable-workflow.com/sdk@v0.1.0`, public Go proxy ZIP | Build the [Go fixture](https://github.com/durable-workflow/sdk-go/tree/07202462b1b15774b0471c1325112546c2fe7428/scripts/conformance/failure_envelope) with `GOWORK=off go build`. Use the resulting executable. |
| PHP | `durable-workflow/sdk:3.46.0`, Composer dist ZIP from commit `bbb47d6a6fdb7f3a27e301584db8a7a1949ed253` | `php php.php <vendor/autoload.php>` with PHP CLI and pcntl. |
| Python | `durable-workflow==2.39.0`, PyPI wheel | Install with `pip install --index-url https://pypi.org/simple durable-workflow==2.39.0`. Use the virtualenv's Python with `-I` and the reviewed [Python adapter](https://github.com/durable-workflow/sdk-python/blob/fe3227d1781f2df6cd78e4372f10821573461a02/scripts/conformance/activity_failure/adapter.py). |
| Rust | `durable-workflow = "=5.5.2"`, crates.io archive | `cargo build --locked -j 2 --manifest-path rust/Cargo.toml`. Match the archive hash to `durable-workflow` in the lock before using the executable. |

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
The [checked-in installed receipt](installed-native-3.35.0.json) has nine passing
directions, three unqualified Go receiver directions, and the open cause gap.
Shared contract CI exercises the strict receipt validator.
