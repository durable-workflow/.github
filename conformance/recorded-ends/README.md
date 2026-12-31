# How a run ended

A replay test runs today's workflow code against the history of a run that has ended. It has to find that the
code now ends in another way, not only that it takes other steps. All SDKs share this rule and these files.

## The rule

The event that closed the run decides:

| Closing event | What the workflow must do now |
| --- | --- |
| `WorkflowCompleted` | Complete with an equal result. Equal means the same as for [arguments](../argument-comparison/README.md): the order of a map's entries doesn't matter, for example. |
| `WorkflowFailed` | Fail with the same `exception_type`. Its message and its details may differ. |
| `WorkflowContinuedAsNew` | Continue as new. The event doesn't hold the workflow type and the arguments of the next run, so they aren't compared. |
| `WorkflowCancelled`, `WorkflowTerminated`, `WorkflowTimedOut` | Anything. The workflow didn't decide this end alone. |
| None | Anything. The run was still open. |

A workflow that still waits where its history completed, failed or continued as new differs, too.

If the run completed or failed, the workflow must also take no new step before its end: a condition that already
holds, a side effect or a change of search attributes, for example. A version marker isn't a new step. History
doesn't have it, so the workflow takes the old code (`-1`).

If the recorded result can't be read, for example because the Server stores it outside the history, the SDK says so
and doesn't fail the test.

A running worker doesn't make this comparison, because it never replays a run that has ended.

## The files

Each file is a portable history export from Server 3.83.0. The workflow type is `ends`, the task queue is `ends`,
and the only argument says how the run ends. It's a bare string. A workflow in Go normally takes a struct, so
there the test takes an `avro.Value`. The workflow has no steps, so every SDK can write it:

| File | Argument | What the workflow did |
| --- | --- | --- |
| [`complete.json`](complete.json) | `"complete"` | Returned `"done"` |
| [`fail.json`](fail.json) | `"fail"` | Failed with the type `Refused` and the message `not today` |
| [`continue.json`](continue.json) | `"continue"` | Continued as new with the argument `"complete"` |

The stack trace is taken out of `fail.json`, and its checksum is computed again without it.

## What each SDK tests

The workflow as it was replays all three files. These changed workflows are each reported:

| File | The workflow now |
| --- | --- |
| `complete.json` | returns `"changed"` |
| `complete.json` | waits for a timer |
| `complete.json` | fails |
| `complete.json` | runs a side effect, or waits for a condition that already holds, and then returns `"done"` |
| `fail.json` | fails with the type `Declined` |
| `fail.json` | returns `"done"` |
| `fail.json` | runs a side effect and then fails with the type `Refused` |
| `continue.json` | returns `"done"` |

These still replay:

- a workflow that fails with the type `Refused` and another message, with `fail.json`
- a workflow that asks for a version first, takes the old code and then ends as recorded, with `complete.json` and
  `fail.json`
