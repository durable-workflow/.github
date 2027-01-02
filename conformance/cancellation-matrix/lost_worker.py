"""Loses the worker in the middle of a run, on a real Server, and lets another one of the same version go on.

python3 lost_worker.py --sdk go --worker COMMAND [--suite children] [--points middle|all] [--stop] [--report DIRECTORY]

The cases are those of run.py. Each case first runs with one worker: that says how many workflow tasks it has. Then it runs
again for each point: after the nth workflow task the worker is killed, or asked to stop with `--stop`, and a new one goes
on. `--points middle` takes one point in the middle, `all` takes every one.

A run that goes wrong is a finding, unless known-failures.json has it, or the run's history has a reason (REASONS) whose
numbers fit. Two more runs with the same stop are a hint for whoever looks into a finding.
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
from rawproto.http import ProtocolError

# How much longer than in run.py something may take. A task that the lost worker had is offered again after 60 seconds.
PATIENCE = 90
KEPT = 60
# An activity that a killed worker had is offered again after 300 seconds.
GIVEN_BACK, KILLED_PATIENCE = 300, 330
STOPPING_SECONDS = 15
# A run's own cleanup time in seconds, longer than the Server keeps a task for a worker that is gone.
CLEANUP, KILLED_CLEANUP = 120, 420


class Switch:
    """One case: ends the worker after a number of workflow tasks and starts a new one."""

    def __init__(self, options, case: dict, after: int | None):
        self.options, self.case, self.after = copy.copy(options), case, after
        self.lock, self.switched, self.events = threading.RLock(), False, None
        self.outlived = False  # a process of the lost worker
        self.workers: list[Taken] = []
        self.histories: dict[str, list] = {}
        self.options.make_worker, self.options.attach = self.make, self.attach
        self.options.patience = 0 if not after else PATIENCE if options.stop else KILLED_PATIENCE
        self.tasks = 0
        self.stopped_at, self.gone_at, self.left, self.held, self.let_go = None, None, [], [], False

    def attach(self, run) -> None:
        self.run, self.polls = run, run.proxy.gate(r"-tasks/poll$", closed=False)
        run.proxy.on_done = self.done
        drive, close, drained = run.drive, run.close, run.drained

        def driven():
            events = drive()
            self.tasks = run.proxy.done
            return events

        def closed():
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
            worker = Taken(self, command, *rest)
            self.workers.append(worker)
            return worker

    def done(self, done: int) -> None:
        if done == self.after:
            self.run.proxy.set(self.polls, True)
            threading.Thread(target=self.take_over, daemon=True).start()

    def take_over(self) -> None:
        run = self.run
        with self.lock:
            self.stopped_at = time.time()
            run.killed_at = None if self.options.stop else self.stopped_at
            for worker in self.workers:
                worker.leave(not self.options.stop)
            # An answer that was held when its worker left still waits at its gate, but it counts no more.
            self.held = [(gate, gate.waiting) for gate in run.proxy.gates if gate.closed and gate.waiting and gate is not self.polls]
            # The Server gives these to another worker only after the time that the lost one had for them.
            with run.proxy.lock:
                self.left = list(run.proxy.open_tasks.values())
                run.proxy.open_tasks.clear()
                self.gone_at = time.time()
            # A held activity ends only when one of these files is there.
            release = getattr(run, "release", None)
            self.let_go = bool(release and (release.exists() or list(release.parent.glob(f"{release.name}-*"))))
            if any(task["kind"] == "activity" for task in self.left):
                self.options.patience = KILLED_PATIENCE
            try:
                self.events = len(run.events()) if run.run_id else 0
            except (ProtocolError, OSError):
                self.events = 0
            self.switched = True
            for worker in self.workers:
                worker.come(self.options.worker)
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

    def go(self) -> dict:
        result = matrix.run_case(self.options, self.case)
        if self.outlived:
            result["wrong"].append("a process of the lost worker was still there, so this run shows nothing")
        if self.gone_at:  # Tasks that were on their way to the lost worker.
            self.left += [task for task in self.run.proxy.given if task["polled_at"] < self.gone_at <= task["at"]]
        return {**result, "after": self.after, "switched": self.switched, "events_before": self.events, "tasks": self.tasks, "histories": self.histories,
                "stopped_at": self.stopped_at, "gone_at": self.gone_at, "left": self.left, "let_go": self.let_go, "killed": not self.options.stop, "case": self.case}


class Taken(matrix.Worker):
    """A worker whose process a new one can replace."""

    def __init__(self, switch: Switch, command, *rest):
        self.switch, self.rest, self.left, self.replaced = switch, rest[:5], False, False
        super().__init__(command, *self.rest)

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
            # PHP's worker is several processes. Those that outlive the first one would go on with the run themselves.
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()
        for _ in range(50):
            try:
                os.killpg(self.process.pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.switch.outlived = True

    def come(self, command) -> None:
        if not self.left:
            return
        # What the lost worker reported isn't the new one's fault. The names of steps stay, because cases count them.
        before = ["lost: " + line.replace("task failed", "task went wrong") if line.startswith(("error", "warn")) or "failed" in line or "level=ERROR" in line else line for line in self.output]
        new = matrix.Worker(command, *self.rest)
        new.output[:0] = [*before, "== the new worker"]
        self.output, self.process = new.output, new.process
        self.stopped = self.left = False
        self.replaced = True

    def stop(self, wait: float = 15) -> None:
        with self.switch.lock:
            super().stop(wait)


def seconds(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp).timestamp()


def only_attempt(result: dict) -> str | None:
    """The lost worker was doing the only attempt of an activity."""
    events = result["histories"].get("run", [])
    began = {event["payload"]["activity_execution_id"]: seconds(event["timestamp"]) for event in events if event["event_type"] == "ActivityStarted"}
    given_back = KILLED_PATIENCE if result["killed"] else 5
    for event in events:
        if event["event_type"] not in ("ActivityFailed", "ActivityTimedOut"):
            continue
        activity, ended = event["payload"]["activity"], seconds(event["timestamp"])
        start, limit = began.get(activity["id"], ended), (activity.get("retry_policy") or {}).get("max_attempts")
        if limit and activity["attempt_count"] == limit and start <= result["gone_at"] and result["stopped_at"] <= ended <= result["gone_at"] + given_back:
            return (f"{activity['type']} had {limit} of {limit} attempts. It began {result['gone_at'] - start:.1f} s before the worker was gone, "
                    f"and failed {ended - result['stopped_at']:.1f} s after its stop began")
    return None


def only_local_attempt(result: dict) -> str | None:
    """The lost worker was doing the only attempt of a local activity that the Server had admitted.

    The attempt is over with its own lease, and the next worker's requests are refused until then. It must not wait longer.
    """
    events = result["histories"].get("run", [])
    began = {event["payload"]["activity_execution_id"]: event for event in events if event["event_type"] == "ActivityStarted"}
    for event in events:
        start = began.get(event["payload"].get("activity_execution_id"))
        if event["event_type"] != "ActivityFailed" or start is None or not event["payload"].get("local_activity"):
            continue
        limit = (event["payload"]["activity"].get("retry_policy") or {}).get("max_attempts", 1)
        started, lease, ended = seconds(start["timestamp"]), seconds(start["payload"]["lease_expires_at"]), seconds(event["timestamp"])
        if start["payload"]["attempt_number"] == limit and result["killed"] and started <= result["gone_at"] and lease <= ended <= lease + 5:
            return f"{event['payload']['activity_type']} had {limit} of {limit} attempts. It failed {ended - lease:.1f} s after its lease was over"
    return None


def timed_out_first(result: dict) -> str | None:
    """The run's own time limit passed before the Server gave the lost worker's activity to another one."""
    events = result["histories"].get("run", [])
    ended = next((seconds(event["timestamp"]) for event in events if event["event_type"] == "WorkflowTimeoutCleanupStarted"), None)
    lost = [task for task in result["left"] if task["kind"] == "activity"]
    if ended is None or events[-1]["event_type"] != "WorkflowTimedOut" or not result["gone_at"] <= ended < result["gone_at"] + GIVEN_BACK:
        return None
    waiting = [event for event in events if event["event_type"] == "ActivityCancelled" and not event["payload"].get("attempt_number")]
    return f"it ended {ended - result['gone_at']:.1f} s after the loss" if lost or waiting else None


def cleaned_up_too_late(result: dict) -> str | None:
    """The time for the cancelled run's cleanup passed while the Server still kept the task for the lost worker."""
    events, left = result["histories"].get("run", []), [task for task in result["left"] if task["kind"] == "workflow"]
    asked = next((event for event in events if event["event_type"] == "CooperativeCancellationRequested"), None)
    if not asked or not left or any(event["event_type"] == "CooperativeCancellationDelivered" for event in events):
        return None
    ended, limit = events[-1], seconds(asked["payload"]["cleanup_deadline_at"])
    outcome = (ended["payload"].get("cancellation_cleanup") or {}).get("outcome")
    if ended["event_type"] != "WorkflowCancelled" or outcome != "deadline_expired" or not result["gone_at"] <= limit < result["gone_at"] + KEPT:
        return None
    late = seconds(ended["timestamp"]) - limit
    return f"the time was over {limit - result['gone_at']:.1f} s after the loss, and the run closed {late:.1f} s later" if 0 <= late <= 5 else None


def held_too_long(result: dict) -> str | None:
    """The case held an answer of the new worker, while the run waited for the lost worker's activity."""
    held = [line for line in result.get("requests", []) if re.search(r"/workflow-tasks/[^/]+/complete, held until the worker gave up", line)]
    return f"{len(held)} answers, for {len(result['wrong'])} failures" if len(held) >= len(result["wrong"]) and result["left"] else None


DELIVERY = ("CancellationScopeRequested", "CancellationScopeDeliveryPrepared", "CancellationScopeDelivered")


def held_past_the_lease(result: dict) -> str | None:
    """The case held the new worker's `prepare` until the lost worker's activity had come back. The task was no longer the worker's then.

    The Server refuses it, and the worker delivers the cancellation in the run's next task, once.
    """
    events = result["histories"].get("run", [])
    kinds = [event["event_type"] for event in events]
    lost = {task["type"].split()[0] for task in result["left"] if task["kind"] == "activity"}
    if result["case"].get("moment") != "during_delivery" or len(result["wrong"]) != 1 or [kinds.count(kind) for kind in DELIVERY] != [1, 1, 1]:
        return None
    asked, prepared, delivered = (kinds.index(kind) for kind in DELIVERY)
    back = [event for event in events[asked:prepared] if event["event_type"] == "ActivityRetryScheduled" and event["payload"].get("activity_type") in lost]
    if not back or not delivered > prepared or kinds[-1] != "WorkflowCompleted":
        return None
    held = seconds(back[0]["timestamp"]) - seconds(events[asked]["timestamp"])
    return f"it was held for {held:.0f} s, and a task's lease lasts {KEPT} s" if held > KEPT else None


def cancelled_before_a_new_attempt(result: dict) -> str | None:
    """The lost worker had begun a local activity, which history doesn't have. The run was cancelled before another worker could run it again."""
    events, printed = result["histories"].get("run", []), result.get("worker", [])
    kinds = [event["event_type"] for event in events]
    if not result["killed"] or not any(task["kind"] == "workflow" for task in result["left"]) or "CooperativeCancellationRequested" not in kinds:
        return None
    if result["case"].get("first", "").startswith("shield_"):
        return None  # A cancellation doesn't reach this activity, so it has to run again.
    asked = kinds.index("CooperativeCancellationRequested")
    if kinds[asked + 1:asked + 2] != ["CooperativeCancellationDelivered"] or any((event["payload"].get("activity") or {}).get("type") == "matrix.held" for event in events):
        return None
    if [line for line in printed if line.startswith(("local ", "== "))] != ["local kept", "== the new worker"]:
        return None
    cancelled, delivered = (seconds(event["timestamp"]) for event in events[asked:asked + 2])
    if result["let_go"] or not result["gone_at"] <= delivered:
        return None  # The activity could have ended before the loss, or the lost worker went on with the run.
    lost = result["stopped_at"] - cancelled
    return f"it was cancelled {abs(lost):.2f} s {'before' if lost > 0 else 'after'} the loss, and another worker delivered that {delivered - cancelled:.1f} s later"


def ran_again(result: dict) -> str | None:
    """The lost worker had run a local activity, or begun it, and the Server didn't know that yet."""
    printed = [line for line in result.get("worker", []) if line.startswith(("local ", "== "))]
    if not result["killed"] or not any(task["kind"] == "workflow" for task in result["left"]) or printed != ["local kept", "== the new worker", "local kept"]:
        return None
    began = [seconds(event["timestamp"]) for events in result["histories"].values() for event in events
             if event["event_type"] == "ActivityStarted" and event["payload"].get("activity_type") == "matrix.held"]
    if len(began) != 1 or began[0] <= result["gone_at"]:
        return None
    return f"the Server learned of it {began[0] - result['gone_at']:.1f} s after the loss, from another worker"


def stopped_with_the_next_step(result: dict) -> str | None:
    """The lost worker had the task for a scope's cancellation. The next worker got it after the wait for the next step, and did both in it."""
    events = result["histories"].get("run", [])
    kinds, tasks = [event["event_type"] for event in events], [(event["payload"].get("task") or {}).get("id") for event in events]
    if not result["killed"] or kinds.count("RepairRequested") != 1 or "ScopeCancellationRequested" not in kinds:
        return None
    asked, repaired = kinds.index("ScopeCancellationRequested"), kinds.index("RepairRequested")
    # No other worker's task has come since the request.
    if kinds[asked + 1:repaired] != ["TimerScheduled", "TimerFired"] or tasks[asked] != tasks[asked + 1]:
        return None
    # The repaired task schedules the next activity and stops the open member. That activity may start and end meanwhile, in its own task.
    did = [place for place in range(repaired + 1, len(events)) if tasks[place] == tasks[repaired]]
    if [kinds[place] for place in did[:3]] != ["ActivityScheduled", "CancellationScopeDeliveryPrepared", "CancellationScopeDelivered"]:
        return None
    if not {"ActivityCancelled", "ChildCancellationRequested"} & set(kinds[repaired + 1:]):
        return None
    requested, scheduled = (seconds(events[place]["timestamp"]) for place in (asked, did[0]))
    if not requested <= result["gone_at"] <= scheduled:
        return None
    return f"the scope was cancelled {result['gone_at'] - requested:.2f} s before the loss, and another worker got its task {scheduled - result['gone_at']:.1f} s after it"


# Why a run ends in another way than without the loss, although worker and Server did what they should. A reason counts only
# if the numbers in the run's history fit (`rule`), and if everything that went wrong looks like it (`says`).
REASONS = [
    {"name": "the worker was lost during an activity's only attempt", "rule": only_attempt,
     "says": r"(?s)(shut down or was deregistered before the activity finished|activity_lease_expired).*attempt (\d+) of \2"},
    {"name": "the worker was lost during a local activity's only attempt", "rule": only_local_attempt,
     "says": r"^history has ActivityCompleted:matrix\.local \d+ times after the delivery|^the cleanup's activity ran 0 times$"
             r"|cleanup failed: interrupted: Local activity attempt was interrupted|: local_activity_previous_attempt_live$"},
    {"name": "the run timed out before the lost activity came back", "rule": timed_out_first,
     "says": r"^timed out waiting for the (lead's|step's own) result$"},
    {"name": "the time for the cleanup passed before another worker got the task", "rule": cleaned_up_too_late,
     "says": r"^timed out waiting for the activity$"},
    {"name": "the case held an answer longer than the worker waits", "rule": held_too_long,
     "says": r"^the worker logged error workflow task failed .*complete workflow task: request_failed: no complete answer within"},
    {"name": "the case held the cancellation longer than a task's lease", "rule": held_past_the_lease,
     "says": r"^the Server refused workflow-tasks/\*/cancellation-scopes/prepare: cancellation_scope_workflow_claim_mismatch$"},
    {"name": "the run was cancelled before another worker began the lost local activity again", "rule": cancelled_before_a_new_attempt,
     "says": r"^history doesn't have one result of each activity: \[\]$"},
    {"name": "the worker was lost before it could report the local activity", "rule": ran_again,
     "says": r"^these activities ran: \['local kept', 'local kept'\], not \['local kept'\]$"},
    {"name": "the lost worker had the task that stops the open member", "rule": stopped_with_the_next_step,
     "says": r"^the open member wasn't stopped before the next activity$"},
]


def reason(result: dict) -> str | None:
    for entry in REASONS:
        if all(re.search(entry["says"], line) for line in result["wrong"]) and (numbers := entry["rule"](result)):
            return f"{entry['name']}: {numbers}"
    return None


GOES_ON, KNOWN, EXPLAINED = "go on", "fail as listed in known-failures.json", "end as they must after the loss"
BEFORE, UNEXPLAINED = "ended before the loss", "UNEXPLAINED"


def verdict(result: dict, alone: dict, listed: list[dict]) -> str:
    """How a run ended. Only the last one is a finding."""
    if not result["wrong"]:
        return GOES_ON if result["switched"] else BEFORE
    if any(matrix.explains(entry, result["case"], one) for entry in listed for one in (alone, result)):
        return KNOWN
    result["reason"] = reason(result) if result["switched"] and not result["broken"] else None
    return EXPLAINED if result["reason"] else UNEXPLAINED


def points(alone: dict, which: str) -> list[int]:
    tasks = alone["tasks"]
    if tasks < 2:
        return []
    return list(range(1, tasks)) if which == "all" else [max(1, tasks // 2)]


def run_all(options, jobs: list[tuple[dict, int | None]]) -> list[dict]:
    if not jobs:
        return []
    with ThreadPoolExecutor(options.parallel) as pool:
        return list(pool.map(lambda job: Switch(options, *job).go(), jobs))


def main() -> int:
    matrix.end_workers_when_stopped()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sdk", required=True)
    parser.add_argument("--server", required=True)
    parser.add_argument("--worker", type=shlex.split, required=True, help="the command that starts a worker")
    parser.add_argument("--suite", action="append", choices=sorted(matrix.SUITES), help="repeatable; by default all that the SDK has")
    parser.add_argument("--case", action="append", help="run only cases whose ID contains this (repeatable)")
    parser.add_argument("--points", choices=("middle", "all"), default="middle")
    parser.add_argument("--stop", action="store_true", help="ask the first worker to stop in place of killing it")
    parser.add_argument("--token", default=ci.TOKEN)
    parser.add_argument("--parallel", type=int, default=12)
    parser.add_argument("--poll-seconds", type=float, default=2)
    parser.add_argument("--report", type=Path, help="a directory for the results and the complete histories")
    options = parser.parse_args()
    options.workers, options.ends, options.small = "uncached", None, False
    matrix.CLEANUP_SECONDS = CLEANUP if options.stop else KILLED_CLEANUP
    known = json.loads((matrix.HERE / "known-failures.json").read_text())
    findings = 0
    for suite in options.suite or ("cases", "exits", *ci.SUITES):
        document = json.loads((matrix.HERE / f"{suite}-v1.json").read_text())
        options.suite, options.document, options.no_shield = suite, document, document.get("no_shield", [])
        cases = [case for case in document["cases"] if options.sdk in case.get("only", [options.sdk]) and options.sdk not in case.get("except", [])]
        if options.sdk != "typescript":  # as in ci.py: the other workers don't know the other cases of these two
            cases = [case for case in cases if suite != "cases" and (suite != "exits" or "scope_in_shield" in case["id"] and options.sdk not in options.no_shield)]
        if options.case:
            cases = [case for case in cases if any(part in case["id"] for part in options.case)]
        # These cases lose their worker themselves, or start other runs that need it.
        cases = [case for case in cases if not any(case.get(own) for own in ("away", "killed", "takeover", "silent_runs")) and case.get("by") not in ("killed", "refused") and options.sdk not in case.get("refused", {})]
        if suite == "losers":  # a run that waits for corrected code doesn't go on with another worker
            cases = [case for case in cases if not matrix.waits_for_code(options.sdk, case)]
        if suite == "cases":  # a refused step isn't a run that goes on
            cases = [case for case in cases if not any(matrix.matches(entry, case) for entry in known["refused"].get(options.sdk, []))]
        listed = known["server"] if suite == "cases" else [*known.get(suite, {}).get("server", []), *known.get(suite, {}).get(options.sdk, [])]
        alone = {result["id"]: result for result in run_all(options, [(case, None) for case in cases])}
        for name, result in alone.items():
            if result["wrong"] and not any(matrix.explains(entry, result["case"], result) for entry in listed):
                findings += 1
                print(f"UNEXPLAINED without a loss: {name}: {result['wrong'][0][:400]}", flush=True)
        jobs = [(case, point) for case in cases for point in points(alone[case["id"]], options.points)]
        results = run_all(options, jobs)
        for result in results:
            result["ends"] = verdict(result, alone[result["id"]], listed)
        doubtful = {(result["id"], result["after"]) for result in results if result["ends"] == UNEXPLAINED}
        again = run_all(options, [job for job in jobs if (job[0]["id"], job[1]) in doubtful] * 2)
        counts = dict.fromkeys((GOES_ON, KNOWN, EXPLAINED, BEFORE, UNEXPLAINED), 0)
        for result in results:
            counts[result["ends"]] += 1
            if result["ends"] not in (EXPLAINED, UNEXPLAINED):
                continue
            print(f"{result['ends']}: {result['id']} after task {result['after']} of {alone[result['id']]['tasks']} ({result['seconds']} s)", flush=True)
            for line in [result["reason"]] if result.get("reason") else result["wrong"]:
                print(f"     {line[:400]}", flush=True)
            if result["ends"] == EXPLAINED:
                continue
            findings += 1
            result["again"] = [other["wrong"] for other in again if (other["id"], other["after"]) == (result["id"], result["after"])]
            if result["left"]:
                print("     the lost worker had: " + ", ".join(f"{task['kind']} {task['type']}, {result['stopped_at'] - task['at']:.1f} s old" for task in result["left"]), flush=True)
            print(f"     hint: {sum(not wrong for wrong in result['again'])} of {len(result['again'])} other runs with the same stop went on", flush=True)
        single = sum(result["tasks"] < 2 for result in alone.values())
        print(f"{options.sdk} {suite}: {len(cases)} cases, {len(jobs)} runs that lose their worker: " + ", ".join(f"{count} {what}" for what, count in counts.items())
              + (f"; without a second task: {single}" if single else ""), flush=True)
        if options.report:
            write(options, suite, alone.values(), results)
    return 1 if findings else 0


def write(options, suite: str, alone, results) -> None:
    """The results of a suite in one file, and the histories of each run in one of its own."""
    folder = options.report / f"{options.sdk}-{suite}"
    folder.mkdir(parents=True, exist_ok=True)
    kept = []
    for result in (*alone, *results):
        histories = result.pop("histories", {})
        if result["after"]:
            (folder / f"{result['id']}@{result['after']}.json").write_text(json.dumps(
                {"case": result["id"], "lost_after_task": result["after"], "events_before_the_loss": result["events_before"], "histories": histories}, indent=1) + "\n")
        kept.append(result)
    (options.report / f"{options.sdk}-{suite}.json").write_text(json.dumps(kept, indent=1) + "\n")


if __name__ == "__main__":
    sys.exit(main())
