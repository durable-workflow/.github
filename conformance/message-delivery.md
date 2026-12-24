# How messages reach a workflow

This is the contract for signals, updates and message streams between Durable Workflow Server and the SDKs for Go, PHP, Python, Rust and TypeScript. It holds from Server 3.77.0 on.

**A workflow reads each message once.** It reads the messages of a stream in the order of their position, and the signals of one name in the order in which the Server received them. Every replay gives each read the same messages as the first time.

## What the Server promises

1. It applies the messages of a stream in the order of their position, and the signals of one name in the order of their arrival. That also holds if a cancellation ends the wait that a message had reserved.
2. If a cancellation ends a wait before the Server has applied a signal or message to it, the next wait for that name or stream gets it. That holds for a run's cancellation and for a scope's.
3. A run that continues as new passes on each stream's position first and then all unread messages, in their order. The position is a `SignalReceived` with `through_position`. It has no `SignalApplied` before the new run's first task.
4. Within one stream of a workflow ID, a message ID has one position. A sender that got no answer can repeat a message: the Server answers with the first position and stores nothing, also after the message was read and after the workflow continued as new. The same ID with other content is refused with `message_identity_conflict`. So an SDK can tell messages apart by their position. Once the run has closed, a repeat gets `run_not_active`, even if the first one had arrived.

## What an SDK does

| Question | What answers it |
| --- | --- |
| Has the message arrived? | `SignalReceived`. That alone doesn't show it to the workflow: a message can arrive while a task runs that doesn't know it. |
| Is it available to the workflow? | Its `SignalApplied`, whatever the workflow was waiting for at that time. |
| Has the workflow read it? | The stream's own `MessageCursorAdvanced`, whose `stream_key` is the stream's name, or the wait that returned it. |
| Where does a stream start? | At the position that the run got when it continued as new, from its `SignalReceived` on, or at 0. |

- **The recorded wait wins.** If the next recorded step is a wait for this stream or signal, the workflow waits there, even if a message is available. The message stays available, and that wait returns it.
- **A batch keeps its size.** On replay, a read of several messages returns those that it returned the first time, and none that arrived later.
- **A cancellation at a wait leaves its message unread.** If the Server applied a message to a wait, and the workflow gets a cancellation at that wait instead, the next read returns the message. That holds for a run's cancellation and for a scope's.
- **What was read stays read.** Once a read has returned a message to the workflow, a later cancellation doesn't make it unread again.
- **A message that came before the cancellation is read.** If the Server applied a message to a wait before the cancellation was requested, the read returns it, and the cancellation comes at the workflow's next call.
- **A decided race takes no more signals.** After history has decided a race, a signal goes to the next wait for its name, even if its `SignalApplied` names a wait of the race.
- **A signal that names no wait** doesn't take a wait that an earlier `SignalApplied` names.
- **Look back only.** No decision may need a row that a later task brings. Otherwise the first run and the replay decide differently.

`MessageCursorAdvanced` with a `stream_key` that starts with `instance:` counts all messages of the run, read or not. It decides nothing.

## Runs that the previous release started

Such a run has older rows first and newer ones after them. The boundary is the first of these rows, which only Server 3.77.0 writes:

- a `SignalApplied` without `value`
- an `UpdateApplied` that isn't directly followed by its own `UpdateCompleted`

An SDK can also use a row that it writes itself and that its previous release never wrote, or a field that Server 3.76.0 added to a message's row when a worker took it.

Before the boundary, a message is available if the stream's own cursor or the run's cursor has reached it. "Available" means that a read gets it without opening a wait. It doesn't mean that the workflow has read it.

**A later step means that the workflow went on.** Server 3.76.0 could record a signal behind a cancellation that was already requested, and then the workflow's next step. If the wait has ended and a later step is recorded, the workflow has passed that wait. The cancellation goes to the step at which the workflow stands now.

A run without such a row isn't necessarily an older run: a new run has none at first. An SDK treats a row as older only if something recorded says so.

This section goes away in the release after the one for Server 3.77.0.

## Tests

The programs in [cancellation-matrix/messages.py](cancellation-matrix/messages.py) check this contract for all five SDKs, on a real Server. [message-programs.md](cancellation-matrix/message-programs.md) describes them.
