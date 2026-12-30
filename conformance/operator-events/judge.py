"""What each workflow of the operator-event check has to do, and whether a run did it."""
from __future__ import annotations

import collections
from dataclasses import dataclass, field
from datetime import datetime

from disturbances import ACTIVITY_LOST, cut_off, interrupted, leases_lost

CLOSED = {"completed", "failed", "cancelled", "terminated", "timed_out"}
UNWANTED = ("ActivityFailed", "ActivityTimedOut", "ActivityCancelled", "ChildRunFailed", "ChildRunCancelled", "ChildRunTerminated", "TimerCancelled")
# How a message ends. One without such an event is lost without a word.
SETTLED = {"SignalReceived": ("signal_id", {"SignalApplied", "SignalRejected"}), "UpdateAccepted": ("update_id", {"UpdateCompleted", "UpdateFailed", "UpdateRejected"})}
Problem = tuple[str, str]


@dataclass
class Expected:
    status: str
    # None if the workflow has no result.
    output: str | None
    # The activities that have to end.
    steps: list[str]
    # How many seconds the run takes with nothing in its way.
    seconds: float
    # Events that somebody caused.
    allowed: dict[str, int] = field(default_factory=dict)


def at(event: dict) -> float:
    return datetime.fromisoformat((event.get("timestamp") or event["recorded_at"]).replace("Z", "+00:00")).timestamp()


def expected(run: dict) -> Expected:
    seconds, timer = run["seconds"], run["timer"]
    asked = run.get("asked", run["started"]) - run["started"]
    return {
        "order": lambda: Expected("completed", "shipped", ["reserve", "check", "ship"], sum(seconds[:3]) + timer),
        "approval": lambda: Expected("completed", f"Ada {run['notes']}", ["reserve", "ship"], max(seconds[0], asked) + seconds[1]),
        "fulfil": lambda: Expected("completed", "parcel parcel", [], sum(seconds[:2]) + timer),
        "trip": lambda: Expected("failed", None, ["flight", "hotel", "charge", "refund-hotel", "refund-flight"], sum(seconds), {"ActivityFailed": 1}),
        "cancelled": lambda: Expected("cancelled", None, ["refund"], asked + seconds[1], {"ActivityCancelled": 1}),
        # Go drops the workflow task with the local activity, and the Server waits 15 seconds before it sends another.
        "quoted": lambda: Expected("cancelled", None, ["refund"], asked + seconds[1] + (16 if run.get("sdk") == "go" else 0), {"ActivityCancelled": 1}),
        "tidied": lambda: Expected("cancelled", None, ["refund"], asked + seconds[1], {"ActivityCancelled": 1}),
        "change": lambda: Expected("completed", "changed", ["refund", "ship"], asked + sum(seconds[1:3]), {"ActivityCancelled": 1}),
        "cart": lambda: Expected("completed", None, ["open", *(f"pack-{number}" for number in run["items"])], max(seconds[0], asked) + seconds[1] * (len(run["items"]) + 2)),
        "leave": lambda: Expected("cancelled", None, ["refund"], asked + seconds[2], {"ActivityCancelled": 1}),
    }[run["kind"]]()


def came_too_late(run: dict, history: list[dict]) -> Expected | None:
    """The other right end of a run whose activity was recorded before the cancellation reached it.

    A customer's change cancels the scope only when a worker runs the workflow's code for it. If no worker does that until
    the activity has ended, the scope ends as if nobody had asked.
    """
    seconds, asked = run["seconds"], run.get("asked", run["started"]) - run["started"]
    if run["kind"] in ("cancelled", "tidied") and (run["status"], run["output"]) == ("completed", "ship"):
        return Expected("completed", "ship", ["ship"], max(asked, seconds[0]))
    if (run["kind"], run["status"], run["output"]) == ("quoted", "completed", "ship"):
        return Expected("completed", "ship", ["quote", "ship"], max(asked, seconds[0] + seconds[2]))
    if (run["kind"], run["status"], run["output"]) == ("change", "completed", "kept"):
        order = [event["event_type"] for event in history if event["event_type"] in ("ActivityCompleted", "CancellationScopeRequested")]
        if order and order[0] == "ActivityCompleted":
            return Expected("completed", "kept", ["old", "ship"], max(asked, seconds[0]) + seconds[2])
    return None


def cart_problems(run: dict) -> list[Problem]:
    """A cart has every item that the Server accepted before it was closed, once, and perhaps some that came after that."""
    if run["kind"] != "cart" or run["status"] != "completed":
        return []
    try:
        packed = [int(number) for number in str(run["output"]).split(",") if number]
    except ValueError:
        return [("wrong end", f"output {run['output']!r}")]
    problems = []
    if missing := [number for number in run["items"] if number not in packed]:
        problems.append(("message lost", f"items {missing} aren't in {packed}"))
    if twice := [number for number, count in collections.Counter(packed).items() if count > 1]:
        problems.append(("message twice", f"items {twice} in {packed}"))
    if unknown := set(packed) - set(run["items"]) - set(run["late_items"]):
        problems.append(("message from nowhere", f"items {sorted(unknown)} in {packed}"))
    return problems


def unsettled(chain: list[dict]) -> list[Problem]:
    """The messages that the Server accepted and that no later event of any run in the chain mentions."""
    problems = []
    for name, (key, ends) in SETTLED.items():
        settled = {event["payload"].get(key) for event in chain if event["event_type"] in ends}
        for event in chain:
            known = event["payload"]
            if event["event_type"] == name and known.get(key) not in settled and not str(known.get("signal_name", "")).startswith("__"):
                problems.append(("message lost", f"{name} {known.get('signal_name') or known.get('update_name')} has no end"))
    return problems


def repeats(steps: list[dict], lost: dict[str, float], outages: list[list[float]]) -> tuple[list[str], list[Problem]]:
    """An activity may run again only if its worker was lost, or the Server was away when it had to report."""
    allowed, problems = [], []
    starts = collections.defaultdict(list)
    for step in steps:
        if step["phase"] == "start":
            starts[step["step"]].append(step)
    for name, runs in starts.items():
        for first, second in zip(runs, runs[1:]):
            if lost.get(first["worker"], float("inf")) < second["t"]:
                allowed.append(f"{name.split('-')[0]} after its worker was lost")
            elif any(begin < second["t"] and end + 5 > first["t"] for begin, end in outages):
                allowed.append(f"{name.split('-')[0]} after an outage")
            else:
                problems.append(("ran twice", f"{name} of {first['id']} on {first['worker']} and {second['t'] - first['t']:.1f} seconds later on {second['worker']}"))
    return allowed, problems


def missing_steps(wanted: list[str], steps: list[dict]) -> list[Problem]:
    done = {step["step"] for step in steps if step["phase"] == "end"}
    missing = [name for name in wanted if name not in done]
    if not missing:
        return []
    return [("refund missing" if any("refund" in name for name in missing) else "step missing", ", ".join(missing))]


def end_problems(run: dict, right: Expected) -> list[Problem]:
    if run["status"] not in CLOSED:
        return [("stands still", f"status {run['status']}")]
    if run["status"] != right.status or right.output not in (None, run["output"]):
        return [("wrong end", f"{run['status']} {run['output']!r} instead of {right.status} {right.output!r}")]
    return []


def lateness(run: dict, chain: list[dict], right: Expected, limit: float, began: float) -> list[Problem]:
    if run["status"] not in CLOSED:
        return []
    closed = next(event for event in reversed(chain) if event["event_type"] != "ActivityCancellationAcknowledged")
    run["late"] = round(at(closed) - run["started"] - right.seconds, 1)
    if run["late"] <= limit:
        return []
    waits = sorted(((at(after) - at(before), before["event_type"], after["event_type"], at(before) - began) for before, after in zip(chain, chain[1:])), reverse=True)[:2]
    return [("late", f"{run['late']} seconds; longest waits: " + "; ".join(f"{wait:.0f} s from {one} to {two} at {start:.0f}" for wait, one, two, start in waits))]


def allowed_too(run: dict, chain: list[dict], steps: list[dict], events: list[dict], children: dict[str, list[dict]] | None = None) -> int:
    """The limit has the lease of one killed worker's activity in it. A run that lost more of them may take that much longer.

    Nobody else gets an activity before the lease of its killed worker is over, so each kill costs the whole lease. The
    kill and the attempts in history have to fit, see `leases_lost`. A run also waits for what its children lost. They
    run side by side, so only the one that lost the most counts.
    """
    def lost_by(identifier: str, history: list[dict]) -> int:
        return leases_lost(history, [step for step in steps if step["id"] == identifier], events)

    if (lost := lost_by(run["id"], chain) + max((lost_by(*child) for child in (children or {}).items()), default=0)) < 2:
        return 0
    run["note"] = f"{lost} killed workers had one of its activities, one after the other"
    return (lost - 1) * ACTIVITY_LOST


def cleanup_problems(run: dict, chain: list[dict], own: list[dict], right: Expected, events: list[dict], problems: list[Problem]) -> list[Problem]:
    """A cleanup that the Server cut off is a problem, unless the operator took the time for it. Then the run gets a note."""
    ended = chain[-1] if chain and chain[-1]["event_type"] == "WorkflowCancelled" else next((event for event in chain if event["event_type"] == "WorkflowCancelled"), None)
    if ended is None or (ended["payload"].get("cancellation_cleanup") or {}).get("outcome") != "deadline_expired":
        return problems
    need = right.seconds - (run["asked"] - run["started"]) + 3
    if reason := cut_off(chain, own, events, at(ended), need):
        run["note"] = f"the cleanup was cut off: {reason}"
        # At the end of the time, the Server stops the refund that still runs, or whose end it didn't hear of during an outage.
        deadline = ended["payload"]["cancellation_cleanup"].get("cleanup_deadline_at")
        stopped = [event for event in chain if deadline and event["event_type"] == "ActivityCancelled" and at(event) >= at({"recorded_at": deadline}) - 0.5]
        expected_too = ("recorded without a reason", f"{right.allowed.get('ActivityCancelled', 0) + len(stopped)} ActivityCancelled")
        return [(kind, detail) for kind, detail in problems if kind not in ("late", "refund missing") and (not stopped or (kind, detail) != expected_too)]
    return [*problems, ("cleanup cut off", f"after {run.get('cleanup') or 600} seconds, although it needs only {need:.0f}")]


def interrupted_problems(run: dict, chain: list[dict], own: list[dict], right: Expected, events: list[dict], problems: list[Problem]) -> list[Problem]:
    """If the operator took the only attempt of a local activity, its failure is right, and a refund that it did can be missing."""
    if not (reasons := interrupted(chain, own, events)):
        return problems
    failed = ("recorded without a reason", f"{right.allowed.get('ActivityFailed', 0) + len(reasons)} ActivityFailed")
    if failed not in problems:
        return problems
    run["note"] = f"the only attempt of a local activity was interrupted: {' and '.join(reasons)}"
    return [problem for problem in problems if problem != failed and problem != ("refund missing", "refund")]


def judge(run: dict, chain: list[dict], steps: list[dict], limit: float, began: float, lost: dict[str, float], outages: list[list[float]], events: list[dict] | None = None, children: dict[str, list[dict]] | None = None) -> list[Problem]:
    """`chain` has the events of all runs of the workflow ID, `children` those of each child, `steps` what its activities wrote, those of its children too, and `events` is what the operator did."""
    right = expected(run)
    if late := came_too_late(run, chain):
        right, run["note"] = late, "the cancellation came too late"
    own = [step for step in steps if step["id"] == run["id"]]
    problems = [*end_problems(run, right), *cart_problems(run), *missing_steps(right.steps, own)]
    run["repeated"] = []
    for identifier in sorted({step["id"] for step in steps}):
        allowed, wrong = repeats([step for step in steps if step["id"] == identifier], lost, outages)
        run["repeated"] += allowed
        problems += wrong
    if run["kind"] == "fulfil":
        for number in (1, 2):
            problems += missing_steps(["pack", "ship"], [step for step in steps if step["id"] == f"{run['id']}-{number}"])
    counts = collections.Counter(event["event_type"] for event in chain)
    problems += [("recorded without a reason", f"{counts[name]} {name}") for name in UNWANTED if counts[name] > right.allowed.get(name, 0)]
    if run["status"] in CLOSED:
        problems += unsettled(chain)
    problems = interrupted_problems(run, chain, own, right, events or [], problems + lateness(run, chain, right, limit + allowed_too(run, chain, steps, events or [], children), began))
    return cleanup_problems(run, chain, own, right, events or [], problems)
