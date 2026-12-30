"""Runs ordinary workflows while the workers, the Server or its database are replaced, stopped or frozen.

python3 conformance/operator-events/run.py --sdk go --worker ./worker --image IMAGE --scenario rolling

Every run has to end as its workflow says, with every refund, and without waiting longer than the documented times.
See README.md.
"""
from __future__ import annotations

import argparse
import collections
import gzip
import json
import os
from pathlib import Path
import random
import shlex
import signal
import subprocess
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "raw-protocol"), str(HERE.parent / "cancellation-matrix")]
from judge import CLOSED, at, judge  # noqa: E402
from known import Case, explain, listed  # noqa: E402
from rawproto.client import ControlPlane  # noqa: E402
from rawproto.http import ProtocolError, Transport  # noqa: E402
from refusals import logged, unexplained  # noqa: E402

# The Server lives only as long as this run and listens on the loopback address; the token protects nothing.
TOKEN = "operator-token"
KINDS = ("order", "approval", "fulfil", "cart", "trip", "cancelled", "change", "quoted", "tidied", "leave")
# How many seconds a run may take beyond its own work and timers. A stopped worker finishes its activities first.
# A workflow task's lease is 60 seconds and an activity's 300, and a lost worker's tasks wait that long.
LATE = {"quiet": 15, "rolling": 12, "together": 60, "server": 90, "database": 150, "frozen": 200, "frozen-long": 420, "killed": 420}
# A cleanup has 10 minutes. A run that is still open this long after the last event stands still.
STUCK = 720
STOP_TIME = 45
# How many seconds a customer gives the cleanup. None is the default, 600.
CLEANUPS = (None, 60, 30)
SDKS = ("go", "php", "python", "rust", "typescript")
REPORTS = Path("build/operator-events/reports")


def now() -> float:
    return time.time()


def docker(*arguments: str, check: bool = True) -> str:
    result = subprocess.run(["docker", *arguments], check=False, capture_output=True, text=True)
    if check and result.returncode:
        raise SystemExit(f"docker {arguments[0]} ended with {result.returncode}: {result.stderr.strip()[-2000:]}")
    return result.stdout.strip()


class Stack:
    """A Server with PostgreSQL, both with their default settings."""

    def __init__(self, image: str, port: int, name: str):
        self.image, self.port, self.name = image, port, name
        self.database = f"{name}-database"
        self.url = f"http://127.0.0.1:{port}"

    def __enter__(self) -> "Stack":
        self.remove()
        docker("network", "create", self.name)
        # For a machine with other work on it, for example "--memory 2g".
        limits = shlex.split(os.environ.get("EVENTS_DOCKER_OPTIONS", ""))
        docker("run", "-d", *limits, "--name", self.database, "--network", self.name, "-e", "POSTGRES_DB=dw", "-e", "POSTGRES_USER=dw", "-e", "POSTGRES_PASSWORD=dw", "postgres:18")
        self.wait_for_database()
        # A Server that was built from source only starts with DW_RUST_EXPERIMENTAL. A release doesn't need it.
        settings = ["--network", self.name, "-e", "DW_RUST_EXPERIMENTAL=1", "-e", "DW_AUTH_DRIVER=token", "-e", f"DW_AUTH_TOKEN={TOKEN}", "-e", "DB_CONNECTION=pgsql", "-e", f"DB_HOST={self.database}",
                    "-e", "DB_PORT=5432", "-e", "DB_DATABASE=dw", "-e", "DB_USERNAME=dw", "-e", "DB_PASSWORD=dw"]
        docker("run", "--rm", *limits, *settings, self.image, "schema-bootstrap")
        docker("run", "-d", *limits, "--name", self.name, "-p", f"127.0.0.1:{self.port}:8080", *settings, self.image)
        self.wait_until_ready()
        return self

    def __exit__(self, *_) -> None:
        self.remove()

    def wait_for_database(self) -> None:
        for _ in range(90):
            if subprocess.run(["docker", "exec", self.database, "pg_isready", "-h", "127.0.0.1", "-U", "dw"], capture_output=True, check=False).returncode == 0:
                return
            time.sleep(1)
        raise SystemExit("PostgreSQL didn't get ready within 90 seconds")

    def wait_until_ready(self) -> None:
        cp = Transport(self.url, TOKEN)
        for _ in range(240):
            try:
                cp.get("/ready", plane="none", timeout=5)
                return
            except (ProtocolError, OSError):
                time.sleep(0.5)
        raise SystemExit("the Server didn't get ready within 120 seconds")

    def remove(self) -> None:
        for container in (self.name, self.database):
            docker("rm", "-f", "-v", container, check=False)
        docker("network", "rm", self.name, check=False)


class Worker:
    def __init__(self, command: list[str], env: dict[str, str], name: str, logs: Path):
        self.name = name
        self.asked = False
        self.log = logs / f"{name}.log"
        with self.log.open("w") as output:
            self.process = subprocess.Popen(command, env={**env, "WORKER_NAME": name}, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)

    def send(self, number: int) -> None:
        if self.process.poll() is None:
            self.process.send_signal(number)

    def terminate(self) -> None:
        self.asked = True
        self.send(signal.SIGTERM)


class Fleet:
    """The worker processes. One that ends by itself is a finding, and gets a successor as under any supervisor."""

    def __init__(self, check: "Check", command: list[str], env: dict[str, str], size: int):
        self.check, self.command, self.env = check, command, env
        self.lock = threading.RLock()
        self.started = 0
        self.slots = [self.new() for _ in range(size)]
        self.closing = False
        threading.Thread(target=self.supervise, daemon=True).start()

    def new(self) -> Worker:
        with self.lock:
            self.started += 1
            return Worker(self.command, self.env, f"w{self.started}", self.check.logs)

    def supervise(self) -> None:
        while not self.closing:
            time.sleep(1)
            with self.lock:
                for slot, worker in enumerate(self.slots):
                    if worker.asked or worker.process.poll() is None:
                        continue
                    tail = worker.log.read_text(errors="replace")[-600:]
                    case = Case(self.check.events, worker=worker.name, ended=now())
                    self.check.judged("worker ended by itself", worker.name, f"exit code {worker.process.returncode}: {tail}", case)
                    self.slots[slot] = self.new()

    def wait_for_end(self, worker: Worker) -> None:
        asked = now()
        try:
            worker.process.wait(STOP_TIME)
            self.check.log(f"{worker.name} ended {now() - asked:.1f} s after SIGTERM with {worker.process.returncode}")
        except subprocess.TimeoutExpired:
            self.check.finding("worker did not stop", worker.name, f"still there {STOP_TIME} seconds after SIGTERM")
            self.check.lost[worker.name] = now()
            worker.process.kill()
            worker.process.wait()

    def stop(self) -> None:
        self.closing = True
        for worker in self.slots:
            worker.terminate()
        for worker in self.slots:
            self.wait_for_end(worker)


class Check:
    def __init__(self, options):
        self.options = options
        self.random = random.Random(f"{options.seed}-{options.scenario}")
        self.queue = "shop"
        self.directory = REPORTS / f"{options.sdk}-{options.scenario}"
        self.logs = self.directory / "workers"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.steps_file = self.directory / "steps.jsonl"
        self.steps_file.write_text("")
        self.findings: list[dict] = []
        # The faults that these releases are known for, and the findings that are one of them.
        self.listed = listed({f"sdk-{options.sdk}": options.sdk_version, "server": options.server_version})
        self.known: list[dict] = []
        self.events: list[dict] = []
        self.results: list[dict] = []
        self.lock = threading.Lock()
        # When a worker was lost: killed or frozen.
        self.lost: dict[str, float] = {}
        # When the Server or its database was away.
        self.outages: list[list[float]] = []
        # The Server's answers other than success.
        self.answers = collections.Counter()
        self.finished = threading.Event()
        self.ended = 0.0
        self.began = now()

    # -- what happened

    def log(self, text: str) -> None:
        print(f"{now() - self.began:7.1f} {text}", flush=True)

    def event(self, name: str, **more) -> dict:
        event = {"t": now(), "event": name, **more}
        self.events.append(event)
        self.log(f"EVENT {name} {more or ''}")
        return event

    def finding(self, kind: str, what: str, detail: str, **more) -> None:
        with self.lock:
            before = [event["event"] for event in self.events if event["t"] <= more.get("at", now())][-1:]
            self.findings.append({"t": now(), "kind": kind, "what": what, "detail": detail, "last_event": before, **more})
        self.log(f"FINDING {kind}: {what}: {detail[:700]}")

    def judged(self, kind: str, what: str, detail: str, case: Case, **more) -> None:
        """A finding, unless it's a known fault of these releases."""
        entry = explain(self.listed, case, kind, detail)
        if entry is None:
            self.finding(kind, what, detail, **more)
            return
        with self.lock:
            self.known.append({"t": now(), "kind": kind, "what": what, "detail": detail, "issue": entry["issue"], **more})
        self.log(f"KNOWN {entry['issue']} {kind}: {what}: {detail[-300:]}")

    # -- the events of an operator

    def pause(self, least: float, most: float) -> None:
        time.sleep(self.random.uniform(least, most))

    def rolling(self) -> None:
        for slot in range(len(self.fleet.slots)):
            with self.fleet.lock:
                old, self.fleet.slots[slot] = self.fleet.slots[slot], self.fleet.new()
            time.sleep(2)
            self.event("SIGTERM", worker=old.name)
            old.terminate()
            self.fleet.wait_for_end(old)
        self.pause(5, 15)

    def together(self) -> None:
        with self.fleet.lock:
            old = list(self.fleet.slots)
            self.event("SIGTERM to all")
            for worker in old:
                worker.terminate()
        for worker in old:
            self.fleet.wait_for_end(worker)
        with self.fleet.lock:
            self.fleet.slots = [self.fleet.new() for _ in old]
            self.event("new workers")
        self.pause(20, 45)

    def server(self) -> None:
        outage = [now(), float("inf")]
        self.outages.append(outage)
        self.event("Server restarts")
        docker("restart", self.stack.name)
        self.stack.wait_until_ready()
        outage[1] = now()
        self.event("Server ready", away=round(outage[1] - outage[0], 1))
        self.pause(20, 45)

    def database(self) -> None:
        # Stopped, its port refuses connections. Paused, it answers nothing.
        gone, back = self.random.choice((("stop", "start"), ("pause", "unpause")))
        seconds = self.random.uniform(20, 60)
        outage = [now(), float("inf")]
        self.outages.append(outage)
        self.event(f"database {gone}", seconds=round(seconds))
        docker(gone, self.stack.database)
        time.sleep(seconds)
        docker(back, self.stack.database)
        self.stack.wait_for_database()
        self.stack.wait_until_ready()
        outage[1] = now()
        self.event("database back", away=round(outage[1] - outage[0], 1))
        self.pause(45, 75)

    def freeze(self, seconds: float) -> None:
        with self.fleet.lock:
            worker = self.random.choice(self.fleet.slots)
        self.lost[worker.name] = now()
        self.event("SIGSTOP", worker=worker.name, seconds=round(seconds))
        os.killpg(worker.process.pid, signal.SIGSTOP)
        time.sleep(seconds)
        os.killpg(worker.process.pid, signal.SIGCONT)
        self.event("SIGCONT", worker=worker.name)
        self.pause(20, 40)

    def kill(self) -> None:
        with self.fleet.lock:
            slot = self.random.randrange(len(self.fleet.slots))
            worker = self.fleet.slots[slot]
            worker.asked = True
            self.lost[worker.name] = now()
            self.event("SIGKILL", worker=worker.name)
            os.killpg(worker.process.pid, signal.SIGKILL)
            worker.process.wait()
            self.fleet.slots[slot] = self.fleet.new()
        self.pause(20, 40)

    def play(self) -> None:
        events = {
            "quiet": lambda: self.pause(10, 10), "rolling": self.rolling, "together": self.together, "server": self.server, "database": self.database,
            "frozen": lambda: self.freeze(self.random.uniform(70, 110)), "frozen-long": lambda: self.freeze(330), "killed": self.kill,
        }[self.options.scenario]
        end = now() + self.options.minutes * 60
        time.sleep(20)
        while now() < end:
            events()

    # -- the runs

    def ask(self, what: str, call, seconds: float = 300):
        """Repeats a request until the Server has answered it, as a client does. Returns None if the run was closed already."""
        end = now() + seconds
        while True:
            try:
                return call()
            except (ProtocolError, OSError) as error:
                status = getattr(error, "status", 0)
                with self.lock:
                    self.answers[f"{what} {status} {getattr(error, 'reason', '') or type(error).__name__}"] += 1
                if status == 409 and getattr(error, "reason", "") == "run_not_active" and what != "start":
                    return None
                if status == 409 and what == "start":
                    return {}  # an earlier try has started it
                # The Server says so for an update whose run no worker has seen yet.
                retry = isinstance(getattr(error, "body", None), dict) and error.body.get("retryable") is True
                if (0 < status < 500 and status != 429 and not retry) or now() > end:
                    self.finding("request refused", what, str(error))
                    raise
                time.sleep(1)

    def plan(self, kind: str, number: int) -> dict:
        """Everything about a run that is left to chance."""
        draw = self.random.uniform
        seconds = [round(draw(12, 18) if self.random.random() < 0.1 else draw(0.2, 3), 1) for _ in range(5)]
        if kind == "order":
            seconds[1] = round(draw(0.2, 3), 1)
        if kind in ("cancelled", "change", "quoted", "tidied"):
            seconds[0] = round(draw(4, 15), 1)
        if kind == "quoted":
            seconds[1] = round(draw(0.2, 3), 1)
        if kind == "tidied":
            seconds[1] = round(draw(12, 20), 1)
        if kind in ("cart", "leave"):
            seconds[1] = round(draw(0.1, 0.8), 2)
        gaps = [round(draw(0.02, 1.5), 2) for _ in range(self.random.randint(4, 12))]
        return {"id": f"{self.options.scenario}-{number}-{kind}", "kind": kind, "seconds": seconds, "timer": self.random.randint(1, 15), "wait": round(draw(0.5, 10), 1),
                "notes": self.random.randint(0, 3), "gaps": gaps, "signals": [self.random.random() < 0.5 for _ in gaps], "items": [], "late_items": [],
                "sdk": self.options.sdk, "cleanup": self.random.choice(CLEANUPS) if kind in ("cancelled", "quoted", "tidied") else None}

    def start_runs(self) -> None:
        number = 0
        threads = []
        while not self.finished.is_set():
            kind = KINDS[number % len(KINDS)]
            run = self.plan(kind, number)
            thread = threading.Thread(target=self.follow, args=(run,), daemon=True)
            thread.start()
            threads.append(thread)
            number += 1
            self.finished.wait(self.options.gap)
        for thread in threads:
            thread.join()

    def follow(self, run: dict) -> None:
        try:
            self.drive(run)
        except (ProtocolError, OSError):
            pass  # it's a finding already
        except Exception as error:  # a fault of this driver must not look like a passed run
            self.finding("the driver failed", run["id"], repr(error))

    def drive(self, run: dict) -> None:
        cp = ControlPlane(Transport(self.stack.url, TOKEN))
        identifier, kind = run["id"], run["kind"]
        plan = {"id": identifier, "queue": self.queue, "timer": run["timer"], "seconds": run["seconds"], "open": False, "packed": []}
        workflow = "cart" if kind == "leave" else kind
        self.ask("start", lambda: cp.start(f"shop.{workflow}", identifier, self.queue, [plan]))
        run["started"] = now()
        customer = {"approval": self.approve, "cancelled": self.cancel, "change": self.change, "quoted": self.cancel, "tidied": self.cancel, "cart": self.fill, "leave": self.leave}.get(kind)
        if customer:
            customer(cp, run)
        shown = self.wait_for_end(cp, run)
        run["status"], run["output"], run["run_id"] = shown["status"], shown.get("output"), shown["run_id"]
        chain = self.chain(cp, run)
        steps = self.steps_of(identifier)
        children = self.children(cp, chain)
        problems = judge(run, chain, steps, LATE[self.options.scenario], self.began, self.lost, self.outages, self.events, children)
        if problems:
            case = Case(self.events, LATE[self.options.scenario], run, chain, children, steps)
            for problem, detail in problems:
                self.judged(problem, identifier, detail, case, run_kind=kind, at=run["started"])
            (self.directory / "histories").mkdir(exist_ok=True)
            (self.directory / "histories" / f"{identifier}.json").write_text(json.dumps({"run": run, "problems": problems, "steps": steps, "events": self.events, "shown": shown, "history": chain, "children": children}, indent=1))
        with self.lock:
            self.results.append(run)
            with gzip.open(self.directory / "histories.jsonl.gz", "at") as every:
                every.write(json.dumps({"run": run, "history": chain}) + "\n")

    def wait_for_end(self, cp: ControlPlane, run: dict) -> dict:
        while True:
            shown = self.ask("describe", lambda: cp.describe(run["id"]))
            if shown["status"] in CLOSED or (self.ended and now() - max(self.ended, run["started"]) > STUCK):
                return shown
            time.sleep(3)

    def chain(self, cp: ControlPlane, run: dict) -> list[dict]:
        """The events of every run of this workflow ID, the oldest run first."""
        if run["kind"] not in ("cart", "leave"):
            return self.ask("history", lambda: cp.history(run["id"], run["run_id"]))
        runs = self.ask("runs", lambda: cp.runs(run["id"]))["runs"]
        found = [self.ask("history", lambda one=one: cp.history(run["id"], one["run_id"])) for one in runs]
        run["continued"] = len(found) - 1
        return [event for events in sorted(found, key=lambda events: at(events[0])) for event in events]

    def children(self, cp: ControlPlane, chain: list[dict]) -> dict[str, list[dict]]:
        """The history of each child: a parent's own history doesn't say what a late child waited for."""
        started = [event["payload"] for event in chain if event["event_type"] == "ChildRunStarted"]
        return {child["child_workflow_instance_id"]: self.ask("history", lambda child=child: cp.history(child["child_workflow_instance_id"], child["child_workflow_run_id"])) for child in started}

    # -- the customers

    def wait_for_step(self, run: dict, name: str) -> None:
        while not any(step["step"] == name for step in self.steps_of(run["id"])):
            if now() - run["started"] > STUCK:
                self.finding("never started", run["id"], f"the activity {name} didn't start")
                return
            time.sleep(0.5)

    def request_cancel(self, cp: ControlPlane, run: dict) -> None:
        self.ask("cancel", lambda: cp.t.post(f"/workflows/{run['id']}/cancel", {"reason": "the customer cancelled", **({"cleanup_timeout_seconds": run["cleanup"]} if run["cleanup"] else {})}))
        run["asked"] = now()

    def approve(self, cp: ControlPlane, run: dict) -> None:
        time.sleep(run["wait"])
        for number in range(run["notes"]):
            self.ask("update", lambda number=number: cp.update(run["id"], "add-note", [{"text": f"note {number}"}], wait_for="accepted", request_id=f"{run['id']}-{number}"))
        self.ask("signal", lambda: cp.signal(run["id"], "approve", [{"by": "Ada"}], request_id=f"{run['id']}-approve"))
        run["asked"] = now()

    def cancel(self, cp: ControlPlane, run: dict) -> None:
        self.wait_for_step(run, "quote" if run["kind"] == "quoted" else "ship")
        time.sleep(min(run["wait"], run["seconds"][0] / 2))
        self.request_cancel(cp, run)

    def change(self, cp: ControlPlane, run: dict) -> None:
        self.wait_for_step(run, "old")
        time.sleep(min(run["wait"], run["seconds"][0] / 2))
        self.ask("update", lambda: cp.update(run["id"], "change", [{"text": "another size"}], wait_for="accepted", request_id=f"{run['id']}-change"))
        run["asked"] = now()

    def send_item(self, cp: ControlPlane, run: dict, number: int) -> bool:
        """Sends one item as a signal or an update. Returns whether the Server accepted it."""
        key = f"{run['id']}-item-{number}"
        if run["signals"][number]:
            return self.ask("signal", lambda: cp.signal(run["id"], "item", [{"number": number}], request_id=key)) is not None
        return self.ask("update", lambda: cp.update(run["id"], "add", [{"number": number}], wait_for="accepted", request_id=key)) is not None

    def fill(self, cp: ControlPlane, run: dict) -> None:
        for number, gap in enumerate(run["gaps"][:-2]):
            time.sleep(gap)
            if self.send_item(cp, run, number):
                run["items"].append(number)
            else:
                self.finding("wrong end", run["id"], f"the cart ended before item {number}")
                return
        self.ask("signal", lambda: cp.signal(run["id"], "close", [{"by": "Ada"}], request_id=f"{run['id']}-close"))
        run["asked"] = now()
        # Two more come while the workflow finishes, or after that. It may take them or not, but they mustn't vanish.
        for number, gap in list(enumerate(run["gaps"]))[-2:]:
            time.sleep(gap / 4)
            if self.send_item(cp, run, number):
                run["late_items"].append(number)

    def leave(self, cp: ControlPlane, run: dict) -> None:
        self.wait_for_step(run, "open")
        for number, gap in enumerate(run["gaps"]):
            time.sleep(gap)
            self.send_item(cp, run, number)
        self.request_cancel(cp, run)

    def steps_of(self, identifier: str) -> list[dict]:
        """What the activities of this run and of its children wrote. Reads JSON only for their lines."""
        marks = [f'"id":{space}"{identifier}{end}' for space in ("", " ") for end in ('"', "-")]
        return [json.loads(line) for line in self.steps_file.read_text().splitlines() if any(mark in line for mark in marks)]

    # -- all of it

    def run(self) -> int:
        options = self.options
        env = {name: value for name, value in os.environ.items() if name not in ("GH_TOKEN", "GITHUB_TOKEN")}
        with Stack(options.image, options.port, options.name) as self.stack:
            env |= {"DURABLE_WORKFLOW_SERVER_URL": self.stack.url, "DURABLE_WORKFLOW_AUTH_TOKEN": TOKEN, "TASK_QUEUE": self.queue, "STEPS_FILE": str(self.steps_file.resolve())}
            self.fleet = Fleet(self, shlex.split(options.worker), env, options.workers)
            time.sleep(5)
            starter = threading.Thread(target=self.start_runs)
            starter.start()
            try:
                self.play()
            finally:
                self.finished.set()
                self.ended = now()
                self.event("no more events")
                starter.join()
                self.fleet.stop()
                (self.directory / "server.log").write_text(subprocess.run(["docker", "logs", self.stack.name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False).stdout[-3_000_000:])
        return self.report()

    def report(self) -> int:
        for log in sorted(self.logs.glob("*.log")):
            for refusal, times in collections.Counter(unexplained(logged(log.read_text(errors="replace").splitlines()), True)).items():
                self.finding("request refused", log.stem, f"{refusal} ({times} times)")
        kinds = collections.Counter(finding["kind"] for finding in self.findings)
        late = sorted(run["late"] for run in self.results if "late" in run)
        repeated = collections.Counter(text for run in self.results for text in run.get("repeated", []))
        summary = {
            "sdk": self.options.sdk, "scenario": self.options.scenario, "image": self.options.image, "seed": self.options.seed, "runs": len(self.results),
            "ended": collections.Counter(f"{run['kind']} {run['status']}" for run in self.results), "events": collections.Counter(event["event"] for event in self.events),
            "findings": kinds, "known": collections.Counter(f"{one['issue']} {one['kind']}" for one in self.known), "allowed_repeats": repeated, "answers": self.answers, "notes": collections.Counter(run["note"] for run in self.results if "note" in run), "continued": sum(run.get("continued", 0) for run in self.results),
            "late": {"median": late[len(late) // 2], "p95": late[int(len(late) * 0.95)], "most": late[-1]} if late else {},
        }
        (self.directory / "report.json").write_text(json.dumps({"summary": summary, "findings": self.findings, "known": self.known, "events": self.events, "runs": self.results}, indent=1))
        print("\nSUMMARY " + json.dumps(summary, indent=1))
        return 1 if self.findings or not self.results else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sdk", choices=SDKS, required=True)
    parser.add_argument("--worker", required=True, help="the command that starts one worker process")
    parser.add_argument("--image", required=True)
    parser.add_argument("--sdk-version", default="", help="the release that the worker has, for known-faults.json; empty for anything else")
    parser.add_argument("--server-version", default="", help="the release in the image, likewise")
    parser.add_argument("--scenario", choices=LATE, required=True)
    parser.add_argument("--minutes", type=float, default=6)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--gap", type=float, default=1, help="seconds between two new runs")
    parser.add_argument("--seed", default="1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--name", default="operator-events")
    return Check(parser.parse_args()).run()


if __name__ == "__main__":
    raise SystemExit(main())
