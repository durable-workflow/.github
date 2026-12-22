# Cross-SDK saga compensation and restart

This experiment runs Go, PHP, Python, Rust and TypeScript workflows that reserve
two steps, encounter an intentional activity failure, then compensate in reverse
order. Each workflow runtime runs compensation in all five languages. The
twenty-five directions check the completed result, persisted activity order, and
outputs from both compensation activities. The planned reservations and
compensation use fixture activities. The published Server saga runner has
separate PHP/Python scenarios.

## Run the published saga matrix

Run this from `conformance/polyglot` with Docker Compose available:

```sh
scripts/sdk-sagas.sh
```

It uses the repository's pinned published Server and SDKs, with the Go SDK
pinned in `go_worker/go.mod` and the TypeScript SDK in
`typescript_worker/package.json`, and creates its own isolated stack. All five
workers share one task queue, and the Server routes each task to a worker that
registered its workflow or activity type. In all twenty-five workflow/compensation
directions it runs, in order:

1. `sagas/client.py`: completed reverse-order compensation.
2. `sagas/client.py --compensation-failure`: the terminal compensation failure.
3. `sagas/restart_client.py`: the workflow worker stops at the persisted
   restart boundary, the signal is recorded while it is absent, and a new
   container finishes the run and its compensation.
4. `sagas/effect_recovery_client.py`: the committed-effect recovery described
   in the last section. `scripts/sdk-saga-effect-recovery.sh` runs only this
   step.

This repository's `published SDK sagas` CI job runs the command. The runner
removes its containers, network, images and disposable ledger on exit.

### Go workflows and compensations

The Go SDK has no `Saga` type. `sample-app.saga.go.compensate-*` records each
compensation after its reservation succeeds. When an `*ActivityError` ends the
workflow body, it calls the compensations by hand in reverse order and stops at
the first one that fails. That failure closes the run with an
`ApplicationError` of type `SagaCompensationFailed`. Its message and details
name the initiating failure and the failed compensation activity. The
completion, compensation-failure, restart and committed-effect checks are the
same for the Go cells.

A Go handler takes exactly one input struct. The runners start a Go workflow
with one `{"marker", "scenario"}` record. Workflows in every runtime call a Go
compensation with one `{"marker", "recover_effect"}` record. A Go workflow sends
the same record to PHP, Python, Rust and TypeScript compensations, and those
fixtures unwrap it. The Go restart workflows are `sample-app.saga.go.restart-compensate-*`
and wait in `workflow.AwaitCondition`, so they record `ConditionWaitOpened`
like PHP and Python.

### TypeScript workflows and compensations

`sample-app.saga.typescript.compensate-*` registers each compensation with
`ctx.saga().addCompensation()` after its reservation succeeds, and calls
`compensate()` with the `ActivityFailure` that ended the forward steps. A
compensation that fails closes the run as `SagaCompensationFailed`, whose
message names both failures. The restart workflows are
`sample-app.saga.typescript.restart-compensate-*` and wait in `ctx.condition`,
so they record `ConditionWaitOpened`. TypeScript runs every case in every
direction.

## Run the walkthrough manually

This manual walkthrough uses the
[Sample App](https://github.com/durable-workflow/sample-app) playground as the
disposable local Server. Run the playground commands from a Sample App
checkout and the worker commands from `conformance/polyglot`; the PHP worker
needs a Composer install of `durable-workflow/sdk` two directories above it.
Use only a disposable local Server, never a customer namespace. The first playground
workflow finishes before returning and leaves the local stack up.

```sh
scripts/playground doctor
PLAYGROUND_COMPOSE_PROJECT=conformance-saga scripts/playground rust
```

Set the runtime URL printed by the playground. In Codespaces this normally
uses `host.docker.internal`; on a local host it normally uses `127.0.0.1`.
The token below belongs only to the disposable stack. Set these values in
each terminal:

```sh
export DURABLE_WORKFLOW_RUNTIME_URL=http://host.docker.internal:18082
export DURABLE_WORKFLOW_NAMESPACE=default
export DURABLE_WORKFLOW_TASK_QUEUE=conformance-saga
export DURABLE_WORKFLOW_WORKER_TOKEN=playground-token
export DURABLE_WORKFLOW_CLIENT_TOKEN=playground-token
```

Start each worker in a separate terminal:

```sh
cargo run --quiet --locked --manifest-path rust_worker/Cargo.toml --bin saga_compensation_worker
```

```sh
php sagas/php_worker.php
```

```sh
python sagas/python_worker.py
```

```sh
(cd go_worker && POLYGLOT_GO_MODE=saga go run ./matrix)
```

```sh
(cd typescript_worker && npm ci --ignore-scripts &&
  DURABLE_WORKFLOW_SERVER_URL="$DURABLE_WORKFLOW_RUNTIME_URL" \
  DURABLE_WORKFLOW_AUTH_TOKEN="$DURABLE_WORKFLOW_WORKER_TOKEN" \
  POLYGLOT_TYPESCRIPT_MODE=saga node src/matrix/main.ts)
```

Then run the client from a sixth terminal:

```sh
python sagas/client.py
```

The client reports each completed direction and ends with
`25/25 saga compensation directions completed`. A missing handler, mismatched
activity result, absent planned failure, or out-of-order compensation fails the
run.

With the same disposable stack and workers, exercise a terminal compensation
failure in all twenty-five directions:

```sh
python sagas/client.py --compensation-failure
```

This input makes `undo-second` fail on its first attempt. The client requires
the typed `SagaCompensationFailed` terminal event, both recorded activity
failures, and no scheduled `undo-first`. The ordinary client command above
still checks that both compensations complete in reverse order.

To check cold replay before compensation, leave the disposable stack and all
workers up. Choose each combination of `go`, `php`, `python`, `rust` and
`typescript` for the workflow and compensation flags. Restart the worker for
the workflow language in each pair. The commands below show PHP with Python compensation.

For each row, start one workflow with its flags:

```sh
python sagas/restart_client.py start \
  --workflow-runtime php --compensation-runtime python
```

After it prints `restart_boundary`, stop the selected parent worker and wait
for that process to exit. While it is stopped, deliver the signal using the
printed ID and the same flags:

```sh
python sagas/restart_client.py signal <workflow-id> \
  --workflow-runtime php --compensation-runtime python
```

Start a new process for that parent worker, keeping the other workers running,
then verify the resumed run with the same flags:

```sh
python sagas/restart_client.py verify <workflow-id> \
  --workflow-runtime php --compensation-runtime python
```

The boundary is a persisted signal wait after the first reserve; verification
requires exactly one wait and signal before the second reservation, one
completion of each reserve, and reverse-order compensation by the selected
runtime. Go, PHP, Python and TypeScript record a `ConditionWaitOpened`. Rust
records `SignalWaitOpened`. Match the run ID from `start` to the run ID from
`verify`. Record both parent worker process identities and the signal/verify
order for each run.

Record the UTC time, exact published Server, Go, PHP, Python, Rust and
TypeScript versions, twenty-five completed directions, twenty-five
terminal-compensation-failure directions, and twenty-five restart outcomes on the
[conformance audit](https://github.com/durable-workflow/.github/issues/122).

Stop the workers, then remove only this local stack and its volumes:

```sh
PLAYGROUND_COMPOSE_PROJECT=conformance-saga scripts/playground down rust
```

## Recover after a compensation commits an external effect

Run this from `conformance/polyglot` with Docker Compose available:

```sh
scripts/sdk-saga-effect-recovery.sh
```

The command uses the repository's pinned published Server and SDKs and
creates its own isolated stack. It runs all twenty-five workflow and compensation
language pairs. In each pair, the second-step compensation commits a reversal
in a separate SQLite service and waits before reporting completion. The runner
observes the commit, kills the compensation worker, and starts a new container.

The replacement must retry the same compensation with a new attempt ID. The
downstream service returns the original reversal for the same operation key.
The client checks both delivery receipts, the original run ID, the timeout
that caused the retry, and the completed reverse-order compensation results.
Each JSON line identifies the run, the two attempts, their worker containers,
and the single downstream effect.
The runner removes its containers, network and disposable ledger on exit.

The downstream service owns idempotency for the operation key. Use an
equivalent application contract when a worker can stop between committing a
reversal and reporting its completion.
