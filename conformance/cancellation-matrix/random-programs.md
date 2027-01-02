# Random programs

A program says what a workflow does, and when the driver cancels its run or its scopes. Each SDK's worker has one workflow, `matrix.program`, that follows it. [program_run.py](program_run.py) runs many at a time and meanwhile asks workers to stop, kills them and freezes them. Then [program_check.py](program_check.py) reads the histories, all calls of the workers to the Server and what the activities printed, and says what was wrong.

- `programs.py SDK SEED` prints a program. The same seed always gives an SDK the same program.
- `program_run.py --sdk python --worker "python workers/python/worker.py" --programs 1:30` runs 30 random ones. `--programs named` runs the small ones around faults that random ones have found, and `--programs FILE` a JSON list. `--seconds 0` leaves the workers alone, as CI does with the named ones.
- The *Random programs* workflow runs 2,400 with one SDK. Start it before each release of an SDK or of the Server. `first` picks the programs.
- `program_shorten.py REPORT PROGRAM` looks for the shortest program that still has the same fault. It takes the options of `program_run.py`, and some minutes.

A fault depends on timing. A program that failed once may pass the next time, so keep the report: it has the program, its history and all calls.

## The format

A program is `{"id", "steps", "clean", "outside"}`. `clean` is what the workflow does if its run is cancelled, before it ends with an activity whose ID is `cleaned`. Each step has an `op`, and an `id` that no other step has:

| `op` | What it does |
| --- | --- |
| `activity` | Runs for `ms`. `fails` attempts of `attempts` fail. With `final`, the first failure is the last one. It sends a heartbeat within `heartbeat` seconds, or none if it's `silent`. `every` says how many milliseconds pass between two of them, otherwise 300. `on_cancel` is its cancellation policy. `finally` tells whether the worker drops the run while it waits here. An attempt may take `limit` seconds, and the next one comes after `backoff`, or else after 1 and then 2. With `local` it runs in the workflow's own worker. `odd` puts something in the text of its errors, and in TypeScript also of its heartbeats, that JSON or PostgreSQL can't hold: `half` a character, or a NUL (`nul`). |
| `child` | Follows `steps`, and `clean` if it's cancelled. `on_cancel` and `on_close` are its policies. |
| `signal` | Waits for the signal `name`. Only in Go and Rust, where that's a step of its own. |
| `timer` | Waits `seconds`. They can have a fraction, which the SDK rounds up, and can be below 0, which counts as 0. |
| `condition` | Waits until the run has got so many `signals`, or for `seconds`. With 0 signals it's true already. With `flag`, it waits for what another step with `sets` changes when it has ended. |
| `group` | Waits for all `members`, with a failure `policy` or none. |
| `race` | Waits for the first of two `members`. `loser` says what happens to the other one: `leave`, `await` or `cancel`. With `keep`, a later `join` waits for it. With `winner` the workflow first waits for the winner once more. |
| `block` | The workflow's code takes `ms` milliseconds, the first time that a worker gets there. |
| `effect` | Runs a side effect. Its function gives another value each time. |
| `start` | Starts `step` and goes on. A later `join` with the same `keep` waits for it. With `again`, one after that can wait for it once more. |
| `through` | Takes `step` through the scope `id`, which the workflow has left. Not in PHP and Python, where a scope can only be cancelled. |
| `prepare` | Prepares `step` without starting it, for a later `join`. Only Go has that. |
| `scope` | Follows `steps` in a cancellation scope, and `clean` if it's cancelled: around the scope, or with `within` in the scope itself, in a shield. With `bare`, no shield is around it, but it has a shielded scope of its own. With `wrap` another error carries the cancellation out of it. `shield` keeps the cancellation of the scope around it away. |
| `shield` | Follows `steps` in a shield. |
| `caught` | Follows `steps`. If a cancellation arrives there, the workflow takes it and goes on without a shield. |
| `cancel` | Cancels the scope that the workflow is in, or with `id` the one with this number. |
| `fail` | Fails. Only children do that. Its text can be `odd`, too. |

`outside` lists what the driver cancels or sends: `cancel` names scopes by their IDs, or `run`. With `nothing`, the driver only sends an update, which the workflow answers in the middle of whatever it waits for. It does so `ms` after the scope `after` has opened, or after the start of the run. With `down`, all workers are frozen meanwhile. `with` names more scopes, which the same update cancels. Once a run has its cancellation, the Server gives its workers no more updates, and the driver cancels a scope with an update. So it leaves the scopes in `clean` alone, and if it cancels the run, every step ends by itself. `sends` names signals that go to the run at that time.

## What an SDK can't write

`CANNOT` in [programs.py](programs.py) says what an SDK can't write. Its programs leave that out, so fewer named programs mean smaller coverage:

| SDK | Named programs | What is left out |
| --- | --- | --- |
| Go | 524 | A group or a race in a scope. Waiting for the loser of a race. A condition in a group. A local activity in a group with a failure policy. A step that goes on while the workflow does something else. A condition with a time limit of 0, which means no limit there. Two branches of code, of which one sets what the other one waits for. |
| PHP | 852 | A child workflow in a group or a race in a scope. A local activity in a group with a failure policy. Two such branches. |
| Python | 766 | A condition in a group. A local activity in a scope, in a group with a failure policy, or beside other steps in a shield. Two such branches. |
| Rust | 703 | A child workflow beside other kinds in a group with a failure policy. A local activity in a scope or a group, or with a cancellation policy. Half a character in a text, so `odd` is always a NUL there. |
| TypeScript | 665 | A group in a group. A local activity in a scope or a group, or with a cancellation policy. |

The Server takes only some pairs in a race. An activity can race only a timer, and a local activity nothing. Go and TypeScript refuse the other pairs even if a condition among them is true already, and the race would end without the Server.

## What counts as a fault

A run that stands still or ends wrongly, a run in which nothing happens for 6 seconds longer than its timers, steps and retries take, a run that completes although it was cancelled before its last step had ended, a whole replay that ends differently, a lost cleanup, an activity that ran twice or never stopped without a reason or had more attempts than it may, an activity that failed before its last attempt or whose error lost its text, and a side effect or a local activity that ran twice although the Server had got the task of the first time.

**Each refusal of the Server (4xx) and each task without an answer also counts**, unless one of the narrow conditions in `program_check.py` explains it. A run often goes on after either, so nothing else would show it. And when a run has ended, each step of a cancelled scope has to be stopped.

**"not tried" is a fault too.** Some named programs are about a step that is still open when a cleanup awaits it. They name it in `awaits`. If it had already ended, the program showed nothing.

**Only the driver can have lost a worker.** If the SDK or the Server says that a worker was lost, the driver must have killed or frozen that one while it had the task, or it had asked it to stop, and the worker was gone or had used up its time for that. A worker that is still stopping keeps what it runs. It also has to go on with its heartbeats: 18 seconds without one are a fault, and 20 seconds if nobody asked it to stop. After 30, the Server gives its tasks to another worker. The same goes for an attempt whose function never began. So a worker that gives up by itself shows.

**The programs named `session`** have activities in a worker session with a name of its own (`sid`), which one run uses or two, one after the other. A session can be over (`ttl`), or an activity closes it (`closes`). What comes after that in the same run fails, and another run can use the name again.

**The programs named `flag`** have a condition on a variable that the workflow sets when a step has ended: afterwards, or beside the condition in another branch of its code. It's true if the step ended before the condition's time limit. In `close` both end at about the same time, so the history says what's right.

**A program with `gone`** is about two cancellations of which a worker hears late: the one of an inner scope, and then one from further out. The worker that gets the task after the first one never hears of it, and the step with this ID ends before the next worker comes.

**A program with `meets`** says how often, in percent, the driver cancels the run just as a worker delivers a scope's cancellation. Otherwise that's 25.

**A program with `away`** is about a Server that is away for 3 seconds while an activity runs that has one attempt: it refuses connections (`refused`), gives no answer until it's back (`silent`), or handles requests and ends their connections without an answer (`cut`). All programs with the same form run together, and the absence begins once all their activities run. In `rare`, the next heartbeat is due just then. With `stop` the Server stays, and the activity's worker is asked to stop while it has 60 seconds for that and the activity takes 45. In Rust, these are 25 and 22 seconds. Each of these completes, and its function began once.

**A program with `slow`** is about a Server that answers, but slowly: each `request` of a worker is under way for 1.5 seconds, or each `answer`. All programs with the same form run together. They need a Server with its default leases: a lease of 10 seconds runs out after a few such requests. In every program, but here above all, the worker has to report the end of a local activity at once, within 0.7 seconds, and not only when another request has its answer. Only a failure with another attempt to come may wait for the other members of a group. If the Server then counts the activity as timed out, that's no fault. And if the Server has admitted an attempt, its function begins. In `busy`, local activities keep a worker busy with one workflow task for 40 seconds or longer: many short ones, some longer ones, or one or two that take 65 seconds.

**The programs named `clocks`** have whatever counts time: leases, heartbeats, time limits, retries, waits, a worker session with a lease of 10 seconds, and a cleanup that has a minute. Run them against a Server whose clock is 90 seconds ahead of the worker's, and one 90 seconds behind, with default leases (libfaketime in the Server's image, `FAKETIME=+90s`). That is longer than a workflow task's lease, so a worker that compares the Server's times with its own clock gives up every task, or keeps one that it no longer has. With `unready`, the worker gets a 503 for 6 seconds when it reports the end of these activities: from a gateway, or as the Server `says` it while its database is away. It has to repeat the report. If it doesn't repeat that an activity has stopped, the Server lets the cleanup begin only when a third of the cleanup's time is over, and the checker says so. The driver finds the difference in the Server's `Date` and takes it off the times in the histories.

**What ends before its time limit keeps its result, after one attempt.** What doesn't is stopped then, and not before. If an activity ended less than half a second before or after its limit and lost its result, the checker can't tell, and lists it under `TOO CLOSE TO ITS TIME LIMIT TO JUDGE`.

**A fault that somebody already works on** stands in `KNOWN` in `program_check.py`, by program, with the version that ends it. The checker prints each one as `KNOWN` above its total and doesn't count it. Take it off the list with that version.
