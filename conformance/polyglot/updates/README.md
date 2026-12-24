# Published SDK workflow updates

Run all twenty-five Go/PHP/Python/Rust/TypeScript client/update-handler directions from
`conformance/polyglot` with Docker Compose and Node.js:

```bash
while IFS= read -r assignment; do export "$assignment"; done \
  < <(scripts/resolve-current-artifacts.sh)
SDK_UPDATES_COMPOSE_PROJECT_NAME=conformance-sdk-updates scripts/sdk-updates.sh
```

To check authored validators, use the same command as the hosted update check,
with the same assignments:

```bash
SDK_UPDATES_COMPOSE_PROJECT_NAME=conformance-update-validators scripts/sdk-updates.sh --validators
```

From every Go/PHP/Python/Rust/TypeScript client to the PHP, Python, Rust and
TypeScript workers, the authored echo validator approves the original input
and the handler returns its recorded result. From the PHP, Python and Rust
clients, a second input must return the SDK's typed pre-acceptance rejection
for the original run. Its
history must contain one `UpdateRejected` audit event and no acceptance,
application or completion for that request. Worker logs confirm the approval
and detect an invalid input entering the handler. The validated update
requires a live worker before acceptance. The existing unvalidated echo
still exercises acceptance with workers offline, replacement and duplicate
recovery on the same tuple.

The checked-in tuple pins published Server, PHP/Python SDK packages and Rust
crate versions, `go_worker/go.mod` pins the published Go SDK and
`typescript_worker/package.json` the published TypeScript SDK. The command
builds the existing workers, starts an isolated MySQL and native Server stack,
and exercises each of the five client languages against each of the five
handler languages. These are client-to-handler directions.
The Server's existing update experiment separately covers its embedded probe,
PHP process boundary, Python SDK surface fixtures, validators and diagnostics.

The Rust worker's registration includes handler argument contracts and declared
signals that Server records when starting a run.

Each call checks the named handler's result through the real SDK client and
persisted `UpdateAccepted`/`UpdateCompleted` history. It then kills all five
workers, accepts an update while those processes are absent, starts replacements,
and requires the same update/run identities and one completion. Repeating the
request returns that original completion. A failed Rust handler must persist a
failed update while leaving its workflow live. All five original workflows
finish once after a signal.

Set `SDK_UPDATES_FINISH_RACE_REPETITIONS` to run up to twenty additional Rust
runs after the matrix. Each receives three signals and one stateful update,
then receives its completion signal immediately after the update acknowledgement.
The command requires the original run, exact final state, one workflow completion
and one application of each signal. Actions runs ten repetitions. This probes
the replay window without waiting for an extra query or signal-wait checkpoint.
It uses the same published packages and isolated stack.

A second workflow, `polyglot.<sdk>.update-views`, returns what an update's handler sees. The rule for
all SDKs: **everything that is applied before the update, never the update itself.** An application that
adds up its updates would otherwise count one twice.

- **One task:** without a worker, the run gets a signal, two updates, another signal and a third update.
  The new worker gets all of them with one task. The second handler sees the first update and the first
  signal, the third one sees all before it.
- **Replay:** the workers are killed and replaced. The answers, the query and the next update still agree.
- **Validator** (not Go, see above): it refuses an update that expects anything but what the validator
  sees. The one it accepts returns the same view from its handler.
- **Upgrade:** `scripts/sdk-timers.sh --sdk-application-upgrades` does two updates on the previous Server and a
  third one on the current Server, for PHP, Python and Rust.

A result error prints the current run, complete history, API diagnostics and registered workers
before cleanup. These bounded observations retain the original error and help
distinguish an undelivered task from failed replay or an absent worker.

The PHP 2.x recipe also enabled Apache poll metadata in its Server container.
Native Server 3.x has no Apache front end, so failure logs contain only the
native Server's own output alongside the Rust replay and callback records.

The Python client must raise `UpdateFailed` with the handler's message and
matching workflow, run, update and failure IDs. Repeating that failed request
must return the same error identities with one durable failed completion.

A Rust query and update inspect the same original workflow input and committed
signals before and after worker replacement, including a map argument, one nested
array argument and no arguments. The update result must also match
its persisted completion. This exercises the immutable state snapshot that a
stateful handler uses to reconstruct its input and prior signal deliveries.
The Rust workflow consumes these three signals before waiting for completion.

All twenty-five client/handler directions also increment workflow state. Each original
run accumulates five changes and records their request identities in order.
Queries must return this accumulated value without adding workflow history.
After all workers are killed, another increment and its duplicate are admitted
for each run. Fresh workers must recover the prior state, apply that increment
once and return the original accepted identity. Repeating the earlier completed
updates through all five clients returns their original results, while queries
retain the latest state. Each final workflow result must contain that same state.
The queued mutation recovery check allows 90 seconds for the normal 60-second
task lease to expire after SIGKILL. It repeats only the same accepted request,
reports the measured wait and fails on changed identities, failed outcomes or
an expired recovery budget. A short HTTP wait returning acceptance does not
complete this recovery check.

Python uses its bound update and query methods. Go registers `echo`,
`validated-echo` (with `worker.RegisterUpdateValidator`) and `increment` with
`worker.RegisterUpdate` and `counter` with `worker.RegisterQuery`. Its handlers
change a state value that the workflow stores with `workflow.WithValue`, and
replay rebuilds that state from the recorded updates. PHP reconstructs state through
the documented committed-history context. Rust reconstructs a typed workflow
instance and queries its detached replayed state. PHP and Rust update handlers
apply the current request after recovering earlier applied updates. Server
records the new application when it commits the handler's completion. TypeScript
registers `echo`, `validated-echo` (with its validator) and `increment` with
`ctx.setUpdateHandler` and `counter` with `ctx.setQueryHandler`. Its handlers
change local variables of the workflow function, which replay rebuilds. These
authoring surfaces share the same durable outcome.

### Go cells

Go runs as a client and as a handler in every phase that iterates the client
and handler languages: the echo directions, stateful
increments and queries, the accepted increment while all workers are absent,
replacement and completed duplicates, and the final completion. Because a Go
workflow handler takes one input struct, the runner starts `polyglot.go.updates`
with one `{"request": <workflow ID>}` record. The Go client
(`POLYGLOT_GO_MODE=update-client`) submits through `client.StartUpdate` with
the request ID and reads `UpdateHandle.Result`.

The Go client approves updates through the PHP, Python, Rust and TypeScript
validators.
These validator cells are not applicable to Go:

| Cell | Reason |
| --- | --- |
| Any client to the Go validator | Go SDK v0.35.0 sends query contracts only for protected queries. `polyglot.go.updates` declares the `counter` query without a contract, so Native does not treat its workflow contract as durable. Native then admits `validated-echo` without calling the registered Go validator, and a refused input reaches the handler. |
| Validator refusal from the Go client | The Go client's `*client.Error` carries the `update_validator_rejected` code and HTTP 422, but not the validator message or the refused update ID that this check compares with the `UpdateRejected` audit event. |

### TypeScript cells

TypeScript runs as a client and as a handler in the same phases as Go, and the
other four clients also exercise its validator, with approvals from every client
and refusals from the PHP, Python and Rust clients. The TypeScript client
(`POLYGLOT_TYPESCRIPT_MODE=update-client`) submits through `WorkflowHandle.update`
with the request ID and prints the result it returns.

This validator cell is not applicable to TypeScript:

| Cell | Reason |
| --- | --- |
| Validator refusal from the TypeScript client | `WorkflowUpdateFailedError` in `@durable-workflow/sdk` 0.5.4 carries the workflow ID, update ID, `update_validator_rejected` reason and validator message, but not the run ID or the HTTP status that this check compares. |

The queued echo, committed snapshot, handler failure and finish race stay
Rust-only.

The installed Rust crate must return `UnsupportedUpdateValidators` for a
registration contract with an empty validator name. Rust SDK 4.25.0 and later
support authored pre-accept update validators on compatible Server versions.
The registration check covers malformed declarations. Use `--validators` for
authored validator execution. Loss during an external effect and other update
ordering races require their own checks.

The command prints the exact tuple, Server digest, UTC interval, SDK results,
run/update identities and relevant durable events. Report the scenario outcomes
on the owning issue. Its exit trap removes the task stack, volumes and worker
images on success or failure. If externally interrupted, clean up with the same
project name:

```bash
COMPOSE_PROJECT_NAME=conformance-sdk-updates \
  docker compose -f docker-compose.yml down --volumes --remove-orphans
```
