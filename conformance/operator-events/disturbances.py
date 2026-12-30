"""Whether an operator took the time that a cancelled run had for its cleanup."""
from __future__ import annotations

from datetime import datetime

# Seconds until another worker has the workflow task of a cancelled run whose worker was lost: its lease and a poll.
TASK_LOST = 17
# The most that it can take: the lease of a workflow task is 60 seconds, and the worker can have renewed it just before.
LEASE_LOST = 62
# The lease of an ordinary activity: a killed worker's activity comes back when it's over, within so many seconds more.
ACTIVITY_LOST, ACTIVITY_BACK = 300, 5
# Seconds until every worker asks again after an outage.
BACK = 10
# A run that is quiet for so many seconds waits for something.
WAIT = 8
# The operator's events that take a worker away, and whether what it had is lost.
WORKER_EVENTS = {"SIGTERM": False, "SIGSTOP": True, "SIGKILL": True}
AWAY = {"Server restarts": "Server ready", "database stop": "database back", "database pause": "database back", "SIGTERM to all": "new workers"}
FOREVER = float("inf")


def at(event: dict) -> float:
    return datetime.fromisoformat((event.get("timestamp") or event["recorded_at"]).replace("Z", "+00:00")).timestamp()


def until(events: list[dict], begin: dict, name: str, worker: str | None = None) -> float:
    return min((event["t"] for event in events if event["event"] == name and event["t"] > begin["t"] and event.get("worker") == worker), default=FOREVER)


def waits(chain: list[dict], own: list[dict], events: list[dict], begin: float, end: float) -> list[tuple[float, float]]:
    """When nothing happened in the run, and none of its activities was at work that also ended. A frozen worker isn't at work."""
    ends = {(step["step"], step["worker"]): step["t"] for step in own if step["phase"] == "end"}
    busy = [(at(event), at(event)) for event in chain]
    for step in own:
        if step["phase"] == "start":
            frozen = min((event["t"] for event in events if event["event"] == "SIGSTOP" and event["worker"] == step["worker"] and event["t"] >= step["t"]), default=FOREVER)
            busy.append((step["t"], max(step["t"], min(frozen, ends.get((step["step"], step["worker"]), 0)))))
    found, last = [], begin
    for start, stop in sorted((max(start, begin), stop) for start, stop in busy if stop >= begin and start < end) + [(end, end)]:
        if start - last >= WAIT:
            found.append((last, start))
        last = max(last, min(stop, end))
    return found


def disturbances(chain: list[dict], own: list[dict], events: list[dict], begin: float, end: float) -> list[tuple[str, float]]:
    """What the operator did that hit the run between its cancellation and the end of its cleanup, and from when on it could go on."""
    found, quiet = [], waits(chain, own, events, begin, end)
    ends = {(step["step"], step["worker"]): step["t"] for step in own if step["phase"] == "end"}
    before = [event["event_type"] for event in chain if at(event) < end - 0.5]
    # An activity that a lost worker had comes back after 300 seconds. A local activity comes back with the workflow task.
    given = bool(before) and before[-1] in ("ActivityScheduled", "ActivityStarted")
    for event in events:
        if event["event"] in AWAY:
            back = until(events, event, AWAY[event["event"]])
            if event["t"] < end and back > begin:
                found.append((event["event"], back + BACK))
    hit: dict[tuple, tuple[str, float]] = {}
    for wait in quiet:
        # Several workers may stop at about the same time, but one wait is the loss of one of them.
        for event in events:
            name, start = event["event"], event["t"]
            if name not in WORKER_EVENTS:
                continue
            last = until(events, event, "SIGCONT", event["worker"]) if name == "SIGSTOP" else start
            # What the worker had begun for this run is lost with it, and so is the time that it took until then.
            had = any(step["worker"] == event["worker"] and step["phase"] == "start" and step["t"] <= start < ends.get((step["step"], step["worker"]), FOREVER) for step in own)
            if start - 1 <= wait[0] <= last + 3 or had and wait[0] <= start <= wait[1]:
                lost = given and WORKER_EVENTS[name] and wait[1] >= end - 0.5
                hit[name, event["worker"], start] = (f"{name} of the worker with the refund" if lost else name, FOREVER if lost else max(wait[0], min(start, wait[1])) + TASK_LOST)
                break
    # A step of the cleanup that a killed worker had is lost, also while an activity from before the cancellation still works.
    # Then the run isn't quiet, so there's no wait that shows it.
    for event in events if not hit else ():
        if event["event"] == "SIGKILL" and any(step["worker"] == event["worker"] and step["phase"] == "start" and begin <= step["t"] <= event["t"] < min(end, ends.get((step["step"], step["worker"]), FOREVER)) for step in own):
            hit["SIGKILL", event["worker"], event["t"]] = ("SIGKILL", event["t"] + TASK_LOST)
    return found + list(hit.values())


def leases_lost(chain: list[dict], own: list[dict], events: list[dict]) -> int:
    """How many times the run waited for the whole lease of an ordinary activity because its worker was killed.

    The worker had begun it, or it was killed just when the activity was scheduled, so that nobody else got it. The
    next thing that history has of the activity comes when the lease is over: the retry, or the start on another worker.
    """
    found = 0
    kills = [event for event in events if event["event"] == "SIGKILL"]
    for number, event in enumerate(chain):
        key, begin = event["payload"].get("activity_execution_id"), at(event)
        if key is None or event["event_type"] not in ("ActivityScheduled", "ActivityStarted"):
            continue
        after = next((later for later in chain[number + 1:] if later["payload"].get("activity_execution_id") == key), None)
        if after is None or after["event_type"] not in ("ActivityRetryScheduled", "ActivityStarted") or not ACTIVITY_LOST - 1 <= at(after) - begin <= ACTIVITY_LOST + ACTIVITY_BACK:
            continue
        if event["event_type"] == "ActivityScheduled":
            hit = any(abs(kill["t"] - begin) <= 1 for kill in kills)
        else:
            workers = {step["worker"] for step in own if step["phase"] == "start" and abs(step["t"] - begin) <= 1}
            hit = any(kill["worker"] in workers and begin - 1 <= kill["t"] < at(after) for kill in kills)
        found += hit
    return found


def interrupted(chain: list[dict], own: list[dict], events: list[dict]) -> list[str]:
    """Why each local activity with one attempt ended as `interrupted`: what the operator did to its worker, or an outage, soon before that.

    Go makes one attempt unless the workflow asks for more, so a lost worker is the end of the activity. An activity
    that has no such reason is missing here.
    """
    found, begun = [], {event["payload"].get("activity_execution_id"): at(event) for event in chain if event["event_type"] == "ActivityStarted"}
    for event in chain:
        payload = event["payload"]
        if event["event_type"] != "ActivityFailed" or payload.get("exception_type") != "interrupted" or payload.get("execution_mode") != "local":
            continue
        activity, failed = payload.get("activity") or {}, at(event)
        start = begun.get(payload.get("activity_execution_id"))
        if start is None or (activity.get("retry_policy") or {}).get("max_attempts") != 1 or activity.get("attempt_count") != 1:
            continue
        workers = {step["worker"] for step in own if step["phase"] == "start" and abs(step["t"] - start) <= 1}
        for one in events:
            if one["event"] in WORKER_EVENTS and one["worker"] in workers and start - 1 <= one["t"] <= failed:
                # The next worker waits for the lease. If it's killed as well, the Server repairs the task again, and the one after it waits.
                second = next((two for two in events if two["event"] == "SIGKILL" and two["worker"] != one["worker"] and one["t"] < two["t"] <= min(failed, one["t"] + LEASE_LOST) and failed <= two["t"] + LEASE_LOST
                               and any(event["event_type"] == "RepairRequested" and one["t"] < at(event) < two["t"] for event in chain)
                               and any(event["event_type"] == "RepairRequested" and two["t"] < at(event) <= failed + 0.5 for event in chain)), None)
                if failed <= one["t"] + LEASE_LOST or second:
                    found.append(one["event"] if failed <= one["t"] + LEASE_LOST else f"{one['event']} of two workers")
                    break
            if one["event"] in AWAY and one["t"] <= failed and start <= (back := until(events, one, AWAY[one["event"]])) and failed <= max(back + BACK, one["t"] + LEASE_LOST):
                found.append(one["event"])
                break
    return found


def cut_off(chain: list[dict], own: list[dict], events: list[dict], end: float, need: float) -> str | None:
    """Why the cleanup had no chance until `end`. None if at most one thing hit the run and `need` seconds were left after it."""
    begin = next((at(event) for event in chain if event["event_type"] == "CooperativeCancellationRequested"), end)
    found = disturbances(chain, own, events, begin, end)
    if len(found) > 1:
        return " and ".join(sorted(name for name, _ in found))
    if found and end - max(found[0][1], begin) < need:
        return f"{found[0][0]}, and too little time was left"
    return None
