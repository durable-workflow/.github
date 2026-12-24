# How a worker closes its sessions

A worker closes a session with `DELETE /api/worker/sessions/{sessionId}`, also when it stops
(`"reason": "worker_shutdown"`). What the answer says is the same for all five SDKs.

| `outcome` | `session.status` | When |
| --- | --- | --- |
| `closed` | `closed` | The worker closed the session. |
| `closed` | `orphaned` | The worker stops. The session stays open, and the next worker takes it over with its work. |
| `closed` | `expired` | The worker stops, and the session's lease or its lifetime had already run out. |
| `already_closed` | `closed` | The session was closed before. |

**For an SDK:**

- Each of these answers means that the worker no longer holds the session. None of them is an error, and
  a worker that stops reports none.
- An SDK goes by `outcome`. It doesn't refuse a `session.status` that it doesn't know.
- If closing a session fails for another reason, a worker that stops logs it and stops normally: the lease
  ends by itself.

A test for this lets the lease run out before the worker stops: an activity in a session with a lease of
5 seconds, 12 seconds without work, then the stop.
