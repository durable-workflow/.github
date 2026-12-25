"""Tells the faults in known-faults.json from new ones, by what a finding's histories, events and logs show."""
import json
from pathlib import Path
import re

from judge import CLOSED, at

LISTED = json.loads((Path(__file__).resolve().parent / "known-faults.json").read_text(encoding="utf-8"))["faults"]
# How long a workflow task can be missing until the Server repairs it, in seconds.
REPAIR = 35
LOST_REPORT = re.compile(r"Error: transport error: .*/api/worker/workflow-tasks/[^/]+/(complete|fail)\)\s*$")


def listed(versions: dict[str, str]) -> list[dict]:
    """The faults of the releases in a run. `versions` leaves out whatever isn't a release."""
    return [entry for entry in LISTED if versions.get(entry["part"]) == entry["version"]]


def stops(events: list[dict]) -> list[tuple[float, str | None]]:
    """When workers got SIGTERM, and which. None stands for all of them."""
    return [(event["t"], event.get("worker")) for event in events if event["event"].startswith("SIGTERM")]


def freezes(events: list[dict]) -> list[tuple[float, float]]:
    ends = {(event["worker"], event["t"]) for event in events if event["event"] == "SIGCONT"}
    return [(event["t"], min((t for worker, t in ends if worker == event["worker"] and t > event["t"]), default=float("inf")))
            for event in events if event["event"] == "SIGSTOP"]


def repairs(history: list[dict]) -> list[tuple[float, float]]:
    """The waits that ended when the Server gave out a workflow task once more."""
    waits = [(at(before), at(after)) for before, after in zip(history, history[1:]) if after["event_type"] == "RepairRequested"]
    return [(begin, end) for begin, end in waits if end - begin <= REPAIR]


class Case:
    """What one run, or one worker that ended, left behind."""

    def __init__(self, events: list[dict], limit: float = 0, run: dict | None = None, chain: list[dict] | None = None,
                 children: dict[str, list[dict]] | None = None, steps: list[dict] | None = None, worker: str = "", ended: float = 0):
        self.events, self.limit, self.run, self.chain, self.steps = events, limit, run or {}, chain or [], steps or []
        self.histories = {self.run.get("id", ""): self.chain, **(children or {})}
        self.worker, self.ended = worker, ended

    def late_only_for(self, waits: list[tuple[float, float]]) -> bool:
        """Whether the run would have been in time without the longest of these waits. Children wait side by side."""
        return bool(waits) and self.run["late"] - max(end - begin for begin, end in waits) <= self.limit


def stopping_worker_keeps_a_task(case: Case, kind: str, _detail: str) -> bool:
    waits = [wait for history in case.histories.values() for wait in repairs(history)]
    return kind == "late" and case.late_only_for([wait for wait in waits if any(-0.5 <= wait[0] - stop <= 3 for stop, _ in stops(case.events))])


def dropped(case: Case) -> list[float]:
    """When the worker of a running local activity got SIGTERM, for each one that ran again."""
    lines, found = [step for step in case.steps if step["step"] == "check"], []
    starts = [step for step in lines if step["phase"] == "start"]
    for first, second in zip(starts, starts[1:]):
        end = min((step["t"] for step in lines if step["phase"] == "end" and step["worker"] == first["worker"] and step["t"] > first["t"]), default=float("inf"))
        found += [stop for stop, worker in stops(case.events) if worker in (None, first["worker"]) and first["t"] - 0.5 <= stop <= min(end + 0.2, second["t"])][:1]
    return found


def local_activity_dropped(case: Case, kind: str, detail: str) -> bool:
    found = dropped(case)
    if kind == "ran twice":
        again = sum(step["step"] == "check" and step["phase"] == "start" for step in case.steps) - 1
        return detail.startswith("check of ") and len(found) == again
    return kind == "late" and case.late_only_for([wait for wait in repairs(case.chain) if any(wait[0] <= stop <= wait[1] for stop in found)])


def frozen_worker_gives_up(case: Case, kind: str, detail: str) -> bool:
    awake = [event["t"] for event in case.events if event["event"] == "SIGCONT" and event["worker"] == case.worker]
    return kind == "worker ended by itself" and detail.startswith("exit code 1:") and bool(LOST_REPORT.search(detail)) and any(0 <= case.ended - t <= 10 for t in awake)


def frozen_worker_keeps_an_activity(case: Case, kind: str, _detail: str) -> bool:
    waits = []
    for identifier, history in case.histories.items():
        given = {}
        for event in history:
            activity = event["payload"].get("activity_execution_id")
            if event["event_type"] == "ActivityStarted":
                given[activity] = at(event)
            elif event["event_type"] == "ActivityRetryScheduled" and 295 <= at(event) - given.get(activity, 0) <= 305:
                begin = given[activity]
                frozen = any(stop - 0.5 <= begin <= awake for stop, awake in freezes(case.events))
                ran = any(step["id"] == identifier and step["phase"] == "start" and begin - 0.1 <= step["t"] < at(event) for step in case.steps)
                waits += [(begin, at(event))] if frozen and not ran else []
    return kind == "late" and case.late_only_for(waits)


def frozen_worker_loses_an_activity(case: Case, kind: str, _detail: str) -> bool:
    """The Server records no start for an activity that it only reserved. A Go worker asks every second, so it froze just before."""
    waits = []
    for history in case.histories.values():
        planned = {}
        for event in history:
            activity = event["payload"].get("activity_execution_id")
            if event["event_type"] == "ActivityScheduled":
                planned[activity] = at(event)
            elif event["event_type"] == "ActivityStarted" and 295 <= at(event) - planned.get(activity, 0) <= 305:
                begin = planned[activity]
                waits += [(begin, at(event))] if any(-0.2 <= begin - stop <= 1.5 and awake - stop >= 30 for stop, awake in freezes(case.events)) else []
    return kind == "late" and case.late_only_for(waits)


def result_lost(case: Case, kind: str, detail: str) -> bool:
    if (kind, detail) != ("refund missing", "refund") or not case.chain:
        return False
    last = case.chain[-1]
    asked = next((at(event) for event in case.chain if event["event_type"] == "CooperativeCancellationRequested"), 0)
    ended = {event["payload"].get("activity_execution_id"): at(event) for event in case.chain if event["event_type"] == "ActivityCompleted"}
    begun = {event["payload"].get("activity_execution_id") for event in case.chain if event["event_type"] == "ActivityScheduled"}
    return (last["event_type"] == "WorkflowCancelled" and (last["payload"].get("cancellation_cleanup") or {}).get("outcome") == "not_delivered"
            and begun == set(ended) and all(end <= asked for end in ended.values()))


def scope_never_delivered(case: Case, kind: str, detail: str) -> bool:
    if case.run.get("status") in CLOSED or not (kind == "stands still" or kind.endswith("missing")):
        return False
    delivered = {event["payload"].get("scope_id") for event in case.chain if event["event_type"] == "CancellationScopeDelivered"}
    asked = [at(event) for event in case.chain if event["event_type"] == "CancellationScopeRequested" and event["payload"].get("scope_id") not in delivered]
    return bool(asked) and max(event["t"] for event in case.events) - asked[0] > 30


FAULTS = {check.__name__: check for check in (
    stopping_worker_keeps_a_task, local_activity_dropped, frozen_worker_gives_up, frozen_worker_keeps_an_activity,
    frozen_worker_loses_an_activity, result_lost, scope_never_delivered)}


def explain(entries: list[dict], case: Case, kind: str, detail: str) -> dict | None:
    return next((entry for entry in entries if FAULTS[entry["fault"]](case, kind, detail)), None)
