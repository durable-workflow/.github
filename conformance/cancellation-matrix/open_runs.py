"""Begins runs with one version of an SDK and ends them with another, on a real Server.

python3 open_runs.py --sdk go --old COMMAND --new COMMAND [--suite children] [--points middle|all] [--report DIRECTORY]

The cases are those of run.py. Each case first runs with the old worker alone: that says how many workflow tasks it has,
and whether the old version can finish it. Then it runs again for each point: after the nth workflow task the old worker
is stopped, and the new one goes on. `--points middle` takes one point in the middle, `all` takes every one, and
`--kill` ends the old worker at once in place of asking it to stop.

With `--server` everything runs there. With `--image` and `--next-image`, the script starts the Server itself: runs begin
on the first image, and between the two workers the second one takes over its database.

A run that goes wrong with the switch is a finding, unless the old version goes wrong in the same way, or the run's history
has a reason (REASONS) whose numbers fit. For whoever looks into a finding, both versions get each workflow task after the
switch once more with the same history, and the whole run is repeated: once from the old version to the old one, and twice
as before.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import ci
import run as matrix
from proxy import Proxy
from rawproto.http import ProtocolError

# How much longer than in run.py something may take. A task that the old worker had is offered again after 60 seconds.
PATIENCE = 90
# An activity that a killed worker had is offered again after 300 seconds.
KILLED_PATIENCE = 330
STOPPING_SECONDS = 15
# A run's own cleanup time in seconds, longer than the Server keeps a task for a worker that is gone.
CLEANUP, KILLED_CLEANUP = 120, 420
BATCH = 12
# The batch waits this long for its slower cases before the Server is replaced. Their old worker then goes on with the new one.
SLOWEST = 40


class Servers:
    """The Server that a batch of cases uses, and the one that takes over its database. All requests go through `front`."""

    def __init__(self, first: str, then: str | None):
        self.then = then
        self.address = ci.start_server(first, keep=True)
        self.front = Proxy(self.address)
        self.gate = self.front.gate("", closed=False)

    def replace(self) -> None:
        self.front.set(self.gate, True)
        deadline = time.monotonic() + 12
        while self.front.passing and time.monotonic() < deadline:
            time.sleep(0.1)
        subprocess.run(["docker", "stop", ci.CONTAINER], check=True, stdout=subprocess.DEVNULL)
        ci.remove_server()
        self.address = ci.start_server(self.then, keep=True)
        self.front.port = int(self.address.rsplit(":", 1)[1])
        self.front.set(self.gate, False)

    def close(self) -> None:
        if self.front.broken:
            print(f"{len(self.front.broken)} requests got no answer from the Server, for example {self.front.broken[0][:300]}. Its container and the end of its log:", flush=True)
            subprocess.run(["docker", "ps", "-a", "--filter", f"name={ci.CONTAINER}", "--format", "{{.Status}}"], check=False)
            subprocess.run(["docker", "logs", "--tail", "20", ci.CONTAINER], check=False)
        self.front.open()
        self.front.close()
        ci.remove_server()
        subprocess.run(["docker", "volume", "rm", "-f", ci.VOLUME], check=False, stdout=subprocess.DEVNULL)


class Meeting:
    """The Server is replaced once, when the cases of a batch have come to their point or have ended."""

    def __init__(self, servers: Servers, cases: int):
        self.servers, self.missing = servers, cases
        self.lock, self.replaced = threading.Condition(), threading.Event()
        threading.Thread(target=self.wait, daemon=True).start()

    def wait(self) -> None:
        with self.lock:
            self.lock.wait_for(lambda: self.missing <= 0, SLOWEST)
        try:
            self.servers.replace()
        except (SystemExit, subprocess.CalledProcessError) as error:
            print(f"the Server couldn't be replaced: {error}", flush=True)
            os._exit(1)  # without a Server, every other case would only wait
        self.replaced.set()

    def here(self) -> None:
        with self.lock:
            self.missing -= 1
            self.lock.notify_all()


class Switch:
    """One case: stops the old worker after a number of workflow tasks and starts the new one."""

    def __init__(self, options, case: dict, after: int | None, meeting: Meeting | None):
        self.options, self.case, self.after, self.meeting = copy.copy(options), case, after, meeting
        self.lock, self.switched, self.events, self.told = threading.RLock(), False, None, False
        self.workers: list[Taken] = []
        self.histories: dict[str, list] = {}
        self.options.make_worker, self.options.attach = self.make, self.attach
        self.options.patience = 0 if not after else KILLED_PATIENCE if options.kill else PATIENCE
        self.tasks = 0
        self.stopped_at, self.gone_at, self.left, self.held = None, None, [], []

    def attach(self, run) -> None:
        self.run, self.polls = run, run.proxy.gate(r"-tasks/poll$", closed=False)
        run.proxy.on_done = self.done
        drive, close, drained = run.drive, run.close, run.drained

        def driven():
            events = drive()
            self.tasks = run.proxy.done
            return events

        def closed():
            self.tell()
            with self.lock:
                self.keep()
                self.tasks = self.tasks or run.proxy.done
                close()

        def polls_drained(gate) -> None:
            # The case holds the answer of a step and now the polls. If the worker with that answer is gone,
            # another one has to do the step first, and for that it needs its polls.
            with self.lock:
                again = [(held, before) for held, before in self.held if held.closed]
                self.held = []
            for held, before in again:
                run.proxy.set(gate, False)
                run.wait("the step's own result from the new worker", lambda held=held, before=before: held.waiting > before)
                run.proxy.set(gate, True)
            drained(gate)

        run.drive, run.close, run.drained = driven, closed, polls_drained

    def make(self, command, *rest) -> "Taken":
        with self.lock:
            worker = Taken(self, self.options.new if self.switched else command, *rest)
            self.workers.append(worker)
            return worker

    def done(self, done: int) -> None:
        if done == self.after:
            self.run.proxy.set(self.polls, True)
            threading.Thread(target=self.take_over, daemon=True).start()

    def tell(self) -> None:
        if self.meeting and not self.told:
            self.told = True
            self.meeting.here()

    def take_over(self) -> None:
        run = self.run
        with self.lock:
            self.stopped_at = time.time()
            for worker in self.workers:
                worker.leave(self.options.kill)
            # An answer that was held when its worker left still waits at its gate, but it counts no more.
            self.held = [(gate, gate.waiting) for gate in run.proxy.gates if gate.closed and gate.waiting and gate is not self.polls]
            # The Server gives these to another worker only after the time that the old one had for them.
            self.left = list(run.proxy.open_tasks.values())
            run.proxy.open_tasks.clear()
            self.gone_at = time.time()
            if any(task["kind"] == "activity" for task in self.left):
                self.options.patience = KILLED_PATIENCE
            try:
                self.events = len(run.events()) if run.run_id else 0
            except (ProtocolError, OSError):
                self.events = 0
            self.tell()
            if self.meeting:
                self.meeting.replaced.wait(SLOWEST + 90)
            self.switched, run.proxy.kept = True, []
            for worker in self.workers:
                worker.come(self.options.new)
        self.run.proxy.set(self.polls, False)

    def keep(self) -> None:
        """Keeps the complete histories of the run and its children."""
        run = self.run
        try:
            self.histories = {"run": run.events()} if run.run_id else {}
            for event in self.histories.get("run", []):
                if event["event_type"] == "ChildRunStarted":
                    child = event["payload"]
                    self.histories[child["child_workflow_run_id"]] = run.cp.history(child["child_workflow_instance_id"], child["child_workflow_run_id"])
        except (ProtocolError, OSError):
            pass

    def answer(self, command: list[str], task: dict) -> str:
        """What a fresh worker of a version does with a workflow task that another one got after the switch: its first request about it."""
        proxy = Proxy(self.options.server)
        body = json.loads(task["data"])
        shift = time.time() + 60
        for holder in (body, body["task"]):
            if "lease_expires_at" in holder:
                holder["lease_expires_at"] = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(shift))
        proxy.instead = {"task_id": task["task_id"], "data": json.dumps(body), "pages": self.run.proxy.pages}
        worker = matrix.Worker(command, proxy.url, self.options.token, self.run.queue, 0, {"RELEASE": str(self.run.release)} | self.run.settings)
        deadline = time.monotonic() + 30
        while proxy.first_request is None and worker.process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        worker.stop(3)
        proxy.close()
        if proxy.first_request is None:
            return "no answer: " + " / ".join(worker.output[-3:])[-300:]
        return shape(**proxy.first_request)

    def replay(self) -> list[dict]:
        """Both versions get each workflow task again that the new worker got, with the same history. So a fault in the replay shows each time."""
        tasks = {}
        for number, task in enumerate(self.kept, 1):  # a task that failed comes again with the same history
            given = json.loads(task["data"])["task"]
            tasks.setdefault((task["run_id"], given.get("total_history_events"), len(given.get("history_events") or [])), (number, task))
        return [{"task": number, "old": self.answer(self.options.worker, task), "new": self.answer(self.options.new, task)} for number, task in list(tasks.values())[:8]]

    def go(self) -> dict:
        result = matrix.run_case(self.options, self.case)
        self.kept = self.run.proxy.kept or []
        if self.switched and (self.options.replay or result["wrong"] and self.case["id"] not in self.options.unfinished):
            result["replayed"] = self.replay()
        return {**result, "after": self.after, "switched": self.switched, "events_before": self.events, "tasks": self.tasks, "histories": self.histories,
                "stopped_at": self.stopped_at, "gone_at": self.gone_at, "left": self.left, "killed": self.options.kill, "same": self.options.new == self.options.worker, "case": self.case}


def shape(route: str, body: str) -> str:
    """An answer without what differs from one worker to the next: its route, and the commands or the error in it."""
    try:
        said = json.loads(body)
    except ValueError:
        said = {}
    if "commands" in said:
        steps = [" ".join(str(command[key]) for key in ("type", "activity_type", "workflow_type", "sequence") if command.get(key) is not None) for command in said["commands"]]
        return f"{route}: {', '.join(steps) or 'no command'}"
    failure = said.get("failure") or {}
    return f"{route}: {failure.get('message', '')[:300]}" if failure else route


class Taken(matrix.Worker):
    """A worker whose process another version can replace."""

    def __init__(self, switch: Switch, command, *rest):
        self.switch, self.rest, self.left = switch, rest, False
        super().__init__(command, *rest)

    def leave(self, kill: bool) -> None:
        """Stops the process, unless the case has done that itself."""
        if self.process.poll() is not None or self.stopped:
            return
        self.stopped = self.left = True
        if not kill:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(STOPPING_SECONDS)
            except subprocess.TimeoutExpired:
                kill = True
        if kill:
            self.process.kill()
            self.process.wait()

    def come(self, command) -> None:
        if not self.left:
            return
        # What the old worker reported isn't the new one's fault. The names of steps stay, because cases count them.
        before = ["old: " + line.replace("task failed", "task went wrong") if line.startswith(("error", "warn")) or "failed" in line or "level=ERROR" in line else line for line in self.output]
        new = matrix.Worker(command, *self.rest)
        new.output[:0] = [*before, "== the new worker"]
        self.output, self.process = new.output, new.process
        self.stopped = self.left = False

    def stop(self, wait: float = 15) -> None:
        with self.switch.lock:
            super().stop(wait)


def seconds(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp).timestamp()


def only_attempt(result: dict) -> str | None:
    """The old worker was doing the only attempt of an activity when it left."""
    events = result["histories"].get("run", [])
    began = {event["payload"]["activity_execution_id"]: seconds(event["timestamp"]) for event in events if event["event_type"] == "ActivityStarted"}
    given_back = KILLED_PATIENCE if result["killed"] else 5
    for event in events:
        if event["event_type"] not in ("ActivityFailed", "ActivityTimedOut"):
            continue
        activity, ended = event["payload"]["activity"], seconds(event["timestamp"])
        start, limit = began.get(activity["id"], ended), (activity.get("retry_policy") or {}).get("max_attempts")
        if limit and activity["attempt_count"] == limit and start <= result["gone_at"] and result["stopped_at"] <= ended <= result["gone_at"] + given_back:
            return (f"{activity['type']} had {limit} of {limit} attempts. It began {result['gone_at'] - start:.1f} s before the old worker was gone, "
                    f"and failed {ended - result['stopped_at']:.1f} s after its stop began")
    return None


# Why a run may go wrong after a switch through no fault of the new version. A reason counts only if the numbers in the
# run's history fit (`rule`), and if everything that went wrong looks like it (`says`). Any other run is a finding.
REASONS = [
    {"name": "the old worker left during an activity's only attempt", "rule": only_attempt,
     "says": r"(?s)(shut down or was deregistered before the activity finished|activity_lease_expired).*attempt (\d+) of \2"},
]


def reason(result: dict) -> str | None:
    for entry in REASONS:
        if all(re.search(entry["says"], line) for line in result["wrong"]) and (numbers := entry["rule"](result)):
            return f"{entry['name']}: {numbers}"
    return None


def alike(first: list[str], second: list[str]) -> bool:
    """Whether two runs went wrong in the same way, apart from IDs and times."""
    return bool(first) and [re.sub(r"[0-9A-Z]{26}|\d+", "", line) for line in first] == [re.sub(r"[0-9A-Z]{26}|\d+", "", line) for line in second]


KNOWN, KNOWN_FAULT = [], "fail as an entry in known-failures.json says"
GOES_ON, OLD_TOO, EXPLAINED = "go on", "the old version can't finish them either", "have a reason that isn't the new version"
BEFORE, REPLAY, UNEXPLAINED = "ended before the switch", "FAIL IN THE REPLAY", "UNEXPLAINED"


def verdict(result: dict, alone: dict, control: list[str]) -> str:
    """How a run ended. Only the last two are findings, and each of them makes the check red."""
    if not result["wrong"]:
        return GOES_ON if result["switched"] else BEFORE
    if any("/fail" in task["new"] and (result["same"] or "/fail" not in task["old"]) for task in result.get("replayed", [])):
        return REPLAY
    if result.get("broken") or alone.get("broken"):
        return UNEXPLAINED  # a lost connection of the test isn't the old version's fault either
    if alone["wrong"] or alike(result["wrong"], control):
        return OLD_TOO
    if any(matrix.explains(entry, result["case"], result) for entry in KNOWN):
        return KNOWN_FAULT
    result["reason"] = reason(result) if result["switched"] else None
    return EXPLAINED if result["reason"] else UNEXPLAINED


def points(alone: dict, which: str) -> list[int]:
    # Where the old version stands still, the new one may take over after its last task, too.
    tasks = alone["tasks"] + bool(alone["wrong"])
    if tasks < 2:
        return []
    return list(range(1, tasks)) if which == "all" else [max(1, tasks // 2)]


def run_all(options, jobs: list[tuple[dict, int | None]]) -> list[dict]:
    """Runs each case with its point, in batches if the Server has to be replaced."""
    if options.server:
        with ThreadPoolExecutor(options.parallel) as pool:
            return list(pool.map(lambda job: Switch(options, *job, None).go(), jobs))
    results = []
    if not options.next_image or jobs[0][1] is None:
        servers, mine = Servers(options.image, None), copy.copy(options)
        try:
            mine.server = servers.front.url
            with ThreadPoolExecutor(options.parallel) as pool:
                return list(pool.map(lambda job: Switch(mine, *job, None).go(), jobs))
        finally:
            servers.close()
    for first in range(0, len(jobs), BATCH):
        batch, mine = jobs[first:first + BATCH], copy.copy(options)
        servers = Servers(options.image, options.next_image)
        try:
            mine.server = servers.front.url
            meeting = Meeting(servers, len(batch))
            with ThreadPoolExecutor(len(batch)) as pool:
                results += pool.map(lambda job: Switch(mine, *job, meeting).go(), batch)
        finally:
            servers.close()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sdk", required=True)
    parser.add_argument("--old", dest="worker", type=shlex.split, required=True, help="the command that starts the worker that begins the runs")
    parser.add_argument("--new", type=shlex.split, required=True, help="the command that starts the one that ends them")
    parser.add_argument("--suite", action="append", choices=sorted(matrix.SUITES), help="repeatable; by default all that the SDK has")
    parser.add_argument("--case", action="append", help="run only cases whose ID contains this (repeatable)")
    parser.add_argument("--points", choices=("middle", "all"), default="middle")
    parser.add_argument("--kill", action="store_true", help="end the old worker at once")
    parser.add_argument("--replay", action="store_true", help="give both versions each workflow task again also for runs that go on")
    parser.add_argument("--server", help="a Server that is running")
    parser.add_argument("--image", help="the Server that this script starts")
    parser.add_argument("--next-image", help="the Server that takes over before the new worker comes")
    parser.add_argument("--token", default=ci.TOKEN)
    parser.add_argument("--parallel", type=int, default=0)
    parser.add_argument("--poll-seconds", type=float, default=2)
    parser.add_argument("--report", type=Path, help="a directory for the results and the complete histories")
    options = parser.parse_args()
    if bool(options.server) == bool(options.image):
        parser.error("name either --server or --image")
    options.parallel = options.parallel or (8 if options.sdk == "php" else 12 if options.kill else 8)  # killed runs mostly wait
    options.workers, options.ends, options.small = "uncached", None, False
    matrix.CLEANUP_SECONDS = KILLED_CLEANUP if options.kill else CLEANUP
    findings = 0
    for suite in options.suite or ("cases", "exits", *ci.SUITES):
        document = json.loads((matrix.HERE / f"{suite}-v1.json").read_text())
        options.suite, options.document, options.no_shield = suite, document, document.get("no_shield", [])
        cases = [case for case in document["cases"] if options.sdk in case.get("only", [options.sdk]) and options.sdk not in case.get("except", [])]
        if options.sdk != "typescript":  # as in ci.py: the other workers don't know the other cases of these two
            cases = [case for case in cases if suite != "cases" and (suite != "exits" or "scope_in_shield" in case["id"] and options.sdk not in options.no_shield)]
        if options.case:
            cases = [case for case in cases if any(part in case["id"] for part in options.case)]
        if not cases:
            continue
        alone = {result["id"]: result for result in run_all(options, [(case, None) for case in cases])}
        listed = json.loads((matrix.HERE / "known-failures.json").read_text())
        KNOWN[:] = [*listed["server"], *listed["refused"].get(options.sdk, [])] if suite == "cases" else [*listed.get(suite, {}).get("server", []), *listed.get(suite, {}).get(options.sdk, [])]
        for case in cases:
            result = alone[case["id"]]
            known = any(matrix.explains(entry, case, result) for entry in KNOWN)
            if result["wrong"] and options.new == options.worker:
                findings += not known
                print(f"{'KNOWN' if known else 'UNEXPLAINED'} without a stop: {case['id']}: {result['wrong'][0][:400]}", flush=True)
        options.unfinished = {name for name, result in alone.items() if result["wrong"]}
        jobs = [(case, point) for case in cases for point in points(alone[case["id"]], options.points)]
        results = run_all(options, jobs) if jobs else []
        # Would the run have gone on with the old version? The same switch again, from the old worker to another old one.
        # Two more runs with the new version are only a hint for whoever looks for the reason: they meet other moments.
        doubtful = {(result["id"], result["after"]) for result in results if result["wrong"] and not alone[result["id"]]["wrong"]}
        once_more = [(case, point) for case, point in jobs if (case["id"], point) in doubtful]
        control = copy.copy(options)
        control.new = options.worker
        unchanged = {(other["id"], other["after"]): other["wrong"] for other in (run_all(control, once_more) if once_more and options.new != options.worker else [])}
        again = run_all(options, once_more * 2) if once_more else []
        counts = dict.fromkeys((GOES_ON, OLD_TOO, KNOWN_FAULT, EXPLAINED, BEFORE, REPLAY, UNEXPLAINED), 0)
        for result in results:
            key = result["id"], result["after"]
            result["with_the_old_one"] = unchanged.get(key)
            result["again"] = [other["wrong"] for other in again if (other["id"], other["after"]) == key]
            result["ends"] = verdict(result, alone[result["id"]], unchanged.get(key, []))
            counts[result["ends"]] += 1
            if result["ends"] in (EXPLAINED, REPLAY, UNEXPLAINED):
                findings += result["ends"] != EXPLAINED
                print(f"{result['ends']}: {result['id']} after task {result['after']} of {alone[result['id']]['tasks']} ({result['seconds']} s)", flush=True)
                for line in [result["reason"]] if result.get("reason") else result["wrong"]:
                    print(f"     {line[:400]}", flush=True)
                if result["ends"] == EXPLAINED:
                    continue
                for line in alone[result["id"]].get("broken", []):
                    print(f"     the old worker's run alone lost a connection: {line[:300]}", flush=True)
                if result["left"]:
                    print("     the old worker left behind: " + ", ".join(f"{task['kind']} {task['type']}, {result['stopped_at'] - task['at']:.1f} s old" for task in result["left"]), flush=True)
                for task in result.get("replayed", []):
                    if task["old"] != task["new"]:
                        print(f"     task {task['task']} from the same history: the old version answers {task['old']}\n          and the new one {task['new']}", flush=True)
                print(f"     hint: {sum(not wrong for wrong in result['again'])} of {len(result['again'])} other runs with the same stop went on; from the old version to the old one: "
                      + ("it went on" if result["with_the_old_one"] == [] else str(result["with_the_old_one"])[:200]), flush=True)
        single = [case["id"] for case in cases if alone[case["id"]]["tasks"] < 2 and not alone[case["id"]]["wrong"]]
        print(f"{options.sdk} {suite}: {len(cases)} cases, {len(jobs)} runs with a switch: " + ", ".join(f"{count} {what}" for what, count in counts.items())
              + (f"; without a second task: {len(single)}" if single else ""), flush=True)
        if options.report:
            options.report.mkdir(parents=True, exist_ok=True)
            write(options, suite, alone.values(), results)
    return 1 if findings else 0


def write(options, suite: str, alone, results) -> None:
    """The results of a suite in one file, and each history in one of its own, with the versions behind it."""
    made = {"sdk": options.sdk, "old_sdk": os.environ.get("OLD_VERSION"), "new_sdk": os.environ.get("NEW_VERSION"),
            "server": options.image or options.server, "next_server": options.next_image or options.image or options.server}
    folder = options.report / f"{options.sdk}-{suite}"
    folder.mkdir(exist_ok=True)
    kept = []
    for result in (*alone, *results):
        histories = result.pop("histories", {})
        if result["after"]:
            (folder / f"{result['id']}@{result['after']}.json").write_text(json.dumps(
                {"recorded_by": made, "case": result["id"], "stopped_after_task": result["after"], "events_before_the_switch": result["events_before"], "histories": histories}, indent=1) + "\n")
        kept.append(result)
    (options.report / f"{options.sdk}-{suite}.json").write_text(json.dumps({"recorded_by": made, "results": kept}, indent=1) + "\n")


if __name__ == "__main__":
    sys.exit(main())
