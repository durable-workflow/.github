# Programs for messages

A program says what a workflow does and what it's sent. Each SDK's worker has one workflow, `matrix.messages`, that follows it. [message_run.py](message_run.py) starts the runs, sends the messages and compares what each workflow read with what was sent. [The contract](../message-delivery.md) says what's right.

- `messages.py named` prints a program for each shape that once went wrong or that a guide shows.
- `messages.py FROM COUNT` prints random programs. The same seed always gives the same program.

## A program

| Field | Meaning |
| --- | --- |
| `id` | the name, or `r` and the seed |
| `steps` | what the workflow does, one step after the other |
| `sends` | what it's sent, in this order. The driver waits for each answer before it sends the next one |
| `early` | how many of them are sent before the first worker runs |
| `first_gap_ms` | the time before the first of the others |
| `totals` | how many messages of each name there are: the signals `a` and `b`, the streams `s` and `t`, and `updates` |
| `seconds` | only for a program that runs alone, such as one with many messages: how long the run may take from its first task on. |
| `held` | a proxy holds the worker's first `request`: `prepare` or `deliver` of a scope's cancellation, or the `start`, `heartbeat` or `result` of an activity. `then` says what happens: with `cancel` the run is cancelled before the request goes on; with `kill` the worker is killed after the Server has handled it, and another one starts. `completes` says how many activities of a shield have to complete before the cancellation is delivered. Each of them may start only once. Such a program runs alone |
| `stopping` | the task that is on its way to the worker when it's asked to stop, while its last activity runs for 12 seconds: after a `signal`, the `start` of the run or a `timer`, or an `activity`, also one with only one attempt (`only_attempt`), which may not fail without having run. A second worker starts at once, and the run has to go on within 4 seconds. A stopping worker asks for no new work, and what still arrives is done or given back at once. Such a program runs alone |
| `only` | the SDKs that have the program |
| `declared` | only for Go: a workflow type whose worker declares `a` and `b`. A signal needs a handler for that, and a condition uses up what a handler got. So only programs without a condition can use it |
| `waits_for_worker` | only for an upgrade: `early` counts there, too |
| `split`, `offline` | only for an upgrade: how many go to the old Server while its worker runs, and how many after that worker has stopped |

A send has a `gap_ms` to wait first and a `kind`: `signal`, `stream`, `update`, `open` (a signal that a handler counts), `stop` (see `stoppable`) or `cancel`. The values of each name count from 0. With `twice`, the driver sends the same signal or message again, with the same ID, as a sender does that got no answer. The workflow still reads it once.

The workflow gets the program as JSON text. After it has continued as new, the text also has what the runs before read and counted.

## Steps

The workflow keeps a list of what it has read for each name. It leaves out a step marked * if nothing is left to read, because that step would wait for ever.

| `op` | What it does |
| --- | --- |
| `wait` * | waits for the signal `name` |
| `timed` | the same with a limit of `seconds` |
| `race` *, `any` * | a race of the two signals in `names`; reads the winner |
| `stream` * | receives up to `max` messages of the stream `name` |
| `given_up` *, `given_up_stream` * | opens a scope, cancels it at once, and waits in it for the signal or the stream `name` |
| `condition`, `wait_update` | waits until `count` signals `open`, or as many updates, have arrived, for at most `seconds` |
| `race_open`, `race_update` | a race of that condition, without its limit, and a timer |
| `race_timer`, `race_activity` | a race of a condition that's never true and a timer, and one of an activity and a long timer |
| `group_open`, `group_update`, `group_activity`, `group_timer` | the condition or an activity together with a timer |
| `sleep`, `activity`, `local`, `side_effect` | what they say; a local activity takes `ms` |
| `beating` | an activity that sends one heartbeat and then works for `ms` |
| `block` | holds up the workflow's task, and with it the worker, for `ms`. No workflow should do that; here it gives a message the time to arrive before the task ends |
| `stoppable` * | opens a scope and waits in it for `name`, a signal or a stream. The handler of the update `stop` holds up the task and then cancels the scope. PHP, Python and TypeScript only: in Go and Rust, a handler can't cancel a scope |
| `scope`, `shield` | runs `steps` in a cancellation scope or a shield |
| `again` | continues as new with the steps that follow, if no signal of `a` and `b` is left. Otherwise it does nothing |

After the last step the workflow reads the rest, waits for all updates, and passes its lists to the activity `matrix.report`. A cancelled workflow reads the rest in a shield, without the updates, and reports as well.

## An upgrade

`message_run.py --begin FILE` runs the programs on the previous Server up to a point, and `--end FILE` continues them on
the new one, with the same or another version of the SDK. What a run had recorded before has to stay as it was.
`MATRIX_PART=upgrade` of `ci.py` does this with the pinned SDK. By hand, run it twice, with `--cache 0` and with `--cache 100` for both workers.
A worker without a cache replays each task from the start, and an SDK can record other rows then. The cache is on by
default, so that's the run that users have.

A scope that a program gives up has a cleanup time of 600 seconds. With the default of 30 seconds, a run stands still if
no worker runs for that long at that moment ([server#2054](https://github.com/durable-workflow/server/issues/2054)).

A run that the released pair alone gets wrong as well isn't explained by that. Read its history and its error: the new
version can still be the one that stops it.

## Where an SDK does something else

| SDK | Difference |
| --- | --- |
| Go | It has no limit for a signal wait, so `timed` does nothing. A scope holds no race and no group, and a group mixes no condition with a timer; the condition, the activity or the timer then stands alone. Go declares only signals with a handler, so its runs start before their worker does. |
| PHP, Python | They have no wait for a signal by its name. A condition waits for the signals that arrived, and one condition for both signals takes the place of their race. |
| Python | A group holds no condition; the condition stands alone. |
| PHP, Python, Rust, TypeScript | A program with scopes runs `local` as an ordinary activity. |
| Rust | It reads a name either with `next_signal`, which has a limit, or with `wait_signal`, which can be in a race. `timed` does nothing in a program with a race. |
