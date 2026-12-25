"""Runs ordinary workflows while the workers, the Server or its database are replaced, stopped or frozen.

python3 conformance/operator-events/run.py --sdk go --worker ./worker --image IMAGE --scenario rolling

Every run has to end as its workflow says, with every refund, and without waiting longer than the documented times.
See README.md.
"""
from __future__ import annotations

import argparse
import collections
from datetime import datetime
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "raw-protocol"))
from rawproto.client import ControlPlane  # noqa: E402
from rawproto.http import ProtocolError, Transport  # noqa: E402

# The Server lives only as long as this run and listens on the loopback address; the token protects nothing.
TOKEN = "operator-token"
CLOSED = {"completed", "failed", "cancelled", "terminated", "timed_out"}
KINDS = ("order", "approval", "fulfil", "trip", "cancelled", "change")
# How many seconds a run may take beyond its own work and timers. A stopped worker finishes its activities first.
# A workflow task's lease is 60 seconds and an activity's 300, and a lost worker's tasks wait that long.
LATE = {"quiet": 15, "rolling": 45, "together": 60, "server": 90, "database": 150, "frozen": 180, "frozen-long": 420}
# A cleanup has 10 minutes. A run that is still open this long after the last event stands still.
STUCK = 720
STOP_TIME = 45


def now() -> float:
    return time.time()


def docker(*arguments: str, check: bool = True) -> str:
    return subprocess.run(["docker", *arguments], check=check, capture_output=True, text=True).stdout.strip()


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
        settings = ["--network", self.name, "-e", "DW_AUTH_DRIVER=token", "-e", f"DW_AUTH_TOKEN={TOKEN}", "-e", "DB_CONNECTION=pgsql", "-e", f"DB_HOST={self.database}",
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
                    self.check.finding("worker ended by itself", worker.name, f"exit code {worker.process.returncode}: {tail}")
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
        self.directory = Path(options.report)
        self.logs = self.directory / "workers"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.steps_file = self.directory / "steps.jsonl"
        self.steps_file.write_text("")
        self.findings: list[dict] = []
        self.events: list[dict] = []
        self.results: list[dict] = []
        self.lock = threading.Lock()
        # When a worker was lost: killed or frozen.
        self.lost: dict[str, float] = {}
        # When the Server or its database was away.
        self.outages: list[list[float]] = []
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

    def steps(self) -> dict[str, list[dict]]:
        found = collections.defaultdict(list)
        for line in self.steps_file.read_text().splitlines():
            step = json.loads(line)
            found[step["id"]].append(step)
        return found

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

    def play(self) -> None:
        events = {
            "quiet": lambda: self.pause(10, 10), "rolling": self.rolling, "together": self.together, "server": self.server, "database": self.database,
            "frozen": lambda: self.freeze(self.random.uniform(70, 110)), "frozen-long": lambda: self.freeze(330),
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
                if status in (404, 409) and what != "start":
                    return None
                if status == 409:
                    return {}  # an earlier try has started it
                if (0 < status < 500 and status != 429) or now() > end:
                    self.finding("request refused", what, str(error))
                    raise
                time.sleep(1)

    def plan(self, kind: str) -> tuple[list[float], int]:
        seconds = [round(self.random.uniform(12, 18) if self.random.random() < 0.1 else self.random.uniform(0.2, 3), 1) for _ in range(5)]
        if kind == "order":
            seconds[1] = round(self.random.uniform(0.2, 3), 1)
        if kind in ("cancelled", "change"):
            seconds[0] = round(self.random.uniform(4, 15), 1)
        return seconds, self.random.randint(1, 15)

    def start_runs(self) -> None:
        number = 0
        threads = []
        while not self.finished.is_set():
            kind = KINDS[number % len(KINDS)]
            seconds, timer = self.plan(kind)
            run = {"id": f"{self.options.scenario}-{number}-{kind}", "kind": kind, "seconds": seconds, "timer": timer, "wait": round(self.random.uniform(0.5, 10), 1), "notes": self.random.randint(0, 3)}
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
        plan = {"id": identifier, "queue": self.queue, "timer": run["timer"], "seconds": run["seconds"]}
        self.ask("start", lambda: cp.start(f"shop.{kind}", identifier, self.queue, [plan]))
        run["started"] = now()
        if kind == "approval":
            time.sleep(run["wait"])
            for number in range(run["notes"]):
                self.ask("update", lambda number=number: cp.update(identifier, "add-note", [{"text": f"note {number}"}], wait_for="accepted", request_id=f"{identifier}-{number}"))
            self.ask("signal", lambda: cp.signal(identifier, "approve", [{"by": "Ada"}], request_id=f"{identifier}-approve"))
            run["approved"] = now()
        if kind in ("cancelled", "change"):
            while not any(step["step"] in ("ship", "old") for step in self.steps_of(identifier)):
                if now() - run["started"] > STUCK:
                    self.finding("never started", identifier, "its first activity didn't start")
                    break
                time.sleep(0.5)
            time.sleep(min(run["wait"], run["seconds"][0] / 2))
            if kind == "cancelled":
                self.ask("cancel", lambda: cp.t.post(f"/workflows/{identifier}/cancel", {"reason": "the customer cancelled"}))
            else:
                self.ask("update", lambda: cp.update(identifier, "change", [{"text": "another size"}], wait_for="accepted", request_id=f"{identifier}-change"))
            run["asked"] = now()
        while True:
            shown = self.ask("describe", lambda: cp.describe(identifier))
            if shown and shown["status"] in CLOSED:
                break
            if self.ended and now() - max(self.ended, run["started"]) > STUCK:
                break
            time.sleep(3)
        run["status"], run["output"], run["run_id"] = shown["status"], shown.get("output"), shown["run_id"]
        history = self.ask("history", lambda: cp.history(identifier, run["run_id"]))
        self.judge(run, history)
        with self.lock:
            self.results.append(run)

    def steps_of(self, identifier: str) -> list[dict]:
        # Only the lines of this run, without reading JSON for the others.
        marks = (f'"id":"{identifier}"', f'"id": "{identifier}"')
        return [json.loads(line) for line in self.steps_file.read_text().splitlines() if any(mark in line for mark in marks)]

    # -- the judgement

    def judge(self, run: dict, history: list[dict]) -> None:
        kind, seconds = run["kind"], run["seconds"]
        problems: list[tuple[str, str]] = []
        ends = {"order": ("completed", "shipped"), "approval": ("completed", f"Ada {run['notes']}"), "fulfil": ("completed", "parcel parcel"),
                "trip": ("failed", None), "cancelled": ("cancelled", None), "change": ("completed", "changed")}[kind]
        wanted = {"order": ["reserve", "check", "ship"], "approval": ["reserve", "ship"], "fulfil": [], "trip": ["flight", "hotel", "charge", "refund-hotel", "refund-flight"],
                  "cancelled": ["refund"], "change": ["refund", "ship"]}[kind]
        own = {"order": seconds[0] + run["timer"] + seconds[1] + seconds[2], "fulfil": seconds[0] + run["timer"] + seconds[1], "trip": sum(seconds)}.get(kind)
        if kind == "approval":
            own = max(seconds[0], run["approved"] - run["started"]) + seconds[1]
        if kind in ("cancelled", "change"):
            own = run["asked"] - run["started"] + seconds[1] + (seconds[2] if kind == "change" else 0)
        steps = self.steps_of(run["id"])
        if kind == "cancelled" and (run["status"], run["output"]) == ("completed", "ship"):
            # The activity was done before the workflow could see the request.
            run["note"], wanted = "completed before the cancellation arrived", ["ship"]
        elif kind == "change" and (run["status"], run["output"]) == ("completed", "kept") and not any(event["event_type"] == "CancellationScopeRequested" for event in history):
            wanted = ["old", "ship"]
            own += max(0, seconds[0] - run["asked"] + run["started"])
            finished = max((step["t"] for step in steps if (step["step"], step["phase"]) == ("old", "end")), default=float("inf"))
            applied = next((at(event) for event in history if event["event_type"] == "UpdateCompleted"), 0)
            if finished < applied:
                run["note"] = "the change came too late"
            else:
                problems.append(("cancellation ignored", "the update was there while the workflow waited in its scope"))
        elif run["status"] not in CLOSED:
            problems.append(("stands still", f"status {run['status']}"))
        elif (run["status"], run["output"]) != ends and not (ends[1] is None and run["status"] == ends[0]):
            problems.append(("wrong end", f"{run['status']} {run['output']!r} instead of {ends}"))
        done = [step["step"] for step in steps if step["phase"] == "end"]
        missing = [name for name in wanted if name not in done]
        if missing:
            problems.append(("refund missing" if any("refund" in name for name in missing) else "step missing", ", ".join(missing)))
        problems += self.repeats(run, steps, run["id"])
        if kind == "fulfil":
            for number in (1, 2):
                child = f"{run['id']}-{number}"
                done = self.steps_of(child)
                problems += self.repeats(run, done, child)
                if [name for name in ("pack", "ship") if name not in [step["step"] for step in done if step["phase"] == "end"]]:
                    problems.append(("step missing", f"in the child {child}"))
        allowed = {"trip": {"ActivityFailed": 1}, "cancelled": {"ActivityCancelled": 1}, "change": {"ActivityCancelled": 1}}.get(kind, {})
        counts = collections.Counter(event["event_type"] for event in history)
        for name in ("ActivityFailed", "ActivityTimedOut", "ActivityCancelled", "ChildRunFailed", "ChildRunCancelled", "ChildRunTerminated", "TimerCancelled"):
            if counts[name] > allowed.get(name, 0):
                problems.append(("recorded without a reason", f"{counts[name]} {name}"))
        if run["status"] in CLOSED:
            run["late"] = round(at(history[-1]) - run["started"] - own, 1)
            if run["late"] > LATE[self.options.scenario]:
                gaps = sorted(((at(after) - at(before), before["event_type"], after["event_type"], at(before)) for before, after in zip(history, history[1:])), reverse=True)[:2]
                problems.append(("late", f"{run['late']} seconds; longest waits: " + "; ".join(f"{gap:.0f} s from {one} to {two} at {start - self.began:.0f}" for gap, one, two, start in gaps)))
        for problem, detail in problems:
            self.finding(problem, run["id"], detail, run_kind=kind, at=run["started"])
        if problems:
            (self.directory / "histories").mkdir(exist_ok=True)
            (self.directory / "histories" / f"{run['id']}.json").write_text(json.dumps({"run": run, "steps": steps, "events": self.events, "history": history}, indent=1))

    def repeats(self, run: dict, steps: list[dict], identifier: str) -> list[tuple[str, str]]:
        """An activity may run again only if its worker was lost, or the Server was away when it had to report."""
        problems = []
        starts = collections.defaultdict(list)
        for step in steps:
            if step["phase"] == "start":
                starts[step["step"]].append(step)
        for name, runs in starts.items():
            for first, second in zip(runs, runs[1:]):
                lost = self.lost.get(first["worker"], float("inf")) < second["t"]
                away = any(begin < second["t"] and end + 5 > first["t"] for begin, end in self.outages)
                if lost or away:
                    run.setdefault("repeated", []).append(f"{name} after {'its worker was lost' if lost else 'an outage'}")
                else:
                    problems.append(("ran twice", f"{name} of {identifier} on {first['worker']} at {first['t'] - self.began:.1f} and {second['worker']} at {second['t'] - self.began:.1f}"))
        return problems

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
                (self.directory / "server.log").write_text(subprocess.run(["docker", "logs", self.stack.name], capture_output=True, text=True, check=False).stdout[-3_000_000:])
        return self.report()

    def report(self) -> int:
        kinds = collections.Counter(finding["kind"] for finding in self.findings)
        late = sorted(run["late"] for run in self.results if "late" in run)
        repeated = collections.Counter(text for run in self.results for text in run.get("repeated", []))
        summary = {
            "sdk": self.options.sdk, "scenario": self.options.scenario, "image": self.options.image, "seed": self.options.seed, "runs": len(self.results),
            "ended": collections.Counter(f"{run['kind']} {run['status']}" for run in self.results), "events": collections.Counter(event["event"] for event in self.events),
            "findings": kinds, "allowed_repeats": repeated, "notes": collections.Counter(run["note"] for run in self.results if "note" in run),
            "late": {"median": late[len(late) // 2], "p95": late[int(len(late) * 0.95)], "most": late[-1]} if late else {},
        }
        (self.directory / "report.json").write_text(json.dumps({"summary": summary, "findings": self.findings, "events": self.events, "runs": self.results}, indent=1))
        print("\nSUMMARY " + json.dumps(summary, indent=1))
        return 1 if self.findings or not self.results else 0



def at(event: dict) -> float:
    return datetime.fromisoformat((event.get("timestamp") or event["recorded_at"]).replace("Z", "+00:00")).timestamp()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sdk", required=True)
    parser.add_argument("--worker", required=True, help="the command that starts one worker process")
    parser.add_argument("--image", required=True)
    parser.add_argument("--scenario", choices=LATE, required=True)
    parser.add_argument("--minutes", type=float, default=6)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--gap", type=float, default=1, help="seconds between two new runs")
    parser.add_argument("--seed", default="1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--name", default="operator-events")
    parser.add_argument("--report", default="build/operator-events")
    return Check(parser.parse_args()).run()


if __name__ == "__main__":
    raise SystemExit(main())
