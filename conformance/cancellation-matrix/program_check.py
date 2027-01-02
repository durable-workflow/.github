"""Looks for faults in what program_run.py saw: program_check.py REPORT...

Each refusal of the Server (4xx) and each task without an answer is a fault unless one of the narrow conditions here explains it.
A run often goes on after either of them, so nothing else would show it.
"""
from __future__ import annotations

import itertools
import json
import math
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

# How the update `note` fails if its handler makes a wrong call. In the other SDKs, it makes none yet.
WRONG_CALL = {"python": "heartbeat_timeout must be a whole number", "typescript": "ctx.sleep(): it takes a number of seconds"}
CLOSED = {"completed", "failed", "cancelled", "terminated", "timed_out", "continued"}
ENDS = {"WorkflowCompleted", "WorkflowFailed", "WorkflowCancelled", "WorkflowTerminated", "WorkflowTimedOut"}
CHILD_ENDS = {"ChildRunCompleted", "ChildRunFailed", "ChildRunCancelled", "ChildRunTerminated", "ChildRunTimedOut"}
ACTIVITY_ENDS = {"ActivityCompleted", "ActivityFailed", "ActivityCancelled", "ActivityTimedOut"}
ENDED_BY_ITSELF = {"ActivityCompleted", "ActivityFailed", "ActivityTimedOut", "ChildRunCompleted", "ChildRunFailed", "TimerFired"}
RUN_CANCELLED = {"CooperativeCancellationRequested", "CancelRequested"}
# How long a worker that was frozen may still learn that its tasks are gone.
AFTER_A_FREEZE = 10
# How long nothing may happen in a run although nothing in it takes that long. A task without an answer comes again after its lease of 10 seconds, and a retry may take 2 of them.
IDLE = 6
# What comes from outside, or from a step that goes on. It doesn't mean that the run goes on.
NO_PROGRESS = {"SignalReceived", "UpdateAccepted", "ActivityHeartbeatRecorded"}
# What a task without any new step of the workflow records.
MESSAGES = {"SignalApplied", "MessageCursorAdvanced", "RepairRequested"}
# The longest lease.
LEASE = 10
ACTIVITY_LEASE = 8
# A worker that was asked to stop gives its activities this long, and then up.
SHUTDOWN = 10


# Faults that somebody already works on, by program and fault, with the version that ends them. With that version, the entry goes.
KNOWN = [
    {"sdks": ("php",), "program": r"refused\..*", "faults": "a wrong call ended the run", "until": "PHP SDK 3.81.0, durable-workflow/sdk-php#1055"},
    # Both were cancelled before the step ended, so only the outer cancellation should arrive there. Every cleanup runs.
    {"sdks": ("php",), "program": r"gone\.(itself\.early|update\.together)\..*", "faults": "the cancellations arrived in the wrong order", "until": "PHP SDK 3.81.0, durable-workflow/sdk-php#1060"},
    {"sdks": ("php",), "program": r"slow\..*\.updates\.(group|policy)", "faults": "an update got its answer late", "until": "PHP SDK 3.81.0, durable-workflow/sdk-php#1059"},
    {"sdks": ("rust",), "program": r"crossed\.outside\..*", "faults": "a scope's cancellation never arrived", "until": "the Rust SDK after 6.28.0, durable-workflow/sdk-rust#843"},
    {"sdks": ("rust",), "program": r"elsewhere\..*", "faults": "a scope waited for a step although it was cancelled", "until": "the Rust SDK after 6.28.0, durable-workflow/sdk-rust#843"},
    {"sdks": ("rust",), "program": r"guarded\.(step|loser)\.run\.before", "faults": "an await in a shielded scope gave the wrong end", "until": "the Rust SDK after 6.28.0, durable-workflow/sdk-rust#860"},
    {"sdks": ("rust",), "program": r"guarded\.(step|loser)\.shield\..*", "faults": "an await in a shielded scope gave the wrong end", "until": "the Rust SDK after 6.28.0, durable-workflow/sdk-rust#843"},
    {"sdks": ("typescript",), "program": r"crossed\.behind\..*", "faults": "the cancellations arrived in the wrong order", "until": "the TypeScript SDK after 0.15.0, durable-workflow/sdk-typescript#374"},
    {"sdks": ("typescript",), "program": r"unbegun\.underway\..*", "faults": "a cancellation arrived before the step had stopped", "until": "the TypeScript SDK after 0.15.0, durable-workflow/sdk-typescript#381"},
    {"sdks": ("typescript",), "program": r"flag\..*\.close", "faults": "a condition didn't go by the history", "until": "the TypeScript SDK after 0.15.0, durable-workflow/sdk-typescript#376"},
    # It goes out while the worker reports the end of the task, and changes nothing.
    {"sdks": ("php",), "program": r"(slow|away)\..*", "faults": "refused: workflow heartbeat task_not_leased", "until": "PHP SDK 3.81.0, durable-workflow/sdk-php#1058"},
    # An activity waits for a session that has ended.
    {"sdks": ("go", "php", "python", "rust", "typescript"), "program": r"session\.(again\.later|closed|closed\.again)", "faults": "a run stands still", "until": "Server 3.86.0, durable-workflow/server#2420"},
    {"sdks": ("go", "php", "python", "rust", "typescript"), "program": r"session\.closed\.again", "faults": "an activity didn't go by its session", "until": "Server 3.87.0, durable-workflow/server#2427"},
    # The Server loses the second error, and its attempt waits for the lease. The run goes on then, and no function runs more often than its attempts allow.
    {"sdks": ("go", "python"), "program": r"retried\.(two|pair\..*)", "faults": "local_activity_previous_attempt_live|for another reason|a run waits for nothing|an update got its answer late", "until": "Server 3.86.0, durable-workflow/server#2412"},
]

# The SDKs that don't answer updates yet before a local activity starts.
ANSWERS_LATE = {"php": "PHP SDK 3.81.0, durable-workflow/sdk-php#1059"}


class History:
    """What the Server recorded about one run."""

    def __init__(self, events: list[dict], delay: float = 0):
        self.delay = delay  # how long a request or its answer is under way
        self.events = [(datetime.fromisoformat(event["timestamp"]).timestamp(), event["event_type"], event["payload"]) for event in events]

    def of(self, types: set[str], until: float = float("inf")) -> list[tuple[float, dict]]:
        return [(at, payload) for at, kind, payload in self.events if kind in types and at <= until]

    def ids(self, types: set[str], field: str, until: float = float("inf")) -> set:
        return {payload.get(field) for _, payload in self.of(types, until)}

    def last(self) -> str:
        return " ".join(f"{kind}#{payload.get('sequence', '')}" for _, kind, payload in self.events[-6:])


class Check:
    def __init__(self, report: dict):
        self.report, self.counts, self.faults, self.known = report, Counter(), [], []
        self.workers = {worker["name"]: worker for worker in report["workers"]}
        self.histories: dict[str, History] = {}
        self.parents: dict[str, str] = {}  # the program's ID for each run
        self.programs: dict[str, dict] = {}
        self.steps: dict[tuple, dict] = {}  # a run and an ID give the program's step
        self.ended = max((call["at"] for worker in report["workers"] for call in worker["calls"]), default=0.0)
        self.opened: dict[tuple, float] = {}  # when a worker first told that it opened a scope of a run
        for at, line in sorted((at, line) for worker in report["workers"] for at, line in worker["lines"]):
            told = json.loads(line)
            if told["what"] == "opened":
                self.opened.setdefault((told["run"], told["scope"]), at)
        for run in report["runs"]:
            self.histories[run["run"]], self.parents[run["run"]], self.programs[run["run"]] = History(run["history"], report.get("delay", 1.5) if "slow" in run["program"] else 0), run["program"]["id"], run["program"]
            self.steps |= {(run["run"], str(step.get("id"))): step for step in every_step(run["program"])}
            for child in run["children"]:
                self.histories[child["run"]], self.parents[child["run"]] = History(child["history"]), run["program"]["id"]

    def fault(self, kind: str, text: str, run: str | None = None) -> None:
        """`kind` has no details, so that a shorter program with the same fault can be recognised."""
        self.faults.append({"kind": kind, "program": self.parents.get(run), "text": text[:1500]})

    def lost(self, worker: dict, since: float, until: float, least: float = 0) -> bool:
        """Whether the worker was killed, or frozen for at least so many seconds, at any time between these."""
        return any(start <= until and (end is None or end + AFTER_A_FREEZE >= since and end - start >= least) for start, end in worker["lost"])

    def hit(self, worker: dict, since: float, until: float) -> bool:
        """Whether the driver killed or froze the worker between these, or asked it to stop."""
        return any(start <= until and (end is None or end >= since) for start, end in worker["lost"]) or worker["told"] is not None and worker["told"] <= until

    def awake(self, worker: dict, at: float) -> bool:
        """Whether the worker takes tasks then."""
        return min((call["at"] for call in worker["calls"]), default=-math.inf) <= at < (worker["told"] or math.inf) and not any(start <= at < (end or math.inf) for start, end in worker["lost"])

    def gone(self, worker: dict, at: float) -> bool:
        """Whether the worker had stopped by then, or its time for that was over. Until then, a worker that was asked to stop keeps what it runs."""
        return worker["told"] is not None and (at > worker["told"] + worker["shutdown"] - 1 or worker["ended"] is not None and worker["ended"] < at + 1)

    def all(self) -> None:
        for worker in self.report["workers"]:
            self.process(worker)
            self.calls(worker)
        if unheard := sum(did["what"] == "no answer from the Server" for did in self.report.get("did", ())):
            self.counts["A CONNECTION WITHOUT AN ANSWER FROM THE SERVER"] += unheard
        self.activities()
        self.beginnings()
        self.effects()
        for run in self.report["runs"]:
            self.run(run)
        for known in KNOWN if self.report.get("sdk") else ():
            mine = [fault for fault in self.faults if self.report["sdk"] in known["sdks"] and re.fullmatch(known["program"], fault["program"] or "") and re.search(known["faults"], fault["kind"])]
            self.faults = [fault for fault in self.faults if fault not in mine]
            self.known += [fault | {"until": known["until"]} for fault in mine]

    # The workers.

    def process(self, worker: dict) -> None:
        killed = any(end is None for _, end in worker["lost"])
        if worker["ended"] is None:
            self.fault("a worker doesn't end", f"{worker['name']} still ran long after it was asked to stop: {worker['output'][-3:]}")
        elif not killed and (worker["told"] is None or worker["code"]):
            self.fault("a worker ended by itself", f"{worker['name']} ended with {worker['code']}: {worker['output'][-12:]}")
        # The Server takes a worker for dead that it hasn't heard for 30 seconds. It may notice that only sometimes.
        if (told := worker["told"]) and worker["ended"] and worker["ended"] > told + 18 and not worker["lost"]:
            beats = sorted(itertools.chain(*worker["beats"].values()))
            moments = [max((at for at in beats if at <= told), default=told), *(at for at in beats if at > told), worker["ended"]]
            if (silence := max(after - before for before, after in itertools.pairwise(moments))) > 18:
                self.fault("a stopping worker fell silent", f"{worker['name']} was asked to stop at {worker['told']:.3f}, ended at {worker['ended']:.3f}, and sent no heartbeat for {silence:.1f} seconds")
        # Before that, too. A worker has an ID for each of its processes, or for each time that it registered.
        for name, beats in worker["beats"].items():
            for before, after in itertools.pairwise(sorted(beats)):
                if after - before > 20 and not self.lost(worker, before, after):
                    self.fault("a worker fell silent", f"{worker['name']} ({name}) sent no heartbeat for {after - before:.1f} seconds from {before:.3f}")
        for what in worker["broken"]:
            self.fault("the proxy couldn't handle a request", f"{worker['name']}: {what}")
        for line in worker["output"]:
            if re.search("[Nn]on-?[Dd]eterminis", line):
                self.fault("a replay doesn't fit its history", f"{worker['name']}: {line}")

    def calls(self, worker: dict) -> None:
        given: dict[str, dict] = {}  # the tasks that have no answer yet
        runs: dict[str, str] = {}
        refused: dict[str, float] = {}  # when the Server last refused something for this task
        early: set[str] = set()  # the tasks that came before a retry was due: their claim goes on, so they need an answer
        for call in worker["calls"]:
            task = call["task"]
            if call["route"] == "poll":
                given[task], runs[task] = call, call["run_id"]
                refused.pop(task, None)
                early.discard(task)
                continue
            run, label = runs.get(task), f"{call['kind']} {call['route']}"
            if call["status"] >= 400:
                reason = call["answer"].get("reason") or str(call["answer"].get("message"))[:100]
                why = self.explained(worker, call, reason, self.histories.get(run), refused.get(task), given.get(task, call)["at"]) or ("its worker was frozen" if reason != "local_activity_retry_preparation_mismatch" and self.lost(worker, call["at"], call["at"], 3) else None)
                refused[task] = call["at"]
                if reason == "local_activity_retry_not_due":
                    early.add(task)
                self.counts[f"refused, {why or 'NOT EXPLAINED'}: {label} {call['status']} {reason}"] += 1
                if why is None:
                    self.fault(f"refused: {label} {reason}", f"{worker['name']} at {call['at']:.3f}: {json.dumps(call['answer'])}", run)
            elif call["route"] == "fail" and call["kind"] == "workflow" and (failure := call["failure"] or {}).get("type") != "WorkflowTaskWaitingForHistory":
                text = f"{failure.get('type')}: {failure.get('message')}"
                # A request that was under way when the worker was frozen has no answer. Python's own limit for a task may be over when the worker comes back.
                frozen = max((end - start for start, end in worker["lost"] if end and end > given.get(task, call)["at"] and start < call["at"]), default=0)
                unanswered = frozen >= 1 and str(failure.get("type")).split("\\")[-1] in ("WorkflowTaskRequestFailed", "WorkflowClaimAborted") or frozen >= 5 and text.endswith(": TimeoutError")
                expected = (program := self.programs.get(run)) and re.search(program.get("waits", "$^"), text)
                if (task not in refused or task in early) and not unanswered and not expected:
                    self.fault(f"a workflow task failed: {failure.get('type')}", f"{worker['name']} at {call['at']:.3f}: {text}", run)
            if call["route"] in ("complete", "fail") or call.get("answer", {}).get("claim_released") or call["status"] < 300:
                given.pop(task, None)
        for task, call in given.items():
            self.unanswered(worker, task, call, task in refused and task not in early)

    def unanswered(self, worker: dict, task: str, call: dict, refused: bool) -> None:
        history = self.histories.get(call.get("run_id"))
        # It had the task until the Server gave it to somebody else, or ended the attempt.
        others = [each["at"] for other in self.report["workers"] if other is not worker for each in other["calls"] if each["task"] == task and each["route"] == "poll" and each["at"] > call["at"]]
        ended = [at for at, kind, payload in history.events if kind in ACTIVITY_ENDS | {"ActivityRetryScheduled"} and payload.get("activity_attempt_id") == call.get("activity_attempt_id")] if history and call["kind"] == "activity" else []
        why = ("its worker was lost" if self.lost(worker, call["at"], min([*others, *ended], default=math.inf)) else
               "the Server had refused it" if refused else
               "its worker had just been asked to stop, and another one got it" if worker["told"] and call["at"] > worker["told"] - 1 and self.went_on(worker, task, call["at"], call["at"] + 2 + (history.delay if history else 0)) else
               "the activity was cancelled" if history and call.get("activity_attempt_id") in history.ids({"ActivityCancellationAcknowledged"}, "activity_attempt_id") else
               "the run had ended" if history and call["kind"] == "activity" and history.of(ENDS) else
               "its worker had been asked to stop" if worker["told"] and call["kind"] == "activity" and worker["ended"] and worker["ended"] - worker["told"] > worker["shutdown"] - 1 else
               "its worker had been asked to stop, the run was cancelled, and another one got it" if self.stopped_cancelled(worker, task, call, history) else
               "its worker was asked to stop during a local activity that runs alone (durable-workflow/.github#1111)" if self.stopped_alone(worker, task, call) else None)
        self.counts[f"no answer, {why or 'NOT EXPLAINED'}: {call['kind']} task"] += 1
        if why is None:
            self.fault(f"no answer to a {call['kind']} task", f"{worker['name']} got {task} at {call['at']:.3f} and never answered. {history.last() if history else ''}", call.get("run_id"))

    def stopped_cancelled(self, worker: dict, task: str, call: dict, history: History | None) -> bool:
        """Whether the run was cancelled while its worker, which had been asked to stop, still worked on the task. It gave the task back, and another one had it at once."""
        if call["kind"] != "workflow" or not history or not worker["told"] or call["at"] > worker["told"]:
            return False
        until = worker["ended"] or math.inf
        return any(worker["told"] <= at <= until and self.went_on(worker, task, at, at + 2) for at, _ in history.of(RUN_CANCELLED))

    def stopped_alone(self, worker: dict, task: str, call: dict) -> bool:
        """Whether the worker was asked to stop while a local activity outside of groups and scopes ran or waited for its next attempt, and gave up after its time. Another one got the task when the lease was over at the latest, and the run ended."""
        run, told, ended = call.get("run_id"), worker["told"], worker["ended"]
        if call["kind"] != "workflow" or run not in self.programs or not told or not ended or ended - told < worker["shutdown"] - 1 or call["at"] > told or not self.went_on(worker, task, ended - 1, ended + LEASE + 2) or not self.histories[run].of(ENDS):
            return False
        mine = [line for at, text in worker["lines"] if at < ended and (line := json.loads(text))["what"] in ("start", "end") and line["run"] == run and line.get("local", True)]
        if not mine:
            return False
        step, last = str(mine[-1]["id"]), mine[-1]
        return step in alone(self.programs[run]) and (last["what"] == "start" or last.get("how") == "failed" and last["attempt"] < self.steps[run, step].get("attempts", math.inf))

    def went_on(self, worker: dict, task: str, since: float, until: float) -> bool:
        """Whether another worker got this task in this time. If that's sooner than its lease lasts, the first one had given it back."""
        return any(call["task"] == task and call["route"] == "poll" and since <= call["at"] < until
                   for other in self.report["workers"] if other is not worker for call in other["calls"])

    def holder(self, field: str, value: str, at: float) -> dict | None:
        """The worker that last got a workflow task of this run, or this task, before then."""
        polls = [(call["at"], worker) for worker in self.report["workers"] for call in worker["calls"] if call["route"] == "poll" and call["kind"] == "workflow" and call.get(field) == value and call["at"] <= at]
        return max(polls, key=lambda poll: poll[0])[1] if polls else None

    def explained(self, worker: dict, call: dict, reason: str, history: History | None, refused: float | None, polled: float) -> str | None:
        """Why the Server may refuse this. Each reason has its own condition."""
        # Another Server can have recorded it, whose clock is 2 seconds ahead.
        at, activity = call["at"] + (2.5 if self.report.get("clocks") else 0), call["kind"] == "activity"
        if reason == "session_not_active" and (session := call["answer"]["session"]).get("failure_reason") == "workflows_ended":
            # It has the run's ID, or the one that the program gives it. Server 3.86.0 ends it with its last run.
            users = {session["session_id"]} | {own for run in self.report["runs"] if f'"sid": "{session["session_id"]}"' in json.dumps(run["program"]) for own in (run["run"], *(child["run"] for child in run["children"]))}
            return "the session had ended with its run" if any(self.histories[user].of(ENDS, at + 0.2) for user in users & self.histories.keys()) else None
        if reason == "session_not_active" and session.get("status") == "closed" and any(step.get("closes") and step.get("sid") == session["session_id"] for run in self.report["runs"] for step in every_step(run["program"])):
            return "its activity had just closed the session"
        if reason == "session_not_active" and session.get("failure_reason") == "ttl_expired":
            return "the session's time was over" if datetime.fromisoformat(session["ttl_expires_at"]).timestamp() <= at + 0.2 else None
        if reason == "session_owner_mismatch" and call["answer"]["session"].get("failure_reason") == "lease_expired":
            # A worker that stops gives its sessions back, also one that it no longer had.
            return "the session's lease was over" if datetime.fromisoformat(call["answer"]["session"]["lease_expires_at"]).timestamp() <= at + 0.2 else None
        if history is None:
            return None
        if reason == "cancellation_scope_child_completion_not_established":
            children = history.ids({"ChildWorkflowScheduled"}, "child_workflow_run_id", at) - history.ids(CHILD_ENDS, "child_workflow_run_id", at - 0.5)
            return "a child is still open" if children else None
        if reason == "cancellation_scope_activity_stop_not_acknowledged":
            stops = history.ids({"ActivityCancelled"}, "activity_execution_id", at + 0.2) - history.ids({"ActivityCancellationAcknowledged"}, "activity_execution_id", at - 0.5)
            return "an activity still stops" if stops else None
        if call["route"] in ("admit", "release") and reason in ("task_not_leased", "activity_delivery_cancelled", "stale_activity_delivery", "activity_deadline_expired"):
            # It's the worker's first word about this activity, or it gives it back. A step that blocks the worker can come between.
            # Before the first attempt began, the history only names the task.
            if call.get("activity_attempt_id") in history.ids({"ActivityTimedOut", "ActivityRetryScheduled"}, "activity_attempt_id", at + 2) or any(
                    (payload.get("task") or {}).get("id") == call["task"] for _, payload in history.of({"ActivityTimedOut"}, at + 2)):
                return "the activity's time was up before its worker began it"
            just = history.of({"ActivityCancelled"} | RUN_CANCELLED, at + 0.2)
            return "the activity was cancelled before its worker began it" if just and just[-1][0] > polled - 1 else None
        if activity and reason in ("stale_attempt", "attempt_closed", "run_closed", "run_cancelled"):
            attempt = call["answer"].get("activity_attempt_id") or call.get("activity_attempt_id")
            ended = history.ids(ACTIVITY_ENDS | {"ActivityRetryScheduled"}, "activity_attempt_id", at + 0.2)
            return "the Server had ended this attempt" if attempt in ended or history.of(ENDS, at + 0.2) else None
        if activity and reason in ("start_to_close_timeout", "schedule_to_close_timeout"):
            return "the attempt's time was up" if call.get("activity_attempt_id") in history.ids({"ActivityTimedOut", "ActivityRetryScheduled"}, "activity_attempt_id", at + 0.2) else None
        if activity and reason == "run_terminated":
            # Its workflow was a child that ends with its parent. The worker hears of it with its next heartbeat.
            closed = datetime.fromisoformat(call["answer"]["run_closed_at"]).timestamp() - self.report.get("ahead", 0)
            return "the run had just been terminated" if at < closed + 2 else None
        if not activity and reason in ("run_closed", "run_cancelled"):
            return "the run had ended" if history.of(ENDS, at + 0.2) else None
        if call["route"] == "heartbeat" and reason == "task_not_leased" and call["answer"].get("task_status") == "completed":
            # A process beside the function can send it while the worker reports the function's end, and that answers the task.
            reported = {each["route"].split("/")[-2] for each in worker["calls"] if each["task"] == call["task"] and each["route"].endswith("/outcome") and each["status"] < 300 and at - 0.5 <= each["at"] <= at}
            if any(when < at and (line := json.loads(text))["what"] == "end" and line["call"] in reported for when, text in worker["lines"]):
                return "the end of its local activity had just answered the task"
        if reason in ("task_not_leased", "claim_released", "cancellation_requested"):
            if refused and at - refused < 5:
                return "the refusal before it had ended the claim"
            requests = history.of(RUN_CANCELLED, at + 0.2)
            return "the run was cancelled during the task" if requests and requests[-1][0] > at - 30 else None
        if reason in ("local_activity_deadline_expired", "local_activity_timeout_not_due"):
            # The clocks of the Server and the worker don't agree to the millisecond.
            attempt = call["answer"].get("activity_attempt_id")
            # Before the worker can report that, another member of its list may fail, and then history says that this one was cancelled.
            return "the attempt's time was up" if attempt in history.ids({"ActivityTimedOut", "ActivityRetryScheduled", "ActivityCancelled"}, "activity_attempt_id", at + 5) else None
        if reason == "stale_activity_attempt":
            # The Server had ended it at its time limit by itself, just before the worker asked.
            late = {payload.get("activity_attempt_id") for _, payload in history.of({"ActivityTimedOut", "ActivityRetryScheduled"}, at + 0.2) if "deadline expired" in str(payload.get("message"))}
            attempt = call["answer"].get("activity_attempt_id")
            # A worker that asks from beside the function can ask just when the function's result arrives.
            ends = {"ActivityCompleted", "ActivityFailed", "ActivityRetryScheduled"}
            just = history.ids(ends, "activity_attempt_id", at + 0.2) - history.ids(ends, "activity_attempt_id", at - 0.5 - history.delay)
            return "the attempt's time was up" if attempt in late else "the function had just ended" if attempt in just else None
        if reason == "local_activity_retry_not_due":
            # Another step ended meanwhile, and the Server gave a task for that. The worker gives it back and waits (durable-workflow/server#2410).
            return "the next attempt isn't due yet" if history.of({"ActivityRetryScheduled"}, at) else None
        if reason in ("local_activity_previous_attempt_live", "local_activity_previous_attempt_unresolved"):
            run = next(each["run_id"] for each in worker["calls"] if each["route"] == "poll" and each["task"] == call["task"])
        if reason == "local_activity_previous_attempt_unresolved":
            # The Server has ended that attempt at its time limit meanwhile.
            return "a second error in a list was lost" if self.second_error(run, history, at) else None
        if reason == "local_activity_previous_attempt_live":
            # Another worker had the task before. It was frozen for a while and gave the task back, and its attempt still counts.
            if self.holder("task", call["task"], polled - 0.001) is not None:
                # Since then, others may have asked as well and given it back.
                frozen = any(self.lost(before, at, at, 3) for before in self.report["workers"] if before is not worker and any(each["route"] == "poll" and each["task"] == call["task"] and each["at"] < polled for each in before["calls"]))
            else:  # If that worker reported a failure, the task has another ID now.
                before = self.holder("run_id", run, polled - 0.001)
                had = max((each["at"] for each in before["calls"] if each["route"] == "poll" and each["run_id"] == run and each["at"] < polled), default=at) if before else at
                frozen = before and any(start <= at and (end or math.inf) > had and (end or math.inf) - start >= 3 for start, end in before["lost"])
            return "the worker of the attempt before was frozen" if frozen else "a second error in a list was lost" if self.second_error(run, history, at) else None
        if reason == "operation_cancellation_delivery_reserved" and call["route"] == "complete":
            waiting = history.ids({"CancellationScopeDeliveryPrepared"}, "request_id", at) - history.ids({"CancellationScopeDelivered"}, "request_id", at)
            updates = history.ids({"UpdateAccepted"}, "update_id", at) - history.ids({"UpdateCompleted"}, "update_id", at)
            return "an update has no answer yet while a cancellation waits" if waiting and updates else None
        if reason == "condition_wait_not_open" and call["route"].endswith("checkpoint"):
            # TODO: server#2393. The Server should say "condition_wait_ended" here, as it does for a completion.
            claimed = max((one["at"] for one in worker["calls"] if one["route"] == "poll" and one["task"] == call["task"] and one["at"] < at), default=at)
            races = history.of({"SelectionResolved"}, at)
            return "a race had ended during the task" if races and races[-1][0] > claimed - 0.2 else None
        return "a condition had ended" if reason == "condition_wait_ended" else None

    def second_error(self, run: str, history: History, at: float) -> bool:
        """Two local activities of a list failed, or ran out of time. With the first error, the Server took the task back, so the worker couldn't report the second one."""
        for worker in self.report["workers"]:
            for failed, line in worker["lines"]:
                told = json.loads(line)
                if told["run"] == run and told["what"] == "end" and told.get("local") and told["how"] in ("failed", "stopped") and at - 60 < failed < at and not any(f"/{told['call']}/outcome" in what for _, _, what in worker["sent"]):
                    step = self.steps.get((run, str(told["id"])), {})
                    retries = [payload for _, payload in history.of({"ActivityRetryScheduled"}, at) if payload.get("activity_attempt_id") != told["call"] and (payload.get("activity") or {}).get("local_activity")]
                    over = told["call"] in history.ids({"ActivityTimedOut"}, "activity_attempt_id", at + 5)
                    if (told["attempt"] < step.get("attempts", math.inf) if told["how"] == "failed" else over) and retries:
                        self.known.append({"program": self.parents.get(run), "kind": "a second error in a list was lost", "until": "Server 3.86.0, durable-workflow/server#2412"})
                        return True
        return False

    def limited(self, run: str, step: str, calls: list[dict]) -> None:
        """What ends before its time limit keeps its result, after one attempt. What doesn't is stopped then, and not before."""
        history, limit = self.histories[run], self.steps[run, step]["limit"]
        ids = {payload["activity_execution_id"] for payload in self.scheduled(history) if line_of(payload) == step}

        def times(types: set[str]) -> dict[int, float]:
            return {payload.get("attempt_number"): at for at, payload in history.of(types) if payload.get("activity_execution_id") in ids}

        # The Server decides about these by when it hears of them. Otherwise only the function's own time counts.
        late = 2 if "slow" in self.programs[run] and (step not in alone(self.programs[run]) or "on_cancel" in self.steps[run, step]) else 0
        started, done, over = times({"ActivityStarted"}), times({"ActivityCompleted"}), times({"ActivityTimedOut", "ActivityRetryScheduled"})
        for call in calls:
            attempt, worker = call["attempt"], call["worker"]
            # The Server counts from when it started the attempt. Of some local activities, it hears only when they have ended.
            began = min(call["at"], started.get(attempt, call["at"]))
            spans = [(start, end) for start, end in worker["lost"] if call["ended"] and start < call["ended"] + 2 and (end is None or end > began - 1)]
            if call["ended"] is None or any(end is None or end - start > 1 for start, end in spans) or worker["told"] and worker["told"] < call["ended"] + 2:
                self.counts["a time limit, and a worker that was lost or stopped meanwhile"] += 1
                continue
            # In a short freeze, the worker only loses that time.
            left, near = limit - (call["ended"] - began), 0.5 + sum(end - start for start, end in spans) + (2 if self.report.get("clocks") else 0)
            text = f"step {step}, attempt {attempt}: {call['how']} after {call['ended'] - began:.2f} of {limit} seconds"
            if call["how"] == "stopped" and attempt in over and left > near:
                self.fault("an activity was stopped before its time was up", text, run)
            elif attempt in over and (0.2 < left if call["how"] == "stopped" else call["how"] == "returned" and abs(left) < near):
                self.counts[f"TOO CLOSE TO ITS TIME LIMIT TO JUDGE: {self.parents.get(run)}, {text}"] += 1
            elif call["how"] == "returned" and attempt in over and left > late:
                self.fault("an activity ended in time and lost its result", text, run)
            elif call["how"] == "returned" and attempt in done and left < -1.5:
                self.fault("an activity kept its result after its time was up", text, run)
            else:
                self.counts["a time limit, and the right end"] += 1

    def overdue(self, run: str, step: str, call: dict, again: dict) -> bool:
        """Whether a local activity has another attempt because it ran longer than its time limit. Its `call` isn't the attempt's ID."""
        limit = self.steps.get((run, step), {}).get("limit")
        return bool(limit and call.get("local") and limit - 0.2 < (call["ended"] or again["at"]) - call["at"])

    def activities(self) -> None:
        """Each start of an activity has an end, and a second one has a reason."""
        starts: dict[tuple, list[dict]] = {}
        for worker in self.report["workers"]:
            last: dict[tuple, dict] = {}
            for at, line in worker["lines"]:
                told = json.loads(line)
                if told["what"] == "start":
                    self.counts["local activity"] += bool(told.get("local"))
                    last[told["call"]] = told | {"at": at, "worker": worker, "ended": None, "how": None}
                    starts.setdefault((told["run"], str(told["id"])), []).append(last[told["call"]])
                elif told["what"] == "end":
                    last[told["call"]] |= {"ended": at, "how": told["how"]}
        for (run, step), calls in starts.items():
            # By attempt, because the output of a worker that was frozen is read late, all at once.
            calls.sort(key=lambda call: (call["attempt"], call["at"]))
            timed_out = {payload.get("activity_attempt_id") for _, payload in self.histories[run].of({"ActivityTimedOut", "ActivityRetryScheduled"}) if "deadline expired" in str(payload.get("message"))} if run in self.histories else set()
            if "limit" in self.steps.get((run, step), {}):
                self.limited(run, step, calls)
            for call, again in zip(calls, [*calls[1:], None]):
                lost = self.lost(call["worker"], call["at"], call["ended"] or (again or {}).get("at") or float("inf"))
                if again and call["ended"] and not lost and not call.get("local"):
                    # Its worker was lost between the function's end and the report of it, and until the Server gave the attempt up.
                    told = min((each["at"] for each in call["worker"]["calls"] if each.get("activity_attempt_id") == call["call"] and each["route"] in ("complete", "fail")), default=float("inf"))
                    # Or until its lease was over. The worker may not know of the last renewal yet, which got its answer while the worker stood still.
                    up = min((min(at, datetime.fromisoformat(payload["lease_expires_at"]).timestamp() - 1 if payload.get("lease_expires_at") else at) for at, payload in self.histories[run].of({"ActivityRetryScheduled"}) if payload.get("activity_attempt_id") == call["call"]), default=again["at"]) if run in self.histories else again["at"]
                    lost = any(call["ended"] <= start < min(told, call["ended"] + 1) and (end is None or end >= up) for start, end in call["worker"]["lost"])
                stops = call["worker"]["told"] is not None and (call["ended"] or float("inf")) > call["worker"]["told"]
                if call["attempt"] > self.steps.get((run, step), {}).get("attempts", float("inf")):
                    self.fault("an activity has more attempts than it may", f"step {step}: attempt {call['attempt']} in {call['worker']['name']}", run)
                if call["ended"] is None and not lost and not stops:
                    self.fault("an activity never stops", f"step {step}, attempt {call['attempt']}, in {call['worker']['name']} since {call['at']:.3f}", run)
                if again is None:
                    continue
                why = ("its worker was lost" if lost else "it failed" if call["how"] == "failed" and again["attempt"] > call["attempt"] else "its worker stopped" if stops and call["how"] != "returned" and self.gone(call["worker"], again["at"]) else
                       # Between two attempts of a local activity that runs alone. The next worker begins with the first one (durable-workflow/.github#1111).
                       "its worker stopped" if call.get("local") and call["ended"] and call["ended"] < (call["worker"]["told"] or 0) and self.gone(call["worker"], again["at"]) else
                       "its time was over" if call["call"] in timed_out or self.overdue(run, step, call, again) else
                       self.ran_again(run, call["worker"], call["at"], again["worker"], again["at"]) if call.get("local") else None)
                self.counts[f"again, {why or 'WITHOUT A REASON'}: activity"] += 1
                if why is None:
                    self.fault("an activity ran twice", f"step {step}: {[(one['at'], one['worker']['name'], one['attempt'], one['how'], one['ended']) for one in (call, again)]}", run)

    def beginnings(self) -> None:
        """The function of an activity begins at each attempt that a worker gets, unless the driver did something to that worker, or the activity was cancelled first."""
        begun = {told["call"] for worker in self.report["workers"] for _, line in worker["lines"] if (told := json.loads(line))["what"] == "start"}
        for worker in self.report["workers"]:
            blocks = [(at, at + told["ms"] / 1000) for at, line in worker["lines"] if (told := json.loads(line))["what"] == "block"]
            for call in worker["calls"]:
                history = self.histories.get(call.get("run_id"))
                if call["route"] != "poll" or call["kind"] != "activity" or call.get("activity_attempt_id") in begun | {None} or history is None:
                    continue
                # An answer that the worker never got comes again, with the same attempt.
                later = [each["at"] for each in worker["calls"] if each["task"] == call["task"] and each["at"] > call["at"] and (each["route"] != "poll" or each.get("activity_attempt_id") != call["activity_attempt_id"])]
                until = max(later, default=call["at"] + LEASE)
                mine = {payload["activity_execution_id"] for _, _, payload in history.events if payload.get("activity_attempt_id") == call["activity_attempt_id"] and "activity_execution_id" in payload}
                # The Server may not even have started it, and then its history doesn't know the attempt.
                cancelled = [at for at, payload in history.of({"ActivityCancelled", "ActivityCancellationRequested"} | RUN_CANCELLED, until + 0.5) if payload.get("activity_execution_id") in mine or not mine and at > call["at"] - 1]
                why = ("its worker was lost or stopped" if self.hit(worker, call["at"], until) else "the activity was cancelled" if cancelled or history.of(ENDS, until + 0.5) else
                       "its worker was blocked" if any(start < until and end > call["at"] for start, end in blocks) else
                       # The worker asked with the same request again after it had stood still, and by then the lease of that answer was over.
                       "the answer came again after its lease" if any(each["route"] == "poll" and each.get("activity_attempt_id") == call["activity_attempt_id"] and each["at"] < call["at"] - ACTIVITY_LEASE + 0.5 for each in worker["calls"]) else None)
                self.counts[f"never began, {why or 'WITHOUT A REASON'}: activity"] += 1
                if why is None:
                    ends = [f"{kind} {payload.get('message')}" for _, kind, payload in history.events if payload.get("activity_attempt_id") == call["activity_attempt_id"] and kind in ACTIVITY_ENDS | {"ActivityRetryScheduled"}]
                    self.fault("the function of an activity never began", f"attempt {call['activity_attempt_id']}, in {worker['name']} since {call['at']:.3f}: {ends}", call["run_id"])

    def worker_lost(self, run: str, history: History, at: float, payload: dict) -> bool:
        """Whether it's true that the worker of this attempt was lost."""
        attempt = payload.get("activity_attempt_id")
        began = max((when for when, start in history.of({"ActivityStarted"}, at) if start.get("activity_attempt_id") == attempt), default=at)
        had = next((worker for worker in self.report["workers"] for call in worker["calls"] if call["route"] == "poll" and call["kind"] == "activity" and call.get("activity_attempt_id") == attempt), None) or (
            self.holder("run_id", run, began) if self.local(run, payload) else None)
        if had is None:  # The answer with the task reached nobody, so its worker was gone by then.
            return any(self.hit(worker, began - 30, began + 2) for worker in self.report["workers"])
        # Nothing else makes the loss of a worker true, whatever the SDK or the Server says.
        return self.gone(had, at) or any(start <= at and (end is None or end >= began - 0.5 and end - start >= 1) for start, end in had["lost"])

    def local(self, run: str, payload: dict) -> bool:
        return any(each["activity_execution_id"] == payload["activity_execution_id"] and bool(self.steps.get((run, line_of(each)), {}).get("local")) for each in self.scheduled(self.histories[run]))

    def ran_again(self, run: str, worker: dict, at: float, other: dict, again: float) -> str | None:
        """Why what ran in a workflow task ran once more: the Server never got the task of the first time, or won't get that of the second."""
        def refused(who: dict, since: float, until: float) -> bool:
            # It ran in the last task of the run that this worker had got by then.
            task = next((call["task"] for call in reversed(who["calls"]) if call["route"] == "poll" and call["kind"] == "workflow" and call["run_id"] == run and call["at"] <= since), None)
            # A worker that isn't lost keeps its lease.
            return any(call["task"] == task and call["status"] >= 400 and not str((call.get("answer") or {}).get("reason")).startswith("lease_") and since - 1 <= call["at"] <= until for call in who["calls"])
        return ("its worker was lost" if self.lost(worker, at, again) else "the Server had refused its task" if refused(worker, at, again) else
                "another worker had got the second one's task" if other is not worker and refused(other, again, again + 2) else
                "its worker stopped" if self.gone(worker, again) and at > worker["told"] - 1 else None)

    def passed_on(self, run: str, worker: dict, other: dict, again: float) -> bool:
        """Whether the second worker was frozen with the task until its lease was over, and the first one got it. Then the second may drop it without asking the Server."""
        mine = next((call for call in reversed(other["calls"]) if call["route"] == "poll" and call["kind"] == "workflow" and call["run_id"] == run and call["at"] <= again), None)
        return other is not worker and mine is not None and self.lost(other, mine["at"], again, LEASE - 1) and any(
            call["task"] == mine["task"] and call["route"] == "poll" and mine["at"] < call["at"] <= again for call in worker["calls"])

    def effects(self) -> None:
        """The function of a side effect runs once. It runs again only if the Server never got the task in which it ran."""
        ran: dict[tuple, list[tuple[float, dict]]] = {}
        for worker in self.report["workers"]:
            for at, line in worker["lines"]:
                told = json.loads(line)
                if told["what"] == "effect":
                    ran.setdefault((told["run"], str(told["id"])), []).append((at, worker))
        for (run, step), times in ran.items():
            self.counts["side effect"] += 1
            times.sort(key=lambda time: time[0])
            for (at, worker), (again, other) in zip(times, times[1:]):
                why = self.ran_again(run, worker, at, other, again) or ("another worker had got the second one's task" if self.passed_on(run, worker, other, again) else None)
                self.counts[f"again, {why or 'WITHOUT A REASON'}: side effect"] += 1
                if why is None:
                    self.fault("a side effect ran twice", f"step {step}: {[(at, worker['name']), (again, other['name'])]}", run)

    # The runs.

    def run(self, run: dict) -> None:
        history, key = self.histories[run["run"]], run["run"]
        self.counts[f"run {run.get('status')}"] += 1
        if "stuck" in run:
            self.fault("a run stands still", f"{run['id']} {run['run']}: {History(run['stuck']).last()}", key)
            return
        if "waits" in run["program"]:
            # The SDK refuses a call of it with a reason, which `calls` has read, and the run waits for other code.
            if run["status"] in CLOSED:
                self.fault("a wrong call ended the run", history.last(), key)
            return
        if run["open"]:
            self.fault("a run doesn't end", f"{run['id']}: {history.last()}", key)
            return
        for what in run["replay"]:
            self.fault("the whole replay ends differently", what, key)
        delivered = len(history.of({"CooperativeCancellationDelivered"}))
        if delivered > 1:
            self.fault("the cancellation of a run came twice", f"{delivered} times", key)
        for at, kind, payload in history.events:
            if kind in ENDS | RUN_CANCELLED:
                break  # From here on, the Server takes no more updates.
            if kind == "UpdateRejected":
                self.fault("an update was rejected", f"{payload.get('update_name')} at {at}", key)
        failures = history.of({"WorkflowFailed"})
        unclean = [payload for _, payload in history.of({"WorkflowCancelled"}) if payload.get("closed_reason") == "cleanup_failed"]
        if unclean:
            self.fault("a cleanup failed", str(unclean[-1].get("message")), key)
        elif failures:
            message = str(failures[-1][1].get("message"))
            self.fault(message if message.startswith("FAULT") else "the workflow failed", f"{failures[-1][1].get('exception_type')}: {message}", key)
        elif delivered and run["status"] != "cancelled" or not history.of(RUN_CANCELLED) and run["status"] != "completed":
            self.fault("a run ended wrongly", f"it's {run['status']}, and its cancellation was delivered {delivered} times", key)
        elif not delivered and run["status"] == "completed" and self.missed(run, history):
            self.fault("a run completed although it was cancelled", history.last(), key)
        if delivered and not failures and not unclean and not any(line_of(payload) == "cleaned" for payload in self.scheduled(history)):
            self.fault("a cleanup was lost", history.last(), key)
        if delivered and "cleanup" in run["program"] and (late := history.of({"CooperativeCancellationDelivered"})[0][0] - history.of({"CooperativeCancellationRequested"})[0][0]) > 15:
            self.fault("a cleanup began late", f"{late:.1f} seconds after the cancellation. By then, every step had stopped, and the worker could say so again", key)
        if awaits := run["program"].get("awaits"):
            self.tried(run, history, awaits)
        if "away" in run["program"]:
            self.survived(run)
        if run["program"].get("away", "stop") == "stop":
            self.reported(run["run"])
            self.started(run["run"], history)
        if ".busy." in run["program"]["id"]:
            began = {str(told.get("id")) for worker in self.report["workers"] for _, line in worker["lines"] if (told := json.loads(line)).get("run") == run["run"] and told["what"] == "start"}
            if missing := {str(step["id"]) for step in every_step(run["program"]) if step.get("local")} - began:
                self.fault("not tried", f"{len(missing)} functions never ran", run["run"])
        if run["program"]["id"].startswith("unbegun.underway."):
            self.underway(run, history)
        elif run["program"]["id"].startswith("unbegun.") and not history.of({"CancellationScopeDelivered"}) and run["status"] != "cancelled":
            self.fault("not tried", "the cancellation came after the steps", run["run"])
        if run["program"]["id"].startswith("crossed."):
            self.crossed(run, history)
        if gone := run["program"].get("gone"):
            self.overtaken(run, history, gone)
        for child in run["children"]:
            self.child(child)
        for each in [run, *run["children"]]:
            if each is not run or "gone" not in run["program"]:  # There, the Server waits for a worker that has lost its task.
                self.idle(each["run"], key, self.ended)
        self.failures(run, history)
        self.scopes(run, history)
        self.protected(run, history)
        self.undelivered(run, history)
        self.unheard(run, history)
        self.notes(run, history, key)
        self.flags(run, history)
        self.sessions(run)

    def underway(self, run: dict, history: History) -> None:
        """While a step still stops, the cancellation is prepared. The workflow gets it, and goes on, only when it's delivered."""
        kinds = [kind for _, kind, _ in history.events]
        prepared, delivered = (kinds.index(kind) if kind in kinds else len(kinds) for kind in ("CancellationScopeDeliveryPrepared", "CancellationScopeDelivered"))
        fired = next((index for index in range(prepared, len(kinds)) if kinds[index] == "TimerFired"), len(kinds))
        if fired > delivered or fired == len(kinds):
            self.fault("not tried", "no timer fired while the cancellation was prepared", run["run"])
        elif any(kind in ("ActivityScheduled", "WorkflowCompleted") for kind in kinds[fired:delivered]):
            self.fault("a cancellation arrived before the step had stopped", f"the workflow went on before {'its delivery' if delivered < len(kinds) else 'any delivery'}", run["run"])

    def flags(self, run: dict, history: History) -> None:
        """A condition waits for what a step changes. It's true if that step ended before its time limit, and the history says which came first."""
        for step in every_step(run["program"]):
            if not step.get("flag"):
                continue
            setter = next(one for one in every_step(run["program"]) if one.get("sets"))
            kinds = [(kind, payload) for _, kind, payload in history.events]
            over = next((index for index, (kind, payload) in enumerate(kinds) if kind == "TimerFired" and payload.get("timer_kind") == "condition_timeout"), math.inf)
            did = next((index for index, (kind, payload) in enumerate(kinds) if kind in ("ActivityCompleted", "ChildRunCompleted", "TimerFired") and payload.get("sequence") == sequence_of(setter, history)), math.inf)
            line = next((line for line in self.saw(history) if re.match(rf"(condition {step['id']}|group {step.get('in', '-')}) ", line)), "")
            if bool(re.search("[Tt]rue|Satisfied", line)) != (did < over):
                self.fault("a condition didn't go by the history", f"{line!r}, and the step ended {'before' if did < over else 'after'} the time limit", run["run"])

    def sessions(self, run: dict) -> None:
        """Each activity in a session runs, unless the same run has closed that session before."""
        runs = {run["run"], *(child["run"] for child in run["children"])}
        began = {line["id"] for worker in self.report["workers"] for _, text in worker["lines"] if (line := json.loads(text))["what"] == "start" and line["run"] in runs}
        for level in [run["program"], *(step for step in every_step(run["program"]) if step["op"] == "child")]:
            closed = False
            for step in (step for step in level.get("steps", []) if step.get("sid")):
                if (step["id"] in began) == closed:
                    self.fault("an activity didn't go by its session", f"step {step['id']} {'ran, although the session was closed' if closed else 'never ran'}", run["run"])
                closed = closed or step.get("closes", False)

    def idle(self, run: str, program: str, until: float) -> None:
        """A run goes on soon after its own timers, steps and retries allow it. `program` is the run whose program has the steps."""
        happened = [(at, kind, payload) for at, kind, payload in self.histories[run].events if kind not in NO_PROGRESS]
        happened += [(at, told["what"], told) for worker in self.report["workers"] for at, line in worker["lines"] if (told := json.loads(line))["run"] == run]
        happened.sort(key=lambda event: event[0])
        # When each worker had a task of this run: from the poll until its answer, or until the Server gave the task to somebody else.
        held = []
        for worker in self.report["workers"]:
            for call in (call for call in worker["calls"] if call["route"] == "poll" and call["run_id"] == run):
                answers = [each["at"] for each in worker["calls"] if each["task"] == call["task"] and each["at"] > call["at"] and (each["route"] in ("complete", "fail") or each.get("answer", {}).get("claim_released"))]
                others = [each["at"] for other in self.report["workers"] if other is not worker for each in other["calls"] if each["task"] == call["task"] and each["route"] == "poll" and each["at"] > call["at"]]
                held.append((worker, call["at"], min(answers + others, default=math.inf)))

        def waited(since: float, then: float) -> bool:
            """Whether the run waited for a worker that the driver had killed, frozen or stopped: one that had a task of it, or all of them."""
            if any(self.hit(worker, max(since - LEASE, begun), min(then, ended)) for worker, begun, ended in held if begun < then and ended > since - LEASE):
                return True
            # Or for anyone at all, in tenths of a second.
            if sum(any(self.awake(worker, since + tenth / 10) for worker in self.report["workers"]) for tenth in range(int((then - since) * 10))) < IDLE * 10:
                return True
            # A task can go to a poll whose worker was lost just then. Nobody hears of it before its lease is over.
            return then - since < LEASE + IDLE and any(start - 2 < since + 1 and (end or math.inf) > since - 2 for worker in self.report["workers"] for start, end in worker["lost"])

        # A task takes some requests one after the other: the poll, the beginning of a step, its end, and the task's own end.
        more = 9 if {"slow", "unready"} & set(self.programs.get(program, {})) else 0
        due: dict[str, float] = {}  # how long each open step may take
        for (at, kind, payload), (then, following, _) in zip(happened, happened[1:]):
            if kind in ENDS:
                break
            if kind == "TimerScheduled":
                due[payload["timer_id"]] = datetime.fromisoformat(payload["fire_at"]).timestamp() - self.report.get("ahead", 0)
            elif kind in ("TimerFired", "TimerCancelled"):
                due.pop(payload["timer_id"], None)
            elif kind == "ConditionWaitOpened":  # Signals come at random.
                due[payload["condition_wait_id"]] = at + payload["timeout_seconds"] if payload.get("timeout_seconds") is not None else float("inf")
            elif kind.startswith("ConditionWait"):
                due.pop(payload["condition_wait_id"], None)
            elif kind == "ChildWorkflowScheduled":  # It's a run of its own.
                due[payload["child_workflow_run_id"]] = float("inf")
            elif kind in CHILD_ENDS:
                due.pop(payload["child_workflow_run_id"], None)
            elif kind == "ActivityRetryScheduled":
                due[payload["activity_execution_id"]] = at + (payload.get("retry_backoff_seconds") or 2)
            elif kind == "start":
                due[payload["call"]] = at + self.steps.get((program, str(payload["id"])), {}).get("ms", 0) / 1000
            elif kind == "end":
                due[payload["call"]] = at + self.steps.get((program, str(payload["id"])), {}).get("backoff", 2)  # the longest wait before a retry
            ready = max([at, *due.values()])
            if then - ready > IDLE + more and not waited(ready, then):
                self.fault("a run waits for nothing", f"{then - ready:.1f} seconds from {ready:.3f}, after {kind}#{payload.get('sequence', '')} until {following}", run)

    def tried(self, run: dict, history: History, awaits: dict) -> None:
        """The program is about a step that is still open when a cleanup awaits it: in a scope of its own, or after a race that the step has lost.
        A step that was cancelled counts as open."""
        ended = next((at for at, kind, payload in history.events if kind in ENDED_BY_ITSELF
                      and payload.get("sequence") == sequence_of(self.steps[run["run"], str(awaits["step"])], history)), math.inf)
        if "scope" in awaits:
            reached = self.opened.get((run["run"], awaits["scope"]), math.inf)
            # It awaits the step after these.
            before = list(itertools.takewhile(lambda step: step["op"] != "join", self.steps.get((run["run"], str(awaits["scope"])), {}).get("steps", [])))
            sequences = {sequence_of(step, history) for step in before if step["op"] == "activity"}
            reached = max([reached, *(at for at, payload in history.of({"ActivityCompleted"}) if payload.get("sequence") in sequences)])
        else:
            resolved = min((at for at, _ in history.of({"SelectionResolved"})), default=math.inf)
            reached = min((call["at"] for worker in self.report["workers"] for call in worker["calls"] if call["route"] == "poll" and call["run_id"] == run["run"] and call["at"] > resolved), default=math.inf)
        self.counts["the awaited step was still open" if reached < ended else "NOT TRIED: the awaited step had ended"] += 1
        if reached >= ended:
            self.fault("not tried", f"the awaited step ended {reached - ended:.1f} seconds before the cleanup awaited it", run["run"])
        elif "gives" in awaits:
            gave = next((line for line in self.saw(history) if line.startswith("join ")), "join: the cleanup never got on")
            if "nothing" in gave:
                self.fault("not tried", "the cancellation came before the step that is awaited", run["run"])
            elif awaits["gives"] not in gave:
                self.fault("an await in a shielded scope gave the wrong end", f"{gave}, and not {awaits['gives']}", run["run"])
            elif awaits.get("own"):
                shielded = [payload["scope_id"] for _, payload in history.of({"CancellationScopeOpened"})][-1]
                order = [payload.get("scope_id") for _, kind, payload in history.events if kind in {"CancellationScopeDelivered", "CooperativeCancellationDelivered"}]
                at = next((at for at, payload in history.of({"CancellationScopeDelivered"}) if payload["scope_id"] == shielded), math.inf)
                held = [scope for scope in order[:order.index(shielded)] if scope not in self.before(history, shielded)] if shielded in order else []
                if at > ended or held:
                    self.fault("a shielded scope didn't get its own cancellation at once", "another one came first" if held else "it came after the step's end" if at < math.inf else "it never came", run["run"])

    def before(self, history: History, scope: str) -> set:
        """The scopes whose cancellation the workflow had when `scope` opened."""
        told: set = set()
        for _, kind, payload in history.events:
            if kind == "CancellationScopeOpened" and payload["scope_id"] == scope:
                break
            if kind == "CancellationScopeDelivered":
                told.add(payload["scope_id"])
        return told

    def missed(self, run: dict, history: History) -> bool:
        """The last step is an activity outside of every scope and shield. Whoever waits for it gets a cancellation that came before its end."""
        last = str((run["program"]["steps"] or [{}])[-1].get("id"))
        execution, asked, begun = None, False, None
        for at, kind, payload in history.events:
            asked = asked or kind in RUN_CANCELLED
            if kind == "ActivityScheduled" and line_of(payload) == last:
                execution, begun = payload["activity_execution_id"], at
            elif kind in ACTIVITY_ENDS and payload.get("activity_execution_id") == execution:
                # The worker reports a local activity only with the end of its task. It had ended before the cancellation came.
                return asked and at != begun
        return False

    def failures(self, run: dict, history: History) -> None:
        """An activity fails only as its program says, and after all its attempts. Its text arrives, whatever is in it."""
        ids = {payload["activity_execution_id"]: line_of(payload) for payload in self.scheduled(history)}
        for at, kind, payload in history.events:
            if kind not in ("ActivityFailed", "ActivityRetryScheduled"):
                continue
            step, attempt = ids.get(payload["activity_execution_id"]), payload.get("attempt_number") or 0
            if payload.get("exception_type") in ("activity_lease_expired", "worker_lost") or "lost contact with the worker" in str(payload.get("message")):
                if not self.worker_lost(run["run"], history, at, payload):
                    self.fault("an activity lost its worker, but that worker was healthy", f"step {step}, attempt {attempt}: {payload.get('message')}", run["run"])
                continue
            if kind == "ActivityRetryScheduled":
                continue
            # It was a local activity, and the worker that had the workflow task then was killed or frozen.
            began = max((when for when, start in history.of({"ActivityStarted"}, at) if start["activity_execution_id"] == payload["activity_execution_id"]), default=at)
            interrupted = payload.get("exception_type") == "interrupted" and (ran := self.holder("run_id", run["run"], began)) is not None and self.lost(ran, began, at, 1)
            # The run had closed the session of this activity itself.
            closed = payload.get("exception_type") == "worker_session_ended" and any(one.get("closes") and one.get("sid") and f"its worker session {one['sid']} has ended" in payload["message"] for one in every_step(run["program"]))
            if not interrupted and not closed and f"unlucky {step}" not in str(payload.get("message")):
                self.fault("an activity failed for another reason", f"step {step}: {payload.get('exception_type')}: {payload.get('message')}", run["run"])
            elif attempt < self.steps[run["run"], step].get("attempts", 1) and not self.steps[run["run"], step].get("final"):
                self.fault("an activity failed before its last attempt", f"step {step}: {payload['attempt_number']} of {self.steps[run['run'], step]['attempts']}", run["run"])

    def notes(self, run: dict, history: History, key: str) -> None:
        """Two of three `note` updates make a wrong call, and those fail. Each other one has its answer."""
        answers = {payload["update_id"]: payload for _, payload in history.of({"UpdateCompleted"})}
        first = int((re.findall(r"\d+", run["program"]["id"]) or [0])[0])
        handled = [payload["update_id"] for _, payload in history.of({"UpdateApplied"}) if payload.get("update_name") == "note"]
        for number, update in enumerate(handled, first):
            wrong, said = WRONG_CALL.get(self.report["sdk"]) if number % 3 else None, answers.get(update, {}).get("message")
            if update in answers and "could be applied" not in str(said) and (wrong not in str(said) if wrong else said):
                self.fault("an update has the wrong answer", f"it says {said!r}, not {wrong or 'noted'!r}", key)
            self.counts["wrong calls in an update"] += bool(wrong)
        if "gone" not in run["program"]:  # There, the task with the update is lost too.
            self.slow_answers(run, history, key)

    def paused(self, run: str, since: float, until: float) -> float:
        """For how many seconds between these a local activity of the run waited for its next attempt, while its worker wasn't lost."""
        told = sorted(((at, told, worker) for worker in self.report["workers"] for at, line in worker["lines"] if (told := json.loads(line)).get("local") and told["run"] == run), key=lambda one: one[0])
        total = 0.0
        for step in {told["id"] for _, told, _ in told}:
            mine = [(at, told, worker) for at, told, worker in told if told["id"] == step]
            for (at, last, worker), (again, following, _) in zip(mine, mine[1:]):
                if last["what"] != "end" or following["attempt"] <= last["attempt"]:  # Or the same attempt runs again, because its task was lost.
                    continue
                begun, over = max(at, since), min(again, until)
                total += max(0.0, over - begun - sum(max(0.0, min(end or math.inf, over) - max(start, begun)) for start, end in worker["lost"]))
        return total

    def busy(self, run: str, since: float, until: float) -> float:
        """For how many seconds between these a local activity of the run ran, or a worker that had a task of it couldn't do anything because of a `block`."""
        spans = []
        for worker in self.report["workers"]:
            begun, mine = {}, any(call["route"] == "poll" and call["run_id"] == run and since - 15 < call["at"] < until for call in worker["calls"])
            for at, line in worker["lines"]:
                told = json.loads(line)
                if told["what"] == "start" and told.get("local") and told["run"] == run:
                    begun[told["call"]] = at
                elif told["what"] == "end" and told["call"] in begun:
                    spans.append((begun[told["call"]], at))
                elif told["what"] == "block" and mine:
                    spans.append((at, at + told["ms"] / 1000))
        total, reached = 0.0, since
        for start, end in sorted(spans):
            total += max(0.0, min(end, until) - max(start, reached))
            reached = max(reached, min(end, until))
        return total

    def slow_answers(self, run: dict, history: History, key: str) -> None:
        """An update has its answer soon, unless a worker was lost with a task of the run. While a local activity of the run runs, its worker may be busy with that, but not while
        the next attempt waits. The Server holds an update back once the run was cancelled (durable-workflow/server#2390)."""
        accepted = {payload["update_id"]: at for at, payload in history.of({"UpdateAccepted"})}
        cancelled = next((at for at, _ in history.of({"CooperativeCancellationRequested"})), float("inf"))
        for at, payload in history.of({"UpdateCompleted"}):
            since = accepted.get(payload["update_id"], at)
            took = at - since - self.busy(key, since, at)
            most = 15 if "slow" in run["program"] else 10  # There, it can have missed a task that goes on for several requests.
            if at > cancelled or took < most:
                continue
            if took - self.paused(key, since, at) < most:
                # Either the Server knew of that attempt and held the update back, or the worker had kept the task, and the history got all of it at once.
                local = {payload["activity_execution_id"]: line_of(payload) for payload in self.scheduled(history) if self.local(key, payload)}
                retries = [(scheduled, each["activity_execution_id"]) for scheduled, each in history.of({"ActivityRetryScheduled"}) if scheduled < at - 1 and each.get("activity_execution_id") in local]
                # Whether the Server knew of an attempt that wasn't due yet. Of a local activity that runs alone, it only hears at the end of the task.
                waited = any(local[execution] not in alone(run["program"]["steps"]) and next((begun for begun, each in history.of({"ActivityStarted"}) if begun > scheduled and each.get("activity_execution_id") == execution), math.inf) > since
                             for scheduled, execution in retries)
                had = next((applied for applied, each in history.of({"UpdateApplied"}) if each["update_id"] == payload["update_id"]), math.inf)
                early = any(had < scheduled for scheduled, _ in retries)
                if early and self.report.get("sdk") not in ANSWERS_LATE:
                    self.fault("an update got its answer late", f"{payload['update_id']} after {at - since:.1f} seconds, although a worker had it before the attempt", key)
                    continue
                self.known.append({"program": self.parents.get(key), "until": ANSWERS_LATE[self.report["sdk"]] if early else "Server 3.86.0" if waited else "durable-workflow/.github#1111 is decided",
                                   "kind": "a worker had an update before the attempt of a local activity, and answered it after the last one" if early else "an update waited for the next attempt of a local activity"})
                continue
            lost = any(self.lost(worker, since - 15, at, 1) for worker in self.report["workers"] for call in worker["calls"] if call["route"] == "poll" and call["run_id"] == key and since - 15 < call["at"] < at)
            self.counts[f"an answer to an update after 10 seconds, {'a worker was lost' if lost else 'NO WORKER WAS LOST'}"] += 1
            if not lost:
                self.fault("an update got its answer late", f"{payload['update_id']} after {at - since:.1f} seconds", key)

    def child(self, child: dict) -> None:
        history = self.histories[child["run"]]
        self.counts[f"child {child['status']}"] += 1
        if child["status"] not in CLOSED:
            self.fault("a child doesn't end", f"{child['id']}: {history.last()}", child["run"])
        for _, payload in history.of({"WorkflowFailed"}):
            if "meant to fail" not in str(payload.get("message")):
                self.fault("a child failed", str(payload.get("message")), child["run"])

    @staticmethod
    def scheduled(history: History) -> list[dict]:
        return [payload for _, payload in history.of({"ActivityScheduled"})]

    def scopes(self, run: dict, history: History) -> None:
        """When the run has ended, nothing of a cancelled scope still runs, and nothing started in it after it was told."""
        cancelled = history.ids({"CancellationScopeRequested"}, "scope_id") | ({"root"} if history.of({"CooperativeCancellationDelivered"}) else set())
        closed = history.ids(ACTIVITY_ENDS, "activity_execution_id"), history.ids({"TimerFired", "TimerCancelled"}, "timer_id")
        children = {child["run"]: child["status"] for child in run["children"]}
        told = {payload["scope_id"]: place for place, (_, kind, payload) in enumerate(history.events) if kind == "CancellationScopeDelivered"}
        for place, (_, kind, payload) in enumerate(history.events):
            if kind not in ("ActivityScheduled", "TimerScheduled", "ChildWorkflowScheduled"):
                continue
            scope = scope_of(payload)
            if scope not in cancelled or policy_of(payload) == "abandon":
                continue
            self.counts[f"step of a cancelled scope: {kind}"] += 1
            if kind == "ActivityScheduled":
                open_ = payload["activity_execution_id"] not in closed[0]
            elif kind == "TimerScheduled":
                open_ = payload["timer_id"] not in closed[1]
            else:
                open_ = children[payload["child_workflow_run_id"]] not in CLOSED
            if open_:
                self.fault(f"a step of a cancelled scope wasn't stopped: {kind}", f"sequence {payload.get('sequence')} in {scope}", run["run"])
            if kind != "TimerScheduled" and place > told.get(scope, place) and line_of(payload) not in in_cleanups(run["program"]):  # A timer may be a cleanup there.
                self.fault(f"a step began in a cancelled scope: {kind}", f"sequence {payload.get('sequence')} in {scope}", run["run"])


    def protected(self, run: dict, history: History) -> None:
        """No cancellation stops an activity that the workflow waits for directly in a shield or in a cleanup."""
        executions = {payload["activity_execution_id"]: line_of(payload) for payload in self.scheduled(history)}
        for _, payload in history.of({"ActivityCancelled"}):
            if (step := executions.get(payload.get("activity_execution_id"))) in safe(run["program"]):
                self.fault("an activity in a shield was stopped", f"step {step}", run["run"])

    def overtaken(self, run: dict, history: History, step: int) -> None:
        """A scope was cancelled, then the step in it ended, and then the scope around it was cancelled, or the run. Each cancellation arrives, the inner one first.

        If both were cancelled before the step ended, only the outer cancellation arrives, and it ends both.
        """
        sequence = sequence_of(self.steps[run["run"], str(step)], history)
        opened = [payload["scope_id"] for _, payload in history.of({"CancellationScopeOpened"})]
        requests = [(at, payload.get("scope_id")) for at, kind, payload in history.events if kind in {"CancellationScopeRequested"} | RUN_CANCELLED]
        ended = next((at for at, kind, payload in history.events if kind in ENDED_BY_ITSELF and payload.get("sequence") == sequence), math.inf)
        arrived = next((at for at, _ in history.of({"CancellationScopeDeliveryPrepared", "CooperativeCancellationDelivered"})), math.inf)
        inner = opened[sum(each["op"] == "scope" for each in every_step(run["program"])) - 1]  # Some SDKs open more for the cleanups.
        others = [at for at, scope in requests if scope != inner]
        early = run["program"]["id"].split(".")[2] in ("early", "together")
        if not (any(scope == inner and at < ended for at, scope in requests) and others and ((others[0] < ended < arrived) if early else (ended < others[0] < arrived))):
            return self.fault("not tried", f"the step ended at {ended}, the scopes were cancelled at {requests}, and the first cancellation arrived at {arrived}", run["run"])
        self.counts[f"an outer cancellation came {'before' if early else 'after'} the step's end"] += 1
        told = [payload["scope_id"] for _, payload in history.of({"CancellationScopeDelivered"})]
        if told[:1] != [opened[0] if early else inner] and history.of({"CancellationScopeDelivered"}) or early and len(told) > 1:
            self.fault("the cancellations arrived in the wrong order", f"{told}, and the scopes are {opened}", run["run"])
        # Each of these cleanups is one activity.
        cleanups = {str(step["clean"][0]["id"]) for step in every_step(run["program"]) if step["op"] == "scope"} | ({str(run["program"]["clean"][0]["id"])} if history.of(RUN_CANCELLED) else set())
        if missing := cleanups - {line_of(payload) for payload in self.scheduled(history)}:
            self.fault("the cleanup of a scope was lost", f"activities {sorted(missing)} never began", run["run"])

    def crossed(self, run: dict, history: History) -> None:
        """A scope was cancelled and then, just before the delivery, the run. The scope's cancellation still ends the wait in it."""
        requested, told, run_cancelled = (next((at for at, _ in history.of(kinds)), math.inf) for kinds in ({"CancellationScopeRequested"}, {"CancellationScopeDeliveryPrepared"}, RUN_CANCELLED))
        if requested < math.inf and told == math.inf:
            self.fault("a scope's cancellation never arrived", f"requested at {requested}", run["run"])
        elif run["program"]["id"].split(".")[1] == "behind":
            outer = next(payload["scope_id"] for _, payload in history.of({"CancellationScopeOpened"}))
            at, first = next(iter(history.of({"CancellationScopeDeliveryPrepared"})))
            if first["scope_id"] != outer and any(payload["scope_id"] == outer for _, payload in history.of({"CancellationScopeRequested"}, at)):
                self.fault("the cancellations arrived in the wrong order", f"the outer scope was cancelled before the inner one got its cancellation at {at}", run["run"])
        elif run["program"]["id"].split(".")[1] in ("inside", "outside", "around") and not requested <= run_cancelled <= told < math.inf:
            self.fault("not tried", f"the scope was cancelled at {requested}, the run at {run_cancelled}, and the delivery was at {told}", run["run"])

    def survived(self, run: dict) -> None:
        """The Server was away while this activity ran, or its worker was asked to stop. Its one attempt completed."""
        how, step = run["program"]["away"], self.steps[run["run"], "5"]
        lines = [(at, told) for worker in self.report["workers"] for at, line in worker["lines"] if (told := json.loads(line)).get("run") == run["run"] and told.get("id") == 5]
        began, ended = ([at for at, told in lines if told["what"] == what] for what in ("start", "end"))
        left, back = ([did["at"] for did in self.report["did"] if did["what"] == what and did["how"] == how and did["at"] > min(began, default=0)] for what in ("away", "back"))
        if how == "stop":  # The Server takes a worker for dead that it hasn't heard for 30 seconds.
            back = [at + step["ms"] / 1000 - 10 for at in left]
        tried = left and back and began and ended and began[0] < left[0] and (left[0] < ended[0] < back[0] if step.get("silent") and how != "stop" else back[0] < ended[0])
        if tried and "every" in step:
            # A heartbeat was due meanwhile, and the worker had a second left to repeat it.
            heard = [at for at, _ in self.histories[run["run"]].of({"ActivityHeartbeatRecorded"}, left[0] + 0.5)] or began
            tried = left[0] < began[0] + step["every"] / 1000 < back[0] < heard[-1] + step["heartbeat"] - 1
        if not tried:
            self.fault("not tried", f"the Server was away, or the worker stopping, from {left} to {back}, and the activity ran from {began} to {ended}", run["run"])
        elif [told["how"] for _, told in lines if told["what"] == "end"] != ["returned"] or run["status"] != "completed" or self.histories[run["run"]].of({"ActivityFailed", "ActivityTimedOut", "ActivityRetryScheduled"}):
            self.fault(f"an activity didn't survive {'that its worker was asked to stop' if how == 'stop' else 'that the Server was away'}", f"{[(at, told['what'], told.get('how')) for at, told in lines]}", run["run"])
        else:
            self.counts[f"an activity went on while the Server was away or its worker stopped: {how}"] += 1

    def reported(self, run: str) -> None:
        """A worker reports the end of a local activity at once, also while it waits for the answer to another request."""
        for worker in self.report["workers"]:
            tasks = {call["task"] for call in worker["calls"] if call["route"] == "poll" and call["run_id"] == run}
            lines = [(at, told) for at, line in worker["lines"] if (told := json.loads(line))["run"] == run]
            blocks = [(at, at + told["ms"] / 1000) for at, line in worker["lines"] if (told := json.loads(line))["what"] == "block"]
            for at, told in lines:
                if told["what"] != "end" or not told.get("local") or told["how"] not in ("returned", "failed") or self.lost(worker, at - 1, at + 1):
                    continue
                step = self.steps.get((run, str(told["id"])), {})
                admitted = any(f"/{told['call']}/" in what for _, _, what in worker["sent"])  # Go asks the Server in a cleanup too.
                plain = str(told["id"]) in alone(self.programs[run]) and "on_cancel" not in step and not admitted
                if told["how"] == "failed" and told["attempt"] < step.get("attempts", math.inf) and not step.get("final") and (plain or str(told["id"]) not in alone(self.programs[run])):
                    continue  # The worker runs the next attempt by itself, or waits for the other members (durable-workflow/server#2412).
                if plain and any(when > at and other["what"] == "start" and other["id"] == told["id"] and other["attempt"] == told["attempt"] + 1 for when, other in lines):
                    continue  # It returned after its time limit, so its next attempt is part of the same report.
                # Before the next function, a worker may ask whether it still has the task.
                free = max((end for start, end in blocks if start < at + 0.7 and end > at), default=at)  # A step of another run blocked the worker.
                soon = free + 0.7 + 2 * (self.report.get("delay", 1.5) if self.programs[run].get("slow") else 0)
                if any(at <= when < soon and other["what"] == "start" and other.get("local") for when, other in lines) if plain else not admitted:
                    continue  # The Server learns of several together, and doesn't count their time.
                after = [sent for sent, task, what in worker["sent"] if sent > at - 0.1 and task in tasks and (what in ("complete", "fail") or "checkpoint" in what if plain else what.endswith(f"/{told['call']}/outcome"))]
                if not after or min(after) > free + 0.7:
                    self.fault("the end of a local activity was reported late", f"step {told['id']}, attempt {told['attempt']}: {f'{min(after) - at:.1f} seconds later' if after else 'never'}", run)
                else:
                    self.counts["the end of a local activity was reported at once"] += 1

    def started(self, run: str, history: History) -> None:
        """If the Server admits an attempt of a local activity, its function begins, and at once: its time runs."""
        began = {told["call"]: at for worker in self.report["workers"] for at, line in worker["lines"] if (told := json.loads(line))["what"] == "start"}
        for at, _ in history.of({"RepairRequested"}):
            if history.delay and (worker := self.holder("run_id", run, at)) and not self.hit(worker, at - 30, at):
                self.fault("the Server took a task from a live worker", f"{worker['name']} had it until {at:.3f}", run)
        stops = history.of({"CancellationScopeRequested"} | RUN_CANCELLED)
        for at, payload in history.of({"ActivityStarted"}):
            if not payload.get("local_preparation") or (late := began.get(payload["activity_attempt_id"], math.inf) - at - history.delay) < 1:
                continue
            ended = min((when for when, end in history.of(ACTIVITY_ENDS | {"ActivityRetryScheduled"}) if end.get("activity_attempt_id") == payload["activity_attempt_id"]), default=math.inf)
            worker = self.holder("run_id", run, at)
            if not any(when <= ended for when, _ in stops) and not (worker and self.hit(worker, at - 1, ended)):
                self.fault(f"an attempt was admitted, but its function {'never ran' if late == math.inf else 'began late'}", f"sequence {payload.get('sequence')}, attempt {payload.get('attempt_number')}: {late:.1f} seconds later", run)

    def undelivered(self, run: dict, history: History) -> None:
        """A scope is cancelled, then a step ends that the workflow waits for in it: the workflow gets the cancellation there, or the cleanup never runs."""
        if history.of(RUN_CANCELLED) or history.of({"WorkflowFailed"}):
            return
        plain = {str(number) for number in waited_in_scopes(run["program"]["steps"])}
        told = history.ids({"CancellationScopeDelivered"}, "scope_id")
        at = history.ids({"CancellationScopeDelivered"}, "sequence")  # It may have been the cancellation of a scope around it.
        asked: set[str] = set()
        begun = history.of({"ActivityScheduled", "ChildWorkflowScheduled"})
        steps = {payload.get("sequence"): scope_of(payload) for _, payload in begun if line_of(payload) in plain}
        for _, kind, payload in history.events:
            if kind == "CancellationScopeRequested":
                asked.add(payload["scope_id"])
            step = payload.get("sequence")
            if kind in ENDED_BY_ITSELF and steps.get(step) in asked - told and step not in at:
                self.fault("the cancellation of a scope was lost", f"{steps[step]} was cancelled, then sequence {step} ended in it, and the workflow went on", run["run"])
                return


    def saw(self, history: History) -> list[str]:
        """What the workflow noted at each step. A completed run returns it, and a cancelled one gives it to its last cleanup."""
        from rawproto import avro
        output = (history.of({"WorkflowCompleted"}) or [(0, {})])[-1][1].get("output")
        last = next((avro.decode_envelope(payload["arguments"] if "arguments" in payload else payload["activity"]["arguments"])[0] for payload in self.scheduled(history) if line_of(payload) == "cleaned"), {})
        return [line[1] for line in (avro.decode_envelope(output) if output else last.get("seen")) or [] if isinstance(line, list)]

    def ended_before_the_await(self, history: History, sequence: int) -> bool:
        """Whether another step ended after this one before the workflow began a new one: it waited for that one."""
        after = itertools.dropwhile(lambda event: not (event[1] in ENDED_BY_ITSELF and event[2].get("sequence") == sequence), history.events)
        return next((kind in ENDED_BY_ITSELF for _, kind, payload in itertools.islice(after, 1, None) if kind in ENDED_BY_ITSELF or kind.endswith(("Scheduled", "Opened")) or kind in ("SideEffectRecorded", *ENDS)), False)

    def unheard(self, run: dict, history: History) -> None:
        """The workflow waits in a scope for a step from outside it. When the scope is cancelled, the workflow gets that at once."""
        saw = self.saw(history)
        told = history.ids({"CancellationScopeDelivered"}, "scope_id")
        for scope, step in awaited_from_outside(run["program"]["steps"]):
            sequence = sequence_of(step, history)
            if sequence is None or not any(re.match(rf"scope {scope} .?left", line) for line in saw):
                continue
            asked, arriving, parents, around = set(), set(), {}, set()
            if self.report.get("sdk") == "typescript" and self.ended_before_the_await(history, sequence):
                self.counts["a promise that is settled already is no wait, so no cancellation arrives there"] += 1
                continue
            for at, kind, payload in history.events:
                if kind == "CancellationScopeOpened" and payload["sequence"] > sequence:
                    # The newest scope and those around it. One beside them has ended, perhaps before its cancellation arrived.
                    parents[payload["scope_id"]] = payload["parent_scope_id"]
                    around, parent = set(), payload["scope_id"]
                    while parent in parents:
                        around.add(parent)
                        parent = parents[parent]
                elif kind == "CancellationScopeRequested":
                    asked.add(payload["scope_id"])
                elif kind == "CancellationScopeDeliveryPrepared":
                    arriving.add(payload["scope_id"])
                elif kind == "CancellationScopeDelivered":
                    arriving.discard(payload["scope_id"])
                elif arriving:
                    continue  # The workflow waits for the end of another step, whose cancellation comes first.
                elif payload.get("sequence") == sequence and kind in ENDED_BY_ITSELF and at >= self.opened.get((run["run"], scope), math.inf) and asked & around - told:
                    self.fault("a scope waited for a step although it was cancelled", f"scope {scope} waited for sequence {sequence}", run["run"])
                    break


def safe(program: dict) -> set[str]:
    """The activities that the workflow waits for directly in a shield or in a cleanup."""
    return {str(step["id"]) for block in every_step(program["steps"]) for step in ((block["steps"] if block["op"] == "shield" else []) + block.get("clean", [])) if step["op"] == "activity"}


def in_cleanups(program: dict) -> set[str]:
    """All activities in a shield or in a cleanup, but not in another scope there. They may begin after the cancellation."""
    def activities(steps: list[dict]) -> set[str]:
        inside = [step for step in steps if step["op"] != "scope"]
        return {str(step["id"]) for step in inside if step["op"] == "activity"}.union(*(activities(step.get("members", []) + step.get("steps", []) + ([step["step"]] if "step" in step else [])) for step in inside if step["op"] != "child"))
    return set().union(*(activities((block["steps"] if block["op"] == "shield" else []) + block.get("clean", [])) for block in every_step(program)))


def every_step(value) -> list[dict]:
    """All steps of a program, also in other steps."""
    if isinstance(value, list):
        return [step for one in value for step in every_step(one)]
    return [*([value] if "op" in value else []), *(step for one in value.values() if isinstance(one, (dict, list)) for step in every_step(one))] if isinstance(value, dict) else []


def awaited_from_outside(steps: list[dict], scope: int | None = None, began: dict | None = None) -> list[tuple[int, dict]]:
    """The scopes that wait directly for a step which was started outside of them."""
    began, found = dict(began or {}), []
    for step in steps:
        if step["op"] == "start":
            began[step["keep"]] = (scope, step["step"])
        elif step["op"] == "join" and scope is not None and step["keep"] in began and began[step["keep"]][0] != scope:
            found.append((scope, began[step["keep"]][1]))
        elif step["op"] == "scope":
            found += awaited_from_outside(step["steps"], step["id"], began)
    return found


def waited_in_scopes(steps: list[dict], scope: bool = False) -> list[int]:
    """The activities and children that the workflow waits for directly in a scope. What is in a shield or started for later isn't meant."""
    return [number for step in steps for number in (
        [step["id"]] if step["op"] in ("activity", "child") and scope else waited_in_scopes(step["steps"], True) if step["op"] == "scope" else [])]


def sequence_of(step: dict, history: History) -> int | None:
    """Where the history has this step. A timer and a condition have nothing but their time."""
    began = {"activity": "ActivityScheduled", "child": "ChildWorkflowScheduled", "timer": "TimerScheduled", "condition": "ConditionWaitOpened"}[step["op"]]
    return next((payload["sequence"] for _, payload in history.of({began}) if (line_of(payload) == str(step["id"]) if step["op"] in ("activity", "child") else
                 payload.get("delay_seconds", payload.get("timeout_seconds")) == max(0, math.ceil(step["seconds"])))), None)


def alone(steps) -> set[str]:
    """The local activities outside of groups and scopes."""
    if isinstance(steps, dict):
        if steps.get("op") in ("scope", "group", "race"):
            return set()
        return {str(steps["id"])} if steps.get("local") else alone(list(steps.values()))
    return set().union(*map(alone, steps)) if isinstance(steps, list) else set()


def scope_of(payload: dict) -> str:
    return payload.get("cancellation_scope_id") or (payload.get("activity") or {}).get("cancellation_scope_id") or "root"


def policy_of(payload: dict) -> str | None:
    return payload.get("cancellation_policy") or (payload.get("activity") or {}).get("cancellation_policy")


def line_of(payload: dict) -> str | None:
    """The ID of the program's step that this activity belongs to."""
    from rawproto import avro
    arguments = payload.get("arguments") or (payload.get("activity") or {}).get("arguments")
    return str(avro.decode_envelope(arguments)[0]["id"]) if arguments else None


def check(report: dict) -> Check:
    found = Check(report)
    found.all()
    return found


def main(arguments: list[str]) -> int:
    faults = 0
    for name in arguments:
        found = check(json.loads(Path(name).read_text()))
        for what, times in sorted(found.counts.items()):
            print(f"{times:6} {what}")
        for fault in found.faults:
            print(f"FAULT {fault['program'] or ''} {fault['kind']}\n      {fault['text'][:700]}")
        for (program, kind, until), times in sorted(Counter((fault["program"], fault["kind"], fault["until"]) for fault in found.known).items()):
            print(f"KNOWN {program} {kind}: {times} times, until {until}")
        faults += len(found.faults)
    print(f"FAULTS {faults}")
    return 1 if faults else 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "raw-protocol"))
    raise SystemExit(main(sys.argv[1:]))
