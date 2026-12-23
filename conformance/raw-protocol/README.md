# Raw protocol client

A small worker and control-plane client for the Durable Workflow Server that is built only from the published documentation, not from any SDK. It speaks the worker protocol over HTTP with its own Avro value codec. It drives each scenario through several legal orderings of its asynchronous steps and checks the Server's history and results against what the docs say.

It runs as a release gate for Native Server images. It catches protocol bugs the way a new SDK does: a reader who knows only the docs finds what they leave out and where the Server departs from them.

## Clean-room rule

Only these sources may inform the client:

- the docs site, especially the `polyglot/` pages;
- the protocol catalog at `https://durable-workflow.com/platform-protocol-specs.json` and the specs it links (worker and control-plane OpenAPI, JSON schemas);
- the codec contract, `docs/architecture/polyglot-codec-roundtrip.md` in the workflow repository;
- the shared fixtures in this repository's `conformance/` and `tests/fixtures/`.

SDK and Server source code are off limits. When the docs are missing or ambiguous, record a docs gap (what was needed, where you looked, what you assumed) instead of reading code. Docs gaps are findings, just like Server bugs.

## Running it

It needs Python 3.11 or later and only the standard library. Docker is needed for `--image`.

```bash
# Against an image: start one container, run every ordering, remove the container
python3 -I conformance/raw-protocol/run.py --image ghcr.io/durable-workflow/server:3.76.0

# Against a running Server
python3 -I conformance/raw-protocol/run.py --server http://127.0.0.1:8080 --token "$DW_AUTH_TOKEN"

# One scenario, every HTTP exchange printed
python3 -I conformance/raw-protocol/run.py --server ... --scenario signal-handler -v

# List the scenarios and orderings
python3 -I conformance/raw-protocol/run.py --list

# Offline tests: codec against the golden and framing vectors, scenario registry
cd conformance/raw-protocol && python3 -I -m unittest discover -s tests -t .
```

`--report` writes a JSON report (`durable-workflow.raw-protocol-report/v1`). It holds each ordering's outcome, error, run diagnostics from `/api/workflows/{id}/debug` and the tail of its HTTP exchanges.

## What it checks

Every ordering fails if it sees any of the following:

- a run stays `waiting` while nothing can wake it (no workflow task arrives within the ordering's wait);
- a signal or update is lost: received but never applied, or accepted but never closed, in a completed run;
- history is broken: sequences are not contiguous, there is not exactly one terminal event, or events follow the terminal event;
- the result differs from what the docs say it should be.

| Scenario | Orderings |
| --- | --- |
| `activity`: schedule, complete, retry; resume context on the activity-resumed task | `complete`, `fail-then-retry`, `resume-context` |
| `timer`: timers fire and wake the run in delay order | `one-timer`, `two-timers-reverse-authored` |
| `signal-handler`: a declared handler receives a signal whatever the order of start, registration and signal | `worker-first`, `start-before-registration`, `signal-before-registration`, `signal-while-first-task-leased`, `terminal-command-with-undelivered-signal` |
| `command-contract`: a declared signal wakes the run whatever else the contract declares | `signals-only`, `with-query-contract`, `with-query-name-only`, `with-update-name-only` |
| `signal-wait`: two signals are delivered to a signal wait in receipt order | `after-wait-opens`, `before-first-turn`, `during-first-turn` |
| `query`: query tasks answer control-plane queries; unknown queries are refused | `idle`, `while-task-leased`, `unknown-query` |
| `update`: validated updates are applied or rejected | `during-pending-activity`, `while-task-leased`, `before-first-turn` |
| `child`: a child's completion or failure resumes its parent | `child-completes`, `child-fails` |
| `parallel-group`: all-groups resolve in authored order; failure policies | `authored-order`, `reverse-order`, `middle-first`, `propagate-first-failure`, `cancel-remaining` |
| `race`: an activity races a timer; the loser is cancelled and its late result is inert | `activity-wins`, `timer-wins` |
| `cancellation-scope`: scope cancellation with a late activity stop acknowledgement, or the activity's result in its place | `ack-within-claim`, `ack-after-claim-ends`, `ack-much-later`, `ack-before-claim-ends`, `result-within-claim`, `result-after-claim-ends` |
| `continue-as-new`: an unapplied instance signal carries to the new run | `signal-after-transition`, `signal-during-transition` |
| `heartbeat-and-retry`: heartbeats, heartbeat timeout, start-to-close expiry and retry; a stale attempt's result is refused | `steady-heartbeats`, `heartbeat-stops`, `start-to-close-expires` |
| `terminate-and-cancel`: cancel asks a run to clean up and closes it at once if no worker has taken it; terminate closes it, and leased work sees `run_closed` | `cancel-before-first-turn`, `cancel-pending-activity`, `cancel-waiting-timer`, `cancel-twice`, `cancel-cleanup-too-slow`, `terminate-pending-activity`, `terminate-leased-task` |
| `worker-registration`: a worker's own heartbeats leave its open polls alone, another process's heartbeat ends them; the current registration token still polls after the stale window; registering again keeps a running activity's lease | `heartbeat-without-identity`, `heartbeat-same-process`, `heartbeat-another-process`, `poll-after-stale-window`, `register-again-during-activity` |
| `duplicate-start`: a start with the ID of an open run is refused, or returns that run with `use-existing`; the run keeps its input, its worker can follow the history, and it completes | `refused-while-activity-pending`, `refused-while-timer-pending`, `refused-before-first-turn`, `refused-while-first-task-leased`, `refused-while-paging-history`, `refused-while-last-task-leased`, `existing-returned-while-activity-pending`, `existing-returned-while-first-task-leased` |

Each ordering is a fixed sequence of steps, with no timing races, so a failure reproduces.

## Release gate

`run.py --image IMAGE` exits 0 only when every ordering passes, apart from the entries in [`known-failures.json`](known-failures.json). Each entry names the Server issue that the current release still has. If a listed ordering starts passing, the gate fails until someone removes the entry, so the list cannot go stale.

`.github/workflows/raw-protocol.yml` runs the gate on pull requests and pushes that touch this directory. It runs every ordering against `ghcr.io/durable-workflow/server:3.76.0`, where every ordering that isn't a known failure must pass. Other repositories can call it with `workflow_call`, passing `image` and `client_ref` (the `durable-workflow/.github` commit to run).

Native's release workflow runs the gate as its own job, without secrets, against the pushed candidate digest. That job checks out this repository at a pinned commit and runs `run.py --image`, and publishing the release index waits for it. A release has to pass every ordering, so the job uses `--strict`, which ignores `known-failures.json`. Without it, the first release that fixes a listed issue would fail, because its ordering passes.

`worker-registration/poll-after-stale-window` waits out the stale window that the Server advertises, 30 seconds by default, so it adds about 31 seconds to the gate.

## Findings

Docs gaps in worker heartbeats and registration ([docs issue 934](https://github.com/durable-workflow/durable-workflow.github.io/issues/934)), with what the client assumes:

- No page or spec names a process identity on a heartbeat or a registration. The client sends `process_metrics` with `process_id` (integer), `host` and `process_started_at` (strings) on both. The Server's worker description (`GET /api/workers/{workerId}`) shows these members once a heartbeat has sent them.
- The docs don't say which heartbeats end an open poll. The client follows [issue 892](https://github.com/durable-workflow/.github/issues/892): the worker's own never do, another process's does. On 3.74.0 the latter holds only for a poll without `registration_token`, so `heartbeat-another-process` leaves the optional token out of its workflow poll.
- The heartbeat answer isn't described. It carries `stale_after_seconds`, which the client uses as the stale window; the docs give only its default ([`DW_WORKER_STALE_AFTER_SECONDS`](https://durable-workflow.com/docs/polyglot/server-config-reference)).
- The docs don't say whether a stale registration may poll again with its current token. The client follows issue 892: it may.
- The Worker Protocol page says that registering again "releases the replaced registration's leases". Issue 892 says a running activity keeps its lease, which the client follows.

`duplicate-start` passes on 3.74.0. A refused start adds a `StartRejected` event to the open run, and `use-existing` adds a second `StartAccepted`. Neither wakes the run or takes a step sequence.

Docs gaps in duplicate starts, with what the client assumes:

- No protocol page or spec says what a worker does with an event type it doesn't know. [History events](https://durable-workflow.com/docs/polyglot/history-events) asks a replayer to ignore unknown payload members only. The client looks up the event types it needs and passes over all others.
- The protocol pages don't say that replay passes over `StartRejected` and a later `StartAccepted`. Only the Go SDK page says so, for `StartRejected`. The client takes neither for a step, because their documented payloads have no `sequence`.
- `StartRejected` and `StartAccepted` can appear anywhere in an open run's history, also between a step's events. The docs don't warn about this. The client expects no fixed position.
- History events says that `StartAccepted` gives no workflow task and doesn't say it for `StartRejected`. The client assumes that neither does.
- [Starting a workflow](https://durable-workflow.com/docs/defining-workflows/starting-workflows#duplicate-policy) mentions the event of a refused start, but not the one that `use-existing` adds to the returned run.
- The docs don't say whether history pages of a claim can hold events recorded after the claim. They can on 3.74.0: a page fetched after the refusal ends with `StartRejected`, past the `last_history_sequence` that came with the task. The client reads until there is no page token and checks only that the sequence is contiguous.

Docs gaps, fixed on the docs site:

- Registration at the current protocol version requires `capability_manifest` with `local_activities`, `worker_sessions` and `sticky_execution` entries. The registration example omitted it and sent protocol version 1.0.
- A turn with no new command ends with `fail` and `failure.type: "WorkflowTaskWaitingForHistory"`, because `complete` refuses empty `commands`.
- A terminal command sent while a signal is still undelivered is deferred. The receipt says `outcome: "completed"`, but `run_status` stays open and a delivery task follows.
- A worker needs the `workflow_updates` capability to be leased update tasks.
- The activity heartbeat body is the attempt fence plus top-level progress snapshot fields. `worker_id` and `progress` are refused.
- The workflow-task lease is not five minutes; `lease_expires_at` gives its end.

Docs gaps from durable-workflow/durable-workflow.github.io issue 855, now covered by the docs site, and what the client follows:

- The [workflow task command reference](https://durable-workflow.com/docs/polyglot/workflow-task-commands) lists every command, including signal and condition waits, selections, scope cancellation, and the parallel-group and selection fields.
- The [history event reference](https://durable-workflow.com/docs/polyglot/history-events) lists every event type and its payload, and the two event envelopes (`recorded_at` in worker history, `timestamp` in control-plane history).
- Signal, query and update bodies take `input` and `request_id` ([Server API reference](https://durable-workflow.com/docs/polyglot/server-api-reference#command-request-bodies)). Activity failures go in a `failure` object.
- A binary Avro map that repeats a key keeps its last value; only Avro JSON refuses it ([Map keys](https://durable-workflow.com/docs/polyglot/avro-value-protocol#map-keys)). The fingerprint hex is the wire byte order.
- When a signal creates a workflow task ([Worker Protocol](https://durable-workflow.com/docs/polyglot/worker-protocol#signal-delivery-tasks)). A query name the run does not declare is refused with 404 `rejected_unknown_query` and creates no query task.
