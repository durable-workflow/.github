"""Tells the Server's ordinary refusals (HTTP 409) from those that show a mistake of a worker.

A worker often learns from a 409 that a run is over, or that another worker has its task. Any other 409 means that worker
and Server disagree about what happened. The run can go on after that, for example because the task is tried again, so a
check that only looks at the run's end doesn't see it.
"""
import re

# The run has ended or is being cancelled (also while the worker had the task, which then comes again), the activity was told to stop, or a wait ended while the worker had the task.
OVER = {
    "activity_delivery_cancelled", "cancellation_deadline_expired", "cancellation_requested", "condition_wait_ended", "run_cancelled", "run_closed",
    "run_deadline_expired", "run_not_active",
}
# Another attempt has the task by now, or another process registered with the worker's ID. Only a lost, halted or second
# worker, a lost request or a Server that was away explains that.
REPLACED = {
    "attempt_closed", "heartbeat", "lease_credential_mismatch", "lease_expired", "lease_owner_mismatch", "poll_cached_task_expired", "stale_activity_attempt", "stale_activity_delivery",
    "stale_attempt", "task_not_leased", "workflow_claim_expired", "worker_registration_lost_authority", "worker_registration_superseded",
    "workflow_claim_mismatch", "workflow_task_attempt_mismatch",
}
# The answer to a worker that asks too early: a cancelled scope waits until the cancelled child has ended.
WAITS = {"workflow-tasks/*/cancellation-scopes/deliver: cancellation_scope_child_completion_not_established"}
LOGGED = re.compile(r"""\b409\b(?! ?ms).*?(?:\(|\breason[\\"']*[:=] ?[\\"']*)(?P<reason>[a-z]+_[a-z_]+)|\b409\b(?! ?ms)""")
TASK = re.compile(r"""'task_id': '(\w+)'""")


# Python's HTTP client logs a refused heartbeat without its reason. It only ever says that the lease is over.
HEARTBEAT = re.compile(r"'409 Conflict' for url '\S+/heartbeat'")


def reason(answer: dict) -> str | None:
    """Why the Server refused. `task_not_leased` can have a cause of its own, for example that the run is being cancelled."""
    return answer.get("refused_reason") or answer.get("reason") or answer.get("message")


def unexplained(refusals: list[str], disturbed: bool) -> list[str]:
    """Those of these refusals (`route: reason`) that say something about the worker. `disturbed`: something was lost."""
    fine = OVER | REPLACED if disturbed else OVER
    return [refusal for refusal in refusals if refusal not in WAITS and refusal.rpartition(": ")[2] not in fine]


def logged(lines: list[str]) -> list[str]:
    """The refusals in a worker's log. A 409 whose reason isn't readable counts as one, with its line."""
    refusals = []
    for line in lines:
        if "/HTTP/Status/409" in line or not (found := LOGGED.search(line)):
            continue
        why = found["reason"] or line[:300]
        if cause := re.search(r"refused_reason\W+([a-z_]+)", line):
            why = cause[1]
        elif HEARTBEAT.search(line):
            why = "heartbeat"
        refusals.append(f"log: {why}")
    return refusals


def without_late_reports(lines: list[str]) -> list[str]:
    """Leaves out a second report of a cancellation: the Server refuses a request with `cancellation_requested`, which ends
    the claim, and Python still sends a /fail for that attempt. The reason is then `workflow_task_attempt_mismatch` if the
    worker has the task again already. Each refused request explains one such report of its own task."""
    told, kept = [], []
    for line in lines:
        task = TASK.search(line)
        if task and "cancellation_requested" in line:
            told.append(task[1])
        elif task and "failed to report a refused" in line and "workflow_task_attempt_mismatch" in line and task[1] in told:
            told.remove(task[1])
            continue
        kept.append(line)
    return kept


class Crossings:
    """Drops the refusal of a heartbeat that crossed the accepted end of the same attempt.

    A worker beats beside its work, and PHP does it in a process of its own that is told to stop once the result is
    accepted. The last beat can therefore begin a few milliseconds later. One that begins after that time still counts.
    """

    LATE = 0.5

    def __init__(self, conflicts: list[str]) -> None:
        self.conflicts = conflicts
        self.ends: dict[tuple, float] = {}
        self.beats: list[tuple[tuple, float, str]] = []

    def ended(self, claim: tuple, began: float, now: float) -> None:
        self.ends[claim] = now
        for beat in [beat for beat in self.beats if beat[0] == claim and beat[1] >= began]:
            self.beats.remove(beat)
            self.conflicts.remove(beat[2])

    def refused(self, claim: tuple, began: float, now: float, refusal: str) -> None:
        if claim not in self.ends or began > self.ends[claim] + self.LATE:
            self.beats.append((claim, now, refusal))
            self.conflicts.append(refusal)
