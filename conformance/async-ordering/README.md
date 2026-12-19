# Async ordering corpus, version 1

Phase 0 of the [TypeScript SDK](https://github.com/durable-workflow/.github/issues/763).
The SDK's primary authoring model is a replayed `async` function without a
sandbox. Before that model ships, it must prove that `Promise.all`, `race`,
`any` and `allSettled`, cancellation, `try`/`finally`, and a dependency upgrade
that adds an `await` all produce a deterministic order of durable steps.
[`scenarios-v1.json`](scenarios-v1.json) states that order in existing worker
protocol terms, so any SDK can run it:

- commands;
- cancellation-scope routes;
- history events;
- all-groups;
- selections.

This is a source contract. It advertises no capability and qualifies no
release. Phase 1 of the TypeScript SDK replays every scenario, including the
randomized replays its plan requires. Go, PHP, Python and Rust can run the
scenarios their `bindings` mark as expressible, as a cross-check of the same
protocol shapes.

## Format

The corpus is one JSON document, `durable-workflow.async-ordering-corpus/v1`,
validated by [`scenarios-v1.schema.json`](scenarios-v1.schema.json).

| Field | Meaning |
| --- | --- |
| `status` | `source-contract-not-qualified` until an SDK records an installed result. |
| `minimum_worker_protocol_version` | The worker protocol the steps need. `1.20` adds explicit cancellation policy and cancellation scopes. |
| `selection_member_pairs` | The pairs Native admits in a two-member selection, as `server_capabilities.selection_member_pairs` advertises them. |
| `scenarios` | The cases below. |

Each scenario has these fields:

| Field | Meaning |
| --- | --- |
| `id` | Stable identifier. Fixtures are append-only: a changed scenario gets a new `id`. |
| `covers` | The behaviours the scenario proves, from the list in the schema. |
| `javascript` | The JavaScript construct the scenario pins. It is a sketch, not an SDK API. |
| `shape` | The workflow, in the language-neutral form described below. |
| `native_admission` | `admitted`, or `refused` for a shape Native does not accept. |
| `history` | One valid recorded execution. |
| `turns` | Replay checks: a history prefix and the steps the worker sends next. |
| `expected` | The run's outcome and result, or the refusal. |
| `upgrade` | Optional. A changed workflow and the outcomes replaying the recorded history may have. |
| `bindings` | How Go, PHP, Python, Rust and TypeScript express the shape, in that order. |

### Steps

A step is one durable action a worker sends, in order:

- `{"kind": "command", "sequence": n, "command": {...}}` is a workflow-task
  completion command, exactly as the worker protocol defines it.
  `sequence` is the authored sequence the command takes, or `null` for a
  command that takes none (`cancel_selection_operation` and the terminal
  commands).
- `{"kind": "route", "route": "cancellation-scopes/open", ...}` opens a
  cancellation scope through the workflow-task route. The scope takes the next
  authored sequence.
- `{"kind": "route", "route": "cancellation-scopes/deliver", ...}` prepares and
  delivers a requested scope cancellation at the scope member waiting at
  `sequence` (`call_kind` names the member's kind). It takes no new sequence.

`schedule_activity`, `start_timer`, `request_scope_cancellation` and a scope
opening take the next authored sequence, from 1. A group member's sequence is
its frame's `parallel_group_base_sequence` plus its `parallel_group_index`.
Native validates that relationship.

### History

History events use the replay-regression vocabulary:

- `sequence` is the event's position, from 1;
- `event_type`;
- `id` is `event-<sequence>`, which `SelectionResolved` names in
  `resolution_event_id`;
- `payload` holds the authored `sequence` and the fields that decide identity
  and order.

Every history starts with `WorkflowStarted`. Server-assigned identities are
deterministic placeholders: `activity-<sequence>`, `timer-<sequence>`,
`scope-1` and `scope-request-1`. A payload repeats the group frame of the
command that produced it. Payloads omit clocks, leases, tasks, attempt records
and the other fields a full export carries. A harness that builds offline
history fills them from these fields. Results and arguments are plain JSON
values, and the harness encodes each one with the `avro` payload codec.

### Turns

Give the worker the workflow input and the history prefix through
`history_through`. It must send exactly `steps`, in order, and then wait or
finish. An empty `steps` list means the worker sends nothing at that point: it
waits, without throwing, retrying or reporting an unhandled rejection.

- Concatenating every turn's steps gives the run's full step sequence.
- A cold replay of the whole history sends no steps and produces
  `expected.result`.
- A real run may cut tasks at fewer of these points, because ready wake-ups
  coalesce. Every prefix listed is a state a worker can be given, so the order
  must not depend on where the cut falls.

### Shape

`shape` is a list of statements. A harness translates it into its language's
workflow code, as each `bindings` entry describes.

| Statement | Meaning |
| --- | --- |
| `{"let": x, "await": e}` | Await `e` and bind its value. |
| `{"let": x, "start": e}` | Start `e` and bind its handle without awaiting it. |
| `{"set": x, "value": v}` | Assign a workflow-local value. |
| `{"do": e}` | Await `e` and discard its value. `e` may be a handle reference. |
| `{"return": v}` | Complete the workflow with `v`. |
| `{"try": [...], "catch": {"as": e, "body": [...]}, "finally": [...]}` | `catch` and `finally` are each optional, but one must be present. |
| `{"scope": s, "shield_parent": false, "body": [...]}` | Run `body` in a new cancellation scope named `s`. |
| `{"cancel_scope": s, "reason": r}` | Request cancellation of scope `s`. |
| `{"cancel_losers": x}` | Cancel every open losing member of selection `x`. |

| Expression | Meaning |
| --- | --- |
| `{"activity": type, "args": [...]}` | A durable activity call. |
| `{"timer": seconds}` | A durable timer. |
| `{"all": [...], "policy": p}` | An all-group with `parallel_group_policy` `propagate` (`Promise.all`), `settle` (`Promise.allSettled`) or `cancel_remaining`. |
| `{"race": [[key, e], ...]}` | A two-member durable selection. The first member to settle wins, whether it succeeded or failed. |
| `{"any": [[key, e], ...]}` | The same selection. If the winner failed, await the remaining member's handle. Native has no first-success selection mode. |
| `{"branch": [...]}` | An async member body that runs statements before producing its value. |
| `{"call": name, "await": true}` | Non-durable work. With `await: true` it suspends on a promise that does not depend on history, such as a microtask. |

A value is a JSON literal, an object or array of values, or a reference:
`{"$ref": x}`, or `{"$ref": x, "field": f}` for a field of a bound value. A
selection exposes `key` and `value`, and a caught failure exposes `message`.

### Upgrades

`upgrade.shape` is the workflow after a dependency upgrade. Replaying the
recorded history with it must give one of the outcomes in `acceptable`:

- `same_steps`: every turn sends the same steps as the original, and a new run
  sends the original step sequence;
- `replay_refused`: replay fails with a nondeterminism error at
  `refusal.at_sequence`, where history recorded `refusal.recorded_event_type`.
  The worker sends no step, and the run stays open for a compatible worker.

Accepting different steps is never allowed.

### Bindings

Each binding names the authoring API and has a `status`:

- `expressible`;
- `legacy_shape`: the SDK authors the barrier without `parallel_group_policy`,
  so compare member order and sequences only;
- `not_expressible`, with the reason in `notes`.

A note that says the upgrade is not applicable means the language has no
non-durable suspension point in workflow code. Python may record a version
marker before its first activity group. A Python cross-check therefore compares
relative order and group frames, not absolute sequences.

## What the corpus proves

1. **Authored position decides sequences.** A group member's sequence comes from
   its position in the group. It never depends on the order in which member
   branches reach their first durable call.
2. **History order decides outcomes.** The first failure is the first one
   recorded. A selection's winner is the member that `SelectionResolved` names.
   Neither depends on member position, timestamps or wake-up order.
3. **Late results are inert.** A sibling's or loser's result after the deciding
   event wakes nothing, adds no steps and never surfaces as a rejection.
4. **Producer cancellations are not repeated.** Under `cancel_remaining`, the
   Server records sibling cancellations, and the workflow sends none.
5. **Sequence accounting is exact.**
   - A selection-member cancellation takes no sequence.
   - A scope opening and a scope cancellation request each take one.
   - A delivery takes none.
6. **Upgrades are safe.** Awaits that do not touch history never change the
   steps. An added durable step is refused at the first sequence that differs.
7. **Unsupported shapes fail closed.** A shape outside
   `selection_member_pairs` is refused before any step. It never falls back to
   ungrouped commands, whose resolution order Native does not record.

## Scenarios

| Scenario | JavaScript | Go | PHP | Python | Rust |
| --- | --- | --- | --- | --- | --- |
| `sequential-await` | sequential `await`, upgrade adds non-durable awaits | expressible | expressible | expressible | expressible |
| `all-member-order` | `Promise.all`, upgrade adds an `await` inside a member | legacy shape | expressible | expressible | expressible |
| `all-failure-caught` | `Promise.all` rejection in `try`/`catch` | legacy shape | expressible | expressible | expressible |
| `all-settled-member-order` | `Promise.allSettled` | not expressible | expressible | expressible | expressible |
| `all-cancel-remaining` | cancelling all-group | not expressible | expressible | expressible | expressible |
| `race-winner-cancels-loser` | `race`, cancel the loser | expressible | expressible | expressible | expressible |
| `race-failure-wins-finally` | `race` rejection, `finally` cancels the loser | expressible | expressible | expressible | expressible |
| `any-failed-winner-awaits-remaining` | `Promise.any` | not expressible | expressible | expressible | expressible |
| `race-loser-fails-late` | `race` loser rejects later | expressible | expressible | expressible | expressible |
| `race-two-activities-refused` | `race` of two activities | expressible | expressible | expressible | expressible |
| `scope-cancel-finally-cleanup` | cancellation scope, `try`/`finally` cleanup | expressible | expressible | expressible | expressible |
| `upgrade-durable-await-detected` | upgrade adds a durable `await` | expressible | expressible | expressible | expressible |

The histories follow these recorded Native shapes:

- the parallel-group fixtures in [`../parallel-groups`](../parallel-groups/README.md);
- the selection and loser-cancellation exports retained by the Go, PHP and
  Python SDKs;
- the PHP SDK's cancellation-scope delivery exports, described in the Server's
  [cancellation scope contract](https://github.com/durable-workflow/server/blob/main/docs/contracts/cancellation-scope-execution.md).

## Validation

```bash
python -m unittest tests.test_async_ordering_corpus
```

The test validates the schema and checks the corpus against itself:

- each step is recorded by the matching history event, in order and inside
  its turn;
- authored sequences are contiguous;
- group and selection frames are well formed and match their events;
- admitted selections use an admitted pair;
- the terminal step matches `expected`, and no event after the terminal turn's
  prefix settles an operation;
- an upgrade's refusal names a recorded event;
- this table lists every scenario, with its binding statuses.

## Errata

Scenarios are append-only once an SDK records a result against them. Before
any SDK had, Phase 1 of the TypeScript SDK replayed every turn and found one
error, corrected in place:

- `upgrade-durable-await-detected`: the terminal turn was cut at history 4,
  before activity `corpus.b` completes at event 5, so no worker could send
  `complete_workflow` there. It is now cut at history 5.

Bindings describe each SDK's API, not the scenario, so an SDK updates its own
binding as its design settles. TypeScript Phase 1 decided that only SDK
combinators produce groups and selections: native `Promise.all` and
`Promise.race` over durable promises are refused before any step. Its
`all-member-order` note and `race-two-activities-refused` API say so.
