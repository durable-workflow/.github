"""Tells the faults in known-faults.json from new ones, by what a finding's histories, events and logs show."""
import json
from pathlib import Path

from judge import at

LISTED = json.loads((Path(__file__).resolve().parent / "known-faults.json").read_text(encoding="utf-8"))["faults"]


def listed(versions: dict[str, str]) -> list[dict]:
    """The faults of the releases in a run. `versions` leaves out whatever isn't a release."""
    return [entry for entry in LISTED if versions.get(entry["part"]) == entry["version"]]


class Case:
    """What one run, or one worker that ended, left behind."""

    def __init__(self, events: list[dict], limit: float = 0, run: dict | None = None, chain: list[dict] | None = None,
                 children: dict[str, list[dict]] | None = None, steps: list[dict] | None = None, worker: str = "", ended: float = 0):
        self.events, self.limit, self.run, self.chain, self.steps = events, limit, run or {}, chain or [], steps or []
        self.histories = {self.run.get("id", ""): self.chain, **(children or {})}
        self.worker, self.ended = worker, ended


def result_lost(case: Case, kind: str, detail: str) -> bool:
    if (kind, detail) != ("refund missing", "refund") or not case.chain:
        return False
    last = case.chain[-1]
    asked = next((at(event) for event in case.chain if event["event_type"] == "CooperativeCancellationRequested"), 0)
    ended = {event["payload"].get("activity_execution_id"): at(event) for event in case.chain if event["event_type"] == "ActivityCompleted"}
    begun = {event["payload"].get("activity_execution_id") for event in case.chain if event["event_type"] == "ActivityScheduled"}
    return (last["event_type"] == "WorkflowCancelled" and (last["payload"].get("cancellation_cleanup") or {}).get("outcome") == "not_delivered"
            and begun == set(ended) and all(end <= asked for end in ended.values()))


FAULTS = {check.__name__: check for check in (result_lost,)}


def explain(entries: list[dict], case: Case, kind: str, detail: str) -> dict | None:
    return next((entry for entry in entries if FAULTS[entry["fault"]](case, kind, detail)), None)
