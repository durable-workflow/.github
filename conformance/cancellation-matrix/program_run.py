"""Runs the random programs of programs.py with several workers of one SDK, which it stops, kills and freezes.

    python3 program_run.py --sdk python --worker "python workers/python/worker.py" --server URL --token TOKEN \\
        --programs 1:30 --report build/programs.json

For --seconds it disturbs the workers and cancels runs and scopes as the programs say. Then healthy workers finish the runs.
The report has all that was seen. program_check.py looks for faults in it, also later and on its own.
Give the Server short leases, such as DW_WORKFLOW_TASK_TIMEOUT=10 and DW_ACTIVITY_TASK_TIMEOUT=8.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "raw-protocol")]

import program_check  # noqa: E402
import programs  # noqa: E402
from proxy import Proxy  # noqa: E402
from rawproto.client import ControlPlane  # noqa: E402
from rawproto.http import ProtocolError, Transport  # noqa: E402
from run import CLOSED, Worker, end_workers_when_stopped, replays_whole  # noqa: E402

# More would only wait for a worker, and what a program is about would be over by then.
AT_ONCE = 40
CLEANUP_SECONDS = 600
TASK = re.compile(r"/worker/(workflow|activity)-tasks/([^/]+)/(.+)$")
FIELDS = ("workflow_task_attempt", "activity_attempt_id", "attempt_number", "workflow_id", "run_id")


class Process(Worker):
    """One worker behind a proxy of its own, which writes down what the worker asks and what the Server answers."""

    def __init__(self, driver: Driver, name: str, shutdown: int):
        self.name, self.driver = name, driver
        self.shutdown = 25 if driver.options.sdk == "rust" else shutdown  # A Rust worker has a fixed time to stop.
        self.calls: list[dict] = []
        self.lines: list[tuple[float, str]] = []
        self.lost: list[list[float | None]] = []  # from when until when it was frozen or dead
        self.sent: list[tuple[float, str, str]] = []  # when the worker sent what about which task
        self.beats: dict[str, list[float]] = {}  # when the Server heard from which worker: it registered, or sent a heartbeat of its own
        self.told: float | None = None  # when it was asked to stop
        self.ended: float | None = None
        self.frozen = False
        self.changing = threading.Lock()  # The proxy freezes it from another thread than the one that asks it to stop.
        self.next = time.time() + driver.random.uniform(1, 15)
        self.proxy = Proxy(driver.options.server, *driver.options.also)
        self.proxy.came, self.proxy.before, self.proxy.seen, self.proxy.slow = self.came, self.before, self.seen, driver.slow
        self.proxy.delay = driver.options.delay
        super().__init__(driver.options.worker, self.proxy.url, driver.options.token, driver.queue, driver.options.cache, {"SHUTDOWN": str(self.shutdown)})

    def read(self) -> None:
        with self.process.stdout as lines:
            for line in lines:
                line, now = line.rstrip(), time.time()
                if line == "ready":
                    self.ready.set()
                elif line.startswith("program "):
                    self.lines.append((now, line[8:]))
                    told = json.loads(line[8:])
                    if told["what"] == "start" and (program := next((run["program"] for run in self.driver.runs if run.get("run") == told["run"] and told["id"] in run["program"].get("unready", ())), None)):
                        task = next(call["task"] for call in reversed(self.calls) if call["route"] == "poll" and (
                            call["kind"] == "workflow" and call["run_id"] == told["run"] if told["local"] else call.get("activity_attempt_id") == told["call"]))
                        self.proxy.unready[task] = {"reason": program["says"], "message": program["says"]} if "says" in program else None
                    if told["what"] == "opened":
                        self.driver.opened.setdefault((told["run"], told["scope"]), (now, told.get("name", told["scope"])))
                else:
                    self.output.append(f"{now:.3f} {line}")

    def came(self, path: str) -> None:
        if task := TASK.search(path):
            self.sent.append((time.time(), task[2], task[3]))
        elif path.endswith("/cluster/info"):
            self.sent.append((time.time(), "", "cluster/info"))

    def before(self, path: str) -> None:
        """Two moments that no driver would hit by chance: a worker stops as it asks to begin an activity, or the run is cancelled just as a worker prepares a scope's cancellation."""
        if path.endswith("/admit") and not self.driver.calm and not self.frozen and self in self.driver.slots and random.randrange(100) < 4:
            # The request goes on to the Server. The worker hears of its answer much later, or never.
            if self.freeze():
                self.driver.note("freeze at admit", worker=self.name)
                self.next = time.time() + random.uniform(4, 20)
        if path.endswith("/cancellation-scopes/prepare"):
            task = TASK.search(path)
            workflow = next(call["workflow_id"] for call in reversed(self.calls) if call["task"] == task[2] and call["route"] == "poll")
            # The steps of the others can wait for a cancellation that the driver couldn't send any more.
            program = next((run["program"] for run in self.driver.runs if run["id"] == workflow), {"outside": []})
            if any("run" in act["cancel"] for act in program["outside"]) and random.randrange(100) < program.get("meets", 25):
                self.driver.cancel_run(workflow)

    def lost_with(self, task: dict) -> bool:
        """Whether the worker never hears of this task. A program can ask for that with the task after the one in which a scope was cancelled."""
        run, without = task["run_id"], self.driver.without
        if run in without or not any("gone" in run["program"] for run in self.driver.runs if run["id"] == task["workflow_id"]):
            return False
        if any(event["event_type"] == "CancellationScopeRequested" for event in self.driver.cp.history(task["workflow_id"], run)):
            without.add(run)
        return run in without

    def seen(self, path: str, body: bytes, status: int, answer: bytes, _began: float) -> bytes | None:
        """Writes the request down. Gives another answer if the worker doesn't get this one."""
        kind, _, route = path.partition("/worker/")[2].partition("-tasks/")
        found = json.loads(answer or b"{}") or {}
        if path.endswith(("/worker/heartbeat", "/worker/register")) and status < 300:
            self.beats.setdefault(json.loads(body)["worker_id"], []).append(time.time())
        if route == "poll":
            if task := found.get("task"):
                if kind == "workflow" and self.lost_with(task):
                    self.driver.note("lose a task", worker=self.name, run=task["workflow_id"], task=task["task_id"])
                    # If the worker heard of a lost answer, it would ask for the same task again.
                    return json.dumps(found | {"task": None, "poll_status": "empty"}).encode()
                self.calls.append({"at": time.time(), "kind": kind, "task": task["task_id"], "route": "poll", "status": status} | {key: task[key] for key in FIELDS if key in task})
        elif status >= 400 or route.endswith(("/complete", "/fail")) or found.get("claim_released"):
            call = {"at": time.time(), "kind": kind, "task": route.partition("/")[0], "route": route.partition("/")[2], "status": status}
            sent = json.loads(body or b"{}")
            call |= {key: sent[key] for key in FIELDS if key in sent}
            if status >= 400:
                call["answer"] = {key: value for key, value in found.items() if key not in ("history_events", "server_capabilities")}
            if route.endswith("/fail"):
                call["failure"] = sent.get("failure")
            self.calls.append(call)
        return None

    def signal(self, number: int) -> None:
        try:
            os.killpg(self.process.pid, number)
        except ProcessLookupError:
            pass

    def freeze(self) -> bool:
        with self.changing:
            if self.told is not None:
                return False  # Nothing would thaw it any more.
            self.frozen = True
            self.lost.append([time.time(), None])
            self.signal(signal.SIGSTOP)
        return True

    def thaw(self) -> None:
        self.frozen = False
        self.signal(signal.SIGCONT)
        self.lost[-1][1] = time.time()

    def kill(self) -> None:
        if not self.frozen:
            self.lost.append([time.time(), None])
        self.signal(signal.SIGKILL)

    def tell(self) -> None:
        with self.changing:
            if self.frozen:
                self.thaw()
            self.told = time.time()
            self.process.send_signal(signal.SIGTERM)

    def report(self) -> dict:
        return {"name": self.name, "calls": self.calls, "lines": self.lines, "output": self.output, "broken": self.proxy.broken, "lost": self.lost, "sent": self.sent, "beats": self.beats, "told": self.told,
                "shutdown": self.shutdown, "ended": self.ended, "code": self.process.poll()}


class OwnTime(ControlPlane):
    """A control plane whose histories have the times of this machine, also if the Server's clock is ahead or behind."""

    def __init__(self, server: str, token: str) -> None:
        super().__init__(Transport(server, token))
        seen = []
        for _ in range(25):  # The header has whole seconds, cut off: the largest difference in a good second is the right one.
            with urllib.request.urlopen(f"{server}/api/ready", timeout=10) as answer:
                seen.append(parsedate_to_datetime(answer.headers["Date"]).timestamp() - time.time())
            time.sleep(0.05)
        self.ahead = round(max(seen)) if abs(max(seen)) > 1.5 else 0

    def history(self, workflow_id, run_id):
        return [event | {"timestamp": (datetime.fromisoformat(event["timestamp"]) - timedelta(seconds=self.ahead)).isoformat()} for event in super().history(workflow_id, run_id)]


class Driver:
    def __init__(self, options, chosen: list[dict]):
        self.options, self.random = options, random.Random()
        self.nothing = [{}] if options.sdk == "go" else []  # A Go handler always has an argument.
        self.queue = f"programs-{options.sdk}-{os.getpid()}-{int(time.time())}"
        self.cp = OwnTime(options.server, options.token)
        # When a scope of a run opened, and what the update calls it: its number, or the ID from the Server if the SDK's updates need that.
        self.opened: dict[tuple, tuple] = {}
        self.without: set[str] = set()  # the runs that have lost a task because their program asks for it
        self.left: set[str] = set()  # the runs in which the Server has been away because their program asks for it
        self.did: list[dict] = []
        self.calm = False
        self.slow: str | None = None  # see Proxy.slow
        self.slots: list[Process] = []
        self.leaving: list[Process] = []
        self.gone: list[Process] = []
        self.starting = ThreadPoolExecutor(options.workers)
        self.runs = [{"id": f"{self.queue}-{program['id']}", "program": program, "left": list(program["outside"]), "open": True} for program in chosen]
        self.waiting = list(self.runs)

    def note(self, what: str, **more) -> None:
        self.did.append({"at": time.time(), "what": what, **more})

    def quietly(self, what: str, run: str, request, **more) -> None:
        """A request of the driver. The run can have ended by now."""
        try:
            request()
            self.note(what, run=run, **more)
        except (ProtocolError, OSError) as error:
            self.note(what, run=run, refused=str(error)[:300], **more)

    def cancel_run(self, run: str, cleanup: int = CLEANUP_SECONDS) -> None:
        self.quietly("cancel", run, lambda: self.cp.cancel(run, "outside", cleanup))

    # The workers.

    def new(self, shutdown: int = program_check.SHUTDOWN) -> Process:
        return Process(self, f"w{len(self.slots) + len(self.leaving) + len(self.gone) + 1}-{self.random.randrange(10**6)}", shutdown)

    def replace(self, place: int, *shutdown: int) -> None:
        old = self.slots[place]
        self.leaving.append(old)
        self.slots[place] = self.new(*shutdown)

    def replace_all(self, *shutdown: int) -> None:
        for worker in self.slots:
            worker.tell()
        for place in range(len(self.slots)):
            self.replace(place, *shutdown)

    def disturb(self) -> None:
        for place, worker in enumerate(self.slots):
            if worker.process.poll() is not None:  # by itself: program_check.py counts that as a fault
                self.replace(place)
            if time.time() < worker.next:
                continue
            what = self.random.randrange(100)
            if worker.frozen and what < 75:
                worker.thaw()
                worker.next = time.time() + self.random.uniform(1, 15)
            elif worker.frozen or what < 35:
                self.note("kill", worker=worker.name)
                worker.kill()
                self.replace(place)
            elif what < 55:
                self.note("stop", worker=worker.name)
                worker.tell()
                self.replace(place)
            else:
                self.note("freeze", worker=worker.name)
                worker.freeze()
                worker.next = time.time() + (self.random.uniform(0.5, 6.5) if what < 78 else self.random.uniform(8, 28))

    def collect(self) -> None:
        for worker in [worker for worker in self.leaving if worker.process.poll() is not None]:
            worker.ended = time.time()
            self.leaving.remove(worker)
            self.gone.append(worker)
            worker.proxy.close()

    # The runs.

    def start(self, run: dict) -> None:
        # The ID of a session that several runs use has to be another one each time.
        run["program"] = json.loads(json.dumps(run["program"]).replace('"sid": "', f'"sid": "{run["id"]}.'))
        run["started"], run["run"] = time.time(), self.cp.start("matrix.program", run["id"], self.queue, [run["program"]])["run_id"]

    def more(self) -> bool:
        """Starts as many runs as have room. The ones in which the Server goes away or is slow in the same way run together, and no others do meanwhile."""
        def kind(run: dict) -> tuple:
            return run["program"].get("away"), run["program"].get("slow")
        how, slow = kind(self.waiting[0]) if self.waiting else (None, None)
        running = {kind(run) for run in self.open_runs()}
        if running and (how or slow or running != {(None, None)}):
            return False
        together = next((number for number, run in enumerate(self.waiting) if kind(run) != (how, slow)), len(self.waiting))
        room = min(together, max(0, AT_ONCE - len(self.open_runs())))
        chosen, self.waiting = self.waiting[:room], self.waiting[room:]
        if chosen:
            self.slow = slow
            for worker in self.slots:
                worker.proxy.slow = slow
        if how == "stop":
            self.replace_all(60)
            until = time.time() + 30  # One that is leaving could still get the task, and is never asked to stop again.
            while self.leaving and time.time() < until:
                self.collect()
                time.sleep(0.1)
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(self.start, chosen))
        return bool(chosen)

    def ask(self, run: dict, name, act: dict, target: int) -> None:
        names = [name, *(self.opened[run["run"], other][1] for other in act.get("with", []))]
        # Go has one argument.
        names = [name | {"with": [other["scope"] for other in names[1:]]}] if isinstance(name, dict) else names
        try:
            answer = self.cp.update(run["id"], "cancel", names, wait_for="accepted", timeout=10)[1]
        except ProtocolError as error:
            if "contract_pending" in str(error):  # The Server doesn't know the run's updates before its first workflow task has ended.
                run["left"].append(act | {"ms": act["ms"] + 500})
            raise
        if not act.get("again"):
            run.setdefault("asked", {})[answer["update_id"]] = target

    def ask_again(self, run: dict) -> None:
        """A worker that was killed can have opened a scope that the Server never heard of. Its cancellation failed then, and comes once more."""
        for event in self.cp.history(run["id"], run["run"]) if run.get("asked") else []:
            if event["event_type"] == "UpdateCompleted":
                target = run["asked"].pop(event["payload"]["update_id"], None)
                if target is not None and "exception" in event["payload"]:
                    run["left"].append({"after": target, "ms": 0, "cancel": [target], "again": True})

    def outside(self, run: dict) -> None:
        """Cancels what the program says, once its time has come."""
        for act in list(run["left"]):
            since = self.opened.get((run["run"], act["after"]), [None])[0] if "after" in act else run["started"]
            if since is None or time.time() < since + act["ms"] / 1000:
                continue
            run["left"].remove(act)
            awake = [worker for worker in self.slots if not worker.frozen] if act.get("down") else []
            for worker in awake:
                worker.freeze()
            for target in act["cancel"]:
                if target == "run":
                    self.cancel_run(run["id"], run["program"].get("cleanup", CLEANUP_SECONDS))
                elif target == "nothing":
                    self.quietly("note", run["id"], lambda: self.cp.update(run["id"], "note", self.nothing, wait_for="accepted", timeout=10))
                else:
                    name = self.opened.get((run["run"], target), [0, target])[1]
                    self.quietly("cancel scope", run["id"], lambda name=name, target=target: self.ask(run, name, act, target), scope=target)
            for name in act.get("sends", []):
                self.quietly("signal", run["id"], lambda name=name: self.cp.signal(run["id"], name, self.nothing))
            for worker in awake:
                worker.thaw()

    def leave(self) -> None:
        """The Server goes away for 3 seconds once the activities of all the runs that ask for it have begun, or all workers are asked to stop and others take their places."""
        runs = {run["run"]: run["program"]["away"] for run in self.open_runs() if "away" in run["program"]}
        if not runs or runs.keys() & self.left:
            return
        begun = {told["run"] for worker in self.slots for _, line in list(worker.lines) if (told := json.loads(line))["what"] == "start" and told["id"] == 5}
        if runs.keys() <= begun:
            self.left |= runs.keys()
            time.sleep(1.5)
            how = next(iter(runs.values()))
            self.note("away", how=how)
            if how == "stop":
                self.replace_all()
                return
            for worker in self.slots:
                worker.proxy.leave(how)
            time.sleep(3)
            self.note("back", how=how)
            for worker in self.slots:
                worker.proxy.come_back()

    def open_runs(self) -> list[dict]:
        return [run for run in self.runs if run["open"] and "run" in run]

    def refused(self, run: dict) -> bool:
        """Whether a worker has given back a task of this run with a reason."""
        calls = [call for worker in self.slots for call in list(worker.calls) if call["kind"] == "workflow"]
        tasks = {call["task"] for call in calls if call.get("run_id") == run["run"]}
        return any(call["task"] in tasks and (call.get("failure") or {}).get("type") not in (None, "WorkflowTaskWaitingForHistory") for call in calls)

    def look(self) -> None:
        def one(run: dict) -> None:
            try:
                run["status"] = self.cp.describe(run["id"]).get("status")
            except ConnectionError as error:  # It asks again with the next look.
                self.note("no answer from the Server", run=run["id"], error=repr(error))
                return
            run["open"] = run["status"] not in CLOSED and not (run["program"].get("waits") and self.refused(run))
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(one, self.open_runs()))
        if self.calm:
            for run in self.open_runs():
                self.ask_again(run)

    def goes_on(self, run: dict) -> bool:
        """Whether the run has recorded a step of its own in the last 20 seconds, or a child of it has."""
        history = self.cp.history(run["id"], run["run"])
        for event in reversed(history):
            if datetime.fromisoformat(event["timestamp"]).timestamp() < time.time() - 20:
                return False
            if event["event_type"] not in program_check.NO_PROGRESS | program_check.MESSAGES:
                return True
        return False

    def phase(self, seconds: float, each) -> None:
        """Until all runs have ended or the time is over. It begins anew when `each` has started more of them."""
        until, looked = time.time() + seconds, 0.0
        while time.time() < until and self.open_runs():
            if each():
                until = time.time() + seconds
            for run in self.open_runs():
                self.outside(run)
            self.leave()
            self.collect()
            if time.time() - looked > 2.5:
                self.look()
                looked = time.time()
            time.sleep(0.09)

    def go(self, percent: int) -> None:
        # A run that gets signals faster than its tasks end can't complete.
        runs = [run for run in self.open_runs() if time.time() > run.get("signalled", 0) + (12 if "slow" in run["program"] else 3)]
        if runs and self.random.randrange(100) < percent:
            chosen = self.random.choice(runs)
            chosen["signalled"], run = time.time(), chosen["id"]
            # A signal of Go always has one argument. In PHP, it has the ones that the workflow declares.
            self.quietly("signal", run, lambda: self.cp.signal(run, "go", self.nothing))

    def children(self, history: list[dict]) -> list[dict]:
        found = []
        for event in history:
            if event["event_type"] == "ChildWorkflowScheduled":
                child = {"id": event["payload"]["child_workflow_instance_id"], "run": event["payload"]["child_workflow_run_id"]}
                found.append(child | {"history": self.cp.history(child["id"], child["run"]), "status": self.cp.describe(child["id"], child["run"]).get("status")})
        return found

    def everything(self) -> dict:
        self.slots = list(self.starting.map(lambda _: self.new(), range(self.options.workers)))
        self.more()

        def disturbed() -> None:
            self.disturb()
            self.go(28)

        def healthy() -> bool:
            self.go(60)
            return self.more()
        self.phase(self.options.seconds, disturbed)
        for worker in self.slots:
            if worker.frozen:
                worker.thaw()
        self.note("calm")
        self.calm = True
        print(f"calm, {len(self.open_runs()) + len(self.waiting)} of {len(self.runs)} runs are open", flush=True)
        while self.waiting or self.open_runs():
            self.more()
            self.phase(self.options.rest, healthy)
            # A long program isn't stuck as long as its run records more. No program goes on for 10 minutes.
            until = time.time() + 600
            while time.time() < until and any(self.goes_on(run) for run in self.open_runs()):
                self.phase(10, healthy)
            for run in self.open_runs():
                run["stuck"] = self.cp.history(run["id"], run["run"])
                self.quietly("give up", run["id"], lambda run=run: self.cp.cancel(run["id"], "the time is over", 30))
            self.phase(50, lambda: None)
            if not self.waiting:
                break
        # What runs on after its parent has to end too: nothing but a cancellation ends some of these children.
        until = time.time() + 60
        while True:
            for run in self.runs:
                if "children" not in run or any(child["status"] not in CLOSED for child in run["children"]):
                    run["history"] = self.cp.history(run["id"], run["run"])
                    run["children"] = self.children(run["history"])
            if time.time() > until or all(child["status"] in CLOSED for run in self.runs for child in run["children"]):
                break
            time.sleep(1)
        with ThreadPoolExecutor(4) as pool:
            def replay(run: dict) -> None:
                # The Server itself ends a run that is cancelled before its first workflow task.
                unused = any(event["event_type"] == "CancelRequested" for event in run["history"])
                run["replay"] = [] if run["open"] or unused or run["program"].get("waits") else replays_whole(self.cp, self.options.worker, self.queue, run["id"], run["run"])
            list(pool.map(replay, self.runs))
        for worker in self.slots:
            worker.tell()
        self.leaving += self.slots
        until = time.time() + 40
        while self.leaving and time.time() < until:
            self.collect()
            time.sleep(0.2)
        for worker in self.leaving:
            worker.kill()
        return {"sdk": self.options.sdk, "queue": self.queue, "runs": self.runs, "did": self.did, "clocks": bool(self.options.also), "ahead": self.cp.ahead, "delay": self.options.delay, "workers": [worker.report() for worker in self.gone + self.leaving]}


def add_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--server", default=os.environ.get("DW_SERVER_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--also", action="append", default=[], metavar="URL", help="another Server on the same database, for example with a clock of its own; the workers' requests go to all of them in turn")
    parser.add_argument("--delay", type=float, default=1.5, help="for how many seconds a slow request or answer is under way")
    parser.add_argument("--token", default=os.environ.get("DW_AUTH_TOKEN", ""))
    parser.add_argument("--worker", type=shlex.split, required=True, help="the command that starts the SDK's worker")
    parser.add_argument("--sdk", required=True, choices=tuple(programs.CANNOT))
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--cache", type=int, default=0, help="how many runs each worker keeps in memory")
    parser.add_argument("--seconds", type=float, default=90, help="how long the workers are disturbed")
    parser.add_argument("--rest", type=float, default=180, help="how long healthy workers then have to finish the runs")


def main() -> int:
    end_workers_when_stopped()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_options(parser)
    parser.add_argument("--programs", default="1:30", help="named, FROM:COUNT for random ones, or a file with a JSON list of programs")
    parser.add_argument("--only", default="", help="a regular expression for the IDs")
    parser.add_argument("--report", type=Path, default=Path("programs.json"))
    options = parser.parse_args()
    if options.programs == "named":
        chosen = programs.named(options.sdk)
    elif re.fullmatch(r"\d+:\d+", options.programs):
        first, count = map(int, options.programs.split(":"))
        chosen = [programs.program(first + number, options.sdk) for number in range(count)]
    else:
        chosen = json.loads(Path(options.programs).read_text())
    chosen = [program for program in chosen if re.search(options.only, program["id"])]
    if options.also:
        # Each Server counts a limit by its own clock. If the clocks differ by 2 seconds, that much can be missing.
        for step in (step for program in chosen if ".overdue" not in program["id"] for step in program_check.every_step(program)):
            step |= {name: step[name] + 3 for name in ("limit", "heartbeat") if step.get(name)}
    report = Driver(options, chosen).everything()
    options.report.write_text(json.dumps(report) + "\n")
    return program_check.main([str(options.report)])


if __name__ == "__main__":
    raise SystemExit(main())
