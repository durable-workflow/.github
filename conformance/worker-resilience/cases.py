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
# These concern the worker's registration. It may stop, or register again and go
# on. Registering again cures them, so they are given once.
REGISTRATION_REFUSALS = ("stale_worker_registration", "lease_credential_mismatch")

PLANS = {
    "workflow-completion": {"mode": "none"},
    "activity-admission": {"mode": "activity"},
    "activity-result": {"mode": "activity"},
    "local-activity-record": {"mode": "local"},
    "activity-heartbeat": {"mode": "activity", "heartbeat": True, "seconds": 1},
}


def plan(**values) -> dict:
    return {"mode": "none", "seconds": 0, "heartbeat": False, "start_to_close": 0, "heartbeat_timeout": 0, "signals": 0, **values}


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


@dataclass(frozen=True)
class RefusedToken:
    """The Server refuses the worker's token, for ``kind`` of request or for all of them.

    ``when`` is ``start``, ``twice`` for two short times with a success in
    between, or ``limit`` for good, once the worker runs.
    """

    name: str
    when: str
    reason: str = "unauthorized"
    kind: str | None = None

    @property
    def status(self) -> int:
        return NAMES[self.reason]

    @property
    def plan(self) -> dict:
        return plan()


@dataclass(frozen=True)
class Stop:
    """The worker is asked to stop while its activity runs, and the Server is away when the activity has finished.

    ``hanging`` accepts requests and never answers them, otherwise connections
    are closed. ``seconds`` is how long that lasts, None for good.
    """

    name: str
    hanging: bool
    seconds: float | None

    @property
    def plan(self) -> dict:
        return plan(mode="activity", seconds=4)


@dataclass(frozen=True)
class Connection:
    """Once the worker runs, two requests of each kind fail on their way.

    ``reset`` cuts the connection before the Server gets the request,
    ``broken-answer`` in the middle of the Server's answer. ``bad-gateway`` is
    a proxy that answers 502 because it can't reach the Server.
    """

    name: str

    @property
    def how(self) -> str:
        return self.name.rpartition("/")[2]

    @property
    def plan(self) -> dict:
        return plan(mode="activity", seconds=1)


@dataclass(frozen=True)
class LostTask:
    """The answer that brings a task gets lost, and the Server can't be reached for a moment afterwards.

    Until its lease ends, the Server gives the task again only to a poll with the same ``poll_request_id``.
    """

    name: str
    kind: str

    @property
    def plan(self) -> dict:
        return plan(mode="activity" if self.kind == "activity" else "none")


@dataclass(frozen=True)
class EmptyServer:
    """The Server is replaced by one with an empty database, so it doesn't know the worker."""

    name: str

    @property
    def plan(self) -> dict:
        return plan()


@dataclass(frozen=True)
class Signal:
    """A signal that arrives before the workflow comes to its wait for it, or to a race with it.

    The signal comes with the start, or shortly before the activity ends that
    leads to the wait. ``signal-race-first`` has no such activity, and
    ``signal-race-twice`` has the same race two times.
    """

    name: str
    mode: str
    with_start: bool

    @property
    def signal(self) -> str:
        return "go" if self.mode == "signal-wait" else "halt"

    @property
    def plan(self) -> dict:
        return plan(mode=self.mode, seconds=0 if self.with_start else 1)


@dataclass(frozen=True)
class CountedSignals:
    """Signals that arrive while a condition is open that they don't make true."""

    name: str

    @property
    def plan(self) -> dict:
        return plan(mode="signal-count", signals=COUNTED_SIGNALS)


@dataclass(frozen=True)
class RefusedCondition:
    """A signal leaves a race's condition false, so the race goes on.

    The race has a timer of ``timer`` seconds, and the condition has a limit of
    its own if ``limit`` isn't 0. ``ends_after`` is how long the race takes, or
    0 when a second signal ends it.
    """

    name: str
    ends_after: int = 0
    timer: int = 60
    limit: int = 0

    @property
    def plan(self) -> dict:
        return plan(mode="signal-false-in-race", seconds=self.timer, start_to_close=self.limit)


@dataclass(frozen=True)
class UpdatedCondition:
    """An update makes a condition true for which the workflow waits. ``opened`` is how many conditions the workflow opens."""

    name: str
    opened: int
    sdks: tuple[str, ...] = ("go", "php", "python", "rust", "typescript")

    @property
    def plan(self) -> dict:
        return plan(mode=self.name.replace("/", "-"))


@dataclass(frozen=True)
class ChangedValue:
    """The workflow changes a list after it handed it over, or after a side effect returned it.

    Another worker then replays the run. The workflow fails its run if a list
    doesn't hold what it should.
    """

    name: str
    sdks: tuple[str, ...]

    @property
    def plan(self) -> dict:
        return plan(mode=self.name.rpartition("/")[2])


@dataclass(frozen=True)
class FailureBeforeStep:
    """An activity fails before the workflow awaits a step that it prepared earlier. The run must fail with that error."""

    name: str

    @property
    def plan(self) -> dict:
        return plan(mode="failure-before-step")


@dataclass(frozen=True)
class History:
    """The SDK's client reads a history of several pages."""

    name: str

    @property
    def plan(self) -> dict:
        return plan(mode="cleanup")


# With them, a run has more than 300 events.
HISTORY_SIGNALS = 110


@dataclass(frozen=True)
class HistoryPages:
    """A worker answers a query and validates an update on a run with a history of several pages.

    With ``kept``, it still has the run. ``missing`` is the page that never arrives. With ``goes_on``, a workflow task
    reads the pages, and the run gets another signal meanwhile.
    """

    name: str
    kept: bool = False
    missing: str | None = None
    goes_on: bool = False

    @property
    def plan(self) -> dict:
        return plan(mode="count", signals=HISTORY_SIGNALS)


COUNTED_SIGNALS = 15
CASES = {case.name: case for case in (
    *(Refused(f"refused/{operation}/{reason}", operation, reason)
      for operation, reasons in REFUSALS.items() for reason in reasons),
    *(Refused(f"refused/worker/{reason}", "workflow-completion", reason, may_stop=True, times=1)
      for reason in REGISTRATION_REFUSALS),
    RefusedToken("refused-token/start-unauthorized", "start"),
    RefusedToken("refused-token/start-forbidden", "start", "forbidden"),
    RefusedToken("refused-token/short", "twice", kind="workflow-poll"),
    RefusedToken("refused-token/limit-every-request", "limit"),
    *(RefusedToken(f"refused-token/limit-{kind}", "limit", "forbidden", kind)
      for kind in ("workflow-poll", "workflow-completion", "heartbeat")),
    Idle("idle/start-to-close-below-wait", plan(mode="activity", seconds=4, start_to_close=8)),
    Idle("idle/heartbeat-timeout-below-wait", plan(mode="activity", seconds=4, heartbeat_timeout=8)),
    Idle("idle/start-to-close-above-wait", plan(mode="activity", seconds=12, start_to_close=20)),
    Idle("idle/first-renewal-fails", plan(mode="activity", seconds=4, start_to_close=8), renewal_fails=True),
    Idle("idle/cancellation-cleanup", plan(mode="cleanup", seconds=2)),
    Stop("stop/refused-for-3-seconds", hanging=False, seconds=3),
    Stop("stop/refused-for-good", hanging=False, seconds=None),
    Stop("stop/hanging-for-3-seconds", hanging=True, seconds=3),
    Stop("stop/hanging-for-good", hanging=True, seconds=None),
    *(Connection(f"connection/{how}") for how in ("reset", "broken-answer", "bad-gateway")),
    *(LostTask(f"connection/lost-{kind}-task", kind) for kind in ("workflow", "activity", "query")),
    EmptyServer("connection/empty-server"),
    *(Signal(f"signal/{kind}-{when}", f"signal-{kind}", when == "sent-with-start")
      for kind in ("wait", "race") for when in ("sent-with-start", "during-activity")),
    Signal("signal/race-as-first-step", "signal-race-first", True),
    Signal("signal/race-twice", "signal-race-twice", True),
    CountedSignals("signal/beside-open-condition"),
    RefusedCondition("signal/false-in-race-then-true"),
    RefusedCondition("signal/false-in-race-then-timer", 12, timer=12),
    RefusedCondition("signal/false-in-race-then-limit", 12, limit=12),
    UpdatedCondition("update/condition-in-race", 1),
    # Only TypeScript can open a condition and go on before it is true.
    UpdatedCondition("update/earlier-condition", 2, ("typescript",)),
    FailureBeforeStep("step/failure-before-prepared-step"),
    History("history/several-pages"),
    HistoryPages("history/replayed-by-pages"),
    HistoryPages("history/replayed-from-a-kept-run", kept=True),
    HistoryPages("history/last-page-missing", missing="last"),
    HistoryPages("history/middle-page-missing", missing="middle"),
    HistoryPages("history/run-goes-on", goes_on=True),
    ChangedValue("value/changed-side-effect", ("go", "php", "python", "rust", "typescript")),
    # Rust's types don't let a workflow change an argument after the call.
    ChangedValue("value/changed-argument", ("go", "php", "python", "typescript")),
)}
