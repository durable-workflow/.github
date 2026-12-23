# Cross-SDK activity failure cause pairings

This runner qualifies the portable cause chain from
[Server #1477](https://github.com/durable-workflow/server/issues/1477) across
SDKs. It uses the [shared two-cause fixture](../activity-failure-causes-v1.json)
on one disposable Native with `DW_ACTIVITY_FAILURE_CAUSES_ENABLED=true`. It
also sets `DW_ENV_AUDIT_STRICT=1`, so the strict environment audit must accept the
setting.

Each cell pairs a producer SDK's activity worker with a reader SDK's workflow
worker, on separate task queues. The activity raises the classified
`ledger.limit_exceeded` failure with Avro long 7 and the two native portable
causes. The first attempt is retryable and later attempts are not. The
workflow lists the nested `ledger.storage_busy` type as non-retryable and
allows three attempts, so a cause type can't stop retries.

For every cell the runner checks the following:

- **Retained events.** Native's portable export holds one
  `ActivityRetryScheduled` after attempt 1 and one `ActivityFailed` at
  attempt 2. Both carry the exact ordered list (173 encoded bytes), the outer
  type and message, and the Avro details. Only the terminal event sets the
  flag, and the activity snapshot doesn't copy the list.
- **Workflow catch.** The reader's workflow catches the outer exception, the
  flag, the decoded details and both causes in order.
- **Export.** Every supplied SDK exports the run with
  `?schema=durable-workflow.portable.history-export&schema_version=1` and
  verifies the four-member envelope. Apart from `exported_at`, the body must
  equal Native's.
- **Replay.** Every SDK cold-replays every SDK's export offline and observes
  the same catch.

## Adapters

Each SDK keeps its adapter next to its other conformance scripts:

| SDK | Adapter |
| --- | --- |
| Go | [`scripts/conformance/activity_failure_causes`](https://github.com/durable-workflow/sdk-go/tree/main/scripts/conformance/activity_failure_causes), built with `CGO_ENABLED=0 go build` in that directory |
| PHP | [`scripts/conformance/activity_failure_causes/adapter.php`](https://github.com/durable-workflow/sdk-php/tree/main/scripts/conformance/activity_failure_causes) |
| Python | [`scripts/conformance/activity_failure_causes/adapter.py`](https://github.com/durable-workflow/sdk-python/tree/main/scripts/conformance/activity_failure_causes) |
| Rust | [`scripts/conformance/activity_failure_causes`](https://github.com/durable-workflow/sdk-rust/tree/main/scripts/conformance/activity_failure_causes), built with `cargo build --manifest-path` |
| TypeScript | [`scripts/conformance/activity_failure_causes/adapter.ts`](https://github.com/durable-workflow/sdk-typescript/tree/main/scripts/conformance/activity_failure_causes), run with Node.js |

An adapter takes these verbs:

- `worker activity QUEUE` and `worker workflow QUEUE`, which stop on SIGTERM.
- `run WORKFLOW_QUEUE ACTIVITY_QUEUE WORKFLOW_ID`, which prints
  `{"workflow_id", "run_id", "observed"}`.
- `export WORKFLOW_ID RUN_ID OUT_FILE`.
- `replay ENVELOPE_FILE`, which prints `{"observed"}`.

The workflow type is `conformance.failure.causes.workflow` and the activity
type is `conformance.failure.causes.activity`. All adapters must author the
same activity command: three attempts, one zero backoff interval, a 10-second
start-to-close timeout, and `ledger.storage_busy` as the only non-retryable
type. Otherwise a cold replay of another SDK's history diverges. The runner
sets `DW_REPLAY_ENDPOINT` and `DW_REPLAY_TOKEN_FILE`.

Describe the adapters in a JSON object keyed by SDK. Give each entry an
absolute `argv` and a `version`, which is the release or commit under test.
Then run this from this directory:

```sh
python3 -I run.py adapters.json --image "$NATIVE_IMAGE" --server-commit "$SERVER_COMMIT" \
  --work "$WORK_DIR" --container-prefix "$AGENT_NAME"
```

By default the runner checks every ordered producer and reader pair,
including an SDK paired with itself. Use `--pair php:rust` to select cells.
The receipt and worker logs stay in the work directory. The runner exits
nonzero when any cell fails.

The [server main receipt](receipt-server-1fe9cad81.json) is the first full run.
It used Native built from server `1fe9cad81` and the SDK mains that carry the
causes: Go `24fbbd3`, PHP `e889a2b`, Python `ae80b6c` and Rust `c81ea04`. All 16
producer and reader directions passed, and so did all 256 export and replay
combinations.

The [installed-release receipt](receipt-installed-native-3.54.0.json) reruns
the matrix with the published releases: the
[Native 3.54.0](https://github.com/durable-workflow/server/releases/tag/3.54.0)
image `durableworkflow/server:3.54.0@sha256:f491ceeb00ef6731c24e8f7d365377fcf8e93de646a8dc6d35054cfe40a3ef8e`
(server `ecb38bea7`), PHP SDK 3.53.0 from Packagist, Python SDK 2.45.0 from
PyPI and Rust SDK 5.13.0 from crates.io. Go v1.0.0 was not tagged yet, so Go
is sdk-go main `6596b98` resolved through the module proxy. Each adapter is
the one in its SDK at that release tag (Go: that commit), built or installed
against the published package instead of the checkout. All 16 directions and
all 256 export and replay combinations passed.

The [Go v1.0.0 receipt](receipt-installed-native-3.54.0-go-1.0.0.json) reruns
the full matrix with every SDK installed from its release: the same Native
3.54.0 image and the same PHP 3.53.0, Python 2.45.0 and Rust 5.13.0 adapters,
with Go v1.0.0 (`go.durable-workflow.com/sdk v1.0.0`, commit `7ed2afa`) from
the module proxy and the adapter from its v1.0.0 tag. All 16 directions and
all 256 export and replay combinations passed.

The [five-SDK receipt](receipt-installed-native-3.75.1.json) adds TypeScript.
It used the published
[Native 3.75.1](https://github.com/durable-workflow/server/releases/tag/3.75.1)
image, Go SDK 1.22.0, PHP SDK 3.65.2, Python SDK 2.57.1, Rust SDK 6.10.0 and
TypeScript SDK 0.6.0. All 25 producer and reader directions passed.
