# Operator events

This check runs ordinary workflows with several workers of one SDK, and meanwhile does what an operator does: it
replaces workers, restarts the Server, or takes its database away. The workers are written as in the guides and use the
default settings.

| Scenario | What happens, again and again |
| --- | --- |
| `quiet` | Nothing. It shows that the workflows themselves are right. |
| `rolling` | Each worker gets a successor and then SIGTERM, one after the other. |
| `together` | All workers get SIGTERM. New ones start when the last one has ended. |
| `server` | The Server restarts. Its database is kept. |
| `database` | PostgreSQL is stopped, or answers nothing, for 20 to 60 seconds. |
| `frozen` | A worker is frozen (SIGSTOP) for 70 to 110 seconds, longer than the lease of a workflow task, and goes on. |
| `frozen-long` | The same for 330 seconds, longer than the lease of an activity. |
| `killed` | A worker gets SIGKILL, and a new one starts at once. |

A new workflow starts every second (every three with PHP, whose workers do one task at a time): an order with
activities, a timer and a local activity, an approval with updates and a signal, a parent with two children, a trip
whose payment is refused and whose bookings are refunded, an order that a client cancels, one that a client cancels
during a long local activity, one whose refund is a long local activity, one whose shipment is cancelled by an update,
and two carts that take items as signals and updates and continue as new after every third one. The first cart is
closed, and still gets two items while it finishes. The second is cancelled at any moment. The clients give the cleanup
30, 60 or 600 seconds.

Each activity writes a line to a file when it starts and when it ends. So the check doesn't have to believe the Server.
At the end it asks:

- Did every run end as its workflow says?
- Is anything recorded as failed or cancelled that nobody cancelled?
- Did every signal and update that the Server accepted reach the workflow once, or end visibly?
- Did every refund run? Did an activity run twice although its worker was there and the Server too?
- Did the refund run in the time that the client gave it? It has to, also if one worker is lost. A cleanup may be cut
  off only if two events hit the run, or one left too little time (`disturbances.py`). The report counts those runs
  under `notes`, with the reason. What a lost worker had begun for the cleanup is lost with it, with the time it took.
- Go tries a local activity once. If its worker is lost or the Server is away during that attempt, history has it as
  `interrupted`, and the cleanup that needed it failed. That's right, so it's a note as well. If the next worker is
  killed too while it waits for the lost one's lease, that comes later.
- Did a run wait longer than the documented times? The activity of a killed worker comes back after 300 seconds. A run
  that lost several workers that way may take 300 seconds for each, and the report has a note.
- Did a worker end by itself, or not stop within 45 seconds?

`report.json` has the findings with the event before each, and the Server's refusals. `histories/` has the history of each
run with a finding and of its children, and `histories.jsonl.gz` that of all runs.

## Known faults

`known-faults.json` lists the faults that a release has and this check meets by chance: the version, the issue, and what
is seen. A finding counts as one of them only if the histories, the operator's events and the worker's log show just that
(`known.py`). The report has them under `known`, apart from the `findings`, and they don't fail the run. Everything else
does. A branch, or a Server that isn't the pinned release, has no known faults. When a new release is pinned, its
entries have to go: a test fails until then.

## Run it

It runs every night with the pinned releases. A finding becomes an issue
([nightly failures](../../.github/workflows/nightly-failures.yml)). No pull request waits for the events.

In GitHub Actions, start the [Operator events workflow](../../.github/workflows/operator-events.yml). It can take another
Server image, and [another version of an SDK](../README.md#check-an-sdk-before-its-release). Locally, with Docker:

```sh
EVENTS_SDK=go EVENTS_SCENARIOS="rolling server" python3 -I conformance/operator-events/ci.py
```
