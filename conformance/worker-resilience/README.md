# Worker resilience check

This check runs a worker of each published SDK (Go, PHP, Python, Rust and
TypeScript) against a published Server and asks nine questions:

- **Refused requests.** The Server refuses a request about one run for good.
  Does the worker go on with the other runs?
- **Idle worker.** A worker has waited a while when an activity arrives. Does
  the activity get all of its time?
- **Refused token.** The Server refuses the worker's token. Does the worker
  keep trying for a while, and stop when that doesn't help?
- **Stopping worker.** The Server is away when a worker that was asked to stop
  has finished its activity. Does the result arrive, and does the worker say so
  when it doesn't?
- **Lost connection.** The connection breaks, for example because the Server
  restarts, or the Server comes back with an empty database. Does the worker go
  on?
- **Early signal.** A signal arrives before the workflow comes to its wait for
  it. Does the workflow get it?
- **Open condition.** Signals and updates arrive while a condition is still
  open. Does the workflow go on?
- **Long history.** Does the SDK's client read a history of several pages
  completely?
- **Paged replay.** A query or an update arrives for a run with a history of
  several pages. Does the worker replay all of it, and answer only then?

They found real bugs: a worker that stopped because of one bad task, an
activity that lost the time that its poll had waited, workers that ended at
the first refused poll, and workflows that waited forever for a signal that was
already there, and a client that read the first page of a history again and
again. The
[Worker resilience workflow](../../.github/workflows/worker-resilience.yml)
runs the check on pull requests that change it, after merges, and nightly.

## Run it

You need Docker and Python 3.11 or newer on Linux.

```sh
python3 conformance/worker-resilience/run.py
python3 conformance/worker-resilience/run.py --sdk rust --case idle
python3 conformance/worker-resilience/run.py --list
```

It starts the Server from the
[qualified tuple](../polyglot/qualified-artifact-tuple.json), or the one you
name with `--image`. A proxy in front of it passes everything through except
the requests that a case refuses. Each case gets a fresh worker on its own
task queue.

## Refused requests

One worker handles two runs. The proxy refuses one operation of the first run
every time the worker tries it. Then the second run starts.

**Passes when** the second run completes, the worker process is still running
3 seconds later, and it hasn't sent the refused request more than 20 times.
The report says what became of the first run. That isn't judged, because the
Server hands the task out again when its lease ends.

| Operation | What the proxy refuses |
| --- | --- |
| `workflow-completion` | The completion of the first run's workflow task |
| `activity-admission` | The request that admits its activity before it starts. TypeScript doesn't send it. |
| `activity-result` | The result of its activity, also when it carries the next workflow commands |
| `local-activity-record` | The request that records its local activity: a prepared local activity's own request, or the completion that carries the record |
| `activity-heartbeat` | The heartbeat that its activity sends |

[`cases.py`](cases.py) lists the final errors for each operation. They are the
ones that the Server's handlers for these requests return.

The `refused/worker/*` cases refuse the worker's registration, once, because
registering again cures that. The worker may stop with an error, or register
again and complete the second run. Hanging without either fails the case.

## Idle worker

The driver waits until one activity poll has been open for 15 seconds, then
starts the activity. The proxy measures how long the poll that delivered it
was open. A case where that is less than 14 seconds fails, because it proves
nothing.

| Case | The activity | Its limit |
| --- | --- | --- |
| `start-to-close-below-wait` | Takes 4 s | `start_to_close_timeout` 8 s |
| `heartbeat-timeout-below-wait` | Takes 4 s and sends no heartbeat | `heartbeat_timeout` 8 s |
| `start-to-close-above-wait` | Takes 12 s | `start_to_close_timeout` 20 s |
| `first-renewal-fails` | Takes 4 s, and its first lease renewal gets a 503 | `start_to_close_timeout` 8 s |
| `cancellation-cleanup` | Starts in the cleanup of a cancelled run, takes 2 s | The Server's 10-second lease during a cleanup |

**Passes when** the activity runs once, to its end, and the run completes. In
the last case the run must close as cancelled, with the cleanup done.

Go and TypeScript don't renew a lease that early. For them,
`first-renewal-fails` is the same as the first case.

The activities leave a few seconds of their limits, because starting one takes
time too. A worker that took the wait off a limit would have nothing left, or
5 seconds.

The Go and PHP workers poll for 1 and 5 seconds by default. In these cases
they ask for 30. A PHP process also ends each poll before its next heartbeat
is due, so the check sets the Server's heartbeat interval to 45 seconds.

An idle PHP process waits only in its workflow poll. The Server ends that poll
when an activity arrives, and the process then asks for the activity. So for PHP
the check waits until a workflow poll has been open for 15 seconds, and doesn't
judge how long the poll that brought the activity was open. It runs one PHP
process for the workflow and one for the activity, on two task queues. The
`activity-admission` cases do that too, because a single PHP process gets the
activity with the answer to its workflow completion, already admitted.

## Refused token

These cases check the
[rule for a refused token](https://github.com/durable-workflow/.github/issues/911).
A worker whose first request gets a 401 or 403 stops. A running worker keeps
trying with a growing delay, and stops when one kind of request has been
refused for the limit, 5 minutes unless the program sets another. Each kind of
request counts separately, and only a success of the same kind starts its time
again.

Each case has its own proxy, which answers 401 or 403 before the request
reaches the Server. Times count from the first refused request, because a poll
that is already open can take 30 seconds to end.

| Case | What the proxy refuses | Passes when the worker |
| --- | --- | --- |
| `start-unauthorized`, `start-forbidden` | Everything from the start | Stops within 30 s |
| `short` | The workflow polls for 20 s, and after a completed run for 20 s again | Completes a run after each |
| `limit-every-request` | Everything, once a run has completed | Stops at the limit |
| `limit-workflow-poll`, `limit-workflow-completion`, `limit-heartbeat` | Only that kind of request, once a run has completed | Stops at the limit |

A worker that stops must exit with a code other than 0. In every case its log
must name the status, and never the token. When only one kind is refused, a line
of the log must name the kind and the status together.

The check sets the limit to 30 seconds with `REFUSED_LIMIT_SECONDS`. In `short`,
both times together are longer than that, so a worker that doesn't start its
time again stops too early. A worker may stop up to 90 seconds after the limit,
because it sends a heartbeat only every 45 seconds.

Each driver passes `REFUSED_LIMIT_SECONDS` to its worker.

## Stopping worker

These cases check the
[rule for a stopping worker](https://github.com/durable-workflow/.github/issues/933).
A deployment often restarts the worker and the Server together. The worker gets
SIGTERM while its activity runs. When it reports the finished activity, its own
proxy loses that report and every request after it.

| Case | What happens to the requests | Passes when |
| --- | --- | --- |
| `refused-for-3-seconds` | The connection is closed without an answer, for 3 s | The result arrives and the worker exits with 0 |
| `refused-for-good` | The same until the worker has ended | The worker exits with another code than 0, and a line of its log names the activity and the workflow |
| `hanging-for-3-seconds` | The connection stays open and nothing answers, for 3 s. These requests stay unanswered afterwards, new ones pass. | The result arrives and the worker exits with 0 |
| `hanging-for-good` | The same until the worker has ended | As for `refused-for-good` |

Both kinds are needed: a closed connection fails at once, and a hanging one
only when the worker's own limit for a request ends.

The check sets the time to stop to 20 seconds with `SHUTDOWN_SECONDS`, and the
worker must have ended 30 seconds later. The Rust SDK always takes 25 seconds.

## Lost connection

A restart of the Server, or of a proxy in front of it, breaks the requests that
are on their way. The worker completes one run first. Then its own proxy breaks
the next two requests of each kind, and two runs with an activity start, one
after the other.

| Case | What happens to the request |
| --- | --- |
| `connection/reset` | The connection is reset before the Server gets the request |
| `connection/broken-answer` | The Server handles the request, and the connection is reset in the middle of the answer |
| `connection/bad-gateway` | The proxy answers 502 with an HTML page |

**Passes when** both runs complete within 3 minutes each, and the worker still
runs 3 seconds later. The time is that long because a task whose answer got lost
can come back only when its lease ends.

One broken request isn't enough. Some HTTP clients repeat a request on their own
when a connection that they used before is gone, and that hides the fault.

PHP runs with Guzzle 7, which Laravel applications have. It reports a reset
connection as another kind of error than Guzzle 8 does.

Three cases lose the answer that brings a task. The Server has handed the task
out by then. For the next 3 seconds, every poll of the same kind is reset.

| Case | The lost task |
| --- | --- |
| `connection/lost-workflow-task` | A workflow task |
| `connection/lost-activity-task` | An activity |
| `connection/lost-query-task` | A query |

**Passes when** a poll brings the same attempt of the task within 25 seconds
after that, and the run completes, or the query is answered. The activity starts
once. The Server gives a task again only to a poll with the same
`poll_request_id`, so a worker keeps that ID until it gets an answer. With a new
ID, a workflow task or a query waits until its lease ends, after a minute. The
Server holds an activity for only 10 seconds until the worker confirms it, so
that case doesn't prove that the ID stayed the same.

`connection/empty-server` replaces the Server by one with an empty database, as
`docker compose down -v` and `up` do. The new Server doesn't know the worker and
refuses its polls with `worker_not_registered`. The worker has to register again.
**Passes when** a new run on the new Server completes within 2 minutes and the
worker still runs 3 seconds later.

## Early signal

These cases check the
[rule for a race that is already decided](https://github.com/durable-workflow/.github/issues/942),
and the same for a plain wait. The Server gives a workflow each signal once. If
the workflow has no wait open then, the worker has to keep the signal for a
later one. The end of an activity can be recorded before the signal is applied,
so the workflow comes to its wait first.

| Case | The workflow | When the signal is sent |
| --- | --- | --- |
| `wait-sent-with-start` | An activity, a wait for the signal, an activity | With the start |
| `wait-during-activity` | The same | Up to 0.5 s before the first activity ends |
| `race-sent-with-start` | An activity, a race between a 1-minute timer and a condition that the signal makes true, an activity | With the start |
| `race-during-activity` | The same | Up to 0.5 s before the first activity ends |
| `race-as-first-step` | The race, an activity | With the start |
| `race-twice` | An activity, the race two times, an activity | With the start |

**Passes when** six runs complete within 30 seconds each, and none of them
started the timer. A run where the signal came after the activity's end doesn't
count, and another one takes its place, at most six times.

## Open condition

After a signal, the Server closes only the open condition wait with the highest
sequence, and the other conditions of the same all-group. The others stay open.
A condition that lost its race stays open too.

| Case | What happens | Passes when |
| --- | --- | --- |
| `signal/beside-open-condition` | A condition loses a race. 15 signals arrive while the workflow runs ten activities. Then the workflow waits until it has all signals. | Six runs complete within 30 seconds each |
| `signal/false-in-race-then-true` | The workflow waits for a condition in a race with a one-minute timer. A signal leaves the condition false, another worker takes over, and a second signal makes it true. | The first signal doesn't end the race, and the second one does |
| `signal/false-in-race-then-timer` | The same with a 12-second timer, and only the first signal, after 6 seconds | The race takes 12 seconds |
| `signal/false-in-race-then-limit` | The condition has a limit of its own of 12 seconds. The only signal comes after 6 seconds. | The race takes 12 seconds |
| `update/condition-in-race` | The workflow waits for a condition in a race with a one-minute timer, and an update makes the condition true. | The run completes within 30 seconds |
| `update/earlier-condition` | The workflow opens two conditions, and an update makes the first one true. | The run completes within 30 seconds |

The TypeScript workflow opens its last condition at the start of
`signal/beside-open-condition` and awaits it at the end. The other SDKs can't
open a condition and go on, so `update/earlier-condition` runs on TypeScript
only.

If a signal ends a race whose condition is false, a workflow can take a refusal
for an approval, and no error shows it. If the signal starts the time of the
race again, the workflow waits longer than it says.

Go refuses a
race with a condition in a workflow that has update handlers.

## Long history

In `history/several-pages`, the SDK's client reads a run with more than 300
events. The Server answers with 50 events a page.

**Passes when** the client has read every event once and in order within 30
seconds.

## Paged replay

A run has received 110 signals, which makes more than 300 events. Then the
caller asks how many there were, with a query and with an update whose
validator refuses any other number. The Server sends 50 events a page: the
first page comes with the task, and the worker asks for the others.

| Case | The worker |
| --- | --- |
| `history/replayed-by-pages` | A second worker took the place of the first one, so it has nothing of the run. |
| `history/replayed-from-a-kept-run` | It keeps its runs, so it only gets the events after the ones that it has. |
| `history/last-page-missing` | The page before the last one says that it is the last. |
| `history/middle-page-missing` | The first page names the third one as the next. |
| `history/run-goes-on` | A second worker gets a workflow task, and the run gets another signal while it reads the pages. |

**Passes when** the query answers 110 and the update is accepted. With a
missing page, the query has to fail and the update may not be accepted, and
the reason can't be the validator, because it never ran on the whole history.
In `history/run-goes-on`, the worker has to complete that task, and the workflow
may not see the new signal yet: a task has the history up to its own last event.
The proxy counts the pages: a case that read fewer than two, or that didn't use
the kept run, fails, because it proves nothing.

## Changed value

A value is recorded as it was when the workflow handed it over. What the
workflow does with its own list afterwards changes nothing in history.

| Case | The workflow |
| --- | --- |
| `value/changed-side-effect` | A side effect returns a list with one word. The workflow adds a word and sleeps for 5 seconds. Then the list has to hold both words, each once. |
| `value/changed-argument` | The workflow gives a list with one word to an activity and changes its list before it awaits the activity. The activity has to get the one word. |

While the workflow sleeps, the worker is stopped and another one takes its
place, so the workflow is replayed from history.

**Passes when** the run completes within 30 seconds. The workflow fails its run
when a list holds something else. Rust's types don't allow a change of an
argument after the call, so `value/changed-argument` runs on the other four
SDKs.

## Prepared step

This case belongs to the [rule for forgotten steps](https://github.com/durable-workflow/.github/issues/959).
A check for forgotten steps must not stop a workflow that forgets nothing.

| Case | What the workflow does |
| --- | --- |
| `step/failure-before-prepared-step` | It prepares an activity, calls another one that fails with "sold out", and would then await the first. In TypeScript the first activity has already started by then. |

**Passes when** the run fails with "sold out" within 30 seconds.

## Known failures

A case that fails because of an open issue goes in
[`known-failures.json`](known-failures.json) with the SDKs and the issue, or the
pull request that fixes it:

```json
{"sdks": ["go"], "cases": ["idle/first-renewal-fails"], "issue": "https://github.com/durable-workflow/sdk-go/issues/1"}
```

It is reported without failing the check. When it passes, the check fails
until you remove the entry.

## Drivers

Each SDK's worker is a short program in `drivers/<sdk>`. Its lockfile pins the
published release and the base images are pinned by digest. A driver registers
the workflow `resilience.run` and the activity `resilience.work`, which both
take one plan:

| Field | Meaning |
| --- | --- |
| `mode` | `none` returns at once. `activity` and `local` run the activity. `cleanup` sleeps for an hour and runs the activity when the run is cancelled. `signal-wait` waits for the signal `go`. `signal-race`, `signal-race-first` and `signal-race-twice` race with the signal `halt`; see [Early signal](#early-signal). `signal-count`, `signal-false-in-race`, `update-condition-in-race` and `update-earlier-condition` are described under [Open condition](#open-condition). `changed-side-effect` and `changed-argument` are described under [Changed value](#changed-value). `failure-before-step` is described under [Prepared step](#prepared-step). |
| `seconds` | How long the activity takes, or the timer in `signal-false-in-race` |
| `heartbeat` | Whether it sends a heartbeat first |
| `start_to_close`, `heartbeat_timeout` | The activity's timeouts in seconds, 0 for none. In `signal-false-in-race`, `start_to_close` is the condition's own limit. |
| `signals` | How many `go` signals `signal-count` waits for |

The workflow answers the query `state` with `done`.

The driver also registers the activity `resilience.echo`, which returns its input,
unless it is the Rust driver, and `resilience.reserve`, which fails with
"sold out" and isn't retried. The workflow `resilience.count` counts its `go`
signals until all `signals` are there. Then it starts a timer of 1,000 seconds and
one more for each signal that it has seen, so that history shows the count. Its query `received` answers the count, and its
update `check` is refused by a validator unless `received` in its input is the
count. The activity `resilience.work` prints `activity starts` and `activity ends`. The settings come
from the environment: `SERVER_URL`, `TOKEN`, `TASK_QUEUE`, `WORKER_ID`, `MODE`
(the plan's), `POLL_SECONDS` (Go and PHP, empty for the default), `ROLE`
and `ACTIVITY_QUEUE` (PHP, empty for one process and one queue),
`REFUSED_LIMIT_SECONDS` and `SHUTDOWN_SECONDS` (empty for the SDK's default),
and `KEEP_RUNS` (Go, Python and Rust, how many runs the worker keeps, which PHP
and TypeScript always do).
With `ROLE=history`, the driver prints `history` and a JSON list with the
sequence of each event of the run `RUN_ID` of `WORKFLOW_ID`, and exits.
SIGTERM stops the worker, and an error that it stops with becomes the exit code.
