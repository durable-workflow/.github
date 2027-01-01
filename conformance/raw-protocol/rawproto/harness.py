"""Scenario harness: workers, turns, waits and run invariants."""

from __future__ import annotations

import threading
import time
import uuid

from . import avro
from .client import ControlPlane
from .history import History
from .http import ProtocolError, Transport
from .worker import Worker

TERMINAL_STATUSES = {"completed", "failed", "cancelled", "terminated", "timed_out", "continued"}
TERMINAL_EVENTS = {
    "WorkflowCompleted",
    "WorkflowFailed",
    "WorkflowCancelled",
    "WorkflowTerminated",
    "WorkflowTimedOut",
    "WorkflowContinuedAsNew",
}
WAITING_TYPE = "WorkflowTaskWaitingForHistory"
BASE_CAPABILITIES = [
    "cooperative_cancellation",
    "activity_cancellation_acknowledgement",
    "update_validation_tasks",
    "workflow_updates",
    "query_tasks",
]
GROUP_POLICIES = {"supported": True, "version": 1, "policies": ["propagate", "cancel_remaining", "settle"]}


class ScenarioFailure(AssertionError):
    def __init__(self, message: str, diagnostics: dict | None = None) -> None:
        super().__init__(message)
        self.diagnostics = diagnostics or {}


class Stuck(ScenarioFailure):
    """The run stays open and nothing the client can observe will wake it."""


class Env:
    def __init__(self, base_url: str, token: str | None, namespace: str = "default", verbose: bool = False) -> None:
        self.lines: list[str] = []
        self.verbose = verbose
        self.t = Transport(base_url, token, namespace, log=self._log)
        self.cp = ControlPlane(self.t)
        self.uid = uuid.uuid4().hex[:8]
        self.workers: list[Worker] = []
        self.threads: list[threading.Thread] = []

    def _log(self, line: str) -> None:
        self.lines.append(line)
        if self.verbose:
            print("   ", line[:400])

    def note(self, line: str) -> None:
        self._log("# " + line)

    # ---------------------------------------------------------- identities

    def name(self, label: str) -> str:
        return f"raw-{self.uid}-{label}"

    def worker(
        self,
        queue: str,
        workflows=(),
        activities=(),
        contracts=None,
        groups=False,
        register=True,
        label="w",
        process=None,
    ) -> Worker:
        caps = list(BASE_CAPABILITIES)
        manifest = None
        if groups:
            caps.append("parallel_group_policies")
            manifest = {"parallel_group_policies": GROUP_POLICIES}
        worker = Worker(
            self.t,
            f"{queue}-{label}-{uuid.uuid4().hex[:4]}",
            queue,
            workflows,
            activities,
            contracts,
            caps,
            manifest_extra=manifest,
            process=process,
        )
        if register:
            worker.register()
        self.workers.append(worker)
        return worker

    def close(self) -> None:
        for worker in self.workers:
            try:
                worker.deregister()
            except Exception:  # noqa: BLE001 - cleanup only
                pass
        for thread in self.threads:
            thread.join(timeout=1)

    # ---------------------------------------------------------- background control-plane calls

    def background(self, label: str, call):
        """Run a blocking control-plane call (update, query) on a thread. Returns a handle with .result()."""
        box: dict = {}

        def run():
            try:
                box["value"] = call()
            except Exception as exc:  # noqa: BLE001 - surfaced by result()
                box["error"] = exc

        thread = threading.Thread(target=run, name=label, daemon=True)
        thread.start()
        self.threads.append(thread)

        class Handle:
            @staticmethod
            def result(timeout=60.0):
                thread.join(timeout)
                if thread.is_alive():
                    raise ScenarioFailure(f"{label} did not return within {timeout}s")
                if "error" in box:
                    raise box["error"]
                return box["value"]

            @staticmethod
            def done():
                return not thread.is_alive()

        return Handle()

    # ---------------------------------------------------------- runs

    def describe(self, wid: str, run_id: str | None = None) -> dict:
        return self.cp.describe(wid, run_id)

    def history(self, wid: str, run_id: str | None = None) -> History:
        run_id = run_id or self.describe(wid)["run_id"]
        return History(self.cp.history(wid, run_id))

    def diagnose(self, wid: str) -> dict:
        out: dict = {"workflow_id": wid}
        try:
            desc = self.describe(wid)
            out["status"] = desc.get("status")
            out["run_id"] = desc.get("run_id")
            out["history_tail"] = self.history(wid, desc["run_id"]).tail(14)
        except ProtocolError as exc:
            out["describe_error"] = str(exc)[:300]
        try:
            _, debug = self.t.get(f"/workflows/{wid}/debug")
            execution = debug.get("execution") or {}
            out["liveness_state"] = execution.get("liveness_state")
            out["liveness_reason"] = execution.get("liveness_reason")
            out["wait_kind"] = execution.get("wait_kind")
            out["pending_workflow_tasks"] = [
                {k: t.get(k) for k in ("status", "transport_state", "workflow_resume_source_kind")}
                for t in debug.get("pending_workflow_tasks") or []
            ]
            out["pending_activities"] = len(debug.get("pending_activities") or [])
        except ProtocolError as exc:
            out["debug_error"] = str(exc)[:300]
        return out

    def wait_terminal(self, wid: str, timeout: float = 30.0, statuses=TERMINAL_STATUSES) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            desc = self.describe(wid)
            if desc.get("status") in statuses:
                return desc
            if time.monotonic() > deadline:
                raise Stuck(f"{wid} is still {desc.get('status')} after {timeout}s", self.diagnose(wid))
            time.sleep(0.3)

    # ---------------------------------------------------------- tasks

    def turn(self, worker: Worker, wid: str | None = None, timeout: float = 15.0, kinds=None) -> Turn:
        """Lease the next workflow task (optionally for one workflow id). Raises Stuck if none arrives."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = worker.poll_workflow(1, kinds)
            if task is None:
                continue
            if task.get("task_kind") == "update_validation":
                return Turn(self, worker, task)
            if wid is not None and task.get("workflow_id") != wid:
                raise ScenarioFailure(f"expected a task for {wid}, leased one for {task.get('workflow_id')}")
            return Turn(self, worker, task)
        raise Stuck(f"no workflow task arrived within {timeout}s", self.diagnose(wid) if wid else {})

    def drive(self, worker: Worker, wid: str, decide, timeout: float = 15.0, kinds=None, max_turns: int = 25):
        """Lease and decide this run's workflow tasks until it closes. Raises Stuck if it stops progressing."""
        for _ in range(max_turns):
            if self.describe(wid).get("status") in TERMINAL_STATUSES:
                return
            try:
                turn = self.turn(worker, wid, timeout, kinds)
            except Stuck:
                if self.describe(wid).get("status") in TERMINAL_STATUSES:
                    return
                raise
            decide(turn)
            turn.finish()
        raise ScenarioFailure(f"{wid} did not close within {max_turns} workflow tasks", self.diagnose(wid))

    def no_turn(self, worker: Worker, seconds: float = 2.0, kinds=None) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            task = worker.poll_workflow(1, kinds)
            if task is not None:
                raise ScenarioFailure(
                    f"unexpected workflow task for {task.get('workflow_id')}: "
                    f"{task.get('resume_source_kind')} {task.get('workflow_wait_kind')}"
                )

    def idle_turns(self, worker: Worker, wid: str, seconds: float) -> None:
        """Answer this run's workflow tasks as waiting: for these seconds the workflow has nothing new to do."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            task = worker.poll_workflow(1)
            if task is not None:
                self.check(task.get("workflow_id") == wid, f"expected a task for {wid}, leased one for {task.get('workflow_id')}")
                Turn(self, worker, task).finish()

    def activity(self, worker: Worker, timeout: float = 15.0, wid: str | None = None) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = worker.poll_activity(1)
            if task is not None:
                return task
        raise Stuck(f"no activity task arrived within {timeout}s", self.diagnose(wid) if wid else {})

    def query_task(self, worker: Worker, timeout: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = worker.poll_query(1)
            if task is not None:
                return task
        raise ScenarioFailure(f"no query task arrived within {timeout}s")

    # ---------------------------------------------------------- invariants

    def check(self, condition, message: str, wid: str | None = None) -> None:
        if not condition:
            raise ScenarioFailure(message, self.diagnose(wid) if wid else {})

    def check_run(self, wid: str, status: str, result=None, check_result=True, timeout: float = 30.0) -> History:
        """Wait for a terminal run, then check its status, result and history invariants."""
        desc = self.wait_terminal(wid, timeout)
        h = self.history(wid, desc["run_id"])
        self.check(
            desc.get("status") == status,
            f"{wid}: expected status {status}, got {desc.get('status')}",
            wid,
        )
        if check_result and status == "completed":
            env = desc.get("output_envelope")
            actual = avro.decode_envelope(env) if env else None
            self.check(actual == result, f"{wid}: expected result {result!r}, got {actual!r}", wid)
        check_history(h, wid)
        return h


class Turn:
    """One leased workflow task: its history, the commands to send and the routes used on the way."""

    def __init__(self, env: Env, worker: Worker, task: dict) -> None:
        self.env = env
        self.worker = worker
        self.task = task
        self.kind = task.get("task_kind") or "workflow"
        self.commands: list[dict] = []
        if self.kind == "workflow":
            self.history = History(worker.task_history(task))
            env_args = task.get("arguments")
            self.args = avro.decode_envelope(env_args) if env_args else []
        else:
            self.history = History([])
            self.args = []

    @property
    def wid(self) -> str:
        return self.task.get("workflow_id")

    def resume(self) -> str | None:
        return self.task.get("resume_source_kind")

    # ---------------------------------------------------------- authoring helpers

    def add(self, command: dict) -> Turn:
        self.commands.append(command)
        return self

    def schedule(self, activity_type: str, args=(), **options) -> Turn:
        command = {"type": "schedule_activity", "activity_type": activity_type, "arguments": avro.envelope(list(args))}
        command.update(options)
        return self.add(command)

    def timer(self, seconds: int, **options) -> Turn:
        command = {"type": "start_timer", "delay_seconds": seconds}
        command.update(options)
        return self.add(command)

    def signal_wait(self, name: str, **options) -> Turn:
        command = {"type": "open_signal_wait", "signal_name": name}
        command.update(options)
        return self.add(command)

    def child(self, workflow_type: str, args=(), **options) -> Turn:
        command = {
            "type": "start_child_workflow",
            "workflow_type": workflow_type,
            "arguments": avro.envelope(list(args)),
            "queue": self.task["task_queue"],
        }
        command.update(options)
        return self.add(command)

    def complete_workflow(self, value) -> Turn:
        return self.add({"type": "complete_workflow", "result": avro.envelope(value)})

    def fail_workflow(self, message: str) -> Turn:
        return self.add({"type": "fail_workflow", "message": message})

    def continue_as_new(self, args) -> Turn:
        return self.add({"type": "continue_as_new", "arguments": avro.envelope(list(args))})

    # ---------------------------------------------------------- claim-bound routes

    def open_scope(self, sequence: int, parent: str = "root", shield: bool = False) -> str:
        _, body = self.worker.scope_route(
            self.task, "open", {"sequence": sequence, "parent_scope_id": parent, "shield_parent": shield}
        )
        return body["scope_id"]

    def deliver_scope(self, scope_id, request_id, sequence, call_kind, retry_for: float = 0.0) -> dict:
        """Prepare and deliver a requested scope cancellation at one member.

        With retry_for > 0 the delivery is retried within the claim until it is delivered or the time runs out.
        """
        fields = {"scope_id": scope_id, "request_id": request_id, "sequence": sequence, "call_kind": call_kind}
        self.worker.scope_route(self.task, "prepare", fields)
        deadline = time.monotonic() + retry_for
        while True:
            _, body = self.worker.scope_route(self.task, "deliver", fields)
            if body.get("delivered") or time.monotonic() >= deadline:
                return body
            time.sleep(0.3)

    # ---------------------------------------------------------- ending the claim

    def finish(self, expect=None) -> dict:
        """Complete with the commands, or end the turn without commands."""
        if self.commands:
            return self.worker.complete(self.task, self.commands, expect=expect)
        return self.worker.fail(self.task, "turn ends without a new command", WAITING_TYPE, expect=expect)


def check_history(h: History, wid: str) -> None:
    sequences = [e["sequence"] for e in h.events]
    if sequences != list(range(1, len(sequences) + 1)):
        raise ScenarioFailure(f"{wid}: history sequences are not contiguous: {sequences}")
    terminal = [e for e in h.events if e["event_type"] in TERMINAL_EVENTS]
    if len(terminal) != 1:
        raise ScenarioFailure(f"{wid}: expected one terminal event, found {[e['event_type'] for e in terminal]}")
    if terminal[0] is not h.events[-1]:
        late = [e["event_type"] for e in h.events if e["sequence"] > terminal[0]["sequence"]]
        raise ScenarioFailure(f"{wid}: events recorded after {terminal[0]['event_type']}: {late}")
    received = {e["payload"].get("signal_id") for e in h.of("SignalReceived")}
    applied = {e["payload"].get("signal_id") for e in h.of("SignalApplied")}
    if terminal[0]["event_type"] == "WorkflowCompleted" and received - applied:
        raise ScenarioFailure(f"{wid}: signals received but never applied: {sorted(received - applied)}")
    accepted = {e["payload"].get("update_id") for e in h.of("UpdateAccepted")}
    closed = {e["payload"].get("update_id") for e in h.of("UpdateCompleted")}
    if terminal[0]["event_type"] == "WorkflowCompleted" and accepted - closed:
        raise ScenarioFailure(f"{wid}: updates accepted but never closed: {sorted(accepted - closed)}")


def delivered_signals(turn: Turn, name: str) -> list:
    """First arguments of the signals delivered to workflow code, in receipt order.

    A signal reaches workflow code once SignalApplied records it. The Server
    does that for everything that has arrived when it hands out a task.
    """
    applied = {e["payload"].get("signal_id") for e in turn.history.of("SignalApplied")}
    values = []
    for event in turn.history.of("SignalReceived", signal_name=name):
        payload = event["payload"]
        if payload.get("signal_id") in applied:
            args = avro.decode_envelope(payload["arguments"])
            values.append(args[0] if args else None)
    return values

