# Random programs

A program says what a workflow does, and when the driver cancels its run or its scopes. Each SDK's worker has one workflow, `matrix.program`, that follows it. [program_run.py](program_run.py) runs many at a time and meanwhile asks workers to stop, kills them and freezes them. Then [program_check.py](program_check.py) reads the histories, all calls of the workers to the Server and what the activities printed, and says what was wrong.

- `programs.py SDK SEED` prints a program. The same seed always gives an SDK the same program.
- `program_run.py --sdk python --worker "python workers/python/worker.py" --programs 1:30` runs 30 random ones. `--programs named` runs the small ones around faults that random ones have found, and `--programs FILE` a JSON list. `--seconds 0` leaves the workers alone.
- The *Random programs* workflow runs 2,400 with one SDK. Start it before each release of an SDK or of the Server. `first` picks the programs.
- `program_shorten.py REPORT PROGRAM` looks for the shortest program that still has the same fault. It takes the options of `program_run.py`, and some minutes.

A fault depends on timing. A program that failed once may pass the next time, so keep the report: it has the program, its history and all calls.

## The format

A program is `{"id", "steps", "clean", "outside"}`. `clean` is what the workflow does if its run is cancelled, before it ends with an activity whose ID is `cleaned`. Each step has an `op`, and an `id` that no other step has:

| `op` | What it does |
| --- | --- |
| `activity` | Runs for `ms`. `fails` attempts of `attempts` fail. It sends a heartbeat within `heartbeat` seconds, or none if it's `silent`. `on_cancel` is its cancellation policy. With `finally`, an activity follows in a `finally` block. |
| `child` | Follows `steps`, and `clean` if it's cancelled. `on_cancel` and `on_close` are its policies. |
| `timer` | Waits `seconds`. They can have a fraction, which the SDK rounds up, and can be below 0, which counts as 0. |
| `condition` | Waits until the run has got so many `signals`, or for `seconds`. |
| `group` | Waits for all `members`, with a failure `policy` or none. |
| `race` | Waits for the first of two `members`. `loser` says what happens to the other one: `leave`, `await` or `cancel`. With `keep`, a later `join` waits for it. With `winner` the workflow first waits for the winner once more. |
| `block` | The workflow's code takes `ms` milliseconds, the first time that a worker gets there. |
| `effect` | Runs a side effect. Its function gives another value each time. |
| `start` | Starts `step` and goes on. A later `join` with the same `keep` waits for it. With `again`, one after that can wait for it once more. |
| `scope` | Follows `steps` in a cancellation scope, and `clean` if it's cancelled: around the scope, or with `within` in the scope itself, in a shield. With `wrap` another error carries the cancellation out of it. `shield` keeps the cancellation of the scope around it away. |
| `shield` | Follows `steps` in a shield. |
| `cancel` | Cancels the scope that the workflow is in. |
| `fail` | Fails. Only children do that. |

`outside` lists what the driver cancels: `cancel` names scopes by their IDs, or `run`. With `nothing`, the driver only sends an update, which the workflow answers in the middle of whatever it waits for. It does so `ms` after the scope `after` has opened, or after the start of the run. With `down`, all workers are frozen meanwhile. Once a run has its cancellation, the Server gives its workers no more updates, and the driver cancels a scope with an update. So it leaves the scopes in `clean` alone, and if it cancels the run, every step ends by itself.

## What an SDK can't write

`CANNOT` in [programs.py](programs.py) says what an SDK can't write. Its programs leave that out, so fewer named programs mean smaller coverage:

| SDK | Named programs | What is left out |
| --- | --- | --- |
| Go | 38 | A group or a race in a scope. Waiting for the loser of a race. A condition in a group. A step that goes on while the workflow does something else. A condition with a time limit of 0, which means no limit there. |
| PHP | 177 | A child workflow in a group or a race in a scope. |
| Python | 141 | A condition in a group. |
| Rust | 165 | A child workflow beside other kinds in a group with a failure policy. |
| TypeScript | 177 | A group in a group. |

The Server takes only some pairs in a race. An activity can race only a timer.

## What counts as a fault

A run that stands still or ends wrongly, a whole replay that ends differently, a lost cleanup, an activity that ran twice or never stopped without a reason, and a side effect that ran twice although the Server had got the task of the first time.

**Each refusal of the Server (4xx) and each task without an answer also counts**, unless one of the narrow conditions in `program_check.py` explains it. A run often goes on after either, so nothing else would show it. And when a run has ended, each step of a cancelled scope has to be stopped.
