# Cancellation matrix

A generated test of when a cancellation arrives. It cancels a run or a cancellation
scope at every moment a workflow step has, against a real Server, and checks that the
workflow sees the cancellation once and finishes its cleanup. The cases, the driver and
the proxy are shared. Each SDK adds only a small worker.

| File | What it does |
| --- | --- |
| `cases.py`, `cases-v1.json` | Generates the cases, always the same ones. `cases.py --check` fails if the file is out of date. |
| `exits.py`, `exits-v1.json` | The same for a second suite: a cancellation that leaves a scope. See below. |
| `races-v1.json` | A third suite: a cancellation before, in or after a race or a group. See below. |
| `cleanups.py`, `cleanups-v1.json` | A fourth suite: each kind of wait that is cancelled, times each kind of step in the cleanup. See below. |
| `locals-v1.json` | A fifth suite: a local activity that takes longer than its task's lease. See below. |
| `refunds-v1.json` | A sixth suite: a cleanup that takes longer than a few seconds. See below. |
| `children-v1.json` | A seventh suite: what a cancellation does to a child workflow. See below. |
| `overlaps-v1.json` | An eighth suite: a scope and the scope around it are cancelled at once. See below. |
| `handles-v1.json` | A ninth suite: a cancellation right after a call that leaves no place in history, such as waiting for a handle. See below. |
| `starts-v1.json` | A tenth suite: a step is still open when the workflow cancels its scope. See below. |
| `kept-v1.json` | An eleventh suite: the result of an activity that ends while the run is cancelled. See below. |
| `awaits-v1.json` | A twelfth suite: a step of a scope is awaited outside of it, and the scope and the run are cancelled. See below. |
| `losers-v1.json` | A thirteenth suite: the workflow cancels a member of a race that has been decided. See below. |
| `nested-v1.json` | A fourteenth suite: a step is awaited in a scope inside the one that it was started in. See below. |
| `checkpoints-v1.json` | A fifteenth suite: one task records its steps twice before a scope. See below. |
| `layers-v1.json` | A sixteenth suite: a cancelled scope cleans up, and what is around it is cancelled too. See below. |
| `conflicts-v1.json` | A seventeenth suite: the workflow saw something first that the Server decides otherwise, or waits in a cancelled scope for something that is there. See below. |
| `steps.py`, `steps-v1.json` | An eighteenth suite: which steps can stand before a local activity or a scope in the same task. See below. |
| `unwritable-v1.json` | A nineteenth suite: the workflow or an activity makes a value that no payload can hold. See below. |
| `misread-v1.json` | A twentieth suite: a worker can't read a recorded value the way its code asks for it. See below. |
| `outside-v1.json` | A suite for a step that was started outside of the cancelled or shielded scope in which the workflow awaits it. See below. |
| `together-v1.json` | A suite for SDKs that say in advance where the workflow waits, which is PHP: the cancellation comes with its request. See below. |
| `reports-v1.json`, `stored-v1.json` | The last two suites: values that are too large, and many steps in one task, without and with external payload storage. See below. |
| `messages.py`, `message_run.py` | Programs that check that a workflow reads every signal, update and stream message once and in order, and their driver. See [message-programs.md](message-programs.md). |
| `programs.py`, `program_run.py`, `program_check.py`, `program_shorten.py` | Random programs of steps, scopes and cancellations whose workers are stopped, killed and frozen, their driver, what checks them, and what shortens one that failed. See [random-programs.md](random-programs.md). |
| `values.py`, `value_run.py` | Every value that a workflow sets, in every form, and the driver that checks that it comes back as it was sent. See below. |
| `run.py` | The driver. It starts the runs, cancels them, starts and stops the workers, and checks the results through the Server's API. |
| `lost_worker.py` | Kills the worker in the middle of each case and starts another one. See below. |
| `proxy.py` | Sits between a worker and the Server. It holds requests until history shows an event, and loses requests or answers. So each moment is exact, without waiting for luck. |
| `known-failures.json` | Cases that fail on the current Server or in the current SDKs, each with its issue, and cases that an SDK refuses on purpose. |
| `report_failures.py` | Opens an issue when the night's run fails, for message programs and values with the seeds that repeat them. The night has 600 new random programs for each SDK. |
| `workers/` | One worker for each SDK. |
| `ci.py` | What CI runs: checks the generated files, installs a pinned SDK, starts a Server and runs the suites. TypeScript runs all of them except `together-v1.json`, which only PHP runs. The other SDKs run `outside-v1.json` and the last seventeen (Go leaves no step open in a scope, so it skips `outside-v1.json`, the tenth, twelfth and fourteenth), the cases of the second for a run that is cancelled while a scope opens, and those with a shield the ones for a scope opened inside one. With `MATRIX_PART=messages` it runs `values.py` and the programs of `messages.py` for one SDK. |

## Run it

```sh
python3 conformance/cancellation-matrix/run.py --server http://127.0.0.1:8080 --token "$TOKEN" \
  --sdk typescript --worker "node conformance/cancellation-matrix/workers/typescript/worker.mts"
```

- `--case TEXT` runs only the cases whose ID contains the text. Repeat it for more.
- `--small` runs the cases that cover each pair of target, step and moment.
- `--suite exits` runs the second suite, `--suite races` the third, `--suite cleanups` the fourth, `--suite locals`
  the fifth, `--suite refunds` the sixth, `--suite children` the seventh, `--suite overlaps`
  the eighth, `--suite handles` the ninth, `--suite starts` the tenth, `--suite kept`
  the eleventh, `--suite awaits` the twelfth, `--suite losers` the thirteenth, `--suite nested`
  the fourteenth, `--suite checkpoints` the fifteenth, `--suite layers` the sixteenth, `--suite conflicts` the
  seventeenth, `--suite steps` the eighteenth, `--suite unwritable` the nineteenth, `--suite misread`
  the twentieth, `--suite reports` and `--suite stored` the last two. `--suite outside` runs the one for a step from outside. `--suite together` runs the one for PHP.
- `--workers cached` or `--workers replaced` runs the fourth suite with a worker that keeps runs in memory, or with a
  new worker from the middle of the cleanup on. `--ends returns` or `--ends own_error` lets the workflow return a result
  after its cleanup, or raise another error.
- `--report FILE` writes each case with its events, the worker's log and the last requests.

After each case that passed, a new process replays the exported history of the run, with its closing event. It has to come to
the same end: the same result, the same failure, or a cancellation. Python and PHP compare only the steps, so their workers
here compare the end.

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

A case with `last` has no step after the wait. The work ends after the request, and the
workflow must still see the cancellation at that wait, because there is no later one.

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

## The suite for a cancellation that leaves a scope

When a run is cancelled while it waits in a cancellation scope, the scope gets the cancellation first. **The run's own
arrives where the scope's error leaves the outermost scope.** So the code there gets one error for both, and a plain
cleanup after the scope runs. If code in the scope handled the error, or replaced it by one that doesn't name it, the
run's cancellation arrives at the next step outside.

Each case has a `place` (outside a scope, in one, in two, or with a shield), how the error `leaves` the scope, how the
code outside `catches` it, how it `cleans` up and how it `ends`. `exits-v1.json` explains the values.
The driver checks how the run closed, where the run's cancellation was `delivered`, what the code
outside `caught`, how many cleanup activities ran (`cleaned`), and the `outcome` that the Server
recorded for the cleanup.

**Shields.** A shield protects the code inside it from cancellations that come from outside it
([the rule](https://github.com/durable-workflow/.github/issues/904#issuecomment-7952826165)). 30 cases
check that at each kind of wait. `held` says whether the code inside went on after the request.

| `place` | `origin` | `held` |
| --- | --- | --- |
| `scope_in_shield`: a scope that was opened inside a shield | `run` | yes |
| `scope_in_shield` | `scope`, by its own request | no |
| `shield_in_scope`: a shield inside a scope | `run` or `scope` | yes |

The two `scope_in_shield` rows are what a cleanup needs.

**Opening.** In 8 cases, `exit.*.opening.*`, the run is cancelled while a worker opens the scope. The worker took its task
before the cancellation, so it learns of it only from the scope. The run's cancellation still has to arrive where the
error leaves the scope.

**Differences between SDKs that the cases state:**
- With nested scopes, the error names the innermost scope in PHP, Python and Rust. In Go and TypeScript
  it names the scope whose cancellation was delivered.
- An error that wraps the cancellation counts as a finished timeout cleanup in Go, because its worker
  uses `errors.Is`. In PHP, Python, Rust and TypeScript only the cancellation itself does.
- Go has no cancellation shield. Its sagas compensate without one, and cases with a shield don't run.
- Only Python records the first error by itself when another one replaces it (`implicit`). That must
  not count as naming it.

## The suite for races and groups

The generated cases have a race of an activity and a timer only. This suite has the other shapes: a race with a
condition, a signal or a child workflow, and a group of conditions or of child workflows. Each run is cancelled
`before` its first step, while it waits in the race (`open`), or `after` the race, when it waits in an activity.
It must close as `cancelled`, run its cleanup once, and replay in a new worker.

A run that no worker has ever taken closes at once when it's cancelled, without cleanup. So `before` its first step
the driver takes the first task itself and gives it back.

The case `after` matters most. A worker replays the race in every later task, so an SDK that can't handle a
cancellation there also loses the cleanup of a run that left the race long ago. Go 1.26.1 did
([sdk-go#573](https://github.com/durable-workflow/sdk-go/pull/573)).

The cases that begin with `local` have a local activity instead of a race. Whenever it ran, its outcome must be in
history, once, because the activity really ran:

- `open`: the cancellation arrives while the activity runs. The driver waits until the worker has renewed its
  workflow task, because that's how the worker hears of the cancellation, and only then lets the activity end.
- `unheard`: the activity has ended, and the worker sends its outcome together with the next step. The driver holds
  that request and cancels first. Behind a cancellation the Server refuses a condition as the next step
  (`local_condition`, `local_failing`), and it must keep the outcome all the same.

The cases that end in `.same` or `.replaced` are about the cleanup of a cancelled run. It may use every step except
continue-as-new. Here it takes one step before its activity: a group, a race, a child workflow, a scope, a condition
that a signal meets, or a condition that ends by its time limit. A scope that a cleanup opens starts open, although
the run is cancelled. The cleanup can also cancel that scope itself and so give up on a slow step (`give_up`), also
inside a shield (`give_up_in_shield`): the wait in the scope ends at once, and the cleanup goes on. With `.replaced`,
the worker stops while this step is open, and a new one goes on from history.

At the end of a run that the driver cancelled, history must have the driver's reason. All suites check that.

PHP and Python have no race of signals, and Python has no group of conditions.

## The suite for the steps of a cleanup

`cleanups.py` crosses two lists: what the workflow waits for when the run is cancelled (`wait`), and the step that its
cleanup takes before an activity (`cleanup`). So a fault that needs both, such as a scope directly after a cancelled
timer, can't hide behind the tests of each one. `cleanups-v1.json` explains the values.

**A case passes if:**
1. The run closes as `cancelled`, and the cleanup's activity ran once.
2. After the delivery, history holds the events of the step. So a step that the SDK refuses itself fails the case.
   After `continue`, the run is closed, no activity ran and no other run started.
3. The exported history replays offline, with the SDK's own replay function.
4. The same replay with another step in the cleanup fails. This shows that the replay reads the cleanup at all.
   (Not for `continue`, `uncaught` and `own_error`, because history shows no step of them.)
5. The end says whether the cleanup failed, in the history, in the run and in the history of a parent. After `refused`,
   `child_refused`, `saga_refused` and `own_error`, the close reason is `cleanup_failed`, with the error and the caller's
   reason beside each other. After everything else it's `cancelled`, with no error. All suites check this, because a clean
   end that looks like a failed cleanup would be as wrong as the reverse.

`EXCEPT` in `cleanups.py` names what an SDK doesn't have: a signal wait in PHP and Python, where a workflow waits for a
signal with a condition, a shield in Go, and a group of local activities in Rust and TypeScript.

**After a scope.** With the wait `in_scope`, the run is cancelled inside a scope, and the cleanup after it runs in a
shield. `in_scope_plain` is the same without the shield. Go's worker needs none for `in_scope` either: its shield is a
scope, and that can't hold a group, a race or a service call.

**Through the parent.** In the cases with `through_parent`, the driver itself is the parent. It starts the run as its child
and then closes with the policy `request_cancellation`, for each kind of wait.

## The suite for long local activities

A local activity runs inside a workflow task, and the lease of that task is 60 seconds. The worker has to renew it for
as long as the activity takes, with default settings and without a heartbeat. Between two local activities it has to ask
the Server whether the run goes on.

| Case | What happens | The activity runs |
| --- | --- | --- |
| `local.long` | It takes 90 seconds | once |
| `local.three` | Three of 30 seconds each, one after the other in one task | once each |
| `local.refused` | The step after it has a name that is too long, so the Server refuses the task's answer. 20 seconds later, a worker with the right name takes over | once, and history has its outcome while the step is still refused |
| `local.failing.*` | The task fails after two activities because of a mistake in the workflow's code. 20 seconds later, a worker with corrected code takes over | once each, however often the task fails |
| `local.failing.unread` | The same, and the failing task has read a message after the activities. The corrected code continues as new without reading it | once each, and the new run gets the message |
| `local.failing.unwritable_result` | As `unread`, but the only activity returns a value that no payload can hold, with one attempt. The workflow handles its failure | once, and history has the failure with a reason, however often the task fails |
| `local.failing.unwritable_before` | The same, but the mistake is in a step that the workflow calls before the activities | not at all while the task fails, then once each |
| `local.killed` | The worker is killed, and another one gets the task when the lease is over | twice |
| `local.stopped_in_time` | A deployment: the worker gets `SIGTERM`, and a new one starts. The activity ends 3 seconds later | once, in the old worker |
| `local.stopped_next` | The same, and then the workflow runs a second activity in the same task | once each, in the old worker |
| `local.stopped_beating` | The same, with an activity that sends heartbeats | once, in the old worker |
| `local.stopped_late` | The same, but the activity outlasts the time that the old worker has | twice, the second time in the new worker |
| `local.given_away` | The worker is frozen until another one has the task, and then sends its result | twice, and only the second result counts. Then the first worker, now alone, finishes another run |
| `local.many_cancelled`, `local.many_terminated` | Twelve of 1.2 seconds, one after the other in one task. After two seconds, the run is cancelled or terminated | at most three start, once each |
| `local.many_lost` | The same, with a timer after the third. During the fifth, the worker is frozen until another one has the task and has begun its next activity | the first worker starts nothing more, and the first three don't run again |
| `local.same_id` | Two workers register with the same ID, and a run starts every six seconds for two minutes | An ordinary activity, 5 seconds: once per run. The worker that registered first stops with an error that names the ID, and the other one finishes all runs. One of them can take five minutes: the Server had just reserved its activity for the first worker |

A worker that fails a workflow task has to record the local activities that have completed in it first, with everything
that came before them. The variable `FAULT` names the mistake that the worker's `matrix.race` makes instead of its last
activity: it waits for a signal that the worker doesn't declare (`undeclared`), ends without awaiting a timer
(`unawaited`), passes an argument that no payload can hold (`unwritable`), or leaves an error behind that nothing handles
(`left`). With `unwritable_before` it calls that step first and runs the local activities before it awaits it. Their
outcome couldn't be recorded behind such a step, so the worker has to find the mistake before it starts them.

With `unread`, the input has `reads`: the workflow reads a message of the stream `inbox` before the activities and
another one after them, and then makes one of the other mistakes. The corrected code doesn't read the second message: it
continues as new with `"reads": "last"`, and the new run reads one message and returns its `label`. That has to be the
second one, because what a failed task read after its last local activity isn't recorded. An SDK runs the cases whose `only` names it. Leave out a mistake that can't be made in its language.

The run completes, history has each outcome once and nothing that was cancelled or failed, and a new worker can replay
it. In the cases with `SIGTERM`, the worker gets `SHUTDOWN=default` and has to stop as its SDK does by default: Go waits
20 seconds for running work, Python 30, Rust and TypeScript 25, and PHP until the activity ends. After 45 seconds, the
driver kills it. The driver kills or freezes the
worker's process group. A worker in a container of its own isn't reached by that. In `local.same_id` the variable
`WORKER_ID` sets the ID; a worker with several processes adds the number of the process.

## Long cleanups

In every other suite, the cleanup's activities end at once. Real ones don't: a refund can take a minute. So
`refunds-v1.json` has cleanups of 15, 20, 45 and 75 seconds, whose activities send no heartbeats. Worker and Server have
their default settings, and nobody sets a cleanup time, unless a case below has one.

| Cases | What happens |
| --- | --- |
| `refund.run.15`, `.45`, `.75`, `.two` | The run is cancelled while the workflow waits in a scope. The refunds run after the scope, in a shield. |
| `refund.run.inside`, `.open`, `.saga` | The refunds run inside the scope: after its step was interrupted, in a shield that is already open when the cancellation comes, or in a saga that is compensating. |
| `refund.run.saga_waits*`, `refund.scope.saga_waits*` | A saga in a scope waits for its next step when the run or the scope is cancelled, by the workflow or by an update. Both refunds it registered before have to run. With `.outer`, the scope is inside another one. |
| `refund.run.away` | No worker runs for 45 seconds after the cancellation. |
| `refund.run.stopping`, `refund.scope.stopping` | The worker gets a SIGTERM while the answer with the refund is on its way, as in a rolling deployment. The refund has one attempt. The worker has to run it or give it back. With `.killed`, it's killed at that moment, and the run has 30 seconds for its cleanup: another worker has to do the refund in that time. |
| `refund.run.waiting_poll` | The poll that gets the refund has been open for 20 seconds, which is longer than the Server reserves an activity in a cleanup. |
| `refund.run.member` | Only for TypeScript: in a shield, the refund is started with the scope's own context. The shield holds back the cancellation for it, too. |
| `refund.scope.*` | The same if the workflow cancels the scope itself. Then it goes on after the cleanup. |
| `refund.scope.silent` | The scope waits until its activity has stopped, and the activity's worker never says so. The run goes on when the cleanup time is over, and still does its cleanup. |
| `refund.scope.beside_silent` | 30 runs wait like that, which is more than the workflow tasks a worker runs at once by default. Another run starts and has to finish while they wait. |
| `refund.scope.inside.*` | The scope has a cleanup time of 5 seconds, and the cleanup inside it takes longer: with activities, a timer or a local activity. No step may be stopped or refused for that. |
| `refund.scope.inside.beside`, `refund.scope.inside.outer` | A refund in the cleanup inside the scope runs at the same time as a timer, or the cancelled scope is inside another one that stays open. Go refuses a parallel group in a scope, so it doesn't run the first of the two (durable-workflow/sdk-go#595). |
| `refund.child.*` | The run is a child in a scope that its parent cancels. It gets the whole cleanup time of the scope, also if it's asked only when that time is over, as after an outage (`.late`, `.interrupted`), and no more (`.over`). The driver is the parent, so every SDK is asked at the same moments. |
| `refund.scope.inside.default` | A local activity in the cleanup inside the scope, with a worker's default settings. It runs, or the worker refuses it, names an ordinary activity instead, and the run waits. |

A case passes if each refund starts once and ends once, and the run ends as `cancelled` with a completed cleanup, or as
`completed` if only the scope was cancelled. The Server leases an activity of a cancelled run for 10 seconds, so a worker
that doesn't renew that lease does the refund again and again.

`refund.scope.open` and `refund.scope.away` need longer than the 30 seconds that a scope has by default, and fail until
[server#2054](https://github.com/durable-workflow/server/issues/2054) is fixed. The same two cases with `longer` have 300
seconds and have to pass, so another fault can't hide behind that issue.

## Cancelled children

`children-v1.json` has a workflow that waits for a child workflow and is cancelled. The child has the cancellation policy
`try_cancel` or `abandon`, or the program sets none. Then `try_cancel` holds, which each SDK sends by itself.

| Where the child was started | No policy, `try_cancel` | `abandon` |
| --- | --- | --- |
| The workflow waits for it, outside a scope or in one. The run is cancelled, or the scope. | is cancelled | goes on |
| In a scope that is shielded against its parent. The run is cancelled. | goes on | goes on |
| The workflow started it and waits for something else, in a scope. The run is cancelled, or the scope. | is cancelled | goes on |
| The same outside a scope. The run is cancelled. | goes on | goes on |
| Before the scope that is cancelled. | goes on | goes on |
| In a scope whose body has ended, and the workflow waits outside. The workflow or an update cancels the scope. | is cancelled | goes on |

The workflow waits for one child, for a group of two, or for a race of a child and a timer. In `children.run.fails.*`,
nobody cancels the run: the group stops its other child because one has failed (`cancel_remaining`). Only PHP,
Rust and TypeScript can start a child without waiting for it (`started`, `started_before`).

In the cases with `mixed` steps, the group has a child and other steps: an activity and a child in both orders, a child
between two activities, and a child between two timers. The activity runs until it's told to stop, and says that it stopped
while the workflow already cleans up. The cleanup is an activity, a timer and an activity, without a shield. A worker that
replays the run in the middle of it has to find the place in history where the cancellation arrived. In Go, a child in a
group can't have `wait_cancellation_completed`, so Go leaves out these cases.

In `children.*.settled_after_a_failure` and `children.*.any_after_a_failure`, the group has no child, and one of its
activities has failed for good when the cancellation comes. The first group waits for all its members, here for an activity
that runs until it's told to stop. The second one is a race that the failure has won, and the workflow waits for its timer.
In Go, a workflow can't wait for the loser of a race, so Go leaves the second one out.

In `children.ended.*`, the scope's body has ended when an update cancels the scope, and in `children.ended_itself.*` the
workflow cancels it. For Rust and TypeScript, these two also start an activity or a group of two instead of a child.

In the cases with `lost` or `silent` in their name, the activity or the child has the policy `wait_cancellation_completed`,
and nobody ever says that it has stopped: its worker is gone, or sends heartbeats and nothing else. The Server ends such a
wait in time for the cleanup, so the workflow has to finish its cleanup while the child is still open. History has to say
why the wait for the activity ended, and the activity's late result has to be refused.

A case passes if each child is cancelled and has cleaned up, or hasn't been asked to stop, and if the workflow finishes
its own cleanup. In most cases, the worker replays the run in every task. The cases with `cached` keep it in memory.

## Two cancellations at once

`overlaps-v1.json` has a scope in a scope. The workflow waits in the inner one for an activity that has to stop first
(`wait_cancellation_completed`), and stops only after three seconds. The inner scope is cancelled, and before the
workflow hears of it, the outer scope or the run is cancelled, too.

| Cases | What happens |
| --- | --- |
| `overlap.run.*`, `overlap.scope.*` | An update cancels the inner scope. Then a client cancels the run, or another update the outer scope. |
| `.requested`, `.prepared` | The second cancellation comes when the first is only requested, or when the Server already waits for the activity to stop. |
| `overlap.ended.*` | The workflow waits for a timer in place of the activity. The timer fires between the two cancellations, and the only worker is killed before it can deliver the first one. In `.outer_first`, the outer scope is cancelled first. |
| `.takeover` | The worker is killed after both requests, and another one goes on. |
| `overlap.scope.prepared.child` | In place of the activity, a child has lost a race and runs on. The inner scope is cancelled during a shield, so its cancellation is prepared at a step that isn't scheduled yet. The Server can't take the outer scope's request before the child has stopped, which takes eight seconds. The worker must leave that update open. Go has no race in a scope. |
| `overlap.workflow.*` | The workflow cancels both scopes itself. With `.never`, the activity's worker never says that it stopped. Go has no race in a scope, so its workflow does it without the activity, and without `.never`. |
| `overlap.signal.*` | The run is cancelled, and right after that a signal cancels the inner scope. Both reach the worker in one workflow task, after a signal that led to no step. Only in TypeScript a signal's handler can cancel a scope, so the others use an update. |
| `overlap.later*` | The workflow cancels the outer scope and does the first cleanup in a shield. Then it opens the inner scope and cancels it, too, while its activity runs. Go, PHP and Python can't start an activity without waiting for it, so they cancel first and then wait. |

The workflow has to do both cleanups once, the inner one first, and then the run ends. History has a delivery for each
scope, the inner one first, and in `overlap.run.*` then the run's. **If a worker hears of both cancellations at once, in
`overlap.workflow.*` and `overlap.ended.*`, the outer scope's delivery may count for both.** The workflow's code sees no
difference: the inner scope's error still has that scope's own reason and deadline, and each cleanup runs once.
In `overlap.signal.*` and `overlap.later*`, how many deliveries history has is up to the SDK.

## A cancellation that comes with its request

A worker can say in advance where its workflow waits (`cancellation_point`). If the run is cancelled there, the Server
delivers the cancellation in the same step, and no worker has to take a task for it. PHP does this. In `together-v1.json`
the workflow waits for a timer, an activity or a race of both, and the worker gets no task while the run is cancelled.
History then has to have the delivery right after the request. The cleanup runs once, and in `together.cleanup` a timer
is one of its steps.

Two moments of the other suites lie between the request and the delivery: `request_first` and `during_delivery`. They
only exist if the worker delivers, so the proxy takes the field out of the worker's requests there.

## A cancellation after a handle

In `handles-v1.json`, the workflow makes a call that leaves no place of its own in history, and goes on. Mostly it started
something earlier and now waits for it through its handle. It is cancelled at the next step. A replay could take the
cancellation for the call that had ended before. Then the run stands still, or its code goes another way than the first
time. The worker keeps nothing in memory, so every task replays the workflow from its start.

| Cases | What happens |
| --- | --- |
| `handles.run.*`, `handles.run_in_scope.*`, `handles.scope.*` | A client cancels the run, whose code is in no scope or in one, or an update cancels the scope. |
| `.activity.*`, `.child.*`, `.timer.*` | The handle of a race's member that didn't win. |
| `.winner.*` | The handle of the member that won. |
| `.started_child.*`, `.started_activity.*` | A step that the workflow started without waiting for it. Only PHP, Rust and TypeScript can start a child like that, and only Rust and TypeScript an activity. |
| `.cancelled.*` | The workflow cancels the member that lost a race. |
| `.version.*` | It asks a second time for the version of the same change. |
| `.shield.*`, `.open_shield.*` | It waits for the handle of a race's loser in a shield. In `open_shield`, the cancellation arrives while the shield is open. |
| The last part | The next step: a timer, an activity, a child, a group, a condition, a race, or the handle of a member that is still open. In `started_child`, PHP starts a child and then waits for it. |

The cancellation has to arrive at the next step. The label of the cleanup's activities says where the workflow was. Go has
no handles that a workflow can wait for after a race, so it has only the cases without one, and an activity in the shield.
A Go scope holds no group and no race.

## A step that is open when its scope is cancelled

In `starts-v1.json`, the workflow starts a step in a scope, leaves the scope while the step is open, and cancels the scope
itself. Then it does another step, and awaits the open one or never does. The task in between has written something when
the cancellation has to be delivered at a step that history already has. An SDK that sends both in the wrong order is
refused for ever, one that ends the task without the delivery is never woken, and one that drops what it has written
runs a local activity twice.

| Cases | What happens |
| --- | --- |
| `starts.child.*`, `starts.activity.*`, `starts.timer.*` | The open step. In PHP, an open activity or timer is the member of a race that didn't win, and in Python every open step is. |
| `.shield.*`, `.no_shield.*` | Whether the workflow waits for a second in a shield after the cancellation. |
| `.activity.*`, `.local.*`, `.effect.*`, `.timer.*`, `.child.*`, `.scope.*` | The next step: an activity, a local activity, a side effect, a timer, a child, or a new scope with an activity. For `child.shield` also `.condition.*`, a condition that is true already. |
| `.awaited`, `.left` | Whether the workflow then awaits the open step. |
| `.open_ends`, `.next_ends` | The open step, or the next one, ends while a worker already has the task that has to deliver the cancellation. `starts.race.*` leaves a whole race open there, which PHP and Python can't. |
| `.cached` | The worker keeps the workflow in its cache. |
| `.run_cancelled` | The run is cancelled too, right after the scope, while the workflow waits in its shield. |

A case passes if the open step stops, every other step runs once, and the run completes. If the open activity ends in that moment, the workflow may see its end or
its cancellation. The worker says how often the local activity ran, because one that lost its result leaves nothing in history.
Go doesn't run this suite: it can't start a step without waiting for it, and its scopes hold no race.

## The members of a race that didn't win

In `losers-v1.json`, a race of two members is decided, and the workflow then cancels one of them. An activity and a timer can be cancelled like that. For a child, a group or a signal, the call has to fail
before anything is sent, also if the member has ended, because the Server refuses such a request and the run would stand
still. In Python and TypeScript the refused call fails the workflow task, whether the workflow handles the error (`*.first`, `*.second`,
by the order of the members) or not (`*.uncaught`), and the run waits until a worker has the corrected code. In the other
SDKs, the workflow handles the error and goes on, or the run fails with it. In `*.scope`, the workflow starts the race in a scope and cancels the scope, which
has to stop the children. A Go scope holds no race, so Go doesn't run those.

In `*.run`, the whole run is cancelled while the workflow awaits the loser, and in `*.run_early` while the race is still
open. The run and its children have to stop.

`losers.failed_group.*` has no race. A group has failed with its first member, and the workflow cancels the scope while the
second one is open, inside the scope's body or after it. The open member has to stop before the next activity. Go refuses
a group in a scope.

## A step awaited in an inner scope

In `nested-v1.json`, a step is open, and the workflow awaits it in a scope inside the one that it was started in. Go doesn't
run this suite: it can't start a step without waiting for it.

| Cases | What happens |
|-------|--------------|
| `nested.never.*`, `.before.*`, `.after.*` | The step belongs to a scope, which the workflow cancels inside its body before it opens the inner one. The step has to stop, unless it ends in that moment (`before`, `after`). The run goes on after the scope. |
| `nested*.run.*` | A client cancels the run. The cancellation has to arrive at once, and the cleanup has to run. In `.root`, the step was started before the scope. In `.running`, a worker has it, in `.child`, it's a child workflow, and else no worker takes it. |
| `nested.root.*.scope.*` | Only the scope is cancelled. Its cancellation has to arrive at once. The step was started outside, so it goes on. |
| `nested.second.*` | The step ends in the moment of the cancellation, and the workflow awaits another activity in the inner scope. It mustn't start there, but it has to run if the inner scope is shielded. |
| `nested.behind.*` | A shielded inner scope has an activity of its own, which ends just before the outer scope's cancellation is delivered. After it, the outer scope starts one more, which mustn't run. In `.asked`, an update cancels the outer scope. |

## A step from outside, awaited in a cancelled scope

In `outside-v1.json`, the workflow starts a child, opens a scope, cancels it and awaits the child there. **The scope's
cancellation has to arrive at once, and the child goes on.** Then the workflow awaits the child twice more: in the scope's
cleanup, in a shield, and after the scope. Both give the child's own result. `gives` in each case has all three. This needs
[Server 3.85.0](https://github.com/durable-workflow/server/issues/2401).

| Cases | What happens |
| --- | --- |
| `*.open`, `*.ended`, `*.around` | The child ends long after the cancellation, or just before the worker prepares the delivery. In `around`, it was started in the scope around the cancelled one. |
| `loser.update` | An update cancels the scope while the workflow waits. |
| `*.own` | For comparison: the child was started in the cancelled scope itself, and ends just before the delivery. All three awaits give the cancellation. |
| `*.cleanup.shield`, `*.cleanup.scope` | The run was cancelled before, and all this is its cleanup: in a shield, or in a scope that is shielded from its parent. In `cleanup.again`, the run is cancelled a second time. |
| `*.held.shield`, `*.held.scope` | The run is cancelled while the shield or the shielded scope around all this holds that back. The scope's cancellation comes first, and the run's after the shield. |
| `*.run_first` | The run's cancellation is due at the same await, without a shield. It comes first and stops the child, so all three awaits give a cancellation. |
| `*.shielded.run`, `*.shielded.around` | Nobody cancels the scope, and it's shielded from its parent. While the workflow is in it, the run is cancelled, or the scope around it. The one await gives the step's own result, an activity after it runs, and the cancellation arrives after the scope. |

**The shielded scope is easy to miss.** A worker that lets any cancellation of the run go first passes the cases with a
plain shield and fails those with a shielded scope. The same goes for a worker that asks only where the step was started:
then the cancellation arrives in the middle of a cleanup, and the steps after it are lost.

In `child.*`, the workflow started the child without waiting for it, and in `loser.*`, the child lost a race. In Python a
step can only stay open in a race, and in Rust a started call can be awaited only once, so they run `loser.*`, and Rust
also runs the cases with one await. In `activity.*` and `timer.*`, PHP and Python let the step lose a race. Go doesn't
run this suite: a step starts where the workflow awaits it, and `Get` on the loser of a race gives `ErrSelectionLost`.

## Two checkpoints of one task

Before a task opens a scope or delivers its cancellation, the worker records the steps so far in a checkpoint. In
`checkpoints-v1.json`, one task does that twice from the same step, because the answer to an update takes no step.

| Cases | What happens |
| --- | --- |
| `checkpoints.own.*`, `.update.*`, `.signal.*`, `.group.*` | How the first checkpoint comes about. The second one has a side effect, a condition that is already true or a local activity. |
| `checkpoints.asked.*` | Who cancelled a scope: the workflow itself, in a task that also answers an update, or the update's handler, two scopes at once, or each of them one scope in the same task (`each`). With `.late`, the update comes after the timer that wakes the workflow. In `corrected`, the worker is killed after it recorded the workflow's request, and the next one has corrected code. |
| `checkpoints.undeclared` | The workflow runs a local activity and waits for a signal that its worker doesn't declare. The task has to fail with the signal's name, and the run goes on with a worker that declares it. In Python, a workflow can't read a signal without declaring it. |
| `checkpoints.held.*` | Two timers end in one task. Between the two waits, the workflow starts a scope and an activity behind it, which then joins a race or a group. The scope can't open before the workflow has seen both ends, and the activity has to start once. Go, PHP and Python can't start a step without waiting for it. |
| `checkpoints.killed.*` | The worker is killed between the first checkpoint and the scope, and an update arrives before another worker gets the task. |
| `checkpoints.lost.*` | The answer to the checkpoint with the local activity's outcome is lost, or the next request, or its answer. |
| `checkpoints.refused`, `.length`, `.name`, `.before`, `.before.group`, `.before.mixed` | A search attribute has the wrong type, a text that is too long, or a name that the Server doesn't take. The SDK sends it as it is, and the Server refuses the checkpoint until a worker with corrected code comes, after four attempts with growing pauses. `task_attention` has to name the attribute and the rule. The local activity before it has ended and mustn't run again. In `.before`, the attribute comes first and the local activity behind it, and it has to run once too. In `.before.group`, it's a group of two local activities, and in `.before.mixed` a group of a timer and a local activity. TypeScript doesn't have such groups. |

A case passes if the local activity ran once, history has each answer and each condition's end once, and no task failed.
In `lost` and `refused`, a task may fail.

## A cancellation around a cancelled scope

In `layers-v1.json`, a scope cancels itself and cleans up in a shield. Then the workflow (`*.workflow.*`) or a client
(`*.client.*`) cancels what is around it. In `layers.alone.*`, a client cancels the run while that cleanup still runs, and
in `layers.plain.*` while a shield runs in which nothing is cancelled. `.guard` is the shield that is no scope of its own.
A case's `refused` names the SDKs that refuse its steps there: each time, with this error, and before anything is sent.
Every step in the shield has to run to its end, once.

## Seen first, but not decided first

In `conflicts-v1.json`, a condition comes true in the workflow, but the Server has recorded another end: the other member
of its race (`late_race`, `late_behind`), or the end of its time limit (`late_limit`). The local activity after it mustn't run twice. In `late_behind`, it runs
before the condition. In `answered`, an update is answered while an activity acknowledges that it stops. In
`lost_wait`, two waits for the same signal race in a scope, and the second signal goes to the one that lost.

In `ready`, a scope has received its cancellation, and the workflow waits in it once more. An activity that has ended, a
condition that is true and a signal that is there let it go on. A condition that is false gives it the cancellation again.

In `decided`, the workflow cancels its scope and then waits in it for a condition that is over at once, alone or in a race
with a timer. With a limit of 0, as after a deadline has passed, the workflow gets the scope's cancellation there. With a
condition that is already true, it goes on. Whether it raced the condition makes no difference.

## Every step before a local activity or a scope

A worker records the steps of a task before a local activity starts and before a scope opens. So each step has to
be able to stand there. `steps.py` takes thirteen steps, alone and in pairs: an activity, a timer, a child, a child
whose start is awaited, a signal to another workflow, a service call, the cancellation of a scope or of a race's loser,
the memo, a search attribute, a side effect, a version marker and an item of an output stream.

- A timer, a signal or an update begins the task. The signal or the update makes a condition true, and the update's handler
  cancels the scope, if that is one of the steps.
- The condition is in a race with a child, or it has a time limit. The driver holds the local activity, or the request to
  open the scope, until the child has ended or the time is over.
- The worker keeps the run in memory or replays it.

A step alone comes in each of these forms, and a pair in one of them. In each case the run has to complete with every step
once, the local activity runs once, and no task fails. In Go, PHP and Python, a step whose result comes from outside ends
the task, so what follows it begins the next one.

**Awaiting a loser (`steps.loser.*`).** In a scope, the workflow races a signal or a condition against another wait, and
leaves the scope. The scope is cancelled by the workflow, by an update or together with the run by a client, and the workflow
awaits the loser before or after that. The cancellation has to reach it, and the workflow goes on with a timer and an
activity. Go has no handles, so it has no such cases. PHP and Python wait for a signal with a condition, so they only have
the condition.

**A signal behind a step (`steps.order.*`).** The workflow signals another workflow or calls a service, notes what it has seen
and then waits for a timer that it started earlier. Meanwhile a signal arrives. A replay of the finished run has to give the
workflow that signal at the same place. Go can't wait again for a step that it started earlier, so it has no such cases.

**A failed group (`steps.failed.*`).** In a group of two, one activity fails while the other member is still open, and the run is
cancelled before the worker knows of the failure or the cancellation. The workflow handles the group's error and goes on to another
activity. The run has to end as cancelled after its cleanup, and no task fails. The open member is an activity that no worker takes, or
a local activity that is running. Only Go, PHP and Python take a local activity into a group with other steps, so Rust and TypeScript
have only the first.

## The result of an activity in a cancelled run

In `kept-v1.json`, a client cancels the run while an activity runs, which then ends normally. History has to have its result,
and it must not run again.

| Cases | What happens |
| --- | --- |
| `kept.local.*` | A local activity. The name says what the workflow left open before it in the same task: nothing, a timer, a child, two children, a group, a condition, or the losing child of a race that is over (`loser`) or was decided at once (`decided`). In `started` and `left`, the workflow starts the local activity without waiting for it. |
| `kept.shield.*` | The run is cancelled in a shield, which then starts a timer, a child or a group and runs the local activity. The workflow awaits what it started outside of the shield. |
| `kept.side.*` | A local activity and a condition that holds already, side by side in `Promise.all` (only TypeScript). In `signal`, the run isn't cancelled: a signal arrives while the local activity runs, and the next step depends on which of the two ended first. |
| `.scope`, `.child` | What comes right after the local activity: a new scope with an activity in it, or a child. |
| `kept.calm.*` | The run is cancelled only later. Between the local activity and the scope is nothing, a second local activity, one that fails, a side effect or a version marker. In `.nested`, the scope has a scope in it, and in `.inside` a local activity before that one. |
| `kept.abandon` | The cleanup has an activity with the policy `abandon`, which ends long after the cleanup time. |
| `kept.abandon.late_*` | It ends so many milliseconds after the cleanup time, about when the Server closes the run. |
| `kept.abandon.killed` | Its worker is killed. Another one gets it although the run has closed, and that result counts. |

A case passes if each activity ran once (twice in `killed`, and never in `side.late`) and history has one result of each. In
Go and Python only a race can leave a step open, and PHP can't leave a group or a condition open.

## A step of a scope that is awaited outside of it

In `awaits-v1.json`, the workflow starts a step in a scope, leaves the scope and then waits for the step. The scope is
cancelled through an update, and a client cancels the run. The proxy holds the worker's `prepare` or `deliver` request
until the run's cancellation is in the history, so the order is the same every time.

| Cases | When the run is cancelled |
| --- | --- |
| `late.*.prepare` | The worker has the task and is about to prepare the scope's delivery. |
| `late.*.prepared` | Between the preparation and the delivery. |
| `late.*.delivered` | Right after the delivery. |
| `late.*.run_first` | Before the scope, while a shield holds both back. |
| `.outer`, `.beside` | As above, but the workflow waits for the step in an outer scope, or in a second one. |
| `.shield`, `.outer_shield` | While the scope's body is in a shield. Then the body cancels its scope, and the workflow waits for the step in a shield after it. The run's cancellation arrives after that shield. Only PHP and Python have the activity and the timer here. |
| `.own_shield` | As `.shield`. The scope's body started the step in a shield, but that shield has ended. |
| `.in_shield`, `.run_shield` | The step runs to its end, because a shield around the wait holds the cancellation back: that of the scope while the workflow is still in it, or that of the run. |
| `.cleanup` | Never. The body cancels its scope and gets the cancellation. In the cleanup, in a shield, it starts the step. That was after the delivery, so the workflow waits for the step's end and gets its result. |
| `.takeover` | The worker is killed before the delivery, or right after it in `delivered`, and another one goes on. |

The step is a child, or the loser of a race: an activity or a timer. The scope's cancellation has to arrive at the wait and
stop the step, and its cleanup runs once. Then the run's cancellation arrives, with its own cleanup. In plain `run_first` the
workflow ends after the first cleanup, so the run's cancellation may come too late. Go doesn't run this suite: it can't leave
a step open in a scope.

## A value that no payload can hold

In `unwritable-v1.json`, the code makes a value that no payload can hold: one that the payload format doesn't know, one with
1,025 lists inside each other, or a list of 1,100,000 nulls. A worker reads at most 1,024 levels and 1,048,576 values, so if
an SDK writes more, no worker can read the history again and the run stands still for good.

- **In the workflow** (an activity's argument, a side effect, a signal, a child, a service call, a stream item, the memo or the
  workflow's own result), that is a mistake in the code. The task has to fail, also if the workflow handles the error, and
  nothing of it is in history. Then a worker with corrected code takes over, and the run has to complete with every step once.
- **As an activity's result**, it fails the activity, without another attempt. The workflow gets that error.
- **In a heartbeat's details**, the call fails before anything is sent, also with more than 16 levels. If the activity
  handles the error, it goes on, and the last good details stay its checkpoint. Otherwise it fails, without another
  attempt. The same goes for details above the Server's payload limit.
- **In the details of an activity's failure**, only the details are left out.

## A recorded value that the worker can't read

In `misread-v1.json`, a worker reads a recorded value with the wrong type: the result of an activity or of a child workflow,
or the argument of an update that has been answered. In `misread.stored`, the value lies in the external payload storage, and
the proxy changes a byte of it on its way to a worker that doesn't know it yet. TypeScript has no types for these values at
runtime. There, the worker reads an integer above 2^53 - 1 as a `number`.

The workflow catches the error and would go on with another activity. That activity must not start: the task has to fail, and
it fails again with growing pauses, while history stays as it is and `task_attention` says what is wrong. Then a worker that
reads the value right takes over. It has to complete the run, and the activity, the child and the update's handler have run once.

## Values that are too large, and many steps in one task

The Server takes 2 MB for one encoded payload and 5,000 events at once, if it isn't configured otherwise. A worker that sends
more is refused, and if it then runs the same task again, the run stands still and its local activities run again and again.
The cases of `reports-v1.json` and `stored-v1.json` check the rules that prevent this. No activity's code may run twice.

- **A result that is too large** fails its activity once, with `ActivityResultTooLarge`. The answer to an update fails the
  update, and a query gets an error. Any other value fails the workflow task, which names the size and the limit.
- **What isn't recorded yet goes to the Server as a checkpoint in the same task:** before a local activity if it is more than
  2 MB or 1,000 events, when the task fails, and when a value can't be stored. An early completion doesn't do that. The Server
  hands out the next task at once only if nothing else is open, so the cases with `beside` have an open timer.
- **Steps that are too much only together** fail the workflow task, which names the limit, and the run stays open: 5,100 side
  effects are more than 5,000 events, and 17 side effects of 2 MB are more than the 32 MB of one request. A local activity
  before them is recorded and doesn't run again. Many large results of local activities in one group are recorded in parts.
- **A local activity sends as many heartbeats as it likes.** The Server takes 1,000 for all its attempts, so the newest one
  then takes the place of the last one.
- **While the storage is away** (`stored-v1.json` with `away`), everything that fits inline goes inline, and only a larger
  value waits for the storage.

## Another worker goes on

`lost_worker.py` runs the cases that CI runs for an SDK (see `ci.py` above), kills the worker in the middle, and starts
another one of the same version. Every run has to end as its case says.

[Another worker goes on](../../.github/workflows/lost-worker.yml) runs it on GitHub Actions. **Start it before each release
of an SDK**, with the commit that gets the tag as `ref`, and before each release of the Server, with `server_ref`. `points`
says where the worker is lost: after one workflow task in the middle of the case, or after each of them, one run for each.
With `stop`, the worker is asked to stop and isn't killed.

The report counts five kinds of runs. **Only the last one turns the check red, and each such run does:**

| Result | Meaning |
| --- | --- |
| go on | The run ended as its case says. |
| fail as listed in known-failures.json | An entry there has the case and the error. |
| end as they must after the loss | A rule in `REASONS` in `lost_worker.py` fits. A rule names what went wrong and checks the numbers in the run's history: for example, that the run's own time limit passed before the Server gave the lost activity to another worker. |
| ended before the loss | The case had fewer workflow tasks than when one worker ran it alone. |
| UNEXPLAINED | Everything else. |

For an unexplained run, the report says how two more runs with the same stop ended. **That's only a hint:** they meet other
moments than the first one, so the run stays unexplained even if both go on. A run doesn't count if the test itself lost a
connection. It's unexplained, too. The artifacts have the complete history of each run.

The cases with `away`, `takeover` or `killed` aren't in it, because they lose their worker themselves. Neither are the steps that an SDK
refuses.

## Values come back as they were sent

The Server records a value as it was sent. If a worker compares it in another form, for example without the spaces at
its ends, it refuses its own step at the next replay, and the run stands still. A value that the Server refuses does
the same, because the task comes back again and again. Both happened with ordinary code: a search attribute from a form
field, and an error that was raised without a message.

`values.py` names the places (search attributes, a memo, arguments and results, signals, updates, stream messages, error
messages and the reasons of a cancellation) and the forms: spaces at the ends, empty, only spaces, an empty map and
list, a map with numbers for keys, `2.0`, and a text that's too long only because of its spaces. An error's message also
has a NUL, NULs or line ends at its ends, a NUL written as `\u0000`, and 70 KB. A local activity also fails with a NUL
in the error's type and with a type of 300 characters. `deepest` has as many maps or lists inside each other as one
payload may hold: 1,024 with the list of the arguments. The workflow `matrix.values` sets one value, sleeps for a second
and waits for a signal. Then a new worker takes over, and the run has to finish with the value that was sent. No worker
keeps runs in memory, so each task replays the run from its start. After that the worker answers a query on the closed
run, for which it replays the run to its end.

**Error messages:** a workflow sees the error of a failed local activity before the Server does, and from then on as
the history has it. So it records what it saw first, and a replay has to see the same. An SDK may leave out NULs and
what is over 4 KB, but it may not write a NUL as other characters. CI runs these cases on SQLite, PostgreSQL and MySQL,
because not every database takes every text.

```sh
python3 conformance/cancellation-matrix/value_run.py --server http://127.0.0.1:8080 --token "$TOKEN" \
  --sdk python --worker "python conformance/cancellation-matrix/workers/python/worker.py" --only '^keyword'
```

Four places aren't about a value that the workflow sets:
- `clock`: the time that the workflow reads after a condition. A signal, an update or the time limit ends the wait, or
  all three arrive together. The workflow records what it read, and the replay has to read the same. A time after a
  true condition lies between the signal or update that made it true and the end of the wait. After a time limit it is
  the time when the timer fired, not the time from before the wait.
- `open_wait`: a wait for a signal, a condition or a message is still open when the workflow opens a cancellation
  scope. The activity in the scope has to run before anything ends the wait. Only Rust and TypeScript can write that.
- `race`: the second member of a race wins while the first one is still open. Its result has to be whole and its own: a
  worker that looked for a group's results in the wrong place returned `[null, "one"]` instead of `["one", "two"]`,
  without an error.
- `ending`: how history says that a cleanup ended. The run is cancelled (`cancel`) or reaches its time limit (`limit`)
  while it waits outside a scope (`root`), in a scope (`scope`), or in a child workflow (`child`). Then the cleanup
  `finishes`, `throws` an error, `gives_up` by cancelling a scope of its own, `wraps` the cancellation in another
  error, or comes `too_late`. In `own_scope`, the workflow cancels a scope of its own, the run is cancelled during that
  scope's cleanup, and the workflow then ends with an error of its own: that cleanup failed. It only counts as completed if the workflow ends with the very error that it got. In Go,
  a wrapped cancellation counts too, because `%w` is how Go passes an error on. The closed run also answers a query.

`KNOWN` lists the faults of published SDKs, each with the error it causes and the issue. Another error isn't excused,
and a case that passes has to come off the list. `KNOWN` in `message_run.py` does the same for the message programs.

## Add a test for a fault

**A test for a fault counts only after it has failed on it.** Run it once against a version that has the
fault. The first programs for an update that arrives while a scope is being cancelled passed with a worker
that had the fault: the message came a millisecond too late, and the first step of the program led the
worker around it.

## Add an SDK

Write a program that takes `DW_SERVER_URL`, `DW_AUTH_TOKEN`, `TASK_QUEUE` and `CACHE_SIZE`
from the environment, prints `ready` once it runs, and stops on `SIGTERM`. A line that
starts with `error` fails the case. It registers:
- the workflow `matrix.case`, which gets the case as its argument, and the query `trace`,
- the child workflow `matrix.child`, which returns at once,
- the activities `matrix.step` and `matrix.cleanup`, which return their first argument, and
  `matrix.failing`, which always fails.

For the suite of `exits.py` it also registers the workflow `matrix.exit`, which prints
`caught:run`, `caught:scope`, `caught:wrapped` or `caught:replaced` when the code outside the scope
catches an error. For `races-v1.json` it registers `matrix.race`, and the activity
`matrix.held`, which prints `local` and its argument, and ends once the file named in `RELEASE` exists.
With the argument `fails` it fails. It also ends once the file `RELEASE-` with its argument exists, for
`locals-v1.json`, where the race `locals` has two activities, or `count`. After the one with the number `pause`, it waits for a timer. The activity that `matrix.race` calls at the
end has the name in `AFTER`, or `matrix.step`.
`cleanups-v1.json` uses `matrix.race` too, with `wait` instead of `race`, and the local activity `matrix.local`, which
returns its argument. The activity `matrix.refuse` and the child workflow `matrix.refusing` fail for good with `the
card is closed`. With `ends`, the workflow returns a result after its cleanup (`returns`) or raises another error
(`own_error`). `refunds-v1.json` uses the workflow `matrix.refund` and the activity of the same name, which prints
`refund` and its label and then takes as many seconds as its second argument says. With `parent`, the workflow only
starts itself as a child with that workflow ID, and returns `the child ended` once the child has failed or was
cancelled. With `REPLAY`, the name of a file with an exported history, the program replays that history offline
instead of working, prints `replay ok` if the code fits it, and otherwise fails. `REPLAY_CLEANUP` then replaces the
step of the cleanup. `children-v1.json` uses the workflow `matrix.children` and its child `matrix.sleeper`, which are in a
file of their own (`children.*`).
The Go, Python and Rust workers don't have `matrix.case` yet.

`workers/typescript/worker.mts` is the shortest one to read. If an SDK can do something only
in another way, add it to `DIALECTS` in `run.py`. If it can't do it at all, add the cases to
`refused` in `known-failures.json`, with the words of the refusal.

If every case of a known failure passes, the run fails until its entry is removed. A fault that depends on timing
doesn't show in every run: give its entry `sometimes` with the reason, and `version`, the SDK version that has the
fault. A test then fails as soon as another version is pinned.

The PHP worker needs the SDK's autoloader in `SDK_AUTOLOAD`, the TypeScript worker the
module's path in `SDK_MODULE`. Both default to the installed package beside the worker.
