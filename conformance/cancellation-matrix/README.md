# Cancellation matrix

A generated test of when a cancellation arrives. It cancels a run or a cancellation
scope at every moment a workflow step has, against a real Server, and checks that the
workflow sees the cancellation once and finishes its cleanup. The cases, the driver and
the proxy are shared. Each SDK adds only a small worker.

| File | What it does |
| --- | --- |
| `cases.py`, `cases-v1.json` | Generates the cases, always the same ones. `cases.py --check` fails if the file is out of date. |
| `run.py` | The driver. It starts the runs, cancels them, starts and stops the workers, and checks the results through the Server's API. |
| `proxy.py` | Sits between a worker and the Server. It holds requests until history shows an event, and loses requests or answers. So each moment is exact, without waiting for luck. |
| `known-failures.json` | Cases that the current Server fails, each with its issue, and cases that an SDK refuses on purpose. |
| `workers/` | One worker for each SDK. |

## Run it

```sh
python3 conformance/cancellation-matrix/run.py --server http://127.0.0.1:8080 --token "$TOKEN" \
  --sdk typescript --worker "node conformance/cancellation-matrix/workers/typescript/worker.mts"
```

- `--case TEXT` runs only the cases whose ID contains the text. Repeat it for more.
- `--small` runs the 58 cases that cover each pair of target, step and moment.
- `--report FILE` writes each case with its events, the worker's log and the last requests.

The exit code is 0 if every case passes, fails as listed or is refused as listed. A full
run also fails if a listed Server issue no longer makes any case fail, so that the list
can't grow stale.

## A case

```json
{"id": "scope.child.request_handled", "target": "scope", "step": "child", "moment": "request_handled",
 "by": "update", "before": "memo", "look": "group", "cleanup": ["activity", "timer", "activity"],
 "lost": "answer:prepare", "worker": "uncached"}
```

| Field | Meaning |
| --- | --- |
| `target` | What is cancelled: the `run`, a `scope`, the `inner` or the `outer` of two nested scopes |
| `step` | What the workflow waits for or does in the innermost scope |
| `moment` | When the cancellation comes. `cases-v1.json` explains each one. |
| `by` | Who asks for it: a `client`, a `signal` or `update` handler, or the `workflow` itself |
| `before` | A step that records at once, right before the step |
| `look` | Whether the workflow awaits the whole group or also looks at one member |
| `cleanup` | The cleanup's steps, in the root scope |
| `lost` | A request or an answer that is lost once, for example `answer:prepare` |
| `worker` | With a cache (`cached`), without (`uncached`), or replaced during the cleanup (`replaced`) |

Every target, step and moment occur together. The other fields are spread over those cases,
so that any two values occur together at least once where that is possible.

**A case passes if:**
1. The run closes as `cancelled`, or as `completed` when only a scope was cancelled.
2. No workflow task failed, apart from the lost requests.
3. A new worker without a cache replays the closed run. Its `trace` query shows the
   cancellation once and each cleanup step once, in order.
4. History has exactly the cleanup activities of the case.

The run gets 30 seconds for its cleanup. That's less than a workflow task's lease, so a
worker that sits on a refused task loses the cleanup and fails the case.

## Add an SDK

Write a program that takes `DW_SERVER_URL`, `DW_AUTH_TOKEN`, `TASK_QUEUE` and `CACHE_SIZE`
from the environment, prints `ready` once it runs, and stops on `SIGTERM`. A line that
starts with `error` fails the case. It registers:
- the workflow `matrix.case`, which gets the case as its argument, and the query `trace`,
- the child workflow `matrix.child`, which returns at once,
- the activities `matrix.step` and `matrix.cleanup`, which return their first argument, and
  `matrix.failing`, which always fails.

`workers/typescript/worker.mts` is the shortest one to read. If an SDK can do something only
in another way, add it to `DIALECTS` in `run.py`. If it can't do it at all, add the cases to
`refused` in `known-failures.json`, with the words of the refusal.

The PHP worker needs the SDK's autoloader in `SDK_AUTOLOAD`, the TypeScript worker the
module's path in `SDK_MODULE`. Both default to the installed package beside the worker.
