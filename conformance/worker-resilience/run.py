#!/usr/bin/env python3
"""Worker resilience check: one bad task or a quiet period must not cost other work.

    run.py [--sdk go] [--case refused/activity-result/run_closed] [--parallel 8]
           [--image ghcr.io/durable-workflow/server:TAG] [--report FILE]

Starts the Server in Docker, puts a proxy in front of it, and runs each case
with a fresh worker of each published SDK on its own task queue. See README.md
for the cases. ``known-failures.json`` lists cases that fail because of an
open issue. The check fails when one of them starts to pass, so the list can't
go stale.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

from cases import CASES, HISTORY_SIGNALS, ChangedValue, Connection, CountedSignals, EmptyServer, FailureBeforeStep, History, HistoryPages, Idle, LostTask, Refused, RefusedCondition, RefusedToken, Signal, Stop, UpdatedCondition, plan  # noqa: E402
from no_longer_fails import is_mistake  # noqa: E402
from proxy import Breakage, Fault, LostAnswer, Outage, Pages, Proxy, TokenRefusal  # noqa: E402

DRIVERS = HERE / "drivers"
KNOWN_FAILURES = HERE / "known-failures.json"
TUPLE = HERE.parent / "polyglot" / "qualified-artifact-tuple.json"
SDKS = ("go", "php", "python", "rust", "typescript")
# Go and PHP poll for 1 and 5 seconds by default, too short to be idle for 15.
IDLE = {"POLL_SECONDS": "30"}
# The poll that an idle worker keeps open. An idle PHP process waits in its workflow
# poll, which the Server ends when an activity arrives, and then asks for the activity.
HELD = {"php": "workflow"}
CLOSED = {"completed", "failed", "cancelled", "terminated", "timed_out"}
# More refused requests than this in one case is a tight loop.
MOST_REFUSED = 20
# A Go worker asks for work with every free slot, ten of each kind, while its token is refused.
POLLERS = {"go": 10}
# In seconds: how long a refused token lasts in the ``short`` case, the limit
# that the workers get, how long the first refused request may take, and how
# much later than the limit a worker may stop. A worker sends a heartbeat every
# 45 seconds, so it can notice both that much later.
SHORT, LIMIT, FIRST, LATE = 20, 30, 60, 90
# In seconds: the time that a worker gets to stop, and how much later it may
# end. Its last request can take 10 seconds, and its deregistration too. The
# Rust worker always takes 25 seconds.
STOP, STOP_LATE = 20, 30
SLOW_ANSWER = 5  # A stopping PHP worker gives one request 9 seconds.
# How many runs a signal case starts, because the order in which the Server records the
# signal and the activity's end differs between runs, and how many seconds they may take.
# The timer that races with the signal runs for a minute.
SIGNAL_RUNS, SIGNAL_SECONDS = 6, 30
REFUSAL_AFTER = 6
HISTORY_SECONDS = 30
# From this size on, the Server may compress a page.
PAGE_SIZE = 50
# How long a run may take after its requests lost their connections. The Server hands
# out a task again when its lease ends, and that can take a minute each time.
CONNECTION_SECONDS = 180
# How long the Server can't be reached after the answer with a task got lost, and how soon the worker must
# have the task then. The leases last 60 seconds, and a worker may wait 10 between two polls.
LOST_TASK_OUTAGE, LOST_TASK_SECONDS = 3, 25
# How long a worker may take to register with a new Server and complete a run. Its next
# heartbeat can be 45 seconds away.
EMPTY_SERVER_SECONDS = 120
SIGNAL_INPUT = {"reason": "now"}
# How a line of the worker's log names the kind of request.
KIND_WORDS = {"workflow-poll": r"workflow.*poll|poll.*workflow", "workflow-completion": "complet", "heartbeat": "heartbeat"}


class Failed(Exception):
    """The case's expectation doesn't hold."""


def image_tag(sdk: str) -> str:
    digest = hashlib.sha256()
    for path in sorted((DRIVERS / sdk).rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(DRIVERS).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return f"durable-workflow-worker-resilience-{sdk}:{digest.hexdigest()[:16]}"


def pinned_versions() -> dict[str, str]:
    """The SDK version each driver's lockfile pins."""
    go = next(line for line in (DRIVERS / "go/go.mod").read_text().splitlines() if "go.durable-workflow.com/sdk " in line)
    composer = json.loads((DRIVERS / "php/composer.lock").read_text())
    python = next(line for line in (DRIVERS / "python/requirements.txt").read_text().splitlines()
                  if line.startswith("durable-workflow=="))
    cargo = tomllib.loads((DRIVERS / "rust/Cargo.lock").read_text())
    npm = json.loads((DRIVERS / "typescript/package-lock.json").read_text())
    return {
        "go": go.split()[-1].removeprefix("v"),
        "php": next(p["version"] for p in composer["packages"] if p["name"] == "durable-workflow/sdk"),
        "python": python.split("==", 1)[1].split()[0],
        "rust": next(p["version"] for p in cargo["package"] if p["name"] == "durable-workflow"),
        "typescript": npm["packages"]["node_modules/@durable-workflow/sdk"]["version"],
    }


def load_known(path: Path = KNOWN_FAILURES) -> dict[tuple[str, str], str]:
    return {(sdk, case): entry["issue"]
            for entry in json.loads(path.read_text())["known_failures"]
            for sdk in entry["sdks"] for case in entry["cases"]}


def build(sdk: str) -> str:
    tag = image_tag(sdk)
    if subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0:
        return tag
    arguments = [part for name in ("CARGO_BUILD_JOBS", "GOFLAGS") if os.environ.get(name)
                 for part in ("--build-arg", f"{name}={os.environ[name]}")]
    print(f"Building {tag}", file=sys.stderr, flush=True)
    subprocess.run(["docker", "build", "--quiet", *arguments, "--tag", tag, str(DRIVERS / sdk)],
                   check=True, stdout=subprocess.DEVNULL)
    return tag


class Container:
    def __init__(self, name: str, *arguments: str):
        self.name = name
        subprocess.run(["docker", "run", "--detach", "--name", name, *arguments], check=True, stdout=subprocess.DEVNULL)

    def __enter__(self) -> Container:
        return self

    def __exit__(self, *_: Any) -> None:
        subprocess.run(["docker", "rm", "--force", self.name], capture_output=True)

    def _inspect(self, template: str) -> str:
        return subprocess.run(["docker", "inspect", "--format", template, self.name],
                              capture_output=True, text=True, check=True).stdout.strip()

    def port(self) -> int:
        return int(self._inspect('{{(index (index .NetworkSettings.Ports "8080/tcp") 0).HostPort}}'))

    def exit_code(self) -> int | None:
        running, code = self._inspect("{{.State.Running}} {{.State.ExitCode}}").split()
        return None if running == "true" else int(code)

    def stop(self) -> None:
        subprocess.run(["docker", "kill", "--signal", "TERM", self.name], check=True, stdout=subprocess.DEVNULL)

    def end(self) -> None:
        """Stop it and remove it. A worker that is killed leaves an open poll, which can still get a task."""
        subprocess.run(["docker", "stop", "--time", "40", self.name], check=True, stdout=subprocess.DEVNULL)
        self.__exit__()

    def logs(self) -> str:
        done = subprocess.run(["docker", "logs", self.name], capture_output=True, text=True, errors="replace")
        return done.stdout + done.stderr


def server_container(name: str, token: str, image: str) -> Container:
    """A Server with an empty database."""
    return Container(name, "--memory", "4g", "--publish", "127.0.0.1::8080",
                     "--tmpfs", "/app/database:mode=1777",
                     "--env", f"DW_AUTH_TOKEN={token}",
                     # A PHP worker's polls end before its next heartbeat is due.
                     "--env", "DW_WORKER_HEARTBEAT_INTERVAL_SECONDS=45",
                     "--env", f"DW_HISTORY_PAGE_SIZE_MAX={PAGE_SIZE}", image)


class Server:
    """The Server's control plane."""

    def __init__(self, port: int, token: str):
        self.port, self.token = port, token

    def request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, "/api" + path, None if body is None else json.dumps(body), {
                "Authorization": f"Bearer {self.token}", "Accept": "application/json", "X-Namespace": "default",
                "Content-Type": "application/json", "X-Durable-Workflow-Control-Plane-Version": "2",
            })
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            connection.close()

    def expect(self, method: str, path: str, body: dict | None = None) -> dict:
        # A busy machine can make the Server's SQLite database wait too long.
        for pause in (1, 2, 4, 8, 0):
            status, answer = self.request(method, path, body)
            if status != 503:
                break
            time.sleep(pause)
        if status >= 300:
            raise RuntimeError(f"{method} {path} answered {status}: {json.dumps(answer)[:500]}")
        return answer

    def wait_ready(self) -> None:
        for _ in range(120):
            try:
                if self.request("GET", "/ready")[0] == 200:
                    return
            except (OSError, http.client.HTTPException, ValueError):
                pass
            time.sleep(1)
        raise RuntimeError("the Server isn't ready after 120 seconds")

    def start(self, workflow_id: str, queue: str, run_plan: dict, signal: str | None = None,
              workflow_type: str = "resilience.run") -> None:
        body = {"workflow_type": workflow_type, "task_queue": queue, "input": [run_plan]}
        if signal is None:
            self.expect("POST", "/workflows", {"workflow_id": workflow_id, **body})
        else:
            self.expect("POST", f"/workflows/{workflow_id}/signal-with-start/{signal}",
                        {**body, "signal_input": [SIGNAL_INPUT], "request_id": f"{workflow_id}-start"})

    def signal(self, workflow_id: str, name: str) -> None:
        self.expect("POST", f"/workflows/{workflow_id}/signal/{name}", {"input": [SIGNAL_INPUT]})

    def run_status(self, workflow_id: str) -> str:
        return self.expect("GET", f"/workflows/{workflow_id}")["status"]

    def last_event(self, workflow_id: str) -> dict:
        """For a run with a short history."""
        return self.expect("GET", f"/workflows/{workflow_id}/runs/{self.run_id(workflow_id)}/history?page_size=1000")["events"][-1]

    def events(self, workflow_id: str) -> list[str]:
        """The types of the run's history events."""
        return [event["event_type"] for event in self.history(workflow_id)]

    def history(self, workflow_id: str) -> list[dict]:
        path, events, query = f"/workflows/{workflow_id}/runs/{self.run_id(workflow_id)}/history?page_size=1000", [], ""
        while query is not None:
            page = self.expect("GET", path + query)
            events += page["events"]
            query = f"&next_page_token={quote(page['next_page_token'])}" if page.get("next_page_token") else None
        return events

    def seconds_between(self, workflow_id: str, first: str, second: str) -> float:
        """The time between the first events of these types in a history of one page."""
        page = self.expect("GET", f"/workflows/{workflow_id}/runs/{self.run_id(workflow_id)}/history?page_size=1000")["events"]
        start, end = (next(event["timestamp"] for event in page if event["event_type"] == kind) for kind in (first, second))
        return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()

    def run_id(self, workflow_id: str) -> str:
        return self.expect("GET", f"/workflows/{workflow_id}")["run_id"]


def wait_for(what: str, seconds: float, check, worker: Worker) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        code = worker.exit_code()
        if code is not None:
            raise Failed(f"the worker ended with exit code {code} while the case waited for {what}")
        if time.monotonic() > deadline:
            raise Failed(f"no {what} within {seconds:.0f} seconds")
        time.sleep(0.25)


class Worker:
    """One SDK's worker on one task queue."""

    def __init__(self, sdk: str, tag: str, queue: str, mode: str, proxy: Proxy, token: str):
        self.sdk, self.tag, self.queue, self.proxy = sdk, tag, queue, proxy
        self.environment = {"SERVER_URL": f"http://127.0.0.1:{proxy.port}", "TOKEN": token, "TASK_QUEUE": queue, "MODE": mode}
        self.containers: list[Container] = []

    def start(self, name: str = "worker", **environment: str) -> None:
        settings = {**self.environment, "WORKER_ID": f"{self.queue}-{name}", **environment}
        self.containers.append(Container(
            f"{self.queue}-{name}", "--network", "host", "--init", "--memory", "512m", "--pids-limit", "256",
            *(part for key, value in settings.items() for part in ("--env", f"{key}={value}")), self.tag))

    def start_with_activity_poll(self, **environment: str) -> str:
        """Start a worker that gets the activity from an activity poll. Returns that poll's task queue.

        One PHP process gets its activity with the answer to the workflow
        task's completion. So PHP runs one process for each, on two queues.
        """
        if self.sdk != "php":
            self.start(**environment)
            return self.queue
        activities = f"{self.queue}-activities"
        self.start("workflow", ROLE="workflow", ACTIVITY_QUEUE=activities, **environment)
        self.start("activity", ROLE="activity", TASK_QUEUE=activities, **environment)
        return activities

    def __enter__(self) -> Worker:
        return self

    def __exit__(self, *_: Any) -> None:
        for container in self.containers:
            container.__exit__()

    def exit_code(self) -> int | None:
        return next((code for code in (c.exit_code() for c in self.containers) if code is not None), None)

    def logs(self) -> str:
        return "".join(container.logs() for container in self.containers)


def run_refused(case: Refused, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    first, second = f"{queue}-first", f"{queue}-second"
    if case.operation == "activity-admission":
        worker.start_with_activity_poll()
    else:
        worker.start()
    fault = proxy.add(Fault(first, case.operation, case.status, {
        "reason": case.reason, "message": case.reason, "error": case.reason, "recorded": False,
    }, times=case.times))
    server.start(first, queue, case.plan)
    wait_for(f"{case.operation} request of the first run", 60,
             lambda: fault.hit.is_set() or server.run_status(first) in CLOSED, worker)
    if not fault.hit.is_set():
        if case.operation != "activity-admission":
            raise Failed(f"the worker never sent the {case.operation} request")
        return {"first_run": "doesn't send it", "refused_requests": 0}
    note: dict[str, Any] = {}
    try:
        server.start(second, queue, case.plan)
        wait_for("completed second run", 60, lambda: server.run_status(second) in CLOSED, worker)
        if server.run_status(second) != "completed":
            raise Failed(f"the second run is {server.run_status(second)}")
        time.sleep(3)
        if worker.exit_code() is not None:
            raise Failed(f"the worker ended with exit code {worker.exit_code()} after the second run")
    except Failed as failure:
        if not case.may_stop or worker.exit_code() is None:
            raise
        note["worker"] = str(failure)
    note |= {"first_run": server.run_status(first), "refused_requests": len(fault.seen)}
    if len(fault.seen) > MOST_REFUSED:
        raise Failed(f"the worker sent the refused request {len(fault.seen)} times")
    return note


def stopped(worker: Worker, seconds: float) -> None:
    """Wait until the worker has ended with an error."""
    deadline = time.monotonic() + seconds
    while (code := worker.exit_code()) is None:
        if time.monotonic() > deadline:
            raise Failed(f"the worker still runs after {seconds:.0f} seconds")
        time.sleep(0.25)
    if code == 0:
        raise Failed("the worker stopped with exit code 0")


def check_error(log: str, case: RefusedToken, token: str) -> None:
    """The log names the status, and in the same line the kind if only one is refused. It never has the token."""
    if token in log:
        raise Failed("the worker's log contains the token")
    lines = [line for line in log.splitlines() if str(case.status) in line]
    if not lines:
        raise Failed(f"the worker's log doesn't name the status {case.status}")
    if case.kind and not any(re.search(KIND_WORDS[case.kind], line, re.IGNORECASE) for line in lines):
        raise Failed(f"no line of the worker's log names the status {case.status} and the {case.kind}")


def complete(name: str, queue: str, server: Server, worker: Worker, seconds: float = 60) -> None:
    run = f"{queue}-{name}"
    server.start(run, queue, plan())
    wait_for(f"completed {name} run", seconds, lambda: server.run_status(run) in CLOSED, worker)
    if server.run_status(run) != "completed":
        raise Failed(f"the {name} run is {server.run_status(run)}")


def refuse_for_a_while(refusal: TokenRefusal, worker: Worker) -> None:
    """Refuse requests until ``SHORT`` seconds after the first one. An open poll can delay that one."""
    began = time.monotonic()
    refusal.on = True
    wait_for("refused request", FIRST, lambda: refusal.first(began) is not None, worker)
    while (passed := time.monotonic() - refusal.first(began)) < SHORT:
        if worker.exit_code() is not None:
            raise Failed(f"the worker stopped {passed:.0f} seconds after the first refused request")
        time.sleep(0.25)
    refusal.on = False


def refuse_twice(queue: str, server: Server, refusal: TokenRefusal, worker: Worker) -> None:
    refuse_for_a_while(refusal, worker)
    complete("second", queue, server, worker)
    # The second run proves that a workflow poll succeeded, so the time starts again.
    refuse_for_a_while(refusal, worker)
    complete("third", queue, server, worker)


def refuse_until_limit(queue: str, server: Server, refusal: TokenRefusal, worker: Worker) -> None:
    refusal.on = True
    if refusal.kind == "workflow-completion":
        server.start(f"{queue}-second", queue, plan())
    stopped(worker, FIRST + LIMIT + LATE)
    if refusal.first() is None:
        raise Failed("the worker stopped before a request was refused")
    lasted = time.monotonic() - refusal.first()
    if not LIMIT - 1 <= lasted <= LIMIT + LATE:
        raise Failed(f"the worker stopped {lasted:.0f} seconds after the first refused request, the limit is {LIMIT}")


def run_refused_token(case: RefusedToken, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    refusal = proxy.token_refusal
    if case.when == "start":
        refusal.on = True
        worker.start()
        stopped(worker, 30)
    else:
        worker.start(REFUSED_LIMIT_SECONDS=str(LIMIT))
        complete("first", queue, server, worker)
        (refuse_twice if case.when == "twice" else refuse_until_limit)(queue, server, refusal, worker)
    check_error(worker.logs(), case, server.token)
    counts = {kind: len(times) for kind, times in refusal.seen.items()}
    # A poller that waits up to ten seconds between its requests sends fewer than 15. One that repeats a completion with
    # random delays of up to four seconds sends 33 on average, and more than 40 in one of a hundred cases.
    if max(counts.values()) > max(3 * MOST_REFUSED, 15 * POLLERS.get(worker.sdk, 1)):
        raise Failed(f"the worker sent refused requests in a tight loop: {counts}")
    return {"first_run": "goes on" if case.when == "twice" else "stops", "refused_requests": counts}


def run_idle(case: Idle, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    run = f"{queue}-run"
    cleanup = case.plan["mode"] == "cleanup"
    fault = None
    if case.renewal_fails:
        fault = proxy.add(Fault(run, "lease-renewal", 503, {"reason": "unavailable", "message": "unavailable"}, times=1))
    activities = worker.start_with_activity_poll(**IDLE)
    if cleanup:
        server.start(run, queue, case.plan)
        wait_for("first workflow task", 60, lambda: ("workflow-completion", 200) in proxy.requests.get(run, []), worker)
    held = HELD.get(worker.sdk, "activity")
    wait_for(f"{held} poll that is open for {case.wait} seconds", 90,
             lambda: proxy.longest_open_poll(activities, held) >= case.wait, worker)
    if cleanup:
        server.expect("POST", f"/workflows/{run}/cancel", {"cleanup_timeout_seconds": 60})
    else:
        server.start(run, queue, case.plan)
    wait_for("closed run", 90, lambda: server.run_status(run) in CLOSED, worker)
    status, waited = server.run_status(run), proxy.deliveries.get(run, 0.0)
    note = {"run": status, "poll_open_seconds": round(waited, 1), "requests": proxy.requests.get(run, [])}
    if status != ("cancelled" if cleanup else "completed"):
        raise Failed(f"the run is {status}")
    if held == "activity" and waited < case.wait - 1:
        raise Failed(f"the case proves nothing: the poll that brought the activity was open for {waited:.1f} seconds")
    starts, ends = worker.logs().count("activity starts"), worker.logs().count("activity ends")
    if (starts, ends) != (1, 1):
        raise Failed(f"the activity started {starts} times and ended {ends} times")
    if fault is not None:
        note["renewal_failed"] = fault.hit.is_set()
    return note


def run_stop(case: Stop, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    run = f"{queue}-run"
    worker.start(SHUTDOWN_SECONDS=str(STOP))
    server.start(run, queue, case.plan)
    wait_for("running activity", 60, lambda: "activity starts" in worker.logs(), worker)
    worker.containers[0].stop()
    deadline = time.monotonic() + STOP + STOP_LATE
    while (code := worker.exit_code()) is None:
        if time.monotonic() > deadline:
            raise Failed(f"the worker still runs {STOP + STOP_LATE} seconds after it was asked to stop")
        time.sleep(0.25)
    log, events = worker.logs(), server.events(run)
    note = {"run": "result delivered" if "ActivityCompleted" in events else "result lost", "exit_code": code,
            "reports": proxy.outage.reports, "events": events}
    if "activity ends" not in log or proxy.outage.began is None:
        raise Failed(f"the worker ended with exit code {code} before it reported the activity")
    if case.seconds is not None:
        if "ActivityCompleted" not in events:
            raise Failed(f"the result is lost, although the Server was away for only {case.seconds} seconds. "
                         f"The worker sent {proxy.outage.reports} reports and ended with exit code {code}")
        if code != 0:
            slow = [took for _, took, what in proxy.times if what.endswith("/complete 200") and took > SLOW_ANSWER]
            raise Failed(f"the result arrived, but the worker ended with exit code {code}"
                         + (f". The Server took {slow[-1]:.0f} seconds to answer it, so the worker isn't to blame" if slow else ""))
        return note
    if code == 0:
        raise Failed("the result is lost, but the worker ended with exit code 0")
    if not any("resilience.work" in line and run in line for line in log.splitlines()):
        raise Failed("no line of the worker's log names the activity and the workflow of the lost result")
    return note


def run_connection(case: Connection, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    worker.start()
    complete("first", queue, server, worker)
    proxy.breakage.on = True
    for number in range(2):
        run = f"{queue}-run-{number}"
        server.start(run, queue, case.plan)
        wait_for("completed run", CONNECTION_SECONDS, lambda run=run: server.run_status(run) in CLOSED, worker)
        if server.run_status(run) != "completed":
            raise Failed(f"the run is {server.run_status(run)}: {', '.join(server.events(run))}")
    time.sleep(3)
    if worker.exit_code() is not None:
        raise Failed(f"the worker ended with exit code {worker.exit_code()} after the runs")
    broken = sorted(set(proxy.breakage.broken))
    if missing := {"workflow-poll", "workflow-completion", "activity-result"} - set(broken):
        raise Failed(f"the case proves nothing: no {', '.join(sorted(missing))} was broken")
    return {"run": "completed", "broken": broken}


def run_lost_task(case: LostTask, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    if case.kind == "activity":
        worker.start_with_activity_poll()
    else:
        worker.start()
    complete("first", queue, server, worker)
    answer, run = proxy.lost_answer, f"{queue}-{'first' if case.kind == 'query' else 'run'}"
    answer.on = True
    with ThreadPoolExecutor(1) as pool:
        if case.kind == "query":
            query = pool.submit(server.expect, "POST", f"/workflows/{run}/query/state", {})
        else:
            server.start(run, queue, case.plan)
        wait_for(f"poll that brings a {case.kind} task", 30, lambda: answer.lost is not None, worker)
        wait_for(f"second answer with the lost {case.kind} task", LOST_TASK_OUTAGE + LOST_TASK_SECONDS,
                 lambda: answer.lost[0] in (task for task, _ in answer.handed_out), worker)
        if case.kind == "query" and query.result()["result"] != "done":
            raise Failed(f"the query's answer is {query.result()}")
    wait_for("completed run", 60, lambda: server.run_status(run) in CLOSED, worker)
    if server.run_status(run) != "completed":
        raise Failed(f"the run is {server.run_status(run)}: {', '.join(server.events(run))}")
    if attempts := {attempt for task, attempt in answer.handed_out if task == answer.lost[0]} - {answer.lost[1]}:
        raise Failed(f"the worker lost attempt {answer.lost[1]} of the task and got attempt {', '.join(map(str, attempts))}")
    if case.kind == "activity" and (starts := worker.logs().count("activity starts")) != 1:
        raise Failed(f"the activity started {starts} times")
    if not answer.refused:
        raise Failed("the case proves nothing: the worker didn't poll while the Server couldn't be reached")
    return {"run": "completed", "refused_requests": answer.refused}


def run_empty_server(case: EmptyServer, sdk: str, tag: str, queue: str, token: str, image: str) -> dict:
    """Each worker gets its own Servers, one after the other. The proxy keeps its address."""
    with server_container(f"{queue}-server", token, image) as first:
        server = Server(first.port(), token)
        server.wait_ready()
        with Proxy(server.port) as proxy:
            def replace(case: EmptyServer, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
                worker.start()
                complete("first", queue, server, worker)
                first.__exit__()
                with server_container(f"{queue}-empty-server", token, image) as second:
                    empty = Server(second.port(), token)
                    empty.wait_ready()
                    if empty.request("GET", f"/workflows/{queue}-first")[0] != 404:
                        raise Failed("the case proves nothing: the new Server knows the first run")
                    proxy.server_port = empty.port
                    complete("second", queue, empty, worker, EMPTY_SERVER_SECONDS)
                    time.sleep(3)
                    if worker.exit_code() is not None:
                        raise Failed(f"the worker ended with exit code {worker.exit_code()} after the second run")
                return {"run": "completed"}

            return judge(replace, {"sdk": sdk, "case": case.name}, tag, queue, case, server, proxy)


def run_signal(case: Signal, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    worker.start()
    in_time = 0
    for number in range(2 * SIGNAL_RUNS):
        run = f"{queue}-run-{number}"
        server.start(run, queue, case.plan, case.signal if case.with_start else None)
        if not case.with_start:
            wait_for("running activity", 60, lambda run=run: "ActivityStarted" in server.events(run), worker)
            time.sleep(0.5 + 0.08 * (number % SIGNAL_RUNS))
            server.signal(run, case.signal)
        try:
            wait_for("completed run", SIGNAL_SECONDS, lambda run=run: server.run_status(run) in CLOSED, worker)
        except Failed as failure:
            raise Failed(f"{failure}: {', '.join(server.events(run))}") from None
        events = server.events(run)
        if server.run_status(run) != "completed":
            raise Failed(f"the run is {server.run_status(run)}: {', '.join(events)}")
        if not case.with_start and events.index("SignalReceived") > events.index("ActivityCompleted"):
            continue  # The signal came too late to be there before the race.
        if "TimerScheduled" in events:
            raise Failed(f"the race started its timer, although the signal had arrived: {', '.join(events)}")
        in_time += 1
        if in_time == SIGNAL_RUNS:
            return {"run": "completed"}
    raise Failed(f"only {in_time} of {2 * SIGNAL_RUNS} signals arrived before the activity ended")


def run_counted_signals(case: CountedSignals, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    worker.start()
    for number in range(SIGNAL_RUNS):
        run = f"{queue}-run-{number}"
        server.start(run, queue, case.plan)
        wait_for("first activity", 60, lambda run=run: "ActivityScheduled" in server.events(run), worker)
        for _ in range(case.plan["signals"]):
            server.signal(run, "go")
        try:
            wait_for("completed run", SIGNAL_SECONDS, lambda run=run: server.run_status(run) in CLOSED, worker)
        except Failed as failure:
            raise Failed(f"{failure}: {', '.join(server.events(run))}") from None
        if server.run_status(run) != "completed":
            raise Failed(f"the run is {server.run_status(run)}: {', '.join(server.events(run))}")
    return {"run": "completed"}


def run_refused_condition(case: RefusedCondition, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    worker.start()
    run = f"{queue}-run"
    server.start(run, queue, case.plan)
    wait_for("open condition", 60, lambda: "ConditionWaitOpened" in server.events(run), worker)
    time.sleep(REFUSAL_AFTER if case.ends_after else 0)
    server.signal(run, "go")
    try:
        wait_for("applied signal", SIGNAL_SECONDS, lambda: "SignalApplied" in server.events(run), worker)
    except Failed as failure:
        raise Failed(f"{failure}: {', '.join(server.events(run))}") from None
    worker.containers.pop().end()
    worker.start("second")  # It has no run in its cache.
    if not case.ends_after:
        time.sleep(2)
        if server.run_status(run) in CLOSED:
            raise Failed(f"the signal ended the race: {', '.join(server.events(run))}")
        server.signal(run, "halt")
    try:
        wait_for("completed run", SIGNAL_SECONDS, lambda: server.run_status(run) in CLOSED, worker)
    except Failed as failure:
        raise Failed(f"{failure}: {', '.join(server.events(run))}") from None
    if server.run_status(run) != "completed":
        raise Failed(f"the run is {server.run_status(run)}: {', '.join(server.events(run))}")
    seconds = server.seconds_between(run, "ConditionWaitOpened", "SelectionResolved")
    if case.ends_after and not case.ends_after - 1 <= seconds <= case.ends_after + REFUSAL_AFTER / 2:
        raise Failed(f"the race took {seconds:.1f} s instead of {case.ends_after}: {', '.join(server.events(run))}")
    return {"run": "completed", "race_seconds": round(seconds, 1)}


def run_updated_condition(case: UpdatedCondition, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    worker.start()
    run = f"{queue}-run"
    server.start(run, queue, case.plan)
    wait_for("open conditions", 60, lambda: server.events(run).count("ConditionWaitOpened") == case.opened, worker)
    server.expect("POST", f"/workflows/{run}/update/add", {"input": [SIGNAL_INPUT]})
    try:
        wait_for("completed run after the update", SIGNAL_SECONDS, lambda: server.run_status(run) in CLOSED, worker)
    except Failed as failure:
        raise Failed(f"{failure}: {', '.join(server.events(run))}") from None
    if server.run_status(run) != "completed":
        raise Failed(f"the run is {server.run_status(run)}: {', '.join(server.events(run))}")
    return {"run": "completed"}


def run_changed_value(case: ChangedValue, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    worker.start()
    run = f"{queue}-run"
    server.start(run, queue, case.plan)
    wait_for("timer", 60, lambda: "TimerScheduled" in server.events(run) or server.run_status(run) in CLOSED, worker)
    worker.containers.pop().end()
    worker.start("second")  # It has no run in its cache.
    wait_for("completed run", SIGNAL_SECONDS, lambda: server.run_status(run) in CLOSED, worker)
    if server.run_status(run) != "completed":
        raise Failed(f"a list doesn't hold what it should: {', '.join(server.events(run))}")
    return {"run": "completed"}


def run_failure_before_step(case: FailureBeforeStep, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    worker.start()
    run = f"{queue}-run"
    server.start(run, queue, case.plan)
    wait_for("failed activity", 60, lambda: "ActivityFailed" in server.events(run) or server.run_status(run) in CLOSED, worker)
    wait_for("failed run", SIGNAL_SECONDS, lambda: server.run_status(run) in CLOSED, worker)
    events = server.events(run)
    if server.run_status(run) != "failed" or "ActivityFailed" not in events:
        raise Failed(f"the run is {server.run_status(run)}: {', '.join(events)}")
    if "sold out" not in json.dumps(server.last_event(run)):
        raise Failed(f"the run failed for another reason: {json.dumps(server.last_event(run))[:500]}")
    return {"run": "failed with the activity's error"}


def run_history(case: History, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    worker.start()
    run = f"{queue}-run"
    server.start(run, queue, case.plan)
    for _ in range(HISTORY_SIGNALS):
        server.signal(run, "go")
    wait_for("applied signals", 60, lambda: server.events(run).count("SignalApplied") == HISTORY_SIGNALS, worker)
    count = len(server.events(run))
    worker.start("history", ROLE="history", WORKFLOW_ID=run, RUN_ID=server.run_id(run))
    reader = worker.containers[-1]
    deadline = time.monotonic() + HISTORY_SECONDS
    while reader.exit_code() is None and time.monotonic() < deadline:
        time.sleep(0.25)
    if reader.exit_code() != 0:
        raise Failed(f"the client didn't read {count} events within {HISTORY_SECONDS} seconds: exit code {reader.exit_code()}")
    line = next((line for line in reader.logs().splitlines() if line.startswith("history ")), "history []")
    read, after = json.loads(line.removeprefix("history ")), len(server.events(run))
    # The worker may still have recorded something when the client began to read.
    if read != list(range(1, len(read) + 1)) or not count <= len(read) <= after:
        raise Failed(f"the client read {len(read)} events, {len(set(read))} of them different, and the history has {count} to {after}")
    return {"run": f"{len(read)} events"}


def run_history_pages(case: HistoryPages, queue: str, server: Server, proxy: Proxy, worker: Worker) -> dict:
    settings = {"KEEP_RUNS": "10"} if case.kept else {}
    worker.start(**settings)
    run, pages = f"{queue}-run", proxy.pages
    server.start(run, queue, case.plan, workflow_type="resilience.count")
    first = HISTORY_SIGNALS - case.goes_on
    for _ in range(first):
        server.signal(run, "go")
    wait_for("applied signals", 60, lambda: server.events(run).count("SignalApplied") == first, worker)
    if not case.kept:
        worker.containers.pop().end()
        if case.goes_on:
            pages.meanwhile = lambda: server.signal(run, "go")
            server.signal(run, "go")
        worker.start("second")
    wait_for("the timer", 60, lambda: "TimerScheduled" in server.events(run), worker)
    if case.goes_on:
        seen = next(event["payload"]["delay_seconds"] for event in server.history(run) if event["event_type"] == "TimerScheduled") - 1000
        if not pages.interrupted or pages.failed:
            raise Failed("the worker failed the task" if pages.failed else "the workflow task read only one page")
        if seen != HISTORY_SIGNALS:
            raise Failed(f"the task had {HISTORY_SIGNALS} signals, and the workflow saw {seen}")
        return {"run": "saw only the task's events"}
    def ask() -> tuple[int, dict]:
        return server.request("POST", f"/workflows/{run}/query/received", {"input": []})

    if case.missing:  # with every page, the worker answers
        if (whole := ask()[1]).get("result") != HISTORY_SIGNALS:
            raise Failed(f"the query failed with every page: {json.dumps(whole)[:300]}")
        pages.missing = case.missing
    status, answer = ask()
    updated, update = server.request("POST", f"/workflows/{run}/update/check", {
        "input": [{"received": HISTORY_SIGNALS}], "request_id": f"{run}-check", "wait_for": "completed", "wait_timeout_seconds": 20})
    told = f"the query answered {status}: {json.dumps(answer)[:300]}; the update answered {updated}: {json.dumps(update)[:900]}"
    accepted = "UpdateAccepted" in server.events(run)
    if case.missing:
        if pages.withheld != {"query", "update_validation"}:
            raise Failed(f"the proxy withheld a page of {sorted(pages.withheld) or 'nothing'}; {told}")
        if status < 400 or accepted:
            raise Failed(f"the worker answered from a part of the history; {told}")
        if update.get("reason") != "update_validation_worker_failed":
            raise Failed(f"the worker blames the validator; {told}")
        return {"run": "reported"}
    if status != 200 or answer.get("result") != HISTORY_SIGNALS or not accepted:
        raise Failed(f"not every signal counted; {told}")
    if case.kept and min(pages.kept.get(kind, 0) for kind in ("query", "update_validation")) == 0:
        raise Failed(f"the worker didn't use the run that it still had: {pages.kept}")
    if not case.kept and min(pages.read.get(kind, 0) for kind in ("query", "update_validation")) < 2:
        raise Failed(f"the history came in too few pages: {pages.read}")
    return {"run": f"{sum(pages.read.values())} pages"}


def run_case(sdk: str, tag: str, name: str, server: Server, proxy: Proxy, prefix: str, image: str) -> dict:
    case = CASES[name]
    queue = f"{prefix}-{sdk}-{hashlib.sha256(name.encode()).hexdigest()[:8]}"
    result: dict[str, Any] = {"sdk": sdk, "case": name}
    if isinstance(case, RefusedToken):
        # Its own proxy, because it refuses requests that don't name a run.
        with Proxy(server.port, TokenRefusal(case.status, case.reason, case.kind)) as own:
            return judge(run_refused_token, result, tag, queue, case, server, own)
    if isinstance(case, Stop):
        with Proxy(server.port, outage=Outage(case.hanging, case.seconds)) as own:
            return judge(run_stop, result, tag, queue, case, server, own)
    if isinstance(case, Connection):
        with Proxy(server.port, breakage=Breakage(case.how)) as own:
            return judge(run_connection, result, tag, queue, case, server, own)
    if isinstance(case, LostTask):
        with Proxy(server.port, lost_answer=LostAnswer(case.kind, LOST_TASK_OUTAGE)) as own:
            return judge(run_lost_task, result, tag, queue, case, server, own)
    if isinstance(case, HistoryPages):
        with Proxy(server.port, pages=Pages()) as own:
            return judge(run_history_pages, result, tag, queue, case, server, own)
    if isinstance(case, EmptyServer):
        return run_empty_server(case, sdk, tag, queue, server.token, image)
    judged = {Signal: run_signal, CountedSignals: run_counted_signals, RefusedCondition: run_refused_condition, UpdatedCondition: run_updated_condition,
              ChangedValue: run_changed_value, FailureBeforeStep: run_failure_before_step, History: run_history, Refused: run_refused, Idle: run_idle}[type(case)]
    return judge(judged, result, tag, queue, case, server, proxy)


def judge(run, result: dict, tag: str, queue: str, case: Any, server: Server, proxy: Proxy) -> dict:
    started = time.monotonic()
    with Worker(result["sdk"], tag, queue, case.plan["mode"], proxy, server.token) as worker:
        try:
            result |= {"passed": True, **run(case, queue, server, proxy, worker)}
        except (Failed, RuntimeError, OSError) as failure:
            result |= {"passed": False, "failure": str(failure), "log": worker.logs()[-3000:],
                       "requests": {key: value[-20:] for key, value in proxy.requests.copy().items() if key.startswith(queue)},
                       "times": [f"{began - proxy.started:.1f}s +{took:.1f}s {what}" for began, took, what in proxy.times[-40:]]}
    result["seconds"] = round(time.monotonic() - started, 1)
    return result


def classify(results: list[dict], known: dict[tuple[str, str], str]) -> tuple[list[dict], list[dict]]:
    """The failures that aren't known, and the known failures that pass."""
    unexpected = [r for r in results if not r["passed"] and (r["sdk"], r["case"]) not in known]
    stale = [r for r in results if r["passed"] and (r["sdk"], r["case"]) in known]
    return unexpected, stale


def cell(result: dict | None, known: dict) -> str:
    if result is None:
        return ""
    if result["passed"]:
        return "worker stopped" if "worker" in result else f"ok ({result.get('first_run', result.get('run'))})"
    issue = known.get((result["sdk"], result["case"]))
    return f"[known failure]({issue})" if issue else "**FAILED**"


def summary(results: list[dict], known: dict, versions: dict[str, str], image: str) -> str:
    sdks = [sdk for sdk in SDKS if any(r["sdk"] == sdk for r in results)]
    cells = {(r["sdk"], r["case"]): r for r in results}
    lines = ["# Worker resilience", "", f"Server: `{image}`", "",
             "| Case | " + " | ".join(f"{sdk} {versions[sdk]}" for sdk in sdks) + " |", "| --- " * (len(sdks) + 1) + "|"]
    lines += [f"| `{name}` | " + " | ".join(cell(cells.get((sdk, name)), known) for sdk in sdks) + " |"
              for name in dict.fromkeys(r["case"] for r in results)]
    return "\n".join(lines) + "\n"


def run_cases(sdks: list[str], names: list[str], image: str, prefix: str, parallel: int, known: dict) -> list[dict]:
    """Start the Server and the proxy, and run every case with every SDK."""
    tags = {sdk: build(sdk) for sdk in sdks}
    token = secrets.token_hex(16)
    results = []
    with server_container(f"{prefix}-server", token, image) as container:
        server = Server(container.port(), token)
        server.wait_ready()
        with Proxy(server.port) as proxy, ThreadPoolExecutor(parallel) as pool:
            jobs = [pool.submit(run_case, sdk, tags[sdk], name, server, proxy, prefix, image) for name in names for sdk in sdks
                    if sdk in getattr(CASES[name], "sdks", SDKS)]
            for job in jobs:
                result = job.result()
                results.append(result)
                failed = "known" if (result["sdk"], result["case"]) in known else "FAIL "
                print(f"{'ok   ' if result['passed'] else failed} {result['sdk']:10} {result['case']} "
                      f"({result['seconds']}s) {result.get('failure', '')}", flush=True)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sdk", action="append", choices=SDKS,
                        help="repeatable, default $WORKER_RESILIENCE_SDK or all")
    parser.add_argument("--case", action="append", help="a case or the start of its name, repeatable, default all")
    parser.add_argument("--image", help="the Server image, default $WORKER_RESILIENCE_IMAGE or the qualified one",
                        default=os.environ.get("WORKER_RESILIENCE_IMAGE") or json.loads(TUPLE.read_text())["serverImage"])
    parser.add_argument("--parallel", type=int, default=8, help="how many cases run at the same time")
    parser.add_argument("--prefix", default="worker-resilience", help="how container names start")
    parser.add_argument("--report", type=Path, help="write a JSON report here")
    parser.add_argument("--list", action="store_true", help="list the cases")
    args = parser.parse_args(argv)
    names = [name for name in CASES if not args.case or name.startswith(tuple(args.case))]
    if args.list or not names:
        print("\n".join(names or ["No case has that name."]))
        return 0 if names else 2

    chosen = os.environ.get("WORKER_RESILIENCE_SDK")
    sdks = args.sdk or ([chosen] if chosen else list(SDKS))
    known, versions = load_known(), pinned_versions()
    results = run_cases(sdks, names, args.image, f"{args.prefix}-{secrets.token_hex(3)}", args.parallel, known)
    unexpected, stale = classify(results, known)
    for result in unexpected:
        print(f"\n--- {result['sdk']} {result['case']}: {result['failure']}\n{result['requests']}\n" + "\n".join(result['times']) + f"\n{result['log']}")
    mistakes = [result for result in stale if is_mistake(result["sdk"], f"the case {result['case']} of worker resilience")]
    text = summary(results, known, versions, args.image)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write(text)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({"image": args.image, "versions": versions, "results": results}, indent=2) + "\n")
    return 1 if unexpected or mistakes else 0


if __name__ == "__main__":
    sys.exit(main())
