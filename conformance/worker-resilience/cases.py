"""What the worker resilience check runs, as data."""

from __future__ import annotations

from dataclasses import dataclass

NAMES = {
    "task_not_found": 404, "attempt_not_found": 404, "payload_too_large": 413,
    "invalid_request": 422, "unsupported_payload_codec": 422,
    "unauthorized": 401, "forbidden": 403,
}
CLAIM = ("task_not_found", "task_not_leased", "lease_expired", "lease_owner_mismatch", "run_closed")
COMPLETION = (*CLAIM, "workflow_task_attempt_mismatch", "conflicting_completion", "cancellation_deadline_expired",
              "structural_limit_exceeded", "payload_too_large", "invalid_request")

# The final errors that the Server can give to each request. Every reason that
# isn't in NAMES is a 409.
REFUSALS = {
    "workflow-completion": COMPLETION,
    "activity-admission": ("task_not_found", "lease_expired", "lease_owner_mismatch", "stale_activity_delivery",
                           "activity_delivery_admitted", "activity_delivery_cancelled", "activity_deadline_expired",
                           "task_attempt_exhausted", "invalid_request"),
    "activity-result": (*CLAIM, "stale_attempt", "payload_too_large", "unsupported_payload_codec"),
    "local-activity-record": (*COMPLETION, "local_activity_timestamp_out_of_range"),
    "activity-heartbeat": ("task_not_found", "attempt_not_found", "task_not_leased", "lease_expired",
                           "lease_owner_mismatch", "task_mismatch", "stale_attempt", "payload_too_large",
                           "unsupported_payload_codec"),
}
# These concern the worker itself. It may stop, or register again and go on.
# Registering again cures the last two, so they are given once.
WORKER_REFUSALS = ("unauthorized", "forbidden", "stale_worker_registration", "lease_credential_mismatch")

PLANS = {
    "workflow-completion": {"mode": "none"},
    "activity-admission": {"mode": "activity"},
    "activity-result": {"mode": "activity"},
    "local-activity-record": {"mode": "local"},
    "activity-heartbeat": {"mode": "activity", "heartbeat": True, "seconds": 1},
}


def plan(**values) -> dict:
    return {"mode": "none", "seconds": 0, "heartbeat": False, "start_to_close": 0, "heartbeat_timeout": 0, **values}


@dataclass(frozen=True)
class Refused:
    """The Server refuses one operation of the first run. The second run must complete."""

    name: str
    operation: str
    reason: str
    may_stop: bool = False
    times: int | None = None

    @property
    def status(self) -> int:
        return NAMES.get(self.reason, 409)

    @property
    def plan(self) -> dict:
        return plan(**PLANS[self.operation])


@dataclass(frozen=True)
class Idle:
    """An activity arrives in a poll that has been open for ``wait`` seconds."""

    name: str
    plan: dict
    wait: int = 15
    renewal_fails: bool = False


CASES = {case.name: case for case in (
    *(Refused(f"refused/{operation}/{reason}", operation, reason)
      for operation, reasons in REFUSALS.items() for reason in reasons),
    *(Refused(f"refused/worker/{reason}", "workflow-completion", reason, may_stop=True,
              times=1 if "registration" in reason or "lease" in reason else None) for reason in WORKER_REFUSALS),
    Idle("idle/start-to-close-below-wait", plan(mode="activity", seconds=4, start_to_close=8)),
    Idle("idle/heartbeat-timeout-below-wait", plan(mode="activity", seconds=4, heartbeat_timeout=8)),
    Idle("idle/start-to-close-above-wait", plan(mode="activity", seconds=12, start_to_close=20)),
    Idle("idle/first-renewal-fails", plan(mode="activity", seconds=4, start_to_close=8), renewal_fails=True),
    Idle("idle/cancellation-cleanup", plan(mode="cleanup", seconds=2)),
)}
