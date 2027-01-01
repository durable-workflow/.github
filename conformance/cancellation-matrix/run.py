"""Runs the cancellation matrix with one SDK's worker against a real Server."""

from __future__ import annotations

import argparse
import atexit
import itertools
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent), str(HERE.parent / "raw-protocol")]

from cases import STEPS, STOPPING  # noqa: E402
from no_longer_fails import is_mistake  # noqa: E402
from proxy import Proxy  # noqa: E402
from rawproto import avro  # noqa: E402
from rawproto.client import ControlPlane  # noqa: E402
from rawproto.harness import WAITING_TYPE  # noqa: E402
from rawproto.http import ProtocolError, Transport  # noqa: E402
from rawproto.worker import Worker as RawWorker  # noqa: E402
from refusals import unexplained  # noqa: E402

CLOSED = {"completed", "failed", "cancelled", "terminated", "timed_out", "continued"}
POLL = r"/workflow-tasks/poll$"
COMPLETE = r"/workflow-tasks/[^/]+/complete$"
DELIVERY = r"/workflow-tasks/[^/]+/(deliver-cancellation|cancellation-scopes/prepare)$"
ROUTES = {
    "open": r"/cancellation-scopes/open$",
    "prepare": r"/cancellation-scopes/prepare$",
    "deliver": r"/cancellation-scopes/deliver$",
    "deliver-cancellation": r"/deliver-cancellation$",
    "complete": COMPLETE,
}
# Shorter than the 60 seconds that a workflow task's lease lasts: a worker that keeps a refused
# task until then loses the cleanup.
REASON = "matrix"
CLEANUP_SECONDS = 30
OWN_ERROR = "replay failed before query: (wrapped|replaced|(workflow |scope )?cancellation)"
# Where an SDK can only do the same thing another way.
DIALECTS = {
    # A PHP signal only records data: a scope is cancelled by an update, and a signal wait is a condition.
    # It gives up on a delivery after 5 seconds and tries again, and the driver can hold one for longer.
    "php": {"signals_only_record": True, "opens": {"signal": "ConditionWaitOpened"},
            "gives_up": "Scope boundary authority could not be proved|Cancellation delivery was not proved"},
    # A Go workflow waits for a signal with a signal wait.
    # Its handlers take one struct, and a scope holds no group and no selection.
    "go": {"opens": {"condition": "SignalWaitOpened"}, "update": {"label": "outer"}, "input": [{}], "in_scope": {"group": "timer", "selection": "activity"},
           "unanswered": "Go query could not replay workflow history"},
    # `unanswered`: Go, Python and Rust don't answer a query of a closed run whose workflow ended with an error.
    "python": {"unanswered": OWN_ERROR},
    "rust": {"unanswered": OWN_ERROR},
}


class Failed(Exception):
    pass


WORKERS: set[subprocess.Popen] = set()
STARTING = threading.RLock()


@atexit.register
def end_workers() -> None:
    """A worker that outlives this program would talk to whatever gets its port next."""
    for process in WORKERS:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)


def stopped(number: int, _frame: object) -> None:
    STARTING.acquire()  # for good, so that no other thread starts one more
    end_workers()
    os._exit(128 + number)


def end_workers_when_stopped() -> None:
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, stopped)


class Worker:
    def __init__(self, command: list[str], url: str, token: str, queue: str, cache: int, extra: dict[str, str]):
        env = {**os.environ, **extra, "DW_SERVER_URL": url, "DW_AUTH_TOKEN": token, "TASK_QUEUE": queue, "CACHE_SIZE": str(cache)}
        env.pop("GH_TOKEN", None)
        self.output: list[str] = []
        self.stopped = False
        with STARTING:
            self.process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
            WORKERS.add(self.process)
        self.ready = threading.Event()
        threading.Thread(target=self.read, daemon=True).start()
        deadline = time.monotonic() + 60
        while not self.ready.wait(0.2) and self.process.poll() is None and time.monotonic() < deadline:
            pass
        if not self.ready.is_set():
            raise Failed(f"the worker didn't start: {self.output[-5:]}")

    def read(self) -> None:
        with self.process.stdout as lines:
            for line in lines:
                self.output.append(line.rstrip())
                if line.strip() == "ready":
                    self.ready.set()

    def stop(self, wait: float = 15) -> None:
        self.stopped = True
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(wait)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


BEYOND_HISTORY = ("authored a local activity beyond its recorded history", "workflow produced a command absent from recorded history", "and a replay runs no activities")


def replays_whole(cp: ControlPlane, worker: list[str], queue: str, workflow: str, run: str, settings: dict[str, str] | None = None) -> list[str]:
    """The exported history has to replay offline to the end that the run had: the worker compares the closing event too."""
    export = cp.t.get(f"/workflows/{workflow}/runs/{run}/history/export?schema=durable-workflow.portable.history-export&schema_version=1")[1]
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as file:
        json.dump(export, file, ensure_ascii=False)
        file.flush()
        try:
            done = subprocess.run(worker, env={**os.environ, **(settings or {}), "REPLAY": file.name, "TASK_QUEUE": queue}, capture_output=True, text=True, errors="replace", timeout=60, check=False)
        except subprocess.TimeoutExpired:
            return ["the replay of the exported history doesn't end"]
    if done.returncode or "replay ok" not in done.stdout.splitlines():
        last = export["replay_body"]["history_events"][-1]["type"]
        # The Server ended this run in the middle of a task. So the workflow goes on with a step that history doesn't have,
        # which Go, PHP and Rust report. They compared every step before it.
        if last == "WorkflowTerminated" and any(text in done.stdout + done.stderr for text in BEYOND_HISTORY):
            return []
        return [f"the exported history, which ends with {last}, can't be replayed: {(done.stdout + done.stderr).strip()[-300:]}"]
    return []


class Run:
    workflow = "matrix.case"

    def __init__(self, options, case: dict):
        self.options, self.case = options, case
        self.dialect = DIALECTS.get(options.sdk, {})
        self.cp = ControlPlane(Transport(options.server, options.token))
        self.proxy = Proxy(options.server)
        # These moments lie between the request and the delivery.
        self.proxy.says_where_it_waits = case.get("moment") not in ("request_first", "during_delivery")
        self.queue = self.id = f"cm-{os.getpid()}-{time.time_ns() // 1000}-{case['id']}"
        self.workers: list[Worker] = []
        self.run_id = ""
        self.excused = 0
        self.killed_at: float | None = None  # set by lost_worker.py
        # The local activity of races-v1.json ends once this file exists.
        self.release = Path(tempfile.gettempdir()) / f"{self.queue}-release"

    # More environment for the workers.
    settings: dict[str, str] = {}

    def start_worker(self, cache: int, worker_id: str | None = None, after: str | None = None) -> Worker:
        env = {"RELEASE": str(self.release)} | self.settings | ({"WORKER_ID": worker_id} if worker_id else {}) | ({"AFTER": after} if after else {})
        # lost_worker.py replaces the workers in the middle of a run.
        worker = getattr(self.options, "make_worker", Worker)(self.options.worker, self.proxy.url, self.options.token, self.queue, cache, env)
        self.workers.append(worker)
        return worker

    def events(self) -> list[dict]:
        return self.cp.history(self.id, self.run_id)

    def wait(self, what: str, check, seconds: float = 30):
        started = time.monotonic()
        while True:
            try:
                found = check()
            except ProtocolError as error:
                if error.status < 500:
                    raise
                found = None  # a busy Server; the deadline still counts
            if found:
                return found
            if any(worker.process.poll() not in (None, 0) and not worker.stopped for worker in self.workers):
                raise Failed(f"the worker ended while waiting for {what}")
            # While a shield holds a cancellation back, the Server offers tasks that have nothing to do.
            failures = [line for worker in self.workers for line in worker.output if "task failed" in line and "WaitingForHistory" not in line]
            # A worker gives up a request that the driver holds, and sends it again. That's no failed task.
            if self.proxy.holding():
                self.excused = len(failures)
            failures = failures[self.excused:]
            if len(failures) > 3 and len(set(failures[-3:])) == 1:
                raise Failed(f"the same task fails again and again while waiting for {what}: {failures[-1][-230:]}")
            # lost_worker.py waits longer once a worker has left a task behind.
            if time.monotonic() > started + seconds + getattr(self.options, "patience", 0):
                raise Failed(f"timed out waiting for {what}")
            time.sleep(0.05)

    def recorded(self, event_type: str, count: int = 1) -> bool:
        return sum(event["event_type"] == event_type for event in self.events()) >= count

    def held(self, gate) -> bool:
        return gate.waiting > 0

    def request(self) -> None:
        """Requests the cancellation, unless the workflow does it itself."""
        by = self.case["by"]
        if by == "client":
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
        elif by == "signal" and not self.dialect.get("signals_only_record"):
            self.cp.signal(self.id, "stop")
        elif by in ("signal", "update"):
            self.cp.update(self.id, "cancel", [self.case["target"]], wait_for="accepted")

    def touch(self) -> None:
        """Takes the first task and gives it back without a step: a run that no worker ever took closes without cleanup."""
        worker = RawWorker(self.cp.t, f"{self.queue}-first", self.queue, [self.workflow])
        worker.register()
        task = worker.poll_workflow(10)
        if task is None:
            raise Failed("the first task didn't come")
        worker.fail(task, "no step yet", WAITING_TYPE)
        worker.deregister()

    def renewal(self, seconds: float) -> None:
        """Waits until the worker has renewed its task, which tells it of the cancellation. Not every worker does."""
        seen, deadline = len(self.proxy.log), time.monotonic() + seconds
        while time.monotonic() < deadline:
            if any(re.search(r"workflow-tasks/[^/]+/(heartbeat|local-activities/[^/]+/control) 200", line) for line in self.proxy.log[seen:]):
                time.sleep(0.5)
                return
            time.sleep(0.1)

    def drained(self, gate) -> None:
        """Waits until no poll from before the gate closed is still at the Server."""
        time.sleep(self.options.poll_seconds + 0.5)
        self.wait("the worker's next poll", lambda: self.held(gate))

    def argument(self, settles: bool) -> dict:
        case = self.case
        argument = {key: case[key] for key in ("target", "by", "before", "step", "look", "cleanup")}
        return {**argument, "settles": settles, "lead": case["moment"] != "before_first_task", "last": case.get("last", False)}

    def start(self, argument: dict, cache: int) -> None:
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [argument])["run_id"]
        if self.case["moment"] != "before_first_task":
            self.start_worker(cache)

    def drive(self) -> list[dict]:
        case, proxy = self.case, self.proxy
        how, opened, settled = {**STEPS, **STOPPING}[case["step"]]
        opened = self.dialect.get("opens", {}).get(case["step"], opened)
        moment = case["moment"]
        settles = moment in ("outcome_first", "request_first", "request_handled", "during_delivery")
        argument = self.argument(settles)
        polls = proxy.gate(POLL, closed=False)
        completes = proxy.gate(COMPLETE, self.workflow, closed=False)
        self.deliveries = deliveries = proxy.gate(DELIVERY, closed=False)
        lead = proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.step", "lead")
        results = [
            proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.step", "step"),
            proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.step", "member"),
            proxy.gate(r"/activity-tasks/[^/]+/fail$", "matrix.failing"),
            proxy.gate(COMPLETE, "matrix.child"),
        ]
        # The step after it never finishes: a cancellation that missed the step must arrive here.
        proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.step", "after")
        cache = 100 if case["worker"] == "cached" else 0

        def settle() -> None:
            if how == "release":
                for gate in results:
                    proxy.set(gate, False)
            elif how == "signal":
                self.cp.signal(self.id, "go" if case["step"] == "condition" else "arrive", self.dialect.get("input", []))
            if case["step"] == "condition_timeout" and moment == "request_first" and case["by"] != "client":
                # What has arrived goes first: the Server doesn't end the wait before a worker has taken it.
                time.sleep(9)
                return
            self.wait(f"the step's {settled}", lambda: self.recorded(settled, count))

        opening = proxy.gate(ROUTES["open"], closed=moment == "opening")
        self.start(argument, cache)
        if moment == "before_first_task":
            self.touch()
            self.request()
            loss = self.lose()
            self.start_worker(cache)
            return self.finish(loss, cache)
        self.wait("the lead step", lambda: self.recorded("ActivityScheduled"))
        self.wait("the lead's result", lambda: self.held(lead))
        # From here on the step's own events count: the lead adds one of each activity event.
        count = 2 if settled == "ActivityCompleted" else 1
        if moment == "opening":
            proxy.set(lead, False)
            self.wait("the opening of the scope", lambda: self.held(opening))
            self.request()
            loss = self.lose()
            proxy.set(opening, False)
        elif moment == "between_steps":
            proxy.set(polls, True)
            self.drained(polls)
            proxy.set(lead, False)
            self.wait("the lead's outcome", lambda: self.recorded("ActivityCompleted"))
            self.request()
            loss = self.lose()
            proxy.set(polls, False)
        elif moment == "task_running":
            proxy.set(completes, True)
            proxy.set(lead, False)
            self.wait("the task's completion", lambda: self.held(completes))
            self.request()
            loss = self.lose()
            proxy.set(completes, False)
        elif moment == "before_step":
            loss = self.lose()
            proxy.set(lead, False)
        else:
            early = self.lose(("open",))
            proxy.set(lead, False)
            self.wait(f"the step's {opened}", lambda: self.recorded(opened, 2 if opened == "ActivityScheduled" else 1))
            if how == "release":
                # The Server doesn't start an activity or a child of a run that is being cancelled.
                self.wait("the step's own result", lambda: any(self.held(gate) for gate in results))
            loss = early or self.lose()
            if moment == "open":
                self.request()
            elif moment == "stop_held":
                self.request()
                self.wait("the activity's cancellation", lambda: self.recorded("ActivityCancelled"))
                proxy.set(results[0], False)
            elif moment == "request_handled":
                proxy.set(completes, True)
                self.request()
                self.wait("the task's completion", lambda: self.held(completes))
                proxy.set(polls, True)
                self.drained(polls)
                proxy.set(completes, False)
                self.wait("the scope's request", lambda: self.recorded("CancellationScopeRequested"))
                settle()
                proxy.set(polls, False)
            elif moment == "during_delivery":
                proxy.set(deliveries, True)
                self.request()
                self.wait("the delivery", lambda: self.held(deliveries))
                settle()
                proxy.set(deliveries, False)
            else:
                proxy.set(polls, True)
                self.drained(polls)
                first, second = (settle, self.request) if moment == "outcome_first" else (self.request, settle)
                first()
                second()
                proxy.set(polls, False)
        return self.finish(loss, cache)

    def errors(self) -> list[str]:
        """What the workers logged as errors, except what the driver itself caused."""
        # A held answer outlasts the time that a stopping worker has.
        caused = ["the request was aborted", "the request was given up"]
        if self.case.get("moment") == "during_delivery" and "gives_up" in self.dialect:
            caused.append(self.dialect["gives_up"])
        lines = [line for worker in self.workers for line in worker.output if line.startswith("error")]
        return [line for line in lines if not re.search("|".join(caused), line)]

    def lose(self, only: tuple[str, ...] = ()) -> dict | None:
        lost = self.case["lost"]
        if lost is None:
            return None
        what, route = lost.split(":")
        if only and route not in only:
            return None
        return self.proxy.lose(ROUTES[route], what)

    def finish(self, loss: dict | None, cache: int) -> list[dict]:
        if self.case["worker"] == "replaced":
            self.wait("the cleanup", lambda: self.cleaning() or self.closed())
            # A worker that stops waits for its activities, so nothing may hold their results.
            self.proxy.open()
            self.workers[-1].stop(35)
            self.start_worker(cache)
        self.wait("the run to close", self.closed, 60)
        self.lost = loss is None or loss["seen"] > 0
        return self.events()

    def cleaning(self) -> bool:
        return any(e["event_type"] == "ActivityScheduled" and self.activity(e) == "matrix.cleanup" for e in self.events())

    @staticmethod
    def activity(event: dict) -> str | None:
        payload = event["payload"]
        return payload.get("activity_type") or (payload.get("activity") or {}).get("activity_type")

    @staticmethod
    def kill(worker: Worker) -> None:
        worker.stopped = True
        os.killpg(worker.process.pid, signal.SIGKILL)
        worker.process.wait()
        # PHP's worker has processes of its own, and each of them can hold a request open until it is gone.
        until = time.monotonic() + 5
        while time.monotonic() < until:
            try:
                os.killpg(worker.process.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.01)

    def closed(self) -> bool:
        return self.cp.describe(self.id).get("status") in CLOSED

    def check(self, events: list[dict]) -> list[str]:
        """What is wrong with the finished run."""
        case, wrong = self.case, []
        self.proxy.open()
        status = self.cp.describe(self.id).get("status")
        cancels_run = case["target"].startswith("run")
        expected = "cancelled" if cancels_run else "completed"
        if status != expected:
            wrong.append(f"the run is {status}, not {expected}")
        for worker in self.workers:
            worker.stop()
        errors = self.errors()
        if errors:
            wrong.append(f"the worker logged {errors[0][:300]}")
        if not self.replays(wrong):
            return wrong
        if self.trace.count("cancelled") != 1:
            wrong.append(f"the workflow saw the cancellation {self.trace.count('cancelled')} times: {self.trace}")
        cleanups = [entry for entry in self.trace if entry.startswith("cleanup:")]
        if cleanups != [f"cleanup:{n + 1}" for n in range(len(case["cleanup"]))]:
            wrong.append(f"the cleanup ran as {cleanups}")
        scheduled = [e for e in events if e["event_type"] == "ActivityScheduled" and self.activity(e) == "matrix.cleanup"]
        steps = sum(kind != "timer" for kind in case["cleanup"]) + (not cancels_run)
        if len(scheduled) != steps:
            wrong.append(f"history has {len(scheduled)} cleanup activities, not {steps}")
        return wrong

    def answer(self) -> dict | None:
        try:
            return self.cp.query(self.id, "trace", self.dialect.get("input", []), timeout=30)[1]
        except ProtocolError as error:
            # The PHP worker is several processes. The Server refuses a query at once while only
            # those without the workflow are registered.
            if error.reason != "query_worker_incompatible":
                raise
            return None

    def replays(self, wrong: list[str]) -> bool:
        """A fresh worker without a cache replays the closed run and answers from its state."""
        self.start_worker(0)
        try:
            answer = self.wait("a worker that answers the query", self.answer, 10)
            self.trace = avro.decode_envelope(answer.get("result_envelope") or answer["result"]) if not isinstance(answer.get("result"), list) else answer["result"]
        except (Failed, ProtocolError, OSError, KeyError) as error:
            self.trace = []
            wrong.append(f"the closed run can't be replayed: {str(error)[:300]}")
            return False
        return True

    def close(self) -> None:
        for worker in self.workers:
            worker.stop(5)
        self.proxy.close()

    def replays_whole(self) -> list[str]:
        return replays_whole(self.cp, self.options.worker, self.queue, self.id, self.run_id)


class TogetherRun(Run):
    """A case of together-v1.json: the Server delivers the cancellation with the request, while no worker has a task of the run."""

    def __init__(self, options, case: dict):
        super().__init__(options, {"target": "run", "by": "client", "before": "nothing", "look": "group", "moment": "open", "worker": "uncached", "lost": None} | case)
        self.delivered: list[str] = []

    def drive(self) -> list[dict]:
        proxy, opened = self.proxy, STEPS[self.case["step"]][1]
        polls = proxy.gate(POLL, closed=False)
        lead = proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.step", "lead")
        for label in ("step", "member", "after"):
            proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.step", label)
        self.start(self.argument(False), 0)
        self.wait("the lead's result", lambda: self.held(lead))
        proxy.set(lead, False)
        self.wait(f"the step's {opened}", lambda: self.recorded(opened, 2 if opened == "ActivityScheduled" else 1))
        proxy.set(polls, True)
        self.drained(polls)
        before = len(self.events())
        self.request()
        self.delivered = [event["event_type"] for event in self.events()[before:]]
        proxy.set(polls, False)
        return self.finish(None, 0)

    def check(self, events: list[dict]) -> list[str]:
        wrong = super().check(events)
        if "CooperativeCancellationDelivered" not in self.delivered:
            wrong.append(f"the cancellation didn't come with its request, which recorded {self.delivered}")
        return wrong


class ExitRun(Run):
    """A case of exits.py: a cancellation that leaves a scope."""

    workflow = "matrix.exit"

    def __init__(self, options, case: dict):
        super().__init__(options, case)
        if case["place"] != "root":
            self.case = {**case, "step": self.dialect.get("in_scope", {}).get(case["step"], case["step"])}

    def argument(self, settles: bool) -> dict:
        keys = ("place", "leaves", "catches", "cleans", "ends", "records", "step")
        return {**{key: self.case[key] for key in keys}, "settles": settles}

    def start(self, argument: dict, cache: int) -> None:
        limits = {}
        if self.case["by"] == "timeout":
            limits = {"execution_timeout_seconds": 10 + CLEANUP_SECONDS, "timeout_cleanup_seconds": CLEANUP_SECONDS}
        self.start_worker(cache)  # the Server reserves a timeout cleanup only if a live worker supports it

        def start() -> dict | None:
            try:
                return self.cp.start(self.workflow, self.id, self.queue, [argument], **limits)
            except ProtocolError as error:
                if error.reason != "timeout_cleanup_not_supported":
                    raise
                return None  # the worker hasn't registered yet

        self.run_id = self.wait("the worker's registration", start)["run_id"]

    def request(self) -> None:
        origin = self.case["origin"]
        if self.case["by"] == "timeout":
            self.wait("the work deadline", lambda: self.recorded("CooperativeCancellationRequested"))
            return
        if origin == "scope_then_run":
            self.proxy.set(self.deliveries, True)
        if origin != "run":
            self.cp.update(self.id, "cancel", [self.dialect.get("update", "outer")], wait_for="accepted")
        if origin == "scope_then_run":
            self.wait("the scope's delivery", lambda: self.held(self.deliveries))
        if origin != "scope":
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
        if origin == "scope_then_run":
            # The first cleanup step runs until the run's cancellation interrupts it. Otherwise it could
            # finish first, for example while a lost delivery is repeated.
            cleanup = self.proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.cleanup")
            self.proxy.set(self.deliveries, False)
            self.wait("the delivery of the run's cancellation", lambda: self.recorded("CooperativeCancellationDelivered"))
            self.proxy.set(cleanup, False)

    def shown(self, events: list[dict]) -> dict:
        """What the finished run shows, as exits.py expects it."""
        deliveries = [e["payload"] for e in events if e["event_type"] == "CooperativeCancellationDelivered"]
        interrupted = {payload.get("sequence") for payload in deliveries}
        kinds = ["exit" if payload.get("call_kind") == "cancellation_scope" else "step" for payload in deliveries]
        ends = {"WorkflowCompleted": "completed", "WorkflowCancelled": "cancelled", "WorkflowTimedOut": "timed_out", "WorkflowFailed": "failed"}
        end = next(e for e in reversed(events) if e["event_type"] in ends)
        last = end["payload"]
        outcome = (last.get("timeout_cleanup") or last.get("cancellation_cleanup") or {}).get("outcome")
        return {
            # A run that timed out has the status `failed`, so the final event tells more.
            "status": ends[end["event_type"]],
            "delivered": " and ".join(kinds) or "never",
            "caught": " and ".join(sorted({line.strip()[7:] for worker in self.workers for line in worker.output if line.strip().startswith("caught:")})) or None,
            # A cleanup that ended before its interruption was recorded gave the workflow no result.
            "cleaned": sum(e["event_type"] == "ActivityCompleted" and self.activity(e) == "matrix.cleanup"
                           and e["payload"].get("sequence") not in interrupted for e in events),
            "outcome": outcome,
            "held": any(line.strip() == "held" for worker in self.workers for line in worker.output),
        }

    def check(self, events: list[dict]) -> list[str]:
        wrong: list[str] = []
        self.proxy.open()
        for worker in self.workers:
            worker.stop()
        errors = self.errors()
        if errors:
            wrong.append(f"the worker logged {errors[0][:300]}")
        self.replays(wrong)
        if "unanswered" in self.dialect:
            wrong = [line for line in wrong if not re.search(self.dialect["unanswered"], line)]
        self.result = self.shown(events)
        expected = self.case["expected"]
        if self.options.sdk in self.options.no_shield:
            expected = self.case.get("expected_without_shield", expected)
        for key, value in expected.items():
            if isinstance(value, dict):
                value = value.get(self.options.sdk, value["default"])
            if key == "caught" and self.case["cleans"] == "saga":
                continue  # a saga catches the error itself
            if self.result[key] != value:
                wrong.append(f"{key} is {self.result[key]}, not {value}")
        return wrong


class RaceRun(Run):
    """A case of races-v1.json: a cancellation before, in or after a race or a group."""

    workflow = "matrix.race"
    opened = {"condition": ("ConditionWaitOpened", 1), "signal": ("SignalWaitOpened", 2), "child": ("ChildWorkflowScheduled", 1),
              "conditions": ("ConditionWaitOpened", 2), "children": ("ChildWorkflowScheduled", 2)}

    def drive(self) -> list[dict]:
        race, moment, proxy = self.case["race"], self.case["moment"], self.proxy
        child = proxy.gate(COMPLETE, "matrix.child", closed=race in ("child", "children"))
        after = proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.step", "after")
        cleanup = self.case.get("cleanup")
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"race": race, "cleanup": cleanup or "nothing"}])["run_id"]
        local = race.startswith("local")
        completion = proxy.gate(COMPLETE, self.workflow, closed=moment == "unheard")
        if local and moment in ("after", "unheard"):
            self.release.touch()
        if moment == "before":
            self.touch()
            self.request()
        self.start_worker(0)
        if local and moment == "open":
            self.wait("the local activity", self.ran)
            self.request()
            self.renewal(12)
            self.release.touch()
        elif moment == "unheard":
            self.wait("the task's completion", lambda: self.held(completion))
            self.request()
            proxy.set(completion, False)
        elif local and moment == "after":
            self.wait("the activity after it", lambda: self.held(after))
            self.request()
        elif moment != "before":
            self.wait("the race", lambda: self.recorded(*self.opened[race]))
            if moment == "after":
                proxy.set(child, False)
                if race in ("condition", "conditions", "signal"):
                    self.cp.signal(self.id, "arrive" if race == "signal" else "go", self.dialect.get("input", []))
                self.wait("the activity after the race", lambda: self.held(after))
            if cleanup:
                self.clean(cleanup)
            else:
                self.request()
        self.wait("the run to close", self.closed, CLEANUP_SECONDS + 30)
        self.release.unlink(missing_ok=True)
        return self.events()

    def clean(self, kind: str) -> None:
        """Cancels the run and follows the step of its cleanup, for some cases with a new worker in the middle of it."""
        proxy = self.proxy
        if kind.startswith("give_up"):
            self.request()
            return
        held = proxy.gate(COMPLETE, "matrix.child") if kind == "child" else proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.step", "tidy")
        polls = proxy.gate(POLL, closed=False)
        self.request()
        if kind in ("condition", "limit"):
            self.wait("the cleanup's condition", lambda: self.recorded("ConditionWaitOpened", 2))
        else:
            self.wait("the cleanup's step", lambda: self.held(held))
        if self.case["worker"] == "replaced":
            # The old worker ends the step, but gets no workflow task any more.
            proxy.set(polls, True)
            self.drained(polls)
            proxy.set(held, False)
            self.workers[-1].stop(35)
            proxy.set(polls, False)
            self.start_worker(0)
        proxy.set(held, False)
        if kind == "condition":
            self.cp.signal(self.id, "go", self.dialect.get("input", []))

    def ran(self) -> list[str]:
        """The local activities whose code has started."""
        return [line for worker in self.workers for line in worker.output if line.startswith("local ")]

    def request(self) -> None:
        self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)

    def check(self, events: list[dict]) -> list[str]:
        wrong: list[str] = []
        self.proxy.open()
        for worker in self.workers:
            worker.stop()
        status = self.cp.describe(self.id).get("status")
        if status != "cancelled":
            wrong.append(f"the run is {status}, not cancelled")
        cleaned = sum(e["event_type"] == "ActivityCompleted" and self.activity(e) == "matrix.cleanup" for e in events)
        if cleaned != 1:
            wrong.append(f"the cleanup ran {cleaned} times, not once")
        if self.case["race"].startswith("local"):
            # Each activity runs once, and what has run is in history. A worker that hasn't heard of the
            # cancellation yet may still start the second one.
            ran = self.ran()
            first = "local fails" if self.case["race"] == "local_failing" else "local 1"
            allowed = [[]] if self.case["moment"] == "before" else [[first]]
            if self.case["race"] == "locals":
                allowed.append(["local 1", "local 2"])
            if ran not in allowed:
                wrong.append(f"these local activities ran: {ran}, not {allowed[0]}")
            kept = sum(e["event_type"] in ("ActivityCompleted", "ActivityFailed") and self.activity(e) == "matrix.held" for e in events)
            if kept != len(ran):
                wrong.append(f"{len(ran)} local activities ran, but history has the outcome of {kept}")
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        self.replays(wrong)
        if "unanswered" in self.dialect:
            wrong = [line for line in wrong if not re.search(self.dialect["unanswered"], line)]
        return wrong


# The Server takes 191 characters at most, and no SDK checks that.
REFUSED_NAME = "matrix." + "x" * 193


class LocalRun(RaceRun):
    """A case of locals-v1.json: a local activity that takes longer than its workflow task's lease."""

    LEASE = 60
    MANY = {"many_cancelled": "cancelled", "many_terminated": "terminated", "many_lost": "completed"}
    COUNT, TAKES, PAUSE = 12, 1.2, 3  # so many activities of so many seconds, and in `many_lost` a timer after the third
    GRACE = 45  # longer than any SDK waits by default; one without a limit is killed then, as a deployment would

    def refused(self) -> int:
        return sum(bool(re.search("workflow-tasks/[^/]+/fail 200$", line)) for line in self.proxy.log)

    def run_worker(self, worker_id: str | None = None, after: str | None = None) -> Path:
        """Starts a worker that has a release file and a process group of its own."""
        self.release = Path(tempfile.gettempdir()) / f"{self.queue}-release-{len(self.workers)}"
        self.start_worker(0, worker_id=worker_id, after=after)
        return self.release

    def deploy(self, first: Path) -> None:
        """An ordinary deployment: the worker is told to stop, and a new one starts, while the activity runs."""
        old = self.workers[0]
        old.process.send_signal(signal.SIGTERM)
        old.stopped, stopping = True, time.monotonic()
        second = self.run_worker()
        if self.case["how"] != "stopped_late":
            time.sleep(3)
            first.touch()
        try:
            old.process.wait(self.GRACE)
        except subprocess.TimeoutExpired:
            os.killpg(old.process.pid, signal.SIGKILL)
            old.process.wait()
        self.notes = {"stopped_after": round(time.monotonic() - stopping, 1), "exit": old.process.returncode}
        second.touch()

    def many(self) -> list[dict]:
        """Many short local activities, one after the other in a task, while the run or the worker's claim ends."""
        lost = self.case["how"] == "many_lost"
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"race": "locals", "count": self.COUNT, "cleanup": "nothing"} | ({"pause": self.PAUSE} if lost else {})])["run_id"]
        releases = [self.run_worker()]
        began: dict[tuple[int, str], float] = {}

        def until(what: str, holds, limit: float) -> None:
            """Waits, and lets each activity end after its time."""
            def turn() -> bool:
                for number, worker in enumerate(self.workers):
                    for line in worker.output:
                        if line.startswith("local ") and time.monotonic() - began.setdefault((number, line), time.monotonic()) >= self.TAKES:
                            self.free(releases[number], line.split()[1])
                return holds()
            self.wait(what, turn, limit)

        def over() -> bool:
            """The run is closed, and no activity has started for some seconds."""
            return self.closed() and time.monotonic() - max(began.values()) > 4 * self.TAKES

        until("the first local activity", self.ran, 30)
        if lost:
            until("local activity 5", lambda: "local 5" in self.ran(), 30)
            os.killpg(self.workers[0].process.pid, signal.SIGSTOP)
            self.early = self.recorded("ActivityCompleted", self.PAUSE)
            releases.append(self.run_worker())
            until("the other worker's first activity", lambda: any(number == 1 for number, _ in began), self.LEASE + 15)
            os.killpg(self.workers[0].process.pid, signal.SIGCONT)
        else:
            until("two seconds", lambda: time.monotonic() - min(began.values()) >= 2, 5)
            self.cp.cancel(self.id, REASON) if self.case["how"] == "many_cancelled" else self.cp.terminate(self.id)
        until("the run to close and its worker to be done", over, 60)
        return self.events()

    def check_many(self, events: list[dict]) -> list[str]:
        how, wrong = self.case["how"], []
        status, expected = self.cp.describe(self.id).get("status"), self.MANY[how]
        if status != expected:
            wrong.append(f"the run is {status}, not {expected}")
        ran = [[int(line.split()[1]) for line in worker.output if line.startswith("local ")] for worker in self.workers]
        kept = sum(e["event_type"] == "ActivityCompleted" and self.activity(e) == "matrix.held" for e in events)
        if how == "many_lost":
            if not self.early:
                wrong.append(f"history didn't have the first {self.PAUSE} local activities when the worker was frozen")
            if ran != [list(range(1, 6)), list(range(self.PAUSE + 1, self.COUNT + 1))]:
                wrong.append(f"the first worker ran the local activities {ran[0]}, and the second one {ran[1]}")
            if kept != self.COUNT:
                wrong.append(f"history has the outcome of {kept} local activities, not {self.COUNT}")
        else:
            if len(ran[0]) > 3 or ran[0] != list(range(1, len(ran[0]) + 1)):
                wrong.append(f"after two seconds the run was {expected}, and these local activities ran: {ran[0]}")
            if how == "many_cancelled" and kept < len(ran[0]) - 1:
                wrong.append(f"{len(ran[0])} local activities ran, but history has the outcome of {kept}")
        self.replays(wrong)
        return wrong

    def free(self, release: Path, label: str = "1") -> None:
        release.with_name(f"{release.name}-{label}").touch()

    def share_an_id(self) -> list[dict]:
        """Two workers with the same ID, while a run starts every six seconds for two minutes."""
        self.worker_id = f"{self.queue}-worker"
        self.run_worker(self.worker_id)
        # The PHP worker of this matrix is several SDK workers with numbered IDs. It says that it's ready before they
        # have registered, and it ends with the first of them. If the second one came in between, both would end.
        self.wait("the first worker's registrations", lambda: self.settled("register 201", 2), 60)
        self.run_worker(self.worker_id)
        self.runs = [f"{self.id}.{number}" for number in range(20)]
        for number, name in enumerate(self.runs):
            self.run_id = self.cp.start(self.workflow, name, self.queue, [{"race": "work", "label": str(number), "cleanup": "nothing"}])["run_id"]
            time.sleep(6)
        self.workers[0].stopped = self.workers[0].process.poll() is not None
        self.id = self.runs[-1]
        # When the second worker registers, the Server can just have reserved an activity for the first
        # one. Nobody can run or return it then until the lease of 300 seconds is over.
        try:
            self.wait("all runs to close", lambda: self.finished() == len(self.runs), 330)
        except Failed as failed:
            raise Failed(f"{failed}: {self.finished()} of {len(self.runs)} are completed") from failed
        return self.events()

    def settled(self, request: str, seconds: float) -> bool:
        """Whether the worker has made this request and hasn't repeated it for some seconds."""
        times = [float(line.split()[0]) for line in self.proxy.log if line.endswith(request)]
        return bool(times) and time.monotonic() - times[-1] > seconds

    def finished(self) -> int:
        return sum(self.cp.describe(name).get("status") == "completed" for name in self.runs)

    def check_shared_id(self) -> list[str]:
        """The worker that registered first has stopped and says why. The other one has done the work."""
        first, second = self.workers
        wrong = []
        if not first.stopped or not any(self.worker_id in line and "own" in line for line in first.output):
            wrong.append(f"the first worker didn't stop with an error that names the shared ID: {first.output[-5:]}")
        if second.process.poll() is not None:
            wrong.append(f"the second worker ended: {second.output[-5:]}")
        started = [line for worker in self.workers for line in worker.output if line.startswith("work ")]
        again = [line for line in set(started) if started.count(line) > 2]
        if again or len(started) > len(self.runs) + 2:
            wrong.append(f"{len(started)} activities started for {len(self.runs)} runs, and these more than twice: {again}")
        return wrong

    def drive(self) -> list[dict]:
        how = self.case["how"]
        if how == "same_id":
            return self.share_an_id()
        if how in self.MANY:
            return self.many()
        if how.startswith("stopped"):
            self.settings = {"SHUTDOWN": "default"} | ({"BEATS": "1"} if how == "stopped_beating" else {})
        if how == "failing":
            self.settings = {"FAULT": self.case["fault"]}
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"race": self.case.get("race") or ("locals" if how in ("three", "stopped_next", "failing") else "local"), "count": 3 if how == "three" else 2, "cleanup": "nothing"} | ({"attempts": self.case["attempts"]} if self.odd else {}) | ({"reads": "both"} if self.unread else {})])["run_id"]
        for text in ("one", "two") if self.unread else ():
            self.cp.t.post(f"/workflows/{self.id}/message-streams/inbox/messages", {"message_id": text, "input": avro.envelope([{"label": text}])})
        first = self.run_worker(after=REFUSED_NAME if how == "refused" else None)
        if self.case.get("fault") != "unwritable_before":
            self.wait("the local activity", self.ran)
        if how in ("refused", "failing"):
            self.correct(first)
        elif how == "long":
            time.sleep(1.5 * self.LEASE)
            self.free(first)
        elif how == "three":
            for label in ("1", "2", "3"):
                self.wait(f"local activity {label}", lambda: f"local {label}" in self.ran())
                time.sleep(self.LEASE / 2)
                self.free(first, label)
        elif how.startswith("stopped"):
            self.deploy(first)
        else:
            os.killpg(self.workers[0].process.pid, signal.SIGKILL if how == "killed" else signal.SIGSTOP)
            self.workers[0].stopped = how == "killed"
            second = self.run_worker()
            self.wait("the other worker's attempt", lambda: len(self.ran()) == 2, self.LEASE + 15)
            if how == "given_away":
                os.killpg(self.workers[0].process.pid, signal.SIGCONT)
                self.free(first)
                time.sleep(5)
                if self.recorded("ActivityCompleted"):
                    raise Failed("the result of the worker that lost the task counted")
            self.free(second)
        self.wait("the run to close", self.closed, self.LEASE + 30)
        if how == "given_away":
            self.serves_again(first)
        return self.events()

    @property
    def unread(self) -> bool:
        return self.case.get("fault") == "unread"

    @property
    def odd(self) -> bool:
        """The local activity returns a value that no payload can hold."""
        return self.case.get("race") == "local_odd"

    def correct(self, release: Path) -> None:
        """The task fails after the local activities, in the worker or at the Server, until a corrected worker takes over."""
        release.touch()
        time.sleep(20)
        if self.closed():
            raise Failed("the failing task ended the run")
        if self.case["how"] == "failing":
            failed = sum(bool(re.search("workflow-tasks/[^/]+/fail 200$", line)) for line in self.proxy.log)
            if failed < 2:
                raise Failed(f"the worker reported {failed} failed tasks, not at least two")
            if self.case["fault"] == "unwritable_before" and self.ran():
                raise Failed(f"these local activities ran, although a step before them can't be sent: {self.ran()}")
        elif not self.proxy.refusals or not all(re.search("(?i)activity[_ ]type", said) for said in self.proxy.refusals):
            raise Failed(f"the Server didn't refuse the activity's name: {self.proxy.refusals[:1]}")
        self.early = self.recorded("ActivityCompleted")
        self.workers[0].stop(35)
        self.excused = len(self.workers[0].output)  # its failed tasks are what the case is about
        self.settings = {}
        self.run_worker().touch()

    def serves_again(self, release: Path) -> None:
        """The worker that lost its task, now alone, finishes another run."""
        self.workers[1].stop(35)
        self.free(release, "2")
        self.cp.start(self.workflow, f"{self.id}.next", self.queue, [{"race": "locals", "cleanup": "nothing"}])
        self.wait("the worker that lost its task to finish another run", lambda: self.cp.describe(f"{self.id}.next").get("status") == "completed", 90)

    def check(self, events: list[dict]) -> list[str]:
        wrong, how = [], self.case["how"]
        if how == "same_id":
            return self.check_shared_id()
        for worker in self.workers:
            worker.stop(35)
        if how in self.MANY:
            return self.check_many(events)
        status = self.cp.describe(self.id).get("status")
        if status != "completed":
            wrong.append(f"the run is {status}, not completed")
        labels = {"long": ["1"], "refused": ["1"], "three": ["1", "2", "3"], "killed": ["1", "1"], "given_away": ["1", "1"], "stopped_in_time": ["1"], "stopped_next": ["1", "2"], "stopped_beating": ["1"], "stopped_late": ["1", "1"], "failing": ["1", "2"]}[how]
        if how == "given_away":
            labels += ["1", "2"]  # the next run
        if self.odd:
            labels = ["odd"]
        ran = self.ran()
        if how == "refused" and not self.early and len(ran) > 1 and set(ran) == {"local 1"}:
            wrong.append(f"with the activity's name, the Server refused the outcome of the local activity before it, which ran {len(ran)} times")
        elif how == "refused" and not self.early:
            wrong.append(f"history didn't have the outcome of the local activity while the next step was refused; these ran: {ran}")
        elif sorted(ran) != sorted(f"local {label}" for label in labels):
            wrong.append(f"these local activities ran: {ran}")
        kept = sum(e["event_type"] == "ActivityCompleted" and self.activity(e) == "matrix.held" for e in events)
        expected = 0 if self.odd else {"three": 3, "stopped_next": 2, "failing": 2}.get(how, 1)
        if kept != expected:
            wrong.append(f"history has the outcome of {kept} local activities, not {expected}")
        if self.unread:
            new = self.cp.describe(self.id)
            self.run_id, result = new["run_id"], avro.decode_envelope(new["output_envelope"])
            if result != "two":
                wrong.append(f"the new run read the message {result!r}, not 'two'")
        ended = [e["event_type"] for e in events if re.search("Cancel|Fail|TimedOut", e["event_type"])]
        if self.odd:
            why = [e["payload"].get("message") for e in events if e["event_type"] == "ActivityFailed" and self.activity(e) == "matrix.odd"]
            if len(why) != 1 or not why[0]:
                wrong.append(f"history has the failure of the local activity {len(why)} times, with the messages {why}")
            self.notes = {"why": why}
            ended = [kind for kind in ended if kind != "ActivityFailed"]
        if ended:
            wrong.append(f"history has {ended}")
        self.replays(wrong)
        return wrong

    def close(self) -> None:
        for worker in self.workers:
            try:
                os.killpg(worker.process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # it has ended, or it's the replaying worker, which shares the driver's group
        super().close()
        for file in Path(tempfile.gettempdir()).glob(f"{self.queue}-release-*"):
            file.unlink()


REFUSAL = "the card is closed"
ENDS = ("continue", "uncaught", "returns", "saga")
FAILED_CLEANUPS = ("refused", "child_refused", "saga_refused", "own_error")


class CleanupRun(RaceRun):
    """A case of cleanups-v1.json: a cancellation in one kind of wait, and one kind of step in the cleanup."""

    @property
    def delivery(self) -> str:
        # In a scope, the scope's own cancellation comes first.
        return "CancellationScopeDelivered" if self.case["wait"].startswith("in_scope") else "CooperativeCancellationDelivered"

    def drive(self) -> list[dict]:
        wait, cleanup, proxy = self.case["wait"], self.case["cleanup"], self.proxy
        activity = proxy.gate(r"/activity-tasks/[^/]+/complete$", "matrix.step", "held")
        child = proxy.gate(COMPLETE, "matrix.child", closed=wait == "child")
        case = {"wait": wait, "cleanup": "activity" if cleanup == "without_reason" else cleanup}
        if self.ends:
            case["ends"] = self.ends
        cache = 100 if self.options.workers == "cached" else 0
        if self.case.get("parent"):
            parent = self.cp.start(self.workflow, f"{self.id}-parent", self.queue, [{**case, "parent": self.id}])
            self.start_worker(cache)
            self.wait("the child", lambda: any(e["event_type"] == "ChildRunStarted" for e in self.cp.history(parent["workflow_id"], parent["run_id"])))
            self.run_id = self.cp.describe(self.id)["run_id"]
        elif self.case.get("through_parent"):
            self.start_parent(case)
            self.start_worker(cache)
        else:
            self.run_id = self.cp.start(self.workflow, self.id, self.queue, [case])["run_id"]
            self.start_worker(cache)
        self.wait("the wait", lambda: self.recorded(*self.options.document["waits"][wait]["opened"]))
        if self.options.workers == "replaced":
            polls = proxy.gate(POLL, closed=False)
            results = [proxy.gate(r"/activity-tasks/[^/]+/(complete|fail)$", *kind) for kind in (("matrix.step", "tidy"), ("matrix.refuse",), ("matrix.cleanup",))]
        self.request()
        self.wait("the delivery", lambda: self.recorded(self.delivery))
        proxy.set(activity, False)
        proxy.set(child, False)
        if self.options.workers == "replaced":
            self.replace(polls, results)
        if cleanup in ("condition", "signal_wait"):
            opened = "SignalWaitOpened" if cleanup == "signal_wait" else "ConditionWaitOpened"
            self.wait("the cleanup's wait", lambda: opened in self.cleaned(self.events()))
            self.cp.signal(self.id, "arrive" if cleanup == "signal_wait" else "go", self.dialect.get("input", []))
        self.wait("the run to close", self.closed, CLEANUP_SECONDS + 30)
        return self.events()

    @property
    def ends(self) -> str | None:
        """How the workflow ends after its cleanup, where the case doesn't say it."""
        return self.options.ends if self.case["cleanup"] not in (*ENDS, *FAILED_CLEANUPS) else None

    def replace(self, polls, results: list) -> None:
        """Gives the rest of the cleanup to a new worker, once an activity of the cleanup has run, or after two seconds."""
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(self.held(gate) for gate in results) and not self.closed():
            time.sleep(0.05)
        self.proxy.set(polls, True)
        self.drained(polls)
        for gate in results:
            self.proxy.set(gate, False)
        self.workers[-1].stop(35)
        self.proxy.set(polls, False)
        self.start_worker(0)

    def start_parent(self, case: dict) -> None:
        """Starts the run as the child of a workflow that the driver works on itself."""
        self.parent_worker = RawWorker(self.cp.t, f"{self.queue}-parent", f"{self.queue}-parent", ["matrix.parent"])
        self.parent_worker.register()
        self.cp.start("matrix.parent", f"{self.id}-parent", f"{self.queue}-parent")
        child = {"type": "start_child_workflow", "workflow_type": self.workflow, "workflow_id": self.id, "queue": self.queue,
                 "arguments": avro.envelope([case]), "parent_close_policy": "request_cancellation"}
        self.parent_worker.complete(self.parent_task(), [child, {"type": "open_signal_wait", "signal_name": "close"}])
        self.wait("the child", lambda: self.cp.t.get(f"/workflows/{self.id}", expect=(200, 404))[0] == 200)
        self.run_id = self.cp.describe(self.id)["run_id"]

    def parent_task(self) -> dict:
        for _ in range(3):
            if (task := self.parent_worker.poll_workflow(10)) is not None:
                return task
        raise Failed("the parent got no task")

    def request(self) -> None:
        if self.case.get("through_parent"):
            self.parent_worker.register()  # if the run's worker was lost, the parent has said nothing for minutes
            self.cp.signal(f"{self.id}-parent", "close")
            self.parent_worker.complete(self.parent_task(), [{"type": "complete_workflow", "result": avro.envelope(None)}])
            self.parent_worker.deregister()
            return
        reason = None if self.case["cleanup"] == "without_reason" else REASON
        self.cp.cancel(self.id, reason, cleanup_timeout_seconds=CLEANUP_SECONDS)

    def cleaned(self, events: list[dict]) -> list[str]:
        """What history holds after the delivery, with the names of the activities."""
        kinds = [event["event_type"] for event in events]
        after = events[kinds.index(self.delivery) + 1:] if self.delivery in kinds else []
        return [name for event in after for name in (event["event_type"], f"{event['event_type']}:{self.activity(event)}")]

    def check(self, events: list[dict]) -> list[str]:
        wrong: list[str] = []
        self.proxy.open()
        for worker in self.workers:
            worker.stop()
        status = self.cp.describe(self.id).get("status")
        if status != "cancelled":
            wrong.append(f"the run is {status}, not cancelled")
        cleanup, recorded = self.case["cleanup"], self.cleaned(events)
        for name in set(wanted := self.options.document["cleanups"][cleanup]["records"]):
            # The activity or the child workflow that the run waited for can still end after the delivery.
            late = self.case["wait"] == "child" and name == "ChildRunCompleted"
            if not 0 <= recorded.count(name) - wanted.count(name) <= late:
                wrong.append(f"history has {name} {recorded.count(name)} times after the delivery, not {wanted.count(name)}")
        ran = recorded.count("ActivityCompleted:matrix.cleanup")
        if ran != (cleanup not in ("continue", "uncaught", *FAILED_CLEANUPS)):
            wrong.append(f"the cleanup's activity ran {ran} times")
        if self.cp.describe(self.id).get("run_id") != self.run_id:
            wrong.append("a cancelled run was continued")
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        if self.case.get("parent"):
            wrong.extend(self.parent())
        return wrong + self.replayed()

    def parent(self) -> list[str]:
        """The parent goes on, and its history has how the child ended."""
        name = f"{self.id}-parent"
        self.start_worker(0)
        self.wait("the parent to close", lambda: self.cp.describe(name).get("status") not in ("pending", "running", "waiting"))
        self.workers[-1].stop()
        shown = self.cp.describe(name)
        closed = next((e["payload"].get("closed_reason") for e in self.cp.history(name, shown["run_id"]) if e["event_type"] == "ChildRunCancelled"), None)
        expected = "cleanup_failed" if self.case["cleanup"] in FAILED_CLEANUPS or self.ends == "own_error" else "cancelled"
        wrong = [] if closed == expected else [f"the parent's history says that the child ended with {closed}, not {expected}"]
        if (shown.get("status"), shown.get("output")) != ("completed", "the child ended"):
            wrong.append(f"the parent is {shown.get('status')} with {shown.get('output')!r}")
        return wrong

    def replayed(self) -> list[str]:
        """Another workflow, whose cleanup takes another step, must not replay the exported history."""
        export = self.cp.t.get(f"/workflows/{self.id}/runs/{self.run_id}/history/export?schema=durable-workflow.portable.history-export&schema_version=1")[1]
        wrong = []
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as file:
            json.dump(export, file, ensure_ascii=False)
            file.flush()
            if os.environ.get("KEEP"):
                (Path(os.environ["KEEP"]) / f"{self.case['id']}.json").write_text(json.dumps(export))
            # The end of a run that wanted to continue as new shows no step that another one could contradict.
            others = [] if self.case["cleanup"] in ("continue", "uncaught", "own_error") else ["child" if self.case["cleanup"] == "timer" else "timer"]
            for step in others:
                environment = {**os.environ, "REPLAY": file.name, "REPLAY_CLEANUP": step, "TASK_QUEUE": self.queue}
                try:
                    done = subprocess.run(self.options.worker, env=environment, capture_output=True, text=True, errors="replace", timeout=60, check=False)
                except subprocess.TimeoutExpired:
                    wrong.append("the replay of the exported history doesn't end")
                    continue
                if done.returncode == 0 and "replay ok" in done.stdout.splitlines():
                    wrong.append(f"the exported history was also replayed with a {step} in the cleanup")
        return wrong


# The cleanup time of the runs that wait for a silent activity, beside which another run has to finish.
SILENT_SECONDS = 30


class RefundRun(Run):
    """A case of refunds-v1.json: a cleanup that takes a while, with default settings."""

    workflow = "matrix.refund"

    def refunds(self, event_type: str) -> int:
        return sum(e["event_type"] == event_type and self.activity(e) in ("matrix.refund", "matrix.refund.local") for e in self.events())

    def drive(self) -> list[dict]:
        if self.case["by"] == "parent":
            return self.in_a_parents_scope()
        if self.case.get("silent_runs"):
            return self.beside_silent_runs()
        case, away = self.case, self.case.get("away", 0)
        by_client = case["by"] == "client"
        completes = self.proxy.gate(COMPLETE, self.workflow, closed=False)
        ahead = self.proxy.gate(rf"{POLL}|{DELIVERY}", closed=False)
        self.settings = {"PREPARED": "1"} if case.get("local") and not case.get("may_wait") else {}
        if "poll" in case:
            self.settings["POLL_SECONDS"] = str(case["poll"])
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [self.asked()])["run_id"]
        worker = self.start_worker(0)
        if case.get("silent"):
            self.takes_and_says_nothing()
        else:
            self.wait("the scope's timer", lambda: self.refunds("ActivityStarted") or self.recorded("TimerScheduled"))
        if case["by"] == "update":
            self.cp.update(self.id, "cancel", [self.dialect.get("update", "outer")], wait_for="accepted")
        refund = self.proxy.gate_task(r"/activity-tasks/poll$") if case.get("stopping") else None
        if by_client:
            if away:
                self.kill(worker)
            # Without a cleanup time, as in the guides.
            time_left = {"cleanup_timeout_seconds": case["cleanup_time"]} if "cleanup_time" in case else {}
            self.cp.t.post(f"/workflows/{self.id}/cancel", {"reason": REASON, **time_left})
        elif away:
            # The task that cancels the scope is reported, and no worker takes the one after it.
            self.proxy.set(completes, True)
            self.wait("the task that cancels the scope", lambda: self.held(completes))
            self.proxy.set(ahead, True)
            self.proxy.set(completes, False)
            self.wait("the scope's request", lambda: self.recorded("CancellationScopeRequested"))
            self.kill(worker)
        if away:
            time.sleep(away)
            self.proxy.open()
            self.start_worker(0)
        if refund:
            self.wait("the refund for the open poll", lambda: self.held(refund))
            if case["stopping"] == "killed":
                self.kill(worker)
            else:
                worker.stopped = True
                worker.process.send_signal(signal.SIGTERM)
                time.sleep(1)
            self.proxy.open()
            self.start_worker(0)
        try:
            # The first task after a killed worker can wait for the lease of 60 seconds.
            self.wait("the run to close", lambda: self.closed() or self.refused(), 100 + sum(case["seconds"]) + case.get("cleanup_time", 0))
        except Failed as failed:
            undelivered = self.recorded("CancellationScopeRequested") and not self.recorded("CancellationScopeDelivered")
            logged = [line for worker in self.workers for line in worker.output if "workflow task" in line][-1:]
            said = "; the worker logged ".join([str(failed), *logged])
            raise Failed(f"the run didn't close{', and the cancellation of its scope was never delivered' if undelivered else ''}: {said}") from failed
        return self.events()

    def takes_and_says_nothing(self) -> None:
        """A worker takes the activity that the scope waits for, and never reports that it stopped."""
        worker = RawWorker(self.cp.t, f"{self.queue}-silent", f"{self.queue}-silent", [], ["matrix.silent"])
        worker.register()
        self.wait("the silent activity", lambda: worker.poll("activity").get("task"))
        if self.options.sdk == "go":  # its workflow can't cancel the scope while the activity runs, so an update does
            self.cp.update(self.id, "give_up", [{"label": f"{self.case['cleanup_time']}s"}], wait_for="accepted")

    def beside_silent_runs(self) -> list[dict]:
        """More runs than the worker has slots for workflow tasks wait until an activity has stopped. Another run doesn't wait for them."""
        names = [f"{self.id}-silent-{number}" for number in range(self.case["silent_runs"])]
        silent = RawWorker(self.cp.t, f"{self.queue}-silent", f"{self.queue}-silent", [], ["matrix.silent"])
        silent.register()
        asked = self.asked(silent=True, seconds=[], cleanup_time=SILENT_SECONDS)
        runs = {name: self.cp.start("matrix.refund", name, self.queue, [asked])["run_id"] for name in names}

        def having(event_type: str) -> int:
            return sum(any(event["event_type"] == event_type for event in self.cp.history(name, run)) for name, run in runs.items())
        self.start_worker(0)
        for _ in names:
            self.wait("a silent activity", lambda: silent.poll("activity").get("task"))
        if self.options.sdk == "go":  # as in `takes_and_says_nothing`
            for name in names:
                self.cp.update(name, "give_up", [{"label": f"{SILENT_SECONDS}s"}], wait_for="accepted")
        try:
            self.wait("the requests of all scopes", lambda: having("CancellationScopeRequested") == len(names))
            time.sleep(1)
            self.run_id = self.cp.start(self.workflow, self.id, self.queue, [self.asked()])["run_id"]
            self.wait("the run beside them", self.closed, 10)
        except Failed as failed:
            raise Failed(f"{failed}: runs that wait for an activity to stop keep the worker's slots") from failed
        if delivered := having("CancellationScopeDelivered"):
            raise Failed(f"{delivered} activities stopped too early, so this case shows nothing")
        self.wait("the runs that waited", lambda: all(self.cp.describe(name).get("status") == "completed" for name in names), SILENT_SECONDS + 30)
        return self.events()

    def asked(self, **other: object) -> dict:
        """What the workflow gets."""
        case = {**self.case, **other}
        unset = {"timer": 0, "beside": 0, "local": False, "once": False, "outer": False}
        silent = f"{self.queue}-silent" if case.get("silent") else ""
        return {**{key: case[key] for key in ("by", "where", "seconds")}, "time": case.get("cleanup_time", 0), **{key: case.get(key, value) for key, value in unset.items()}, "silent": silent}

    def in_a_parents_scope(self) -> list[dict]:
        """The run is a child in a scope that its parent cancels. The driver works on the parent, so that every SDK is asked at the same moments."""
        case, name = self.case, f"{self.id}-parent"
        parent = RawWorker(self.cp.t, name, name, ["matrix.parent"])
        parent.register()

        def task() -> dict:
            for _ in range(6):
                if (one := parent.poll_workflow(10)) is not None:
                    return one
            raise Failed("the parent got no task")
        try:
            self.cp.start("matrix.parent", name, name)
            first = task()
            scope = parent.scope_route(first, "open", {"sequence": 1, "parent_scope_id": "root", "shield_parent": False})[1]["scope_id"]
            child = {"type": "start_child_workflow", "workflow_type": self.workflow, "workflow_id": self.id, "queue": self.queue, "arguments": avro.envelope([self.asked(by="client", cleanup_time=0)]),
                     "cancellation_scope_id": scope, "cancellation_policy": "try_cancel", "parent_close_policy": "abandon"}
            parent.complete(first, [child, {"type": "open_signal_wait", "signal_name": "cancel"}])
            self.wait("the child", lambda: self.cp.t.get(f"/workflows/{self.id}", expect=(200, 404))[0] == 200)
            self.run_id = self.cp.describe(self.id)["run_id"]
            self.start_worker(0)
            self.wait("the child's timer", lambda: self.recorded("TimerScheduled"))
            self.cp.signal(name, "cancel")
            parent.complete(task(), [{"type": "request_scope_cancellation", "scope_id": scope, "reason": "stop", "cleanup_timeout_seconds": case["cleanup_time"]}])
            last = task()
            request = next(e["payload"]["request_id"] for e in parent.task_history(last) if e["event_type"] == "CancellationScopeRequested")
            for route in ("prepare", "deliver"):
                time.sleep(case.get(f"{route}_after", 0))
                fields = {"scope_id": scope, "request_id": request, "sequence": 2, "call_kind": "child", "sequence_span": 1, "accepts_cleanup_ends_at": True}
                parent.scope_route(last, route, fields)
            parent.complete(last, [{"type": "complete_workflow", "result": avro.envelope(None)}])
            self.wait("the child to close", self.closed, case["cleanup_time"] + 45)
            return self.events()
        finally:
            parent.deregister()

    def childs_time(self, events: list[dict]) -> list[str]:
        """The child gets the whole cleanup time of the scope, counted from its own request, and no more."""
        ends = events[-1]["payload"].get("cancellation_cleanup") or {}
        wrong, outcome = [], "completed" if "refunds" not in self.case else "deadline_expired"
        if ends.get("outcome") != outcome:
            wrong.append(f"the cleanup is {ends.get('outcome')}, not {outcome}")
        asked = next((e for e in events if e["event_type"] == "CooperativeCancellationRequested"), None)
        at, until = (datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None for value in (asked and asked["timestamp"], ends.get("cleanup_deadline_at")))
        given = (until - at).total_seconds() if at and until else None
        if given is None or not self.case["cleanup_time"] - 1.5 <= given <= self.case["cleanup_time"] + 1:
            wrong.append(f"the child got {given} seconds for its cleanup, not {self.case['cleanup_time']}")
        return wrong

    def refused(self) -> list[str]:
        """What the worker says when it can't run the refund as a local activity. The run then waits, and nothing is lost."""
        if not self.case.get("may_wait"):
            return []
        return [line for worker in self.workers for line in worker.output if "a local activity can" in line and "scope" in line]

    def check(self, events: list[dict]) -> list[str]:
        wrong: list[str] = []
        for worker in self.workers:
            worker.stop()
        if self.refused():
            status = self.cp.describe(self.id).get("status")
            if status not in ("pending", "running", "waiting"):
                wrong.append(f"the worker refused the refund, but the run is {status}")
            if not any("ordinary activity" in line or "normal activity" in line for line in self.refused()):
                wrong.append(f"the refusal doesn't name an ordinary activity as the way out: {self.refused()[0][:300]}")
            return wrong
        expected = self.case.get("refunds", len(self.case["seconds"]))
        ended = self.refunds("ActivityCompleted")
        if ended != expected:
            wrong.append(f"{expected} refunds are expected, and they ended {ended} times")
        ran = [line for worker in self.workers for line in worker.output if line.startswith("refund ")]
        if len(ran) != len(self.case["seconds"]) or len(set(ran)) != len(ran):
            wrong.append(f"each refund has to run once, and these ran: {ran}")
        status = "completed" if self.case["by"] in ("workflow", "update") else "cancelled"
        shown = self.cp.describe(self.id)
        if self.case["by"] == "parent":
            wrong.extend(self.childs_time(events))
        if shown.get("status") != status:
            wrong.append(f"the run is {shown.get('status')}, not {status}")
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        return wrong

    def close(self) -> None:
        for worker in self.workers:
            try:
                os.killpg(worker.process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        super().close()


class ChildrenRun(Run):
    """A case of children-v1.json: the workflow waits for a child, and is cancelled."""

    workflow = "matrix.children"

    late = ""  # what the Server said to the late result

    def children(self) -> list[tuple[str, str]]:
        started = [e["payload"] for e in self.events() if e["event_type"] == "ChildRunStarted" and e["payload"]["child_workflow_type"] == "matrix.sleeper"]
        return [(one["child_workflow_instance_id"], one["child_workflow_run_id"]) for one in started]

    def events_of(self, kind: str) -> int:
        return sum(event["event_type"] == kind for event in self.events())

    def stop_them(self, slow: RawWorker, running: list[dict]) -> None:
        """Lets the group's activities say that they stopped, while the workflow's cleanup runs."""
        group = sum(member != "timer" and member != "child" for member in self.case["members"])
        self.wait("the cleanup's first step", lambda: self.events_of("ActivityScheduled") > group or self.closed())
        kind = "CancellationScopeRequested" if self.case["place"] == "scope" else "CooperativeCancellationRequested"
        payload = next(event["payload"] for event in self.events() if event["event_type"] == kind)
        request = payload.get("request_id") or payload["cancellation"]["request_id"]
        for activity in running:
            slow.heartbeat_activity(activity, expect=range(200, 500))
            slow.acknowledge_activity_cancellation(activity, request, expect=range(200, 500))

    def names(self, child: tuple[str, str]) -> list[str]:
        return [event["event_type"] for event in self.cp.history(*child)]

    def drive(self) -> list[dict]:
        case = self.case
        policy = "" if case["policy"] == "none" else case["policy"]
        argument = {"place": case["place"], "step": case["step"], "policy": policy, "seconds": 6 if case["place"] == "shielded" else 600,
                    "members": case.get("members", []), "idle": f"{self.queue}-idle", "alone": "worker" in case}
        if "worker" in case:
            return self.leave_alone(argument)
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [argument])["run_id"]
        self.start_worker(case.get("cache", 0))
        if case["place"].startswith("ended"):
            busy = {"started_activity": 1, "started_activities": 2}.get(case["step"])
            self.wait("the started steps", lambda: self.events_of("ActivityStarted") == busy if busy else len(self.children()) == 1)
            self.wait("the timer outside the scope", lambda: self.events_of("TimerScheduled") == 2)
            if case["place"] == "ended":
                self.cp.update(self.id, "cancel", [self.dialect.get("update", "outer")], wait_for="accepted")
        elif case["step"] != "fails":
            waiting = {"group": 2, "settled": 0, "any": 0}.get(case["step"], 1)
            self.wait("the children to wait", lambda: len(found := self.children()) == waiting and all("TimerScheduled" in self.names(child) for child in found))
            if members := case.get("members"):
                self.wait("the other members", lambda: self.events_of("ActivityScheduled") == members.count("activity") + members.count("refused") and self.events_of("TimerScheduled") == members.count("timer"))
                # The driver runs the group's activities, so that they stop when it says so.
                slow = RawWorker(self.cp.t, f"{self.queue}-idle", f"{self.queue}-idle", [], ["matrix.step"], capabilities=["cooperative_cancellation", "activity_cancellation_acknowledgement"])
                slow.register()
                running = [self.wait("an activity of the group", lambda: slow.poll("activity").get("task")) for member in members if member == "activity"]
                if "refused" in members:
                    self.wait("the group's failure", lambda: self.recorded("ActivityFailed") and (case["step"] != "any" or self.recorded("SelectionResolved")))
                    time.sleep(3)  # the worker hears of it, and the workflow waits on
            if case["step"] == "race" or case["step"].startswith("started"):
                self.wait("the parent's timer", lambda: self.recorded("TimerScheduled"))
            if case["place"] == "scope":
                self.cp.update(self.id, "cancel", [self.dialect.get("update", "outer")], wait_for="accepted")
            else:
                self.cp.cancel(self.id, REASON)
            if case.get("members") and running:
                self.stop_them(slow, running)
        try:
            self.wait("the run to close", self.closed)
        except Failed as failed:
            delivered = self.recorded("CooperativeCancellationDelivered") or self.recorded("CancellationScopeDelivered")
            if delivered and not self.recorded("ActivityScheduled"):
                raise Failed("the cancellation was delivered, and the workflow waits on without it") from failed
            raise
        return self.events()

    def leave_alone(self, argument: dict) -> list[dict]:
        """Nobody ever says that the activity or the child has stopped. The workflow has to clean up in time."""
        case, idle, refused = self.case, argument["idle"], range(200, 500)
        steps = case.get("members", [case["step"]])
        # The driver is the worker that gets lost.
        other = RawWorker(self.cp.t, idle, idle, ["matrix.sleeper"], ["matrix.step"], capabilities=["cooperative_cancellation", "activity_cancellation_acknowledgement"])
        other.register()
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [argument])["run_id"]
        self.start_worker(case.get("cache", 0))
        activity = self.wait("the activity", lambda: other.poll("activity").get("task")) if "held" in steps else None
        if "child" in steps:
            other.complete(self.wait("the child", other.poll_workflow), [{"type": "start_timer", "delay_seconds": 600}])
        if case["place"] == "scope":
            self.cp.update(self.id, "cancel", [self.dialect.get("update", "outer")], wait_for="accepted")
        else:
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=45)
        spoke = 0.0

        def closed() -> bool:
            nonlocal spoke
            if case["worker"] == "silent" and time.monotonic() > spoke + 1.5:
                spoke = time.monotonic()
                other.heartbeat_activity(activity, expect=refused)
            if activity and not self.late and self.recorded("ActivityCancellationAcknowledged"):  # and the cleanup still runs
                status, answer = other.complete_activity(activity, "late", expect=refused)
                self.late = f"{status} {answer.get('reason')}"
            return self.closed()

        self.wait("the run to close", closed, 60)
        return self.events()

    def alone(self, events: list[dict]) -> list[str]:
        """What history has to show if nobody said that the activity or the child has stopped."""
        case, wrong, kinds = self.case, [], [event["event_type"] for event in events]
        steps = case.get("members", [case["step"]])
        delivered = max((at for at, kind in enumerate(kinds) if kind in ("CooperativeCancellationDelivered", "CancellationScopeDelivered")), default=0)
        if "held" in steps:
            why = [event["payload"].get("evidence_source") for event in events if event["event_type"] == "ActivityCancellationAcknowledged"]
            if why != (due := [{"lost": "heartbeat_timeout", "silent": "wait_limit"}[case["worker"]]]):
                wrong.append(f"the wait for the activity ended with {why}, not {due}")
            if self.late != "409 stale_attempt":
                wrong.append(f"the activity's late result got {self.late}")
        if "child" in steps and ("ChildCancellationRequested" not in kinds[:delivered] or "ChildCancellationResolved" in kinds):
            wrong.append("the child has stopped, or wasn't asked before the delivery")
        return wrong

    def check(self, events: list[dict]) -> list[str]:
        case, wrong, found = self.case, [], self.children()
        if "worker" in case:
            wrong += self.alone(events)
        status = self.cp.describe(self.id).get("status")
        expected = "completed" if case["place"] in ("scope", "ended", "ended_itself") or case["step"] == "fails" else "cancelled"
        if status != expected:
            wrong.append(f"the run is {status}, not {expected}")
        if (case.get("members") or "worker" in case) and (steps := sum(event["event_type"] == "ActivityCompleted" for event in events)) != (ran := 3 if case["place"] == "scope" else 2):
            wrong.append(f"{steps} of {ran} activities have run, with those of the cleanup")
        if activities := {"started_activity": 1, "started_activities": 2}.get(case["step"], 0):
            stopped = sum(event["event_type"] == "ActivityCancelled" for event in events)
            if stopped != activities:
                wrong.append(f"{activities - stopped} of {activities} activities went on that had to be cancelled")
        if len(found) != (0 if activities or case["child"] == "none" else 2 if case["step"] == "group" else 1):
            wrong.append(f"history has {len(found)} children")
        if case["child"] == "goes_on":
            time.sleep(3)  # a cancellation that is on its way would arrive now
        for child in found:
            names = self.names(child)
            asked, ended = "CooperativeCancellationRequested" in names, names[-1]
            if case["child"] == "left":
                if not asked or ended.startswith("Workflow"):
                    wrong.append(f"the child was{'' if asked else ' not'} asked to stop, and its last event is {ended}")
                continue
            if case["child"] == "goes_on":
                if asked or ended == "WorkflowCancelled":
                    wrong.append(f"a child was cancelled that has to go on: it ended with {ended}")
                elif case["place"] == "shielded" and ended != "WorkflowCompleted":
                    wrong.append(f"the child in the shielded scope ended with {ended}")
                continue
            try:
                self.wait("the child to end", lambda child=child: self.names(child)[-1] == "WorkflowCancelled", 15)
            except Failed:
                wrong.append("a child goes on that has to be cancelled" if not asked else f"a child was asked to stop, and its last event is {self.names(child)[-1]}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        return wrong

    def close(self) -> None:
        try:
            children = self.children() if self.run_id else []
        except (ProtocolError, OSError):
            children = []  # the driver has said so already
        for name, _run in children:
            try:
                self.cp.terminate(name)
            except (ProtocolError, OSError):
                pass  # it has ended
        super().close()


class OverlapRun(Run):
    """A case of overlaps-v1.json: a scope in a scope is cancelled, and the outer one before the inner one has heard of it."""

    workflow = "matrix.overlap"

    def ended(self) -> str:
        """What a closed run says about its end, or an empty text."""
        ends = ("WorkflowCompleted", "WorkflowFailed", "WorkflowCancelled")
        return next((f"{e['event_type']}: {e['payload'].get('message')}" for e in self.events() if e["event_type"] in ends), "")

    def before_its_end(self, what: str, check):
        """Waits for something, and says how the run ended if it ends first."""
        found = self.wait(what, lambda: check() or self.ended())
        if isinstance(found, str):
            raise Failed(f"the run ended while waiting for {what}: {found[:250]}")
        return found

    def cancel(self, which: str) -> None:
        self.cp.update(self.id, "cancel", [{"label": which} if self.options.sdk == "go" else which], wait_for="accepted")

    def requested(self) -> list[dict]:
        return [event["payload"] for event in self.events() if event["event_type"] == "CancellationScopeRequested"]

    def stopped_by(self) -> str:
        """The request that stops the activity: the one of the scope that it's in. A shield can have opened a scope since then."""
        outer = next(event["payload"]["scope_id"] for event in self.events() if event["event_type"] == "CancellationScopeOpened")
        return next(request["request_id"] for request in self.requested() if request["scope_id"] != outer)

    def drive(self) -> list[dict]:
        case, silent = self.case, f"{self.queue}-silent"
        delivery = self.proxy.gate(DELIVERY, closed=case["moment"] in ("requested", "ended"))
        answer = self.proxy.gate(r"/workflow-tasks/[^/]+/(complete|fail)$", closed=False)
        # This child takes eight seconds for its own cleanup, in a scope with a shield.
        child = {"by": "client", "where": "inside", "seconds": [8], "time": 0, "timer": 0, "beside": 0, "local": False, "once": False, "outer": False, "silent": ""}
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"by": case["by"], "silent": silent, "time": case.get("cleanup_time", 0), "timer": case["stops"] == "timer", "child": child if case["stops"] == "child" else None}])["run_id"]
        worker = self.start_worker(100 if case["by"] == "signal" else case.get("cache", 0))
        if case["moment"] == "ended":
            return self.around_the_timer(worker, delivery)
        slow = RawWorker(self.cp.t, silent, silent, [], ["matrix.silent"], capabilities=["cooperative_cancellation", "activity_cancellation_acknowledgement"])
        slow.register()
        # A Go scope holds no selection, so its workflow can't cancel the scopes while the activity runs.
        alone = self.options.sdk == "go" and case["by"] == "workflow"
        if case["stops"] == "child":
            alone = True
            self.wait("the shield", lambda: len([e for e in self.events() if e["event_type"] == "TimerScheduled"]) == 2)
        activity = None if alone else self.wait("the activity in the inner scope", lambda: slow.poll("activity").get("task") or case["by"] == "later" and self.closed())
        if activity is True:  # the scope was cancelled before its activity had begun
            return self.events()
        if case["by"] == "signal":
            self.proxy.set(answer, True)
            if self.options.sdk == "php":  # a signal that nobody waits for gives its worker no task
                self.cp.update(self.id, "note", ["hello"], wait_for="accepted")
            else:
                self.cp.signal(self.id, "note", [self.dialect.get("update", "hello")])
            self.wait("the first signal's task", lambda: self.held(answer))
            self.cp.cancel(self.id, REASON)
            if self.options.sdk != "typescript":  # only there, a signal's handler can cancel a scope
                self.cancel("inner")
            else:
                self.cp.signal(self.id, "cancel_scope", ["inner"])
            self.proxy.set(answer, False)
            self.before_its_end("the prepared delivery", lambda: self.recorded("CancellationScopeDeliveryPrepared"))
        elif case["by"] not in ("workflow", "later"):
            self.cancel("inner")
        if case["by"] not in ("signal", "later"):
            self.before_its_end("the inner scope's request", self.requested)
        if case["moment"] == "requested":
            self.wait("the delivery", lambda: self.held(delivery))
        elif case["by"] != "later":
            self.before_its_end("the prepared delivery", lambda: self.recorded("CancellationScopeDeliveryPrepared"))
        if case["by"] == "client":
            self.cp.cancel(self.id, REASON)
        elif case["by"] == "update":
            self.cancel("outer")
            time.sleep(2)  # some SDKs only request it when the inner scope has its cancellation
        if case.get("takeover"):
            RefundRun.kill(worker)
        self.proxy.set(delivery, False)
        if case.get("takeover"):
            self.start_worker(0)
        if case["stops"] == "late" and not alone:
            # After a killed worker, the next one gets the task when the lease of 60 seconds is over. Until then, the
            # Server can have given up on the activity.
            refused = range(200, 500)
            for _ in range(30):
                time.sleep(3)
                status, reply = slow.heartbeat_activity(activity, expect=refused)
                if status >= 400 or reply.get("cancel_requested"):
                    break
                slow.renew_activity(activity, expect=refused)
            slow.acknowledge_activity_cancellation(activity, self.stopped_by(), expect=refused)
        self.wait("the run to close", self.closed, 200)
        return self.events()

    def around_the_timer(self, worker: Worker, delivery) -> list[dict]:
        """One cancellation before the timer fires and one after it. The worker that could deliver the first one is killed."""
        first = self.case.get("first", "inner")
        self.wait("the timer", lambda: self.recorded("TimerScheduled"))
        self.cancel(first)
        self.wait("the delivery", lambda: self.held(delivery))
        RefundRun.kill(worker)
        self.proxy.set(delivery, False)
        self.wait("the end of the timer", lambda: self.recorded("TimerFired"))
        self.cancel("inner" if first == "outer" else "outer")
        self.start_worker(0)
        # It gets the task when the lease of 60 seconds is over.
        self.wait("the run to close", self.closed, 200)
        return self.events()

    def check(self, events: list[dict]) -> list[str]:
        wrong, opened = [], [e["payload"]["scope_id"] for e in events if e["event_type"] == "CancellationScopeOpened"]
        names = dict(zip(("outer", "inner"), opened))
        story = []
        for event in events:
            payload = event["payload"]
            if event["event_type"] == "CancellationScopeDelivered":
                story += [f"{name} delivered" for name, scope in names.items() if payload["scope_id"] == scope]
            elif event["event_type"] == "CooperativeCancellationDelivered":
                story.append("run delivered")
        ran = [line for worker in self.workers for line in worker.output if line in ("refund inner", "refund outer")]
        # The two can run on two workers, so history says which one came first.
        order = [f"refund {avro.decode_envelope(e['payload']['activity']['arguments'])[0]}" for e in events
                 if e["event_type"] == "ActivityCompleted" and e["payload"].get("activity_type") == "matrix.refund"]
        ran = order if sorted(ran) == sorted(order) else ran
        self.trace = [*story, *ran, *(e["event_type"] for e in events)]
        # The rule if the worker hears of both at once: the outer scope's delivery may
        # count for both, or each scope gets its own, the inner one first. Both cleanups run once, in this order.
        if self.case["by"] in ("signal", "later"):
            story = []  # how often the workflow hears of the two is up to the SDK
        expected = [["inner delivered", "outer delivered"]]
        if self.case["by"] == "client":  # The outer scope's error leaves it, and the run's cancellation comes with it.
            expected[0].append("run delivered")
        elif self.case["by"] == "workflow" or self.case["moment"] == "ended":
            expected.append(["outer delivered"])
        elif self.case["by"] in ("signal", "later"):
            expected = [[]]
        if story not in expected:
            wrong.append(f"history has {story}, not {expected[0]}")
        if self.case["by"] == "later" and len(opened) < 2:
            wrong.append("the inner scope never opened")
        if any(event["event_type"] == "ActivityCancelled" and event["payload"].get("activity_type") == "matrix.refund" for event in events):
            wrong.append("a cancellation reached a cleanup in a shield")
        if ran != ["refund inner", "refund outer"]:
            wrong.append(f"these cleanups ran: {ran}")
        status, ended = self.cp.describe(self.id).get("status"), "cancelled" if self.case["by"] in ("client", "signal") else "completed"
        if status != ended:
            wrong.append(f"the run is {status}, not {ended}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        # The Server can take the second request only after the first delivery, so the worker mustn't send it before.
        wrong.extend(f"the Server refused a task: {line}" for line in self.proxy.log if re.search(r"workflow-tasks/[^/]+/(complete|cancellation-scopes/checkpoint) 409", line))
        return [*wrong, f"the run ended with {self.ended()}"] if wrong else []


class HandleRun(OverlapRun):
    """A case of handles-v1.json: the workflow is cancelled one step after a call that leaves no place in history."""

    workflow = "matrix.handle"
    ended_by = {"child": "ChildRunCompleted", "started_child": "ChildRunCompleted", "timer": "TimerFired", "winner": "SelectionResolved",
                "cancelled": "SelectionOperationCancelled", "version": "VersionMarkerRecorded"}
    opened_by = {"activity": "ActivityScheduled", "handle": "SelectionResolved", "group": "ActivityScheduled", "condition": "ConditionWaitOpened",
                 "child": "ChildWorkflowScheduled", "started_child": "ChildWorkflowScheduled"}

    def at_the_next_step(self) -> bool:
        """The call has ended, the next step is open, and nothing has happened for two seconds."""
        before = self.events()
        types = [event["event_type"] for event in before]
        ended = self.ended_by.get(self.case["handle"], "ActivityCompleted")
        if ended not in types or self.opened_by.get(self.case["next"], "TimerScheduled") not in types[types.index(ended) + 1:]:
            return False
        time.sleep(2)
        return len(self.events()) == len(before)

    def drive(self) -> list[dict]:
        case = self.case
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{**{name: case[name] for name in ("place", "handle", "next")}, "idle": f"{self.queue}-idle"}])["run_id"]
        self.start_worker(0)
        if case["handle"] == "open_shield":
            self.before_its_end("the activity in the shield", lambda: self.recorded("ActivityStarted"))
            time.sleep(2)  # the race is over, and the shield waits for the activity
            if self.recorded("ActivityCompleted"):
                raise Failed("the activity had ended before the cancellation")
        else:
            self.before_its_end("the next step", self.at_the_next_step)
        if case["place"] == "scope":
            self.cancel("scope")
            self.before_its_end("the scope's request", self.requested)
        else:
            self.cp.cancel(self.id, REASON)
        self.wait("the run to close", self.closed, 60)
        return self.events()

    def check(self, events: list[dict]) -> list[str]:
        self.trace, scope, wrong = [event["event_type"] for event in events], self.case["place"] == "scope", []
        ran = [avro.decode_envelope(e["payload"]["activity"]["arguments"])[0] for e in events
               if e["event_type"] == "ActivityCompleted" and e["payload"].get("activity_type") == "matrix.step"]
        ran = [label for label in (item["label"] if isinstance(item, dict) else item for item in ran) if label != "quick"]  # Go sends an object
        if ran != ["cleanup next"] * 2 + ["after"] * scope:
            wrong.append(f"these steps ran after the cancellation: {ran}")
        delivered = self.trace.count("CancellationScopeDelivered" if scope else "CooperativeCancellationDelivered")
        if delivered != 1:
            wrong.append(f"history has {delivered} deliveries, not 1")
        status, ended = self.cp.describe(self.id).get("status"), "completed" if scope else "cancelled"
        if status != ended:
            wrong.append(f"the run is {status}, not {ended}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        return [*wrong, f"the run ended with {self.ended()}"] if wrong else []


class StartRun(OverlapRun):
    """A case of starts-v1.json: a step is still open when the workflow cancels the scope that it was started in."""

    workflow = "matrix.starts"

    def drive(self) -> list[dict]:
        argument = {name: self.case[name] for name in ("open", "shield", "next", "awaits")} | {"policy": self.case.get("policy", "")}
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{**argument, "idle": f"{self.queue}-idle"}])["run_id"]
        during = self.case.get("during")
        # PHP delivers the cancellation as soon as the shield waits, and the others in the task after it.
        after = during == "open" and self.options.sdk != "php"
        task = self.proxy.gate_task(r"/workflow-tasks/poll$") if after else None
        if task:
            self.proxy.set(task, False)
        delivery = self.proxy.gate(DELIVERY) if during in ("open", "next") and not after else None
        self.start_worker(self.case.get("cache", 0))
        if during == "run":
            self.wait("the scope's request", lambda: self.recorded("CancellationScopeRequested"))
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
        elif during:
            self.meet(during, task or delivery, after)
        # A run that stands still has no failed task and no error. The open step would last longer than this.
        self.wait("the run to close", self.closed, 60)
        return self.events()

    def meet(self, during: str, gate, after: bool) -> None:
        """Ends a step while a worker has the task that delivers the cancellation, but before the task has recorded anything of it."""
        idle = RawWorker(self.cp.t, f"{self.queue}-idle", f"{self.queue}-idle", [], ["matrix.step"], capabilities=["cooperative_cancellation", "activity_cancellation_acknowledgement"])
        idle.register()
        step = None
        if during == "open":
            step = self.wait("the open activity", lambda: idle.poll_activity())
            self.wait("the scope's request", lambda: self.recorded("CancellationScopeRequested"))
            self.proxy.set(gate, True)
        self.wait("the task to hold", lambda: self.held(gate))
        if after:  # the worker reads its history first, and what it then sends has to wait
            sent = self.proxy.gate(r"/workflow-tasks/[^/]+/(complete|cancellation-scopes/\w+|local-activities/\w+)$")
            self.proxy.set(gate, False)
            gate = sent
            self.wait("the task's first request", lambda: self.held(gate))
        for _ in range(3):
            step = step or idle.poll_activity()
        status = idle.complete_activity(step, "done", expect=range(200, 500))[0] if step else None
        self.notes = {"met": status}
        self.proxy.set(gate, False)
        if step is None:  # this SDK schedules it only after the delivery
            step = self.wait("the driver's activity", lambda: idle.poll_activity())
            idle.complete_activity(step, "done")

    def stopped(self) -> bool:
        kind = {"activity": "ActivityCancelled", "timer": "TimerCancelled"}.get(self.case["open"])
        if kind:
            return self.recorded(kind)
        found = [e["payload"] for e in self.events() if e["event_type"] == "ChildRunStarted" and e["payload"]["child_workflow_type"] == "matrix.sleeper"]
        return len(found) == 1 and self.cp.history(found[0]["child_workflow_instance_id"], found[0]["child_workflow_run_id"])[-1]["event_type"] == "WorkflowCancelled"

    def check(self, events: list[dict]) -> list[str]:
        case, wrong = self.case, []
        self.trace = kinds = [event["event_type"] for event in events]
        shown = self.cp.describe(self.id)
        said = ["stopped" if case["awaits"] else "left", case["next"]]
        ends = case.get("during") == "open" and "ActivityCancelled" not in kinds
        if ends and (shown.get("output") or [""])[0] == "ended":
            said[0] = "ended"
        if (shown.get("status"), shown.get("output")) != ("completed", said):
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not completed with {said}")
        # A local activity that lost its result leaves nothing in history, so the worker says what ran.
        ran = [line for worker in self.workers for line in worker.output if line == "refund next"]
        if case["next"] == "local" and len(ran) != 1:
            wrong.append(f"the local activity ran {len(ran)} times")
        # PHP and Python leave a timer open in a race against a quick activity, and the others wait for a second.
        quick = case["open"] == "timer" and self.options.sdk in ("php", "python")
        done, fired = (case["next"] != "none") + (case["next"] in ("activity", "local", "remote", "scope")) + quick + ends, 1 + case["shield"] + (case["next"] == "timer") - quick
        due = {"ActivityCompleted": done, "TimerFired": fired, "ChildRunCompleted": int(case["next"] == "child"),
               "SideEffectRecorded": int(case["next"] == "effect"), "CancellationScopeRequested": 1, "CancellationScopeOpened": 1 + (case["next"] == "scope")}
        wrong.extend(f"history has {kinds.count(kind)} {kind}, not {count}" for kind, count in due.items() if kinds.count(kind) != count)
        try:
            if not ends and not case.get("policy"):
                self.wait("the open step to stop", self.stopped, 15)
        except Failed:
            wrong.append(f"the open {case['open']} goes on that had to be cancelled")
        for worker in self.workers:
            worker.stop()
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        return wrong


class KeptRun(LocalRun):
    """A case of kept-v1.json: the run is cancelled while an activity runs, which then ends normally."""

    workflow = "matrix.kept"
    CLEANUP = 9

    def __init__(self, *arguments: object, **named: object) -> None:
        super().__init__(*arguments, **named)
        self.settings = {"PREPARED": "1"} if self.case["first"] == "beside" else {}

    def finished_once(self) -> bool:
        return any(event["event_type"] == "ActivityCompleted" and self.activity(event) == "matrix.held" for event in self.events())

    def drive(self) -> list[dict]:
        abandon, shield = self.case["first"] == "abandon", self.case["first"].startswith("shield_") or self.case["first"] == "side_late"
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"first": self.case["first"], "between": self.case.get("between", ""), "then": self.case.get("then", "")}])["run_id"]
        release = self.run_worker()
        if abandon:
            self.wait("the workflow's timer", lambda: self.recorded("TimerScheduled"))
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=self.CLEANUP)
        if shield:
            self.wait("the shield's timer", lambda: self.recorded("TimerScheduled"))
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
            release.touch()
        else:
            self.wait("the activity", self.ran)
        if abandon:
            if self.case.get("killed"):
                os.killpg(self.workers[0].process.pid, signal.SIGKILL)
                self.workers[0].stopped = True
                self.free(self.run_worker(), "kept")
                self.wait("the run to close", self.closed, 30)
                self.wait("the second attempt's result", self.finished_once, self.LEASE + 30)
                return self.events()
            if "late" in self.case:
                asked = next(event["payload"] for event in self.events() if event["event_type"] == "CooperativeCancellationRequested")
                ends = datetime.fromisoformat(asked["cleanup_deadline_at"].replace("Z", "+00:00")).timestamp() + self.case["late"] / 1000
                time.sleep(max(0.0, ends - time.time()))
            else:
                time.sleep(2 * self.CLEANUP)
            self.free(release, "kept")
            # A second attempt would find the release and end at once, but say that it ran.
            time.sleep(self.LEASE / 2)
        elif self.case["first"] == "side_signal":
            self.cp.signal(self.id, "go", [])
            time.sleep(1)
            self.free(release, "kept")
        elif self.case.get("calm"):
            release.touch()
            self.wait("the workflow's timer", lambda: self.recorded("TimerScheduled"))
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
        elif not shield:
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
            time.sleep(1)
            self.free(release, "kept")
        self.wait("the run to close", self.closed, 90)
        return self.events()

    def check(self, events: list[dict]) -> list[str]:
        self.trace = [event["event_type"] for event in events]
        kinds = [event["event_type"] for event in events if self.activity(event) == "matrix.held"]
        between, inside = {"again": ["local again"], "fails": ["local fails"]}.get(self.case.get("between"), []), ["local inside"] * (self.case.get("then") == "inside")
        times = 2 if self.case.get("killed") else 0 if self.case["first"] == "side_late" else 1
        expected = ["local kept"] * times + between + inside
        wrong = [] if self.ran() == expected else [f"these activities ran: {self.ran()}, not {expected}"]
        failed = between.count("local fails")
        if self.case["first"] == "beside":
            expected_kinds = ["ActivityScheduled", "ActivityStarted", "ActivityCancelled"]
            wrong += [] if kinds == expected_kinds else [f"history has {kinds}, not {expected_kinds}"]
            failed, kinds = 0, ["ActivityCompleted"]
        if (kinds.count("ActivityCompleted"), kinds.count("ActivityFailed")) != (min(times, 1) + len(between + inside) - failed, failed):
            wrong.append(f"history doesn't have one result of each activity: {kinds}")
        status = self.cp.describe(self.id).get("status")
        ends = "completed" if self.case["first"] == "side_signal" or self.case["first"] == "left" and "ChildRunStarted" in self.trace else "cancelled"
        if status != ends:
            wrong.append(f"the run is {status}, not {ends}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        return wrong


class AwaitRun(OverlapRun):
    """A case of awaits-v1.json: a step of a scope is awaited outside of it, and the scope and the run are cancelled."""

    workflow = "matrix.await"
    stopped = {"child": "ChildCancellationRequested", "activity": "ActivityCancelled", "timer": "TimerCancelled"}

    def refunds(self, events: list[dict]) -> list[str]:
        return [avro.decode_envelope(e["payload"]["activity"]["arguments"])[0] for e in events
                if e["event_type"] == "ActivityCompleted" and e["payload"].get("activity_type") == "matrix.refund"]

    def check_protected(self, kinds: list[str], events: list[dict]) -> list[str]:
        """The step runs to its end. Then the run's cancellation arrives, if there was one."""
        alone, order, status = self.case["order"] == "alone", self.refunds(events), self.cp.describe(self.id).get("status")
        wrong = [] if "ChildRunCompleted" in kinds and "ChildCancellationRequested" not in kinds else ["the step in the shield was stopped"]
        if order != ([] if alone else ["run"]):
            wrong.append(f"these cleanups ran: {order}")
        if status != ("completed" if alone else "cancelled"):
            wrong.append(f"the run is {status}")
        for worker in self.workers:
            worker.stop()
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]

    def check_cleanup(self, kinds: list[str], events: list[dict]) -> list[str]:
        """The cancellation was there before the step began. So the workflow waits for its end, and gets its result."""
        ended = {"child": "ChildRunCompleted", "timer": "TimerFired"}[self.case["step"]]
        wrong, status = [] if ended in kinds else ["the step of the cleanup was stopped"], self.cp.describe(self.id).get("status")
        if kinds.count("CancellationScopeDelivered") != 1:
            wrong.append(f"history has {kinds.count('CancellationScopeDelivered')} deliveries, not 1")
        if order := self.refunds(events):
            wrong.append(f"the workflow got a cancellation at the step, and these cleanups ran: {order}")
        if status != "completed":
            wrong.append(f"the run is {status}, not completed")
        for worker in self.workers:
            worker.stop()
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]

    def drive(self) -> list[dict]:
        case = self.case
        prepare = self.proxy.gate(r"/workflow-tasks/[^/]+/cancellation-scopes/prepare$", closed=case["order"] == "prepare")
        # The run can only be cancelled between the two requests, and a worker only be killed there, if the second one waits.
        deliver = self.proxy.gate(r"/workflow-tasks/[^/]+/cancellation-scopes/deliver$", closed=case["order"] == "prepared" or bool(case.get("takeover")))
        # After the delivery, the worker is killed before it can schedule the first cleanup.
        complete = self.proxy.gate(r"/workflow-tasks/[^/]+/complete$", closed=False)
        # Another worker gets a killed worker's task after 60 seconds.
        time_left = {"cleanup_timeout_seconds": 300} if case.get("takeover") else {}
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"step": case["step"], "order": case["order"], "within": case.get("within", ""), "seconds": case.get("seconds", 600), "idle": f"{self.queue}-idle"}])["run_id"]
        worker = self.start_worker(0)
        # The step is still open: it's the loser of a race that is over, or a child that has started. Python can only start a step in a race.
        raced = case["step"] != "child" or self.options.sdk == "python"
        self.wait("the step", lambda: self.recorded("SelectionResolved" if raced else "ChildRunStarted"))
        if case["order"] == "run_first":
            self.wait("the shield", lambda: any(event["event_type"] == "TimerScheduled" and event["payload"].get("delay_seconds") == 4 for event in self.events()))
            self.cp.cancel(self.id, REASON, **time_left)
        if case.get("within") != "cleanup" and "shield" not in case.get("within", ""):
            self.cancel("second" if case.get("within") == "outer" else "first")
        prepared = lambda: self.recorded("CancellationScopeDeliveryPrepared")  # noqa: E731
        if case["order"] == "prepare":
            self.before_its_end("the worker's request to prepare", lambda: self.held(prepare))
            self.cp.cancel(self.id, REASON, **time_left)
            self.proxy.set(prepare, False)
        elif case["order"] == "prepared":
            self.before_its_end("the prepared delivery", prepared)
            self.cp.cancel(self.id, REASON, **time_left)
        elif case["order"] == "delivered":
            if case.get("takeover"):
                self.before_its_end("the worker's request to deliver", lambda: self.held(deliver))
                self.proxy.set(complete, True)
            self.proxy.set(deliver, False)
            self.before_its_end("the scope's delivery", lambda: self.recorded("CancellationScopeDelivered"))
            self.cp.cancel(self.id, REASON, **time_left)
        if case.get("takeover"):
            self.before_its_end("the prepared delivery", prepared)
            RefundRun.kill(worker)
        self.proxy.set(complete, False)
        self.proxy.set(deliver, False)
        if case.get("takeover"):
            self.start_worker(0)
        if "seconds" not in case:
            self.wait("the scope's delivery", lambda: self.recorded("CancellationScopeDelivered") or self.closed(), 90)
        self.wait("the run to close", self.closed, 150)
        return self.events()

    def check(self, events: list[dict]) -> list[str]:
        wrong, kinds = [], [event["event_type"] for event in events]
        self.trace = kinds
        if self.case.get("within") in ("in_shield", "run_shield"):
            return self.check_protected(kinds, events)
        if self.case.get("within") == "cleanup":
            return self.check_cleanup(kinds, events)
        within = self.case.get("within")
        alone = self.case["order"] == "alone"
        first = self.case["order"] == "run_first" and not within or alone
        deliveries = [kind for kind in kinds if kind in ("CancellationScopeDelivered", "CooperativeCancellationDelivered")]
        expected = ["CancellationScopeDelivered", "CooperativeCancellationDelivered"]
        # The scope that the workflow waits in gets the run's cancellation too, sometimes with the same delivery.
        if within in ("outer", "beside", "outer_shield") and deliveries == [expected[0], *expected]:
            deliveries = expected
        # After `run_first`, the workflow ends at once, and the run's own cancellation may come too late for it.
        if deliveries != expected[:1 if alone else 2] and not (first and deliveries == expected[:1]):
            wrong.append(f"history has the deliveries {deliveries}, not {expected}")
        if self.stopped[self.case["step"]] not in kinds:
            wrong.append("the step was never stopped")
        order = self.refunds(events)
        cleanups = ["step"] if first else ["step", "run"]
        if order != cleanups:
            wrong.append(f"these cleanups ran: {order}, not {cleanups}")
        status, ended = self.cp.describe(self.id).get("status"), "completed" if deliveries == expected[:1] else "cancelled"
        if status != ended:
            wrong.append(f"the run is {status}, not {ended}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        return wrong


def waits_for_code(sdk: str, case: dict) -> bool:
    """Whether the SDK refuses this case's cancellation of a loser, and the run then waits for corrected code.

    The other SDKs still raise an ordinary error. They change with their next versions (durable-workflow/.github#1045).
    """
    return sdk in ("python", "typescript") and case.get("by") in ("handle", "uncaught") and case["members"][case["cancels"]]["kind"] in ("child", "group", "signal")


class LoserRun(Run):
    """A case of losers-v1.json: the workflow cancels one member of a race that has been decided."""

    workflow = "matrix.losers"

    def drive(self) -> list[dict]:
        argument = {name: self.case[name] for name in ("members", "cancels", "by", "open", "leaves") if name in self.case} | {"idle": f"{self.queue}-idle"}
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [argument])["run_id"]
        self.start_worker(0)
        if self.case["by"] == "run":
            count = sum(len(member.get("group", [0])) for member in self.case["members"] if member["kind"] in ("child", "group"))
            self.wait("the children", lambda: [e["event_type"] for e in self.events()].count("ChildRunStarted") == count)
            if "wins" in self.case:
                self.wait("the race", lambda: any(e["event_type"] == "SelectionResolved" for e in self.events()))
            time.sleep(1)  # the workflow goes on to the loser
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
        if waits_for_code(self.options.sdk, self.case):
            self.wait("two failed tasks", lambda: self.closed() or sum(bool(re.search("workflow-tasks/[^/]+/fail 200$", line)) for line in self.proxy.log) >= 2, 40)
            self.reason = str((self.cp.t.get(f"/workflows/{self.id}/debug")[1].get("latest_workflow_task_failure") or {}).get("message"))
            self.workers[0].stop(35)
            self.excused = len(self.workers[0].output)  # its failed tasks are what the case is about
            self.settings = {"CORRECTED": "1"}
            self.start_worker(0)
        # A run that stands still has no error: the Server refuses the task's commands, and the task is repeated.
        self.wait("the run to close", self.closed, 40)
        return self.events()

    def replays_whole(self) -> list[str]:
        return replays_whole(self.cp, self.options.worker, self.queue, self.id, self.run_id, self.settings)

    def errors(self) -> list[str]:
        # PHP logs also the error with which the workflow's own code ends a run.
        lines = [line for line in super().errors() if not re.search(r"worker\.handler_failed (late$|cancel\(\) )", line)]
        # A refused call is an error in the worker's log, too.
        return [line for line in lines if line not in self.workers[0].output] if waits_for_code(self.options.sdk, self.case) else lines

    def children_stopped(self) -> bool:
        started = [e["payload"] for e in self.events() if e["event_type"] == "ChildRunStarted"]
        ends = [self.cp.history(child["child_workflow_instance_id"], child["child_workflow_run_id"])[-1]["event_type"] for child in started]
        if self.case["by"] == "failed_group":  # the first member has failed
            return ends == ["WorkflowFailed", "WorkflowCancelled"] if self.case["open"] == "child" else self.recorded("ActivityCancelled")
        return all(end == "WorkflowCancelled" for end in ends)

    def check(self, events: list[dict]) -> list[str]:
        case, wrong = self.case, []
        self.trace = kinds = [event["event_type"] for event in events]
        shown, kind = self.cp.describe(self.id), case["members"][case["cancels"]]["kind"] if "members" in case else "group"
        stays = kind in ("child", "group", "signal") or kind == "condition" and self.options.sdk == "go"
        if waits_for_code(self.options.sdk, case):
            if (shown.get("status"), shown.get("output")) != ("completed", f"{case['wins']} corrected"):
                wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not completed by the corrected code")
            if "cancel" not in self.reason.lower():
                wrong.append(f"the Server has another reason why the run waits than the refused call: {self.reason}")
        elif case["by"] == "uncaught":
            if shown.get("status") != "failed" or "cancel" not in str(events[-1]["payload"].get("message")).lower():
                wrong.append(f"the run is {shown.get('status')} with {events[-1]['payload']}, not failed with the refused call")
        elif case["by"] == "failed_group":
            if (shown.get("status"), shown.get("output")) != ("completed", "stopped"):
                wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not completed")
            after = max((i for i, kind in enumerate(kinds) if kind == "ActivityScheduled"), default=0)
            if not {"ActivityCancelled", "ChildCancellationRequested"} & set(kinds[:after]):
                wrong.append("the open member wasn't stopped before the next activity")
        elif case["by"] == "run":
            if shown.get("status") != "cancelled":
                wrong.append(f"the run is {shown.get('status')}, not cancelled")
        elif (shown.get("status"), shown.get("output")) != ("completed", said := f"{case['wins']} {'refused' if stays and case['by'] == 'handle' else 'taken'}"):
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not completed with {said!r}")
        if kinds.count("ActivityCompleted") != (case["by"] != "run" and (case["by"] != "uncaught" or waits_for_code(self.options.sdk, case))):
            wrong.append(f"the activity after the race completed {kinds.count('ActivityCompleted')} times")
        try:
            if case["by"] in ("scope", "scope_awaited", "run", "failed_group"):
                self.wait("the children to stop", self.children_stopped, 15)
        except Failed:
            wrong.append("a member goes on although its scope or its run was cancelled")
        for worker in self.workers:
            worker.stop()
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        return wrong


class NestedRun(StartRun):
    """A case of nested-v1.json: a step is awaited in a scope inside the one that it was started in, and a cancellation comes."""

    workflow = "matrix.nested"

    def drive(self) -> list[dict]:
        case, ends = self.case, self.case["ends"]
        argument = {"start": case["start"], "open": "child" if case["open"] == "child" else "activity", "cancels": ends not in ("run", "scope", "asked"),
                    "seconds": 600, "idle": f"{self.queue}-idle", "then": case.get("then", ""), "shield": case.get("shield", False)}
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [argument])["run_id"]
        task = self.proxy.gate_task(r"/workflow-tasks/poll$")
        self.proxy.set(task, False)
        self.start_worker(self.case["cache"])
        if ends in ("run", "scope"):
            idle = self.idle()
            self.wait("the scope around the wait", lambda: [event["event_type"] for event in self.events()].count("CancellationScopeOpened") == (2 if case["start"] == "outer" else 1))
            if case["open"] == "running":
                self.wait("the open activity", lambda: idle.poll_activity())
            time.sleep(1)  # the workflow goes on to the step
            if ends == "run":
                self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
            else:
                self.cp.update(self.id, "cancel", [self.dialect.get("update", "outer")], wait_for="accepted")
        elif ends in ("behind", "asked"):
            self.end_the_inner_step()
        elif ends != "never":
            self.end_the_step(task)
        # A run that stands still has no error. With a client's cancellation, the Server would end it after its cleanup time.
        self.wait("the run to close", self.closed, 20)
        return self.events()

    def idle(self) -> RawWorker:
        idle = RawWorker(self.cp.t, f"{self.queue}-idle", f"{self.queue}-idle", [], ["matrix.step"], capabilities=["cooperative_cancellation", "activity_cancellation_acknowledgement"])
        idle.register()
        return idle

    def end_the_inner_step(self) -> None:
        asked, idle = self.case["ends"] == "asked", self.idle()
        prepare = self.proxy.gate(ROUTES["prepare"])
        step = self.wait("the inner activity or the delivery", lambda: idle.poll_activity() or self.held(prepare))
        early = step is True  # the worker prepares the delivery before it starts the activity
        if early:
            self.proxy.set(prepare, False)
            step = self.wait("the inner activity", lambda: idle.poll_activity())
        if asked:
            self.cp.update(self.id, "cancel", [self.dialect.get("update", "outer")], wait_for="accepted")
        deadline = time.monotonic() + 3
        while not early and time.monotonic() < deadline and not self.held(prepare):
            time.sleep(0.02)
        idle.complete_activity(step, "done")
        self.proxy.set(prepare, False)

    def end_the_step(self, task) -> None:
        idle = self.idle()
        step = self.wait("the open activity", lambda: idle.poll_activity())
        prepare = self.proxy.gate(ROUTES["prepare"])
        self.proxy.set(task, True)
        self.wait("the task that cancels", lambda: self.held(task))
        self.proxy.set(task, False)
        while self.held(task):
            time.sleep(0.0005)
        self.proxy.set(task, True)
        self.wait("the scope's request", lambda: self.recorded("CancellationScopeRequested"))
        self.wait("the delivery or the next task", lambda: self.held(prepare) or self.held(task))
        gate = task
        if self.held(prepare):  # the task that requested the cancellation also delivers it
            self.proxy.set(task, False)
            gate = prepare
        elif self.case["ends"] == "after":
            gate = self.proxy.gate(r"/workflow-tasks/[^/]+/(complete|fail|cancellation-scopes/\w+|local-activities/\w+)$")
            self.proxy.set(task, False)
            self.wait("the task's first request", lambda: self.held(gate))
        idle.complete_activity(step, "done")
        self.proxy.set(gate, False)
        self.proxy.set(prepare, False)

    def check(self, events: list[dict]) -> list[str]:
        ends, wrong = self.case["ends"], []
        self.trace = kinds = [event["event_type"] for event in events]
        shown = self.cp.describe(self.id)
        if ends == "run":
            if shown.get("status") != "cancelled" or "CooperativeCancellationDelivered" not in kinds:
                wrong.append(f"the run is {shown.get('status')}, and its cancellation was delivered {kinds.count('CooperativeCancellationDelivered')} times")
        else:
            stopped, then = [["stopped", "cancelled"]], self.case.get("then")
            if ends in ("before", "after"):
                stopped.append(["ended", "left"])  # the step's own end can come first
            if then == "inner":  # the workflow catches both outcomes and awaits another activity
                said = [[how, f"inner {'done' if self.case['shield'] else 'cancelled'}", "left"] for how, _ in stopped]
            else:
                said = [["inner done", "behind cancelled", "left"]] if then else stopped
            if shown.get("status") != "completed" or shown.get("output") not in said:
                wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not completed with one of {said}")
        done = 1 + (ends in ("before", "after"))
        stops = kinds.count("ActivityCancelled") + ("ChildCancellationRequested" in kinds)
        # The Server stops an open activity when the run completes, which is after the workflow's own last one.
        if ends == "scope" and {"ActivityCancelled", "ChildCancellationRequested"} & set(kinds[:kinds.index("ActivityCompleted")] if "ActivityCompleted" in kinds else kinds):
            wrong.append("the step was stopped, although it belongs to the workflow")
        if ends != "scope" and not self.case.get("then") and (kinds.count("ActivityCompleted") != done or stops != 2 - done):
            wrong.append(f"{kinds.count('ActivityCompleted')} activities completed and {stops} steps were cancelled, not {done} and {2 - done}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(f"the worker logged {line[:300]}" for line in self.errors()[:1])
        return wrong


class OutsideRun(AwaitRun):
    """A case of outside-v1.json: a step is awaited in a cancelled or shielded scope that it wasn't started in."""

    workflow = "matrix.outside"

    def sleeps(self, seconds: int) -> bool:
        return any(event["event_type"] == "TimerScheduled" and event["payload"].get("delay_seconds") == seconds for event in self.events())

    def drive(self) -> list[dict]:
        case = self.case
        before = case["ends"] == "before"
        prepare = self.proxy.gate(ROUTES["prepare"], closed=before)
        argument = {name: case[name] for name in ("step", "from", "by", "within")} | {"run": "cleanup" if case["run"] == "again" else case["run"], "seconds": 4 if before else 14}
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [argument])["run_id"]
        self.start_worker(case.get("cache", 0))
        if case["run"] in ("cleanup", "again"):
            self.wait("the workflow's wait", lambda: self.sleeps(600))
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
        if case["run"] in ("again", "held", "first", "shielded"):
            self.wait("the wait before the scope", lambda: self.sleeps(3))
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
        if case["by"] == "update":
            self.wait("the scope", lambda: self.recorded("CancellationScopeOpened"))
            time.sleep(1)  # the workflow goes on to the step
            self.cancel("outer")
        if before:
            self.wait("the worker's request to prepare", lambda: self.held(prepare) or self.closed())
            self.wait("the step's end", lambda: self.recorded("ChildRunCompleted"))
            self.proxy.set(prepare, False)
        self.wait("the run to close", self.closed, 40)
        return self.events()

    def check(self, events: list[dict]) -> list[str]:
        case, wrong = self.case, []
        self.trace = kinds = [event["event_type"] for event in events]
        # The workflow's last activity has as its argument what the awaits gave. A cancelled run has no result.
        noted = [avro.decode_envelope(e["payload"]["activity"]["arguments"])[0] for e in events if e["event_type"] == "ActivityCompleted"]
        gave = [(note["label"] if isinstance(note, dict) else note).split(",") for note in noted if note not in ("work", "first")]
        if gave != [case["gives"]]:
            wrong.append(f"the awaits gave {gave}, not {case['gives']}")
        status, ended = self.cp.describe(self.id).get("status"), "cancelled" if case["run"] else "completed"
        if status != ended:
            wrong.append(f"the run is {status}, not {ended}")
        # A scope around the step asks the child to stop, too, but only after the await.
        if case["from"] != "scope" and case["by"] != "around" and ("ChildCancellationRequested" in kinds) != (case["run"] == "first"):
            wrong.append("only a cancellation of the run may stop the step")
        for worker in self.workers:
            worker.stop()
        wrong.extend(failed_tasks(self))
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]


def failed_tasks(run: Run) -> list[str]:
    """No task fails in these cases. A run can go on after one, but it waits for that, and the worker logs an error."""
    return [f"the worker failed a workflow task: {failure}" for failure in run.proxy.failures]


class CheckpointRun(StartRun):
    """A case of checkpoints-v1.json: one task records twice from the same step."""

    workflow = "matrix.checkpoints"
    disturbed = 0

    def drive(self) -> list[dict]:
        self.release.touch()  # the local activity ends at once
        complete = self.proxy.gate(r"/workflow-tasks/[^/]+/complete$", closed=False)
        # A worker records the local activity with a checkpoint, or reports it alone if the Server admitted it.
        checkpoint, outcome = r"/(cancellation-scopes/checkpoint|local-activities/[^/]+/outcome)$", b'"outcome"'
        self.loss = None
        if lost := self.case.get("lost"):
            what, route = lost.split(":")
            self.loss = self.proxy.lose(checkpoint, what, holding=outcome) if route == "checkpoint" else self.proxy.lose({"history": r"/history$", "open": ROUTES["open"]}[route], what, holding=outcome, after=re.compile(checkpoint))
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{key: self.case[key] for key in ("by", "step", "then")} | {"idle": f"{self.queue}-idle", "wrong": self.case.get("wrong", "type"), "early": self.case.get("early", False)}])["run_id"]
        if self.case["by"] == "refused":
            return self.correct_the_code()
        if self.case["by"] == "undeclared":
            return self.declare_the_signal()
        value, by = self.dialect.get("update", "hello"), self.case["by"]
        self.start_worker(self.case["cache"], **({"after": "1"} if by == "corrected" else {}))
        # The Server takes no update before the workflow's first task.
        self.wait("the workflow's first wait", lambda: self.recorded({"own": "TimerScheduled", "update": "TimerScheduled", "signal": "ConditionWaitOpened", "group": "ConditionWaitOpened", "killed": "ConditionWaitOpened", "held": "TimerScheduled", "asked": "TimerScheduled", "both": "TimerScheduled", "each": "TimerScheduled", "corrected": "TimerScheduled"}[by]))
        if by in ("asked", "both", "each", "corrected"):
            return self.ask(value)
        if by == "killed":
            return self.kill_after_checkpoint(value)
        if "busy" in self.case:
            # With these, the history has more than one page.
            for _ in range(12):
                self.cp.signal(self.id, "go", self.dialect.get("input", []))
            self.proxy.between_pages = self.disturb
        if by == "held":
            self.wait("both timers", lambda: self.recorded("TimerScheduled", 2))
            poll = self.proxy.gate(r"/workflow-tasks/poll$")
            self.wait("the end of both timers", lambda: self.recorded("TimerFired", 2))
            self.proxy.set(poll, False)
            self.wait("the run to close", self.closed, 30)
            return self.events()
        self.proxy.set(complete, True)
        if by != "own":
            self.cp.update(self.id, "cancel", [value], wait_for="accepted")
        self.wait("the task that cancels the scope", lambda: self.held(complete))
        if by in ("own", "update"):
            self.cp.update(self.id, "note", [value], wait_for="accepted")
        else:
            self.cp.signal(self.id, "go", self.dialect.get("input", []))
        self.proxy.set(complete, False)
        # After a lost request, a task can wait for the end of its lease of 60 seconds.
        self.wait("the run to close", self.closed, 120 if self.loss else 20)
        return self.events()

    def disturb(self) -> None:
        """An event arrives between two pages of a history that the worker reads again."""
        self.disturbed += 1
        self.cp.signal(self.id, "go", self.dialect.get("input", []))

    def ask(self, value: object) -> list[dict]:
        by = self.case["by"]
        opening = self.proxy.gate(ROUTES["open"], closed=by == "corrected")
        if by != "both":
            # While the first update's task goes on, the timer ends and the second update arrives. The next task has both.
            complete = self.proxy.gate(r"/workflow-tasks/[^/]+/complete$")
            self.cp.update(self.id, "note", [value], wait_for="accepted")
            self.wait("the first update's task", lambda: self.held(complete))
            second = [lambda: self.cp.update(self.id, "cancel" if by == "each" else "note", [value], wait_for="accepted"), lambda: self.wait("the end of the timer", lambda: self.recorded("TimerFired"))]
            for happens in reversed(second) if self.case.get("late") else second:
                happens()
            self.proxy.set(complete, False)
        else:
            self.cp.update(self.id, "cancel", [value], wait_for="accepted")
        if by == "corrected":
            self.wait("the request to open the next scope", lambda: self.held(opening))
            RefundRun.kill(self.workers[0])
            self.proxy.set(opening, False)
            self.start_worker(0)
        self.wait("the run to close", self.closed, 120 if by == "corrected" else 20)
        return self.events()

    def correct_the_code(self) -> list[dict]:
        for name, kind in (("MatrixCount", "int"), ("MatrixNote", "string")):
            try:
                self.cp.t.post("/search-attributes", {"name": name, "type": kind})
            except ProtocolError as error:
                if "exists" not in str(error):
                    raise
        self.start_worker(0, after=REFUSED_NAME)
        self.excused = 4  # its refused tasks are what the case is about
        self.wait("the Server's fourth refusal", lambda: len(self.refused_at()) >= 4, 60)
        self.attention = self.cp.describe(self.id).get("task_attention") or {}
        RefundRun.kill(self.workers[0])
        self.start_worker(0)
        self.wait("the run to close", self.closed, 120)
        return self.events()

    def declare_the_signal(self) -> list[dict]:
        self.start_worker(0, after="1")
        self.excused = 100  # its failed tasks are what the case is about
        self.wait("the second failed task", lambda: len(self.proxy.failures) >= 2, 60)
        RefundRun.kill(self.workers[0])
        self.start_worker(0)

        def taken() -> bool:
            """The Server refuses the signal until the new worker has declared it."""
            try:
                self.cp.signal(self.id, "release", self.dialect.get("input", []))
            except ProtocolError as error:
                if "unknown_signal" not in str(error):
                    raise
                return False
            return True
        self.wait("the declaration", taken)
        self.wait("the run to close", self.closed, 120)
        return self.events()

    def refused_at(self) -> list[float]:
        # Not a 409: that worker asks once more in the same attempt, after the Server has taken the task back.
        return [float(line.split()[0]) for line in self.proxy.log if re.search(r"/(checkpoint|checkpoint-group|prepare) 422$", line)]

    def kill_after_checkpoint(self, value: object) -> list[dict]:
        opening = self.proxy.gate(ROUTES["open"])
        self.cp.signal(self.id, "go", self.dialect.get("input", []))
        self.wait("the request to open the scope", lambda: self.held(opening))
        RefundRun.kill(self.workers[0])
        self.proxy.set(opening, False)
        self.cp.update(self.id, "note", [value], wait_for="accepted")
        self.start_worker(0)
        # The next worker gets the task when the lease of 60 seconds is over.
        self.wait("the run to close", self.closed, 120)
        return self.events()

    def check(self, events: list[dict]) -> list[str]:
        self.trace = kinds = [event["event_type"] for event in events]
        shown, wrong, by = self.cp.describe(self.id), [], self.case["by"]
        if by == "held":
            started = [self.activity(event) for event in events if event["event_type"] == "ActivityScheduled"]
            if shown.get("status") != "completed" or len(started) != 1 + (self.case["then"] == "group"):
                wrong.append(f"the run is {shown.get('status')} after {len(started)} activities")
            for worker in self.workers:
                worker.stop()
            return wrong + failed_tasks(self) + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]
        said = [*(["met"] if by == "signal" else []), *(["cancelled"] if by not in ("killed", "refused", "undeclared", "asked", "each", "corrected") else []), self.case["step"], "inner"]
        if shown.get("status") != "completed" or shown.get("output") != said:
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not completed with {said}")
        ran = [line for worker in self.workers for line in worker.output if line.startswith("local ")]
        if sorted(ran) != {"local": ["local once"], "mixed": ["local once"], "locals": ["local again", "local once"]}.get(self.case["step"], []):
            wrong.append(f"these local activities ran: {ran}")
        updates = {"own": 1, "update": 2, "signal": 1, "group": 1, "killed": 1, "refused": 0, "undeclared": 0, "asked": 2, "both": 1, "each": 2, "corrected": 2}[by]
        met = (by in ("signal", "group", "killed")) + (self.case["step"] == "condition")
        counts = {"UpdateCompleted": updates, "ConditionWaitSatisfied": met}
        if by == "undeclared":  # in PHP, the workflow waits for a signal with a condition
            del counts["ConditionWaitSatisfied"]
        if by not in ("asked", "both", "each", "corrected"):  # there, the languages deliver it differently
            counts["CancellationScopeDelivered"] = by not in ("killed", "refused", "undeclared")
        for kind, count in counts.items():
            # Whether the group's own condition is recorded before the scope's cancellation ends the group differs between the languages.
            if kinds.count(kind) not in ((count - 1, count) if by == "group" and kind == "ConditionWaitSatisfied" else (count,)):
                wrong.append(f"history has {kinds.count(kind)} of {kind}, not {int(count)}")
        for worker in self.workers:
            worker.stop()
        if by == "undeclared":
            return wrong + [f"a failed task doesn't name the signal: {failure}" for failure in self.proxy.failures if "release" not in failure]
        if by == "refused":
            times = self.refused_at()[:4]
            pauses = [round(after - before, 1) for before, after in zip(times, times[1:])]
            # Whoever looks at the run has to see what to correct.
            told = {"type": ("MatrixCount", "int"), "length": ("MatrixNote", "2048"), "name": ("Matrix.Count", "letter")}[self.case.get("wrong", "type")]
            if missing := [word for word in told if word not in str(self.attention.get("message"))]:
                wrong.append(f"task_attention doesn't say {missing}: {self.attention}")
            # Nothing changes until somebody corrects the code, so the Server mustn't ask at the same pace forever.
            return wrong + [f"the pauses between the attempts don't grow: {pauses}"] * (not all(after > before for before, after in zip(pauses, pauses[1:])))
        if "busy" in self.case and not self.disturbed:
            wrong.append("the worker read no second page in the middle of a task")
        if self.loss:
            return wrong + ["nothing was lost"] * (not self.loss["seen"])
        wrong.extend(failed_tasks(self))
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]


class LayerRun(StartRun):
    """A case of layers-v1.json: a cancelled scope cleans up, and then the scope around it is cancelled."""

    workflow = "matrix.layers"

    def drive(self) -> list[dict]:
        case, still = self.case, self.case["cleanup"] == "open" or "shape" in self.case
        self.settings = {"PREPARED": "1"}
        for label in ("before", "fails", "middle", "outer", "after", *(() if still else ("1",)), *(() if case["cleanup"] == "group" else ("2",))):
            self.release.with_name(f"{self.release.name}-{label}").touch()
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{key: case[key] for key in ("by", "cleanup", "waits")} | {"guard": case.get("guard", False), "shape": case.get("shape", "")}])["run_id"]
        if self.refusal():
            self.excused = 2  # its refused tasks are what the case is about
        self.start_worker(case["cache"])
        if self.refusal():
            self.wait("the second refusal", lambda: len(self.refused()) >= 2)
            return self.events()
        if still:
            self.wait("the local activity of the cleanup", lambda: "local 1" in self.ran())
        if case["by"] == "client":
            # The outer scope sleeps once the inner one is through with its cleanup.
            self.wait("the outer scope's wait", lambda: still or self.sleeps() or self.ends_group())
            self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
            time.sleep(2)  # a worker that stops the activity has the time to do so
        for label in ("1", "2"):
            self.release.with_name(f"{self.release.name}-{label}").touch()
        self.wait("the run to close", self.closed, 30)
        return self.events()

    def ends_group(self) -> None:
        """Lets the second local activity of a group end once it runs, so after the first one. No scope goes on before that."""
        if "local 2" in self.ran():
            self.release.with_name(f"{self.release.name}-2").touch()

    def refusal(self) -> str | None:
        """The error with which this SDK refuses the case's steps, before it sends anything."""
        return self.case.get("refused", {}).get(self.options.sdk)

    def refused(self) -> list[str]:
        return [line for worker in self.workers for line in worker.output if "task failed" in line and self.refusal() in line]

    def replays_whole(self) -> list[str]:
        return [] if self.refusal() else super().replays_whole()

    def sleeps(self) -> bool:
        """The scopes are open, and the last step is the wait after them. A guard is no scope of its own."""
        kinds = [event["event_type"] for event in self.events()]
        return kinds.count("CancellationScopeOpened") == (3 if self.case["cleanup"] == "deep" else 2) + (0 if self.case.get("guard") else 2 if self.case["cleanup"] == "deep" else 1) and kinds[-1] == "TimerScheduled"

    def ran(self) -> list[str]:
        return [line for worker in self.workers for line in worker.output if line.startswith("local ")]

    def check(self, events: list[dict]) -> list[str]:
        self.trace = [event["event_type"] for event in events]
        if self.refusal():
            others = [line for line in self.errors() if self.refusal() not in line]
            ran = [] if self.ran() == ["local before"] and self.trace.count("ActivityScheduled") == 1 else [f"a refused step ran: {self.ran()}, {self.trace}"]
            return ran + [f"the worker logged {line[:300]}" for line in others[:1]]
        shown, wrong, cleanup, by = self.cp.describe(self.id), [], self.case["cleanup"], self.case["by"]
        first = {"two": ["1", "2"], "group": ["1", "2"], "fails": ["failed"]}.get(cleanup, ["1"])
        middle = ["inner", "middle"] if cleanup == "deep" else []
        said = ["before", *first, *middle, "cancelled", "outer", "after"]
        if by == "client" and shown.get("status") != "cancelled" or by != "client" and (shown.get("status") != "completed" or shown.get("output") != said):
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not {'cancelled' if by == 'client' else f'completed with {said}'}")
        expected = sorted(f"local {'fails' if label == 'failed' else label}" for label in said if label not in ("inner", "cancelled") and not (label == "1" and cleanup == "activity"))
        if "shape" in self.case:
            expected = sorted(f"local {label}" for label in ("before", *first, "after"))
        elif self.options.sdk in ("python", "rust", "typescript"):
            expected = ["local after", "local before"]
        if sorted(self.ran()) != expected:
            wrong.append(f"these local activities ran: {self.ran()}, not {expected}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(failed_tasks(self))
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]


class ConflictRun(StartRun):
    """A case of conflicts-v1.json: something changes between a worker's reading of the history and its answer."""

    workflow = "matrix.conflicts"

    def drive(self) -> list[dict]:
        how = self.case["how"]
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"idle": f"{self.queue}-idle"} | {key: self.case[key] for key in ("how", "race", "true") if key in self.case}])["run_id"]
        if how == "ready":
            self.cp.signal(self.id, "go", self.dialect.get("input", []))
            self.cp.signal(self.id, "arrive", self.dialect.get("input", []))
        self.start_worker(self.case["cache"])
        if how.startswith("late"):
            self.wait("the condition", lambda: self.recorded("ConditionWaitOpened"))
            self.cp.signal(self.id, *(("arrive", []) if how == "late_behind" else ("go", self.dialect.get("input", []))))
            self.wait("the local activity", self.ran)
            time.sleep(6)
            self.released_at = time.time()
            self.release.touch()
        elif how == "answered":
            self.answer_meanwhile()
        elif how == "lost_wait":
            self.wait("the race", lambda: self.recorded("SignalWaitOpened"))
            for name in ("arrive", "arrive", "other"):
                self.cp.signal(self.id, name, [])
                time.sleep(1)
        self.wait("the run to close", self.closed, 30)
        return self.events()

    def answer_meanwhile(self) -> None:
        idle, value = f"{self.queue}-idle", self.dialect.get("update", "hello")
        slow = RawWorker(self.cp.t, idle, idle, [], ["matrix.step"], capabilities=["cooperative_cancellation", "activity_cancellation_acknowledgement"])
        slow.register()
        activity = self.wait("the activity in the scope", lambda: slow.poll_activity())
        self.cp.update(self.id, "cancel", [value], wait_for="accepted")
        self.wait("the prepared delivery", lambda: self.recorded("CancellationScopeDeliveryPrepared"))
        self.cp.update(self.id, "note", [value], wait_for="accepted")
        time.sleep(3)
        request = next(event["payload"]["request_id"] for event in self.events() if event["event_type"] == "CancellationScopeRequested")
        slow.acknowledge_activity_cancellation(activity, request)

    def ran(self) -> list[str]:
        return [line for worker in self.workers for line in worker.output if line.startswith("local ")]

    def check(self, events: list[dict]) -> list[str]:
        self.trace = [event["event_type"] for event in events]
        shown, wrong, how = self.cp.describe(self.id), [], self.case["how"]
        said = {"answered": ["cancelled", "after"], "decided": ["went on" if self.case.get("true") else "cancelled", "after"], "lost_wait": ["inner", "cancelled", "after"], "late_behind": ["once", "child", "after"],
                "ready": ["cancelled", *["activity"] * (self.options.sdk != "go"), "condition", "signal", "cancelled", "after"]}.get(how, ["met", "once", "after"])
        if shown.get("status") != "completed" or shown.get("output") != said:
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not completed with {said}")
        if self.trace.count("UpdateCompleted") != 2 * (how == "answered"):
            wrong.append(f"history has {self.trace.count('UpdateCompleted')} answers to updates")
        # A worker that was lost before the activity could end takes it along, so the next one runs it again.
        lost = [line for worker in self.workers for line in itertools.takewhile(lambda line: line != "== the new worker", worker.output)]
        cut_off = how.startswith("late") and self.killed_at is not None and self.killed_at < self.released_at and "local once" in lost
        if self.ran() != ["local once"] * (how.startswith("late") + cut_off):
            wrong.append(f"these local activities ran: {self.ran()}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(failed_tasks(self))
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]


class StepsRun(ConflictRun):
    """A case of steps.py: steps stand before a local activity or the opening of a scope in the same task."""

    workflow = "matrix.steps"

    def drive(self) -> list[dict]:
        if "loser" in self.case:
            return self.await_the_loser()
        if "order" in self.case:
            return self.signal_after_the_step()
        if "failed" in self.case:
            return self.cancel_after_the_failure()
        case, late = self.case, self.case["wakes"] != "timer"
        opening = self.proxy.gate(ROUTES["open"], closed=False)
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{key: case[key] for key in ("steps", "wakes", "against", "next")} | {"idle": f"{self.queue}-idle"}])["run_id"]
        self.start_worker(case["cache"])
        if late:
            self.wait("the condition", lambda: self.recorded("ConditionWaitOpened"))
            self.proxy.set(opening, True)
            if case["wakes"] == "signal":
                self.cp.signal(self.id, "go", self.dialect.get("input", []))
            else:
                self.cp.update(self.id, "cancel", [self.dialect.get("update", "scope" if "scope_cancel" in case["steps"] else "nothing")], wait_for="accepted")
            self.wait("the step that the task records before", self.ran if case["next"] == "local" else lambda: self.held(opening))
            self.wait("the end of the other side", self.other_side_is_over)
        self.release.touch()
        self.proxy.set(opening, False)
        self.wait("the run to close", self.closed, 30)
        return self.events()

    def await_the_loser(self) -> list[dict]:
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{key: self.case[key] for key in ("loser", "cancels")}])["run_id"]
        self.start_worker(self.case["cache"])
        if self.case["loser"] == "signal":
            self.wait("the race", lambda: self.recorded("SignalWaitOpened", 2))
            self.cp.signal(self.id, "go", self.dialect.get("input", []))
        if self.case["cancels"] != "own":
            self.wait("the end of the race", lambda: self.recorded("SelectionResolved"))
            time.sleep(1)  # some SDKs give the loser up with the race, and then the workflow goes on
            if self.case["cancels"] == "update":
                self.cp.update(self.id, "cancel", ["scope"], wait_for="accepted")
            else:
                self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
        self.wait("the run to close", self.closed, 30)
        return self.events()

    def signal_after_the_step(self) -> list[dict]:
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"order": self.case["order"]}])["run_id"]
        self.start_worker(self.case["cache"])
        self.wait("the step", lambda: self.recorded(self.options.document["steps"][self.case["order"]]["records"]))
        time.sleep(1)  # the workflow has gone on
        self.cp.signal(self.id, "go", self.dialect.get("input", []))
        self.wait("the run to close", self.closed, 30)
        return self.events()

    def cancel_after_the_failure(self) -> list[dict]:
        failure, polls = self.proxy.gate(r"/activity-tasks/[^/]+/fail$", closed=True), self.proxy.gate(POLL, closed=False)
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"failed": self.case["failed"], "idle": f"{self.queue}-idle"}])["run_id"]
        self.start_worker(self.case["cache"])
        self.wait("the failure", lambda: self.held(failure))
        if self.case["failed"] == "local":  # the worker is busy with its task
            self.wait("the local activity", self.ran)
        else:
            self.proxy.set(polls, True)
            self.drained(polls)
        self.proxy.set(failure, False)
        self.wait("the failed member", lambda: self.recorded("ActivityFailed"))
        self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
        self.proxy.set(polls, False)
        if self.case["failed"] == "local":
            self.renewal(15)
        self.release.touch()
        self.wait("the run to close", self.closed, 40)
        return self.events()

    def check_the_failure(self, events: list[dict]) -> list[str]:
        shown, wrong = self.cp.describe(self.id), []
        if shown.get("status") != "cancelled":
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not cancelled")
        scheduled = {event["payload"]["activity_execution_id"]: event["payload"]["activity_type"] for event in events if event["event_type"] == "ActivityScheduled"}
        done = [scheduled[event["payload"]["activity_execution_id"]] for event in events if event["event_type"] == "ActivityCompleted"]
        if done != ["matrix.cleanup"]:
            wrong.append(f"these activities completed: {done}, not only the cleanup")
        if self.ran() != ["local open"] * (self.case["failed"] == "local"):
            wrong.append(f"these local activities ran: {self.ran()}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(failed_tasks(self))
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]

    def check_the_order(self) -> list[str]:
        shown, wrong = self.cp.describe(self.id), []
        # A worker that replays may see the signal earlier. But every later replay has to see it there too, which run_case checks.
        if shown.get("status") != "completed" or shown.get("output") not in (["0"], ["1"]):
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(failed_tasks(self))
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]

    def check_the_loser(self, kinds: list[str]) -> list[str]:
        shown, wrong, ends = self.cp.describe(self.id), [], "cancelled" if self.case["cancels"] == "client" else "completed"
        if shown.get("status") != ends or ends == "completed" and shown.get("output") != ["go", "stopped", "after"]:
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not {ends}")
        if kinds.count("ActivityCompleted") not in ((1,) if ends == "completed" else (0, 1)) or ends == "completed" and kinds.count("CancellationScopeRequested") != 1:
            wrong.append(f"a step is missing or came twice: {kinds}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(failed_tasks(self))
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]

    def other_side_is_over(self) -> bool:
        if self.case["against"] == "limit":
            opened = next(event for event in self.events() if event["event_type"] == "ConditionWaitOpened")
            return time.time() > datetime.fromisoformat(opened["timestamp"]).timestamp() + 3.5
        child = next(event["payload"] for event in self.events() if event["event_type"] == "ChildRunStarted" and event["payload"]["child_workflow_type"] == "matrix.sleeper")
        return self.cp.history(child["child_workflow_instance_id"], child["child_workflow_run_id"])[-1]["event_type"] == "WorkflowCompleted"

    def check(self, events: list[dict]) -> list[str]:
        self.trace = kinds = [event["event_type"] for event in events]
        if "loser" in self.case:
            return self.check_the_loser(kinds)
        if "order" in self.case:
            return self.check_the_order()
        if "failed" in self.case:
            return self.check_the_failure(events)
        case, shown, wrong, records = self.case, self.cp.describe(self.id), [], self.options.document["steps"]
        steps, last = case["steps"], {"local": "once", "scope": "inner"}[case["next"]]
        said = [*(["met"] if case["wakes"] != "timer" else []), *steps, last, "after"]
        if shown.get("status") != "completed" or shown.get("output") != said:
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not completed with {said}")
        if self.ran() != ["local once"] * (case["next"] == "local"):
            wrong.append(f"these local activities ran: {self.ran()}")
        due = Counter(records[step]["records"] for step in steps)
        for once in ("scope_cancel", "loser_cancel"):  # a second request changes nothing
            due[records[once]["records"]] = int(once in steps)
        due["ActivityCompleted"] += 2  # the last two steps
        due["TimerFired"] += 2 + (case["wakes"] == "timer")  # the two races, and the timer that wakes the workflow
        due["UpdateCompleted"] = int(case["wakes"] == "update")
        due["ChildRunCompleted"] += case["against"] == "child"
        for kind in sorted({*due, *(entry["records"] for entry in records.values())}):
            if kinds.count(kind) != due[kind]:
                wrong.append(f"history has {kinds.count(kind)} {kind}, not {due[kind]}")
        for worker in self.workers:
            worker.stop()
        wrong.extend(failed_tasks(self))
        return wrong + [f"the worker logged {line[:300]}" for line in self.errors()[:1]]


class UnwritableRun(LocalRun):
    """A case of unwritable-v1.json: a value that no payload can hold."""

    workflow = "matrix.unwritable"

    def drive(self) -> list[dict]:
        self.settings = {"FAULT": self.case["kind"]}
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"place": self.case["place"], "catches": self.case["catches"], "local": self.case.get("local", False)}])["run_id"]
        self.run_worker()
        if self.case["place"] in ("activity", "heartbeat", "local_heartbeat", "failure", "local_failure"):  # nothing to correct in the workflow
            self.wait("the run to close", self.closed, 60)
            return self.events()
        self.wait("two failed tasks", lambda: self.closed() or self.refused() >= 2, 60)
        self.early = [event["event_type"] for event in self.events()]
        if self.closed() or self.early[-1] != "TimerFired":
            raise Failed(f"history goes on after the timer: {self.early[-4:]}")
        self.workers[0].stop(35)
        self.excused = len(self.workers[0].output)  # its failed tasks are what the case is about
        self.settings = {}
        self.run_worker()
        self.wait("the run to close", self.closed, 60)
        return self.events()

    def check(self, events: list[dict]) -> list[str]:
        self.trace = kinds = [event["event_type"] for event in events]
        for worker in self.workers:
            worker.stop(35)
        status, wrong = self.cp.describe(self.id).get("status"), []
        place, catches = self.case["place"], self.case["catches"]
        expected = "failed" if place in ("activity", "heartbeat", "local_heartbeat") and not catches else "completed"
        if status != expected:
            wrong.append(f"the run is {status}, not {expected}")
        fails = expected == "failed" or place in ("activity", "failure", "local_failure")
        retries = place == "heartbeat" and catches
        if (kinds.count("ActivityFailed"), kinds.count("ActivityRetryScheduled")) != (int(fails), int(retries)):
            wrong.append(f"the activity should {'fail once' if fails else 'not fail'}, after {int(retries)} retries")
        beats = [line for line in self.proxy.log if re.search("activity-tasks/[^/]+/heartbeat ", line)]
        if self.case["kind"] == "huge":  # an SDK may leave its size to the Server
            beats = [line for line in beats if not line.endswith(" 413")]
        if place.endswith("failure"):
            failure = next((event["payload"] for event in events if event["event_type"] == "ActivityFailed"), {})
            if failure.get("exception_type") != "matrix.broken":
                wrong.append(f"the failure's type is {failure.get('exception_type')}")
            # A local activity's failure has no details in every SDK.
            if place == "failure" and bool(failure.get("exception", {}).get("details")) != (self.case["kind"] == "thirty"):
                wrong.append(f"only details that a payload can hold belong to the failure, not {str(failure.get('exception', {}).get('details'))[:200]}")
        if place == "activity":
            types = [event["payload"].get("exception_type") for event in events if event["event_type"] == "ActivityFailed"]
            if types != ["ActivityResultTooLarge" if self.case["kind"] == "huge" else "ActivityCodecError"]:
                wrong.append(f"the activity's failures have the types {types}")
        ran = sum("the activity caught" in line for worker in self.workers for line in worker.output)
        if place == "local_heartbeat" and ran != 1:
            wrong.append(f"the local activity ran {ran} times")
        if place == "heartbeat" and (len(beats) != 1 or not beats[0].endswith(" 200")):
            wrong.append(f"only the heartbeat with good details should be sent: {beats}")
        ran = [sum("the local activity ran" in line for line in worker.output) for worker in self.workers]
        if self.case.get("local") and ran != [0, 1]:  # it can't be recorded before the value is corrected
            wrong.append(f"the local activity ran {ran[0]} times before the value was corrected, and {ran[1:]} times after")
        steps = [self.activity(event) for event in events if event["event_type"] == "ActivityScheduled"]
        after = 1 if expected == "completed" and place != "result" else 0
        if steps.count("matrix.step") != after + (place == "argument"):
            wrong.append(f"these activities ran: {steps}")
        kind = {"side_effect": "SideEffectRecorded", "signal": "ExternalSignalRequested", "child": "ChildWorkflowScheduled", "memo": "MemoUpserted"}.get(place)
        if kind and kinds.count(kind) != 1:
            wrong.append(f"history has {kinds.count(kind)} of {kind}, not one")
        return wrong


class MisreadRun(LocalRun):
    """A case of misread-v1.json: the worker can't read a recorded value, and the workflow catches that."""

    workflow = "matrix.misread"
    exact = 9007199254740993  # 2^53 + 1

    def drive(self) -> list[dict]:
        reads = self.case["reads"]
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"reads": reads}])["run_id"]
        if reads == "update":  # a worker that reads the value right has answered it
            self.settings = {"READS": "right"}
            self.run_worker()
            self.wait("the condition", lambda: self.recorded("ConditionWaitOpened"))
            self.cp.update(self.id, "number", [{"value": self.exact} if self.options.sdk == "go" else self.exact], wait_for="completed")
            self.workers[-1].stop(35)
            self.cp.signal(self.id, "go", self.dialect.get("input", []))
        elif reads == "stored":  # the worker that stored the value may still know it
            result = self.proxy.gate(r"/activity-tasks/[^/]+/complete$")
            self.run_worker()
            self.wait("the activity", lambda: self.held(result))
            polls = self.proxy.gate(r"/workflow-tasks/poll$")
            self.drained(polls)
            self.proxy.set(result, False)
            self.wait("the result", lambda: self.recorded("ActivityCompleted"))
            self.workers[-1].stop(35)
            self.proxy.set(polls, False)
        self.settings, self.proxy.storage_lies = {"READS": "wrong"}, reads == "stored"
        self.excused = 1000  # its failed tasks are what the case is about
        self.run_worker()
        self.wait("the first failed task", lambda: self.closed() or self.proxy.failures, 60)
        self.early = self.events()
        self.wait("the fourth failed task", lambda: self.closed() or len(self.proxy.failures) >= 4, 60)
        self.attention, self.later = self.cp.describe(self.id).get("task_attention") or {}, self.events()
        self.tries = [float(line.split()[0]) for line in self.proxy.log if re.search(r" workflow-tasks/[^/]+/fail 200$", line)]
        self.workers[-1].stop(35)
        self.settings, self.proxy.storage_lies = {"READS": "right"}, False
        self.run_worker()
        self.wait("the run to close", self.closed, 120)
        return self.events()

    def replays_whole(self) -> list[str]:
        """An offline replay reads no values from the storage."""
        return [] if self.case["reads"] == "stored" else super().replays_whole()

    def check(self, events: list[dict]) -> list[str]:
        self.trace = [event["event_type"] for event in events]
        for worker in self.workers:
            worker.stop(35)
        shown, wrong, reads = self.cp.describe(self.id), [], self.case["reads"]
        expected = "5000" if reads == "stored" else str(self.exact)
        if (shown.get("status"), shown.get("output")) != ("completed", expected):
            wrong.append(f"the run is {shown.get('status')} with {shown.get('output')!r}, not completed with {expected!r}")
        if [event["event_type"] for event in self.later] != [event["event_type"] for event in self.early]:
            wrong.append(f"the history went on while the tasks failed: {[event['event_type'] for event in self.later[len(self.early):]]}")
        ran = [self.activity(event) for event in events if event["event_type"] == "ActivityScheduled"]
        if ran != {"activity": ["matrix.number"], "stored": ["matrix.text"]}.get(reads, []):
            wrong.append(f"these activities ran: {ran}")
        counts = self.trace.count("ChildWorkflowScheduled"), self.trace.count("UpdateCompleted")
        if counts != (int(reads == "child"), int(reads == "update")):
            wrong.append(f"history has {counts[0]} child workflows and {counts[1]} answered updates")
        pauses = [round(after - before, 1) for before, after in zip(self.tries, self.tries[1:])][:3]
        if len(pauses) < 3 or not all(after > before for before, after in zip(pauses, pauses[1:])):
            wrong.append(f"the pauses between the attempts don't grow: {pauses}")
        # Each SDK has its own words, and all of them name the place in the history or the activity.
        if not self.attention.get("message") or reads != "stored" and (self.attention.get("reason") != "workflow_replay_blocked" or not re.search(r"sequence \d|matrix\.number", self.attention["message"])):
            wrong.append(f"the run doesn't say what is wrong with it: {self.attention}")
        return wrong


STEP = {"local": True, "step": "activity", "within": "", "takes": 0, "bytes": 0, "beats": 0, "ticks": 0, "fails": False, "calls": 0, "retry": None}


class ReportRun(LocalRun):
    """A case of reports-v1.json or stored-v1.json: activities whose reports or arguments are large."""

    workflow = "matrix.reports"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        plan = [step for step in self.case["plan"] for _ in range(step.get("times", 1))]
        self.case = self.case | {"plan": [{key: value for key, value in step.items() if key != "times"} for step in plan]}
        self.reason = self.case.get("refuses", {}).get(self.options.sdk)
        if self.reason:  # the SDK refuses the last step, so what comes before it has run, and the run stays open
            self.case = self.case | {"fails_task": True, "ends": ["done"] * (len(plan) - 1)}

    def drive(self) -> list[dict]:
        self.proxy.storage_away = "away" in self.case
        self.run_id = self.cp.start(self.workflow, self.id, self.queue, [{"plan": [STEP | step for step in self.case["plan"]], "waits": 3 if "update" in self.case else 0, "returns": self.case.get("returns", 0), "beside": self.case.get("beside", 0), "text": ""}])["run_id"]
        recorded = self.proxy.gate(r"/workflow-tasks/.*checkpoint", closed=True) if "arrives" in self.case else None
        self.run_worker()
        if recorded:  # it reaches the Server while the worker records what ran, and before that is in history
            self.wait("a checkpoint", lambda: recorded.waiting, 60)
            if self.case["arrives"] == "update":
                self.cp.update(self.id, "answer", [STEP | {"bytes": self.case["update"]}], wait_for="accepted", expect=(200, 202))
            else:
                self.cp.cancel(self.id, REASON, cleanup_timeout_seconds=CLEANUP_SECONDS)
            self.proxy.set(recorded, False)
        elif "update" in self.case:  # the task after the timer answers it, and runs the local activity
            self.wait("the first task", lambda: "TimerScheduled" in [event["event_type"] for event in self.events()], 30)
            self.workers[0].stop(35)
            self.cp.update(self.id, "answer", [STEP | {"bytes": self.case["update"]}], wait_for="accepted", expect=(200, 202))
            self.wait("the timer", lambda: "TimerFired" in [event["event_type"] for event in self.events()], 30)
            self.run_worker()
        if "restarts" in self.case:
            done = self.case["restarts"]
            self.wait(f"{done} activities", lambda: sum(event["event_type"] == "ActivityCompleted" for event in self.events()) >= done, 90)
            self.workers[0].stop(35)
            self.run_worker()
        if "fails_task" in self.case:
            self.wait("a failed task", lambda: self.closed() or self.refused(), 60)
            for worker in self.workers:
                worker.stop(35)
                self.excused = len(worker.output)
            return self.events()
        if (away := self.case.get("away")) not in (None, True):
            replaced = self.case.get("replaced", 0)
            time.sleep(away - replaced)
            if replaced:
                self.kill(self.workers[0])
                self.run_worker()
                time.sleep(replaced)
            self.proxy.storage_away = False
        self.wait("the run to close", self.closed, 90)
        if "query" in self.case:
            self.told = self.cp.query(self.id, "told", [STEP | {"bytes": self.case["query"]}], expect=(200, 409, 413, 422, 500))
        return self.events()

    def replays_whole(self) -> list[str]:
        """An offline replay reads no values from the storage, no run with an open task, and at most 64 MB."""
        return [] if self.options.suite == "stored" or "fails_task" in self.case or sum(step.get("calls", 1) for step in self.case["plan"]) > 10 else super().replays_whole()

    def check(self, events: list[dict]) -> list[str]:
        self.trace = [event["event_type"] for event in events]
        for worker in self.workers:
            worker.stop(35)
        status, wrong = self.cp.describe(self.id).get("status"), []
        expected = "cancelled" if self.case.get("arrives") == "cancel" else None if "fails_task" in self.case else "completed"
        if status != expected if expected else status in CLOSED:
            wrong.append(f"the run is {status}")
        if "update" in self.case:
            answers = [event["payload"] for event in events if event["event_type"] == "UpdateCompleted"]
            refused = ["UpdateResultTooLarge" in str(answer) and "bytes" in str(answer) for answer in answers]
            if refused != ["answers" not in self.case]:
                wrong.append(f"the update should {'be answered' if 'answers' in self.case else 'fail as UpdateResultTooLarge, with the size and the limit'}: {str(answers)[:400]}")
        if "query" in self.case:
            size = len(avro.decode_envelope(self.told[1]["result_envelope"])) if self.told[0] == 200 else None
            if size != self.case["query"] if "answers" in self.case else size is not None or "bytes" not in str(self.told):
                wrong.append(f"the query should {'be answered' if 'answers' in self.case else 'fail with the size and the limit'}: {str(self.told)[:400]}")
        ends = [event["payload"].get("exception_type") if event["event_type"] == "ActivityFailed" else "done" for event in events if event["event_type"] in ("ActivityCompleted", "ActivityFailed")]
        if "beside" in self.case:  # the activity that won the race against the timer
            ends = ends[1:]
        expected = self.case["ends"]
        if isinstance(expected, dict):
            expected = expected.get(self.options.sdk, expected["default"])
        if isinstance(expected, str):  # all of them end so
            expected = [expected] * sum(step.get("calls", 1) for step in self.case["plan"] if "step" not in step)
        if ends != expected:
            wrong.append(f"the activities ended with {ends}, not {expected}")
        ran = [line.split()[2] for worker in self.workers for line in worker.output if line.startswith("report activity ")]
        if (reason := self.case.get("refused")) is not None:
            refused = [why for why in self.proxy.conflicts if reason in why]
            self.proxy.conflicts = [why for why in self.proxy.conflicts if reason not in why]
            if not refused or reason not in str(self.proxy.failures):
                wrong.append(f"the task should fail because the Server answers {reason}: {self.proxy.failures[:2]}")
        if (limit := self.case.get("limit")) is not None and str(limit) not in str(self.proxy.failures):
            wrong.append(f"the failed task should name the limit {limit}: {self.proxy.failures[:2]}")
        if self.reason:
            if not self.proxy.failures or any(self.reason not in str(failure) for failure in self.proxy.failures):
                wrong.append(f"the task should fail with {self.reason}: {self.proxy.failures[:2]}")
            if (scheduled := self.trace.count("ActivityScheduled")) != len(expected):
                wrong.append(f"history has {scheduled} activities, not {len(expected)}")
        activities = [str(number) for number, step in enumerate(self.case["plan"]) if "step" not in step for _ in range(step.get("calls", 1))]
        if ran != activities[:len(expected)]:
            wrong.append(f"these activities ran: {ran}")
        return wrong


SUITES = {"awaits": AwaitRun, "cases": Run, "checkpoints": CheckpointRun, "children": ChildrenRun, "conflicts": ConflictRun, "overlaps": OverlapRun, "cleanups": CleanupRun, "exits": ExitRun, "handles": HandleRun, "kept": KeptRun, "layers": LayerRun, "locals": LocalRun, "losers": LoserRun, "misread": MisreadRun, "nested": NestedRun, "outside": OutsideRun, "races": RaceRun, "refunds": RefundRun, "reports": ReportRun, "starts": StartRun, "steps": StepsRun, "stored": ReportRun, "unwritable": UnwritableRun, "together": TogetherRun}


def wrong_end(run: Run, events: list[dict]) -> list[str]:
    """A cancelled run says when its cleanup failed, with the error, and only then."""
    end = next((event["payload"] for event in events if event["event_type"] == "WorkflowCancelled"), None)
    if end is None:
        return []
    if isinstance(run, ExitRun):  # exits-v1.json says for each case and language how the cleanup ends
        outcome = run.case["expected"].get("outcome")
        outcome = outcome.get(run.options.sdk, outcome["default"]) if isinstance(outcome, dict) else outcome
        says = "failed" if end.get("closed_reason") == "cleanup_failed" else "completed"
        return [] if says == outcome else [f"the cleanup should end as {outcome}, and history says {end.get('message')!r}"]
    if run.case.get("ends") == "wrapped":
        return []  # whether an error around the cancellation is another error differs between the languages
    failure = (end.get("cancellation_cleanup") or {}).get("failure")
    failed = run.case.get("cleanup") in FAILED_CLEANUPS or getattr(run, "ends", None) == "own_error"
    if not failed and run.case.get("ends") != "replaced":
        return [f"the history of a clean end says {end.get('message')!r}"] if failure or end.get("closed_reason") == "cleanup_failed" else []
    wrong = []
    if end.get("closed_reason") != "cleanup_failed" or end["cancellation_cleanup"].get("outcome") != "failed":
        wrong.append(f"the cleanup failed, and history says {end.get('closed_reason')} and {end.get('cancellation_cleanup')}")
    if failed:
        if REFUSAL not in str((failure or {}).get("message")) or REFUSAL not in str(end.get("message")):
            wrong.append(f"the failure of the cleanup is {failure}, and the message {end.get('message')!r}")
        if run.case["cleanup"] == "refused" and failure and failure.get("activity_type") != "matrix.refuse":
            wrong.append(f"the failure of the cleanup doesn't name its activity: {failure}")
        shown = run.cp.describe(run.id)
        reason = shown.get("stop_reason") if run.case.get("through_parent") else None if run.case["cleanup"] == "without_reason" else REASON
        if shown.get("closed_reason") != "cleanup_failed" or REFUSAL not in str(shown.get("cleanup_failure")) or shown.get("stop_reason") != reason:
            wrong.append(f"the run shows {[shown.get(name) for name in ('closed_reason', 'stop_reason', 'cleanup_failure')]}")
    return wrong


def reason_lost(events: list[dict]) -> list[str]:
    """The end of a cancelled run has to name the reason that the caller gave."""
    asked = [e["payload"].get("reason") for e in events if e["event_type"] == "CooperativeCancellationRequested"]
    ends = [e["payload"].get("reason") for e in events if e["event_type"] == "WorkflowCancelled"]
    return [f"the run was cancelled with the reason {REASON!r}, and its end says {end!r}"
            for end in ends if REASON in asked and end != REASON]


def run_case(options, case: dict) -> dict:
    started = time.monotonic()
    result = {"id": case["id"], "events": [], "trace": []}
    run = SUITES[options.suite](options, case)
    getattr(options, "attach", lambda _run: None)(run)
    try:
        run.lost, run.trace = True, []
        events = run.drive()
        result["wrong"] = run.check(events) + reason_lost(events) + wrong_end(run, events) or run.replays_whole()
        result["trace"] = run.trace
        if isinstance(run, ExitRun):
            result.update(shown=run.result)
        if not run.lost:
            result["note"] = f"nothing to lose: {case['lost']}"
    except (Failed, ProtocolError, OSError) as error:
        result["wrong"] = [str(error)[:400]]
        try:
            result["debug"] = run.cp.t.get(f"/workflows/{run.id}/debug")[1].get("latest_workflow_task_failure")
            result["status"] = run.cp.describe(run.id).get("status")
            events = run.events()
        except (ProtocolError, OSError):
            events = []
        try:
            run.cp.terminate(run.id)
        except (ProtocolError, OSError):
            pass
    finally:
        run.close()
    # Without its connections, a run says nothing about the SDK.
    result["broken"] = run.proxy.broken[:3]
    result["conflicts"] = run.proxy.conflicts
    lost = bool(run.proxy.losses) or len(run.workers) > 1 or any(getattr(worker, "replaced", False) for worker in run.workers)
    # An activity that had to stop can still report its end, and its attempt is over then.
    stopped = lost or any(event["event_type"] in ("ActivityCancelled", "ActivityTimedOut") for event in events)
    for refusal in run.proxy.conflicts:
        if case.get("away") not in (None, True) and refusal == "workflow-tasks/*/fail: lease_expired":
            continue  # The storage was away longer than a lease. A last try just before its end leaves no time to report.
        result["wrong"] += [f"the Server refused {why}" for why in unexplained([refusal], stopped if refusal.startswith("activity-tasks/") else lost)]
    result["wrong"] += [f"the proxy lost a connection, so this run doesn't count: {why[:300]}" for why in result["broken"]]
    result["events"] = [event["event_type"] + (f":{Run.activity(event)}" if Run.activity(event) else "") for event in events]
    if result["wrong"]:
        result["worker"] = [line for worker in run.workers for line in worker.output if line != "ready"][-6:]
        result["requests"] = run.proxy.log[-40:]
    result["seconds"] = round(time.monotonic() - started, 1)
    result["notes"] = getattr(run, "notes", {})
    return result


def matches(entry: dict, case: dict) -> bool:
    return all(case.get(key) in values for key, values in entry["where"].items())


def explains(entry: dict, case: dict, result: dict) -> bool:
    """Whether a listed failure is what went wrong. It also has to look like its issue, and end like it: the case can fail for another reason too."""
    if not result["wrong"] or result.get("broken") or not matches(entry, case):
        return False
    last, worker = result["events"][-1] if result.get("events") else "", result.get("worker", [])
    said = " ".join([*result["wrong"], *worker, json.dumps(result.get("debug"))])
    if "logged" in entry and not (entry["logged"] in worker and set(result["wrong"]) <= set(entry["says"])):
        return False
    return any(code in said for code in entry["says"]) and last in entry.get("ends", [last])


def fixed(failing: list[dict], results: list[dict]) -> list[str]:
    """The listed issues that no case shows any more. An entry with `sometimes` says why its fault doesn't show in every run."""
    return [entry["issue"] for entry in failing if not entry.get("sometimes") and not any(entry["issue"] in result["known"] for result in results)]


def external_storage(options, enabled: bool) -> None:
    """Switches the external payload storage of the namespace on or off."""
    body = {"driver": "local", "enabled": enabled, "threshold_bytes": 1024}
    Transport(options.server, options.token).request("PUT", "/namespaces/default/external-storage", body, expect=(200,))


def main() -> int:
    end_workers_when_stopped()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default=os.environ.get("DW_SERVER_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--token", default=os.environ.get("DW_AUTH_TOKEN", ""))
    parser.add_argument("--worker", type=shlex.split, required=True, help="the command that starts the SDK's worker")
    parser.add_argument("--sdk", required=True, help="the SDK's name in known-failures.json")
    parser.add_argument("--case", action="append", help="run only cases whose ID contains this (repeatable)")
    parser.add_argument("--suite", choices=sorted(SUITES), default="cases", help="the cases of cases.py, cleanups.py, exits.py or steps.py, or those of the JSON file with that name")
    parser.add_argument("--workers", choices=("uncached", "cached", "replaced"), default="uncached", help="for cleanups: a worker that replays every task, that keeps runs in memory, or that is replaced during the cleanup")
    parser.add_argument("--ends", choices=("returns", "own_error"), help="for cleanups: return a result after the cleanup, or raise another error")
    parser.add_argument("--small", action="store_true", help="run the small set")
    parser.add_argument("--parallel", type=int, default=8)
    parser.add_argument("--poll-seconds", type=float, default=2, help="how long the worker's polls last")
    parser.add_argument("--report", type=Path)
    options = parser.parse_args()
    document = json.loads((HERE / f"{options.suite}-v1.json").read_text())
    cases = [case for case in document["cases"] if options.sdk in case.get("only", [options.sdk]) and options.sdk not in case.get("except", [])]
    complete = len(cases)
    options.document, options.no_shield = document, document.get("no_shield", [])
    if options.small:
        cases = [case for case in cases if case["id"] in document["small_set"]]
    if options.case:
        cases = [case for case in cases if any(part in case["id"] for part in options.case)]
    known = json.loads((HERE / "known-failures.json").read_text())
    if options.suite != "cases":
        failing, refused = [*known.get(options.suite, {}).get("server", []), *known.get(options.suite, {}).get(options.sdk, [])], []
    else:
        failing, refused = known["server"], known["refused"].get(options.sdk, [])
    results = []
    if options.suite in ("misread", "stored"):
        external_storage(options, True)
        atexit.register(external_storage, options, False)
    with ThreadPoolExecutor(options.parallel) as pool:
        for result in pool.map(lambda case: run_case(options, case), cases):
            results.append(result)
            case = next(case for case in cases if case["id"] == result["id"])
            refusals = [entry for entry in refused if matches(entry, case)]
            if refusals:
                said = [entry["reason"] for entry in refusals if any(entry["says"] in line for line in result.get("worker", []))]
                result["refused"] = said
                result["wrong"] = [] if said else [f"not refused, although {refusals[0]['reason']}"]
            result["known"] = [entry["issue"] for entry in failing if explains(entry, case, result)]
            if result["wrong"] and not result["known"]:
                print(f"FAIL {result['id']} ({result['seconds']} s)", flush=True)
                for line in result["wrong"]:
                    print(f"     {line}", flush=True)
    bad = sum(bool(result["wrong"]) and not result["known"] for result in results)
    listed = sum(bool(result["known"]) for result in results)
    print(f"{len(results) - bad - listed} of {len(results)} cases passed, {listed} failed as known, {sum('refused' in r for r in results)} of the passed ones are refused on purpose")
    if len(cases) == complete:
        for issue in fixed(failing, results):
            bad += is_mistake(options.sdk, f"every case of {issue} in the suite {options.suite}")
    if options.report:
        options.report.write_text(json.dumps(results, indent=1) + "\n")
    return 1 if bad or not results else 0


if __name__ == "__main__":
    raise SystemExit(main())
