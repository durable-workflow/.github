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

The [receipt](receipt-installed-native-3.80.0.json) of the newest full run
used the published
[Server 3.80.0](https://github.com/durable-workflow/server/releases/tag/3.80.0)
image, Go SDK 1.28.1, PHP SDK 3.71.1, Python SDK 2.65.1, Rust SDK 6.18.1 and
TypeScript SDK 0.8.0. All 25 producer and reader directions passed.
