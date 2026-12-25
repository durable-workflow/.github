"""Runs the programs of messages.py with one SDK's worker against a real Server.

python3 message_run.py --worker COMMAND --sdk go [--programs named|FROM:COUNT|FILE] [--cache N]

A run passes if its workflow read every message exactly once, and those of each name in their order.
One worker runs a batch of programs at once. A failure prints the program's ID, for a random one its seed.

An upgrade takes two calls. `--begin FILE` starts the runs with the old worker on the old Server, sends a part of
the messages, stops the worker, sends some more, and writes FILE. Then the Server is replaced, with its database
kept. `--end FILE` continues with the new worker and compares.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import signal
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "raw-protocol")]

import messages  # noqa: E402
from rawproto import avro  # noqa: E402
from rawproto.client import ControlPlane  # noqa: E402
from rawproto.http import ProtocolError, Transport  # noqa: E402
from rawproto.worker import Worker as RawWorker  # noqa: E402
from proxy import Proxy  # noqa: E402
from run import Failed, Worker  # noqa: E402

WORKFLOW = "matrix.messages"
OPEN = {"pending", "running", "waiting"}
NAMES = (*messages.SIGNALS, *messages.STREAMS)
CLEANUP_SECONDS = 600
STREAM_SIGNAL = "__durable_workflow_message_stream"
# A fault of a published SDK that a release will fix, by its cause: a run has read or awaited a stream, and a step that
# wakes nothing comes right before a cancellation scope. The worker sends the step without the opening, and the run
# stands still. See scope_left_out(). The version goes with the pin: tests/test_message_driver.py fails until the entry is gone.
LEFT_OUT = {"rust": ("6.17.0", "https://github.com/durable-workflow/sdk-rust/issues/726")}
# A fault of the pinned Server: a run is cancelled just as a worker takes an activity of a shield. The Server refuses the
# start, and the run stands still. See start_refused(). The workers of Go and PHP say so, and Go's names the run, too.
# Python and Rust say nothing, so there it stays red.
START_REFUSED = ("3.78.0", "https://github.com/durable-workflow/server/issues/2227")
REFUSED_START = {"go": "failure_reason=activity_delivery_cancelled", "php": "worker.activity_delivery_abandoned activity_delivery_cancelled"}
# The steps that schedule an activity with these two.
WITH_ACTIVITY = {"activity", "beating", "race_activity", "group_activity", "group_timer"}
# Programs that go wrong every time: what the worker says then, the proxy about a held program, or history as the reason of a
# failure, and the issue. One that passes, or fails in another way, isn't excused.
HELD = ("update_not_answered", "https://github.com/durable-workflow/sdk-typescript/issues/216")
SHIELD = ("/admit 409", "https://github.com/durable-workflow/server/issues/2227")  # Until Server 3.79.0. TypeScript sends no `admit`.
# The answer to the heartbeat shortens the lease to 10 seconds, and these two renew it later.
LEASE = ("lease_expired", "https://github.com/durable-workflow/server/issues/2227")
KNOWN = {
    "typescript": {f"held.{name}": HELD for name in ("cancelled-prepare", "cancelled-deliver", "killed-deliver")},
    **{sdk: {"held.shielded-start": SHIELD} for sdk in ("go", "php")},
    **{sdk: {"held.shielded-start": SHIELD, "held.shielded-heartbeat": LEASE} for sdk in ("python", "rust")},
}
# A stopping worker loses the task that is on its way to it, and the Server gives it to another one only when that worker
# has signed off. Python takes the answer and drops the task. The others give up the poll before the answer is there.
GIVEN_UP = "given up by the worker while a task was on its way"
DROPPED = {
    "go": (GIVEN_UP, "https://github.com/durable-workflow/sdk-go/issues/596"),
    "python": ("RepairRequested", "https://github.com/durable-workflow/sdk-python/issues/754"),
    "rust": (GIVEN_UP, "https://github.com/durable-workflow/sdk-rust/issues/741"),
    "typescript": (GIVEN_UP, "https://github.com/durable-workflow/sdk-typescript/issues/240"),
}
for sdk, dropped in DROPPED.items():
    KNOWN.setdefault(sdk, {}).update({f"stopping.{what}": dropped for what in ("signal", "start", "timer", *(() if sdk == "python" else ("activity", "only_attempt")))})
# TypeScript doesn't confirm that it starts an activity. So the only attempt is used up, although it never ran.
KNOWN["typescript"]["stopping.only_attempt"] = (GIVEN_UP, "https://github.com/durable-workflow/sdk-typescript/issues/236")
# How long a stopping worker is busy with its last activity, and how soon another worker has to go on with the other runs.
BUSY_SECONDS, SOON_SECONDS = 12, 4
WAKES_NOTHING = {"UpdateCompleted", "SideEffectRecorded", "VersionMarkerRecorded", "MemoUpserted", "SearchAttributesUpserted"}
HELD_REQUESTS = {
    "prepare": r"/cancellation-scopes/prepare$", "deliver": r"/cancellation-scopes/deliver$",
    "start": r"/activity-tasks/[^/]+/(admit|complete)$", "result": r"/activity-tasks/[^/]+/complete$",
    "heartbeat": r"/activity-tasks/[^/]+/heartbeat$",
}
MESSAGES = {"SignalReceived", "SignalApplied", "UpdateAccepted", "UpdateApplied", "MessageCursorAdvanced"}


class Batch:
    def __init__(self, options, programs: list[dict], number: int, queue: str | None = None):
        self.options, self.programs = options, programs
        self.queue = queue or f"messages-{options.sdk}-{os.getpid()}-{number}"
        self.errors: dict[str, str] = {}
        self.requests: list[str] = []  # of a held program, which runs alone: what the proxy passed on, and the answers
        self.before: dict[str, dict] = {}  # what begin() saw
        self.cp = ControlPlane(Transport(options.server, options.token))
        # Go declares only signals with a handler. The Server takes the others only for a run that started before its worker registered.
        self.starts_first = options.sdk == "go"

    def id(self, program: dict) -> str:
        return f"{self.queue}-{program['id']}"

    def input(self, **fields) -> list:
        """Go takes one struct, the others take the value itself."""
        return [fields] if self.options.sdk == "go" else list(fields.values())

    def start(self, program: dict) -> None:
        text = json.dumps({key: program[key] for key in ("id", "steps", "totals")}, separators=(",", ":"))
        kind = WORKFLOW + ".declared" if self.options.sdk == "go" and program.get("declared") else WORKFLOW
        self.cp.start(kind, self.id(program), self.queue, self.input(program=text))

    def update(self, workflow: str, name: str, value: int) -> None:
        # An update of a run without a worker's first task is refused until then.
        for _ in range(120):
            try:
                self.cp.update(workflow, name, self.input(value=value), wait_for="accepted")
                return
            except ProtocolError as error:
                if not re.search("contract_pending|unknown_update", str(error)):
                    raise
                time.sleep(0.25)
        raise Failed("the Server never took the update")

    def send(self, program: dict, chosen: list[dict]) -> None:
        workflow = self.id(program)
        for one in chosen:
            time.sleep(one["gap_ms"] / 1000)
            kind, name, value = one["kind"], one.get("name"), one.get("value", 0)
            if one.get("twice"):  # The sender got no answer and repeats the message.
                self.send(program, [{key: field for key, field in one.items() if key != "twice"} | {"gap_ms": 0}])
            if kind == "signal":
                self.cp.signal(workflow, name, self.input(value=value), request_id=f"{name}{value}")
            elif kind == "stream":
                self.cp.t.post(f"/workflows/{workflow}/message-streams/{name}/messages", {"message_id": f"{name}{value}", "input": avro.envelope(self.input(value=value))})
            elif kind == "open":
                try:
                    self.cp.signal(workflow, "open", self.input(value=0))
                except ProtocolError as error:
                    # The totals don't count it, so a workflow that waits for no further one may have ended.
                    if "run_not_active" not in str(error):
                        raise
            elif kind == "update":
                self.update(workflow, "add", value)
            elif kind == "stop":  # Its handler holds up the task and then cancels the scope that the workflow waits in.
                self.update(workflow, "stop", 300)
            else:
                self.cancel(workflow)

    def cancel(self, workflow: str) -> None:
        try:
            self.cp.t.post(f"/workflows/{workflow}/cancel", {"reason": "matrix", "cleanup_timeout_seconds": CLEANUP_SECONDS})
        except ProtocolError as error:
            if "run_not_active" not in str(error):
                raise

    def each(self, action, programs: list[dict]) -> None:
        """Runs an action for all programs at once and notes an error with its program."""
        def one(program: dict) -> None:
            try:
                action(program)
            except (Failed, ProtocolError, OSError) as error:
                self.errors.setdefault(program["id"], f"{type(error).__name__}: {str(error)[:300]}")
        with ThreadPoolExecutor(max(1, len(programs))) as pool:
            list(pool.map(one, programs))

    def begin(self) -> dict:
        """The part of an upgrade before the Server is replaced. Returns what end() needs."""
        def sent(program: dict) -> tuple[int, int]:
            """How many messages the old Server gets while its worker runs, and up to which one after that."""
            split = program.get("split", len(program["sends"]) // 2)
            if any(one["kind"] == "cancel" for one in program["sends"][:split]):
                split = len(program["sends"])  # What follows a cancel request belongs to it.
            more = program["sends"][split:split + program.get("offline", 0)]
            # Without a worker nobody may cancel the run or update it for the first time.
            return split, split + (0 if any(one["kind"] in ("update", "cancel") for one in more) else len(more))

        def first(program: dict) -> None:
            if program not in waiting and not self.starts_first:
                self.start(program)
            time.sleep(program["first_gap_ms"] / 1000)
            self.send(program, program["sends"][program["early"] if program in waiting else 0:sent(program)[0]])
        if self.starts_first:
            self.each(self.start, self.programs)
        waiting = [program for program in self.programs if program.get("waits_for_worker")]
        self.each(lambda program: (None if self.starts_first else self.start(program), self.send(program, program["sends"][:program["early"]])), waiting)
        worker = Worker(self.options.worker, self.options.server, self.options.token, self.queue, self.options.cache, {})
        self.each(first, self.programs)
        time.sleep(0.5)
        worker.stop()
        self.each(lambda program: self.send(program, program["sends"][slice(*sent(program))]), self.programs)
        before = {}

        def keep(program: dict) -> None:
            run = self.cp.describe(self.id(program))["run_id"]
            before[program["id"]] = {"run": run, "events": self.cp.history(self.id(program), run)}
        self.each(keep, self.programs)
        return {"queue": self.queue, "programs": [program | {"sent": sent(program)[1]} for program in self.programs], "errors": self.errors, "before": before}

    def end(self) -> list[dict]:
        """The part of an upgrade after the Server was replaced. What a run had recorded before has to stay as it was."""
        results = self.work(lambda program: self.send(program, program["sends"][program["sent"]:]))
        for program, result in zip(self.programs, results):
            if program["id"] in self.before and (changed := self.changed(program)):
                result["wrong"] = ", ".join(filter(None, (result["wrong"], changed)))
        return results

    def changed(self, program: dict) -> str:
        """The first row from before the upgrade that's no longer the same."""
        before = self.before[program["id"]]
        try:
            now = self.cp.history(self.id(program), before["run"])
        except (ProtocolError, OSError) as error:
            return f"the history from before can't be read: {str(error)[:200]}"
        for number, event in enumerate(before["events"]):
            # Compared as JSON, because Python takes 1, 1.0 and True for equal.
            if number >= len(now) or json.dumps(event, sort_keys=True) != json.dumps(now[number], sort_keys=True):
                return f"row {number + 1} from before the upgrade changed ({event['event_type']})"
        return ""

    def run(self) -> list[dict]:
        if "stopping" in self.programs[0]:  # It runs alone.
            return self.work_stopping(self.programs[0])
        early = [program for program in self.programs if program["early"] or self.starts_first]
        self.each(lambda program: (self.start(program), self.send(program, program["sends"][:program["early"]])), early)

        def rest(program: dict) -> None:
            if program not in early:
                self.start(program)
            time.sleep(program["first_gap_ms"] / 1000)
            self.send(program, program["sends"][program["early"]:])
        return self.work(rest)

    def work(self, action) -> list[dict]:
        """Runs a worker during the action, and until the runs have ended."""
        held = next((program for program in self.programs if "held" in program), None)
        if held:
            return self.work_held(held, action)
        return self.until_closed(self.worker(self.options.server), action)

    def worker(self, server: str, **settings: str) -> Worker:
        return Worker(self.options.worker, server, self.options.token, self.queue, self.options.cache, settings)

    def work_stopping(self, program: dict) -> list[dict]:
        """A worker is asked to stop just as the Server gives it a task, while its last activity runs. A second worker is there soon after.

        The first one may still do the task, or give it back. If it drops the task, the run stands still until that worker
        has signed off. The proxy holds the answer with the task until the worker knows that it has to stop.
        """
        busy = {"id": "busy", "steps": [{"op": "beating", "ms": BUSY_SECONDS * 1000}], "totals": dict.fromkeys(NAMES, 0) | {"updates": 0}}
        what, runs, wrong = program["stopping"], {}, ""
        alone = what in ("activity", "only_attempt")  # Only an activity reaches the queue: its workflow runs elsewhere.
        proxy = Proxy(self.options.server)
        self.requests, workers = proxy.log, [self.worker(proxy.url, SHUTDOWN="default")]

        def names(one: dict) -> list[str]:
            return [event["event_type"] for event in self.cp.history(self.id(one), runs[one["id"]])]

        def begin(one: dict) -> None:
            self.start(one)
            runs[one["id"]] = self.cp.describe(self.id(one))["run_id"]

        def until(reached, what_for: str, seconds: float = 40) -> None:
            deadline = time.monotonic() + seconds
            while not reached():
                if time.monotonic() > deadline:
                    raise Failed(f"timed out waiting for {what_for}")
                time.sleep(0.05)
        waits = {"signal": {"SignalWaitOpened", "ConditionWaitOpened"}, "timer": {"TimerScheduled"}}.get(what)
        try:
            if waits:
                begin(program)
                until(lambda: waits & set(names(program)), "the run that waits")
            begin(busy)
            until(lambda: "ActivityStarted" in names(busy), "the activity of the worker that stops")
            if alone:
                raw = RawWorker(self.cp.t, f"{self.queue}-raw", f"{self.queue}-raw", ["matrix.raw"])
                raw.register()
                self.cp.start("matrix.raw", self.id(program), raw.task_queue)
                runs[program["id"]] = self.cp.describe(self.id(program))["run_id"]
                task = raw.poll_workflow(20)
            gate = proxy.gate_task(rf"/{'activity' if alone else 'workflow'}-tasks/poll$")
            if what == "signal":
                self.send(program, program["sends"])
            elif what == "start":
                begin(program)
            elif alone:
                once = {"retry_policy": {"max_attempts": 1, "backoff_seconds": [1], "non_retryable_error_types": []}} if what == "only_attempt" else {}
                raw.complete(task, [{"type": "schedule_activity", "activity_type": "matrix.step", "queue": self.queue, "arguments": avro.envelope(self.input(label="step")), **once}])
            until(lambda: gate.waiting, f"the task of the worker that stops ({what})")
            workers[0].stopped = True
            workers[0].process.send_signal(signal.SIGTERM)
            time.sleep(0.5)
            proxy.set(gate, False)
            workers.append(self.worker(self.options.server, SHUTDOWN="default"))
            done, began = "ActivityCompleted" if alone else "WorkflowCompleted", time.monotonic()
            until(lambda: {done, "ActivityFailed", "ActivityTimedOut"} & set(names(program)), f"the run whose task arrived ({what})", BUSY_SECONDS + 60)
            took = time.monotonic() - began
            if done not in names(program):
                wrong = f"the activity failed after {took:.0f} s without having run"
            elif took > SOON_SECONDS:
                wrong = f"another worker went on only after {took:.0f} s"
                if took > BUSY_SECONDS + 2:
                    wrong += ", long after the first one had signed off"
            elif "ActivityCompleted" in names(busy):
                raise Failed("the stopping worker's last activity had already ended, so this shows nothing")
            until(lambda: "WorkflowCompleted" in names(busy), "the run of the worker that stops", BUSY_SECONDS + 60)
            starts = sum(event["event_type"] == "ActivityStarted" and activity(event["payload"]) == "matrix.beating" for event in self.cp.history(self.id(busy), runs["busy"]))
            if starts != 1 and not wrong:
                wrong = f"matrix.beating started {starts} times"
            if alone:
                events = self.cp.history(self.id(program), runs[program["id"]])
                self.cp.terminate(self.id(program))
                self.judge = lambda *_: {"id": program["id"], "wrong": self.errors.get(program["id"], ""), "run": runs[program["id"]], "events": [event["event_type"] for event in events], "history": events}
        except (Failed, ProtocolError, OSError) as error:
            wrong = f"{type(error).__name__}: {str(error)[:300]}"
        finally:
            for worker in workers[:-1]:
                worker.stop(30)
            proxy.close()
        if wrong:
            self.errors[program["id"]] = wrong
        return self.until_closed(workers[-1], lambda _: None)

    def work_held(self, program: dict, action) -> list[dict]:
        """At one request of its worker, the run is cancelled, or the worker is killed once the Server has handled the request."""
        path, then = HELD_REQUESTS[program["held"]["request"]], program["held"]["then"]
        proxy = Proxy(self.options.server)
        self.requests, gate, workers = proxy.log, proxy.gate(path), []
        workers.append(self.worker(proxy.url))

        def meddle() -> None:
            deadline = time.monotonic() + self.options.wait
            while not gate.waiting:
                if time.monotonic() > deadline:
                    raise Failed(f"the worker never sent {path}")
                time.sleep(0.01)
            if then == "cancel":
                self.cancel(self.id(program))
                proxy.open()
                return
            loss = proxy.lose(path, "answer")
            proxy.open()
            while not loss["seen"] or not any("lost answer" in line for line in proxy.log):
                if time.monotonic() > deadline:
                    raise Failed(f"the Server never answered {path}")
                time.sleep(0.01)
            workers[0].process.kill()
            workers.append(self.worker(proxy.url))

        def both(one: dict) -> None:
            with ThreadPoolExecutor(1) as pool:
                meddling = pool.submit(meddle)
                action(one)
                meddling.result()
        try:
            self.each(both, self.programs)
            return self.until_closed(workers[-1], lambda _: None)
        finally:
            for worker in workers:
                worker.stop()
            proxy.close()

    def until_closed(self, worker: Worker, action) -> list[dict]:
        try:
            self.each(action, self.programs)
            deadline = time.monotonic() + max(self.options.wait, *(program.get("seconds", 0) + 30 for program in self.programs))
            results = [self.judge(program, deadline) for program in self.programs]
        finally:
            worker.stop()
        said = REFUSED_START.get(self.options.sdk)
        refused = [line for line in worker.output if said and said in line]
        for program, result in zip(self.programs, results):
            line = next((line for line in refused if self.options.sdk != "go" or f"workflow_run_id={result['run']} " in f"{line} "), None)
            if line and result["id"] not in KNOWN[self.options.sdk] and result["wrong"] == "it stands still (waiting)" and start_refused(program, result["history"], self.options.sdk):
                refused.remove(line)  # Each refusal explains one run.
                result |= {"known": f"the start of an activity in a shield was refused: {START_REFUSED[1]}", "wrong": ""}
            reasons = [str(event["payload"].get("failure_reason")) for event in result.get("history", [])]
            if result["id"].startswith("stopping."):
                reasons += result["events"]
            if not result["wrong"]:
                result.pop("history", None)
            else:
                result["log"] = [line for line in worker.output if line.strip() != "ready"][-8:]
                result["requests"] = [line for line in self.requests if not re.search(r"/(status|heartbeat) 200$", line)][-20:]
                result["worker"] = [line for line in worker.output if self.id({"id": result["id"]}) in line or result["run"] in line][-3:]
            says, issue = KNOWN.get(self.options.sdk, {}).get(result["id"], ("", ""))
            if says and not result["wrong"]:
                result["wrong"] = f"it passed: take it off the list of known faults ({issue})"
            elif says and re.match(r"it stands still|\S+ started \d+ times$|another worker went on only after \d+ s$|the activity failed after \d+ s without having run$", result["wrong"]) and any(says in line for line in [*result["worker"], *self.requests, *reasons]):
                result |= {"known": f"{result['wrong']}, {says}: {issue}", "wrong": ""}
        return results

    def scope_left_out(self, workflow: str, run: str, events: list[dict]) -> bool:
        """Whether the run stands still because of LEFT_OUT. If so, it goes on: a message gives it a task, and its first step is the scope."""
        def of_stream(event: dict) -> bool:
            kind, payload = event["event_type"], event["payload"]
            return (kind == "SignalWaitOpened" and payload.get("signal_name") == STREAM_SIGNAL
                    or kind == "MessageCursorAdvanced" and not str(payload.get("stream_key", "instance:")).startswith("instance:"))
        if self.options.sdk not in LEFT_OUT or events[-1]["event_type"] not in WAKES_NOTHING or not any(map(of_stream, events)):
            return False
        # The totals don't count `open`. A repair doesn't always help: the Server can still count a cancelled wait as open.
        self.cp.signal(workflow, "open", self.input(value=0))
        for _ in range(40):
            steps = [event["event_type"] for event in self.cp.history(workflow, run)[len(events):] if event["event_type"] not in MESSAGES]
            if steps:
                return steps[0] == "CancellationScopeOpened"
            time.sleep(0.5)
        return False

    def judge(self, program: dict, deadline: float) -> dict:
        workflow, result = self.id(program), {"id": program["id"], "wrong": "", "run": "", "events": []}
        try:
            while True:
                shown = self.cp.describe(workflow)
                if shown.get("status") not in OPEN or time.monotonic() > deadline:
                    status, result["run"] = shown.get("status"), shown["run_id"]
                    events = self.cp.history(workflow, result["run"])
                    if status not in OPEN or not self.scope_left_out(workflow, result["run"], events):
                        break
                    # The rest of the program is checked like any other. It can meet the fault again.
                    result["known"] = f"a scope didn't open after a step that wakes nothing: {LEFT_OUT[self.options.sdk][1]}"
                    deadline = time.monotonic() + self.options.wait
                time.sleep(0.5)
            if status in OPEN:
                self.cp.terminate(workflow)
        except (ProtocolError, OSError) as error:
            return result | {"wrong": f"{type(error).__name__}: {str(error)[:300]}"}
        steps = [parse(event) for event in events if (event["payload"].get("task") or {}).get("leased_at")]
        took = (parse(events[-1]) - steps[0]).total_seconds() if steps else 0
        result["events"], result["history"] = [event["event_type"] for event in events], events
        cancelled = any(one["kind"] == "cancel" for one in program["sends"]) or program.get("held", {}).get("then") == "cancel"
        reports = [event["payload"] for event in events if event["event_type"] == "ActivityScheduled" and activity(event["payload"]) == "matrix.report"]
        if cancelled and status == "cancelled" and not any(re.search("Scheduled|Opened|Delivered|Recorded", name) for name in result["events"]):
            return result  # No worker had taken a task yet, so there was no cleanup.
        # A shield often protects money: each of its activities has to run, and only once.
        started = Counter((event["payload"].get("sequence"), activity(event["payload"])) for event in events if event["event_type"] == "ActivityStarted")
        again = [f"{name} started {times} times" for (_, name), times in started.items() if times > 1]
        if program["id"] in self.errors:
            result["wrong"] = self.errors[program["id"]]
        elif again and "completes" in program.get("held", {}):
            result["wrong"] = ", ".join(again)
        elif status in OPEN or not reports:
            result["wrong"] = f"it stands still ({status})"
        else:
            read = arguments(reports[-1])
            result["read"] = read
            wrong = [f"{name}: {read[name]} of {program['totals'][name]}" for name in NAMES if read[name] != list(range(program["totals"][name]))]
            if not cancelled and read["updates"] != program["totals"]["updates"]:
                wrong.append(f"updates: {read['updates']} of {program['totals']['updates']}")
            until = result["events"].index("CooperativeCancellationDelivered") if "CooperativeCancellationDelivered" in result["events"] else len(events)
            done = result["events"][:until].count("ActivityCompleted")
            if done < program.get("held", {}).get("completes", 0):
                wrong.append(f"{done} of {program['held']['completes']} activities of the shield completed")
            # A cancel request can also come after the workflow's last step.
            if status not in (("cancelled", "completed") if cancelled else ("completed",)):
                wrong.append(f"the run is {status}")
            # Across an upgrade the time without a worker counts too, so there the limit says nothing.
            if "sent" not in program and took > program.get("seconds", took):
                wrong.append(f"the worker took {took:.0f} s, not {program['seconds']}")
            result["wrong"] = ", ".join(wrong)
        return result


def start_refused(program: dict, events: list[dict], sdk: str) -> bool:
    """Whether the last activity is one of a shield, has never started, and the run was cancelled after it was scheduled."""
    def shielded(steps: list[dict], inside: bool = False, scoped: bool = False) -> list[bool]:
        found = []
        for step in steps:
            if step["op"] in ("scope", "shield"):
                found += shielded(step["steps"], inside or step["op"] == "shield", True)
            elif sdk == "go" and scoped and step["op"] == "group_timer":
                continue  # A Go scope holds no group, so there it's a timer.
            elif step["op"] in WITH_ACTIVITY or step["op"] == "local" and scopes:
                found.append(inside)
        return found
    text = json.dumps(program["steps"])
    # The next run has only the rest of the steps. Go runs `local` as a local activity, also in a scope.
    if '"again"' in text or sdk == "go" and '"local"' in text:
        return False
    scopes = any(f'"{op}"' in text for op in ("scope", "given_up", "given_up_stream", "stoppable"))
    names = [event["event_type"] for event in events]
    scheduled = [number for number, name in enumerate(names) if name == "ActivityScheduled"]
    if not scheduled or len(scheduled) != names.count("ActivityStarted") + 1:
        return False
    after, places = names[scheduled[-1]:], shielded(program["steps"])
    return ("ActivityStarted" not in after and "CooperativeCancellationRequested" in after and "CooperativeCancellationDelivered" not in names
            and len(scheduled) <= len(places) and places[len(scheduled) - 1])


def parse(event: dict) -> datetime:
    return datetime.fromisoformat((event.get("timestamp") or event["recorded_at"]).replace("Z", "+00:00"))


def activity(payload: dict) -> str | None:
    return payload.get("activity_type") or (payload.get("activity") or {}).get("activity_type")


def arguments(payload: dict) -> dict:
    value = avro.decode_envelope(payload.get("arguments") or payload["activity"]["arguments"])[0]
    return json.loads(value["text"] if isinstance(value, dict) else value)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default=os.environ.get("DW_SERVER_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--token", default=os.environ.get("DW_AUTH_TOKEN", ""))
    parser.add_argument("--worker", type=shlex.split, required=True, help="the command that starts the SDK's worker")
    parser.add_argument("--sdk", required=True, choices=("go", "php", "python", "rust", "typescript"))
    parser.add_argument("--programs", default="named", help="named, FROM:COUNT for random ones, or a file with a JSON list")
    parser.add_argument("--only", help="a regular expression for the IDs")
    parser.add_argument("--cache", type=int, default=0, help="how many runs the worker keeps in memory; 0 replays each task from the start")
    parser.add_argument("--batch", type=int, default=60, help="how many programs run at once")
    parser.add_argument("--wait", type=float, default=60, help="how many seconds the runs have after the last message")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--begin", type=Path, metavar="FILE", help="the first part of an upgrade")
    parser.add_argument("--end", type=Path, metavar="FILE", help="the second part of an upgrade, with the FILE of the first")
    options = parser.parse_args()
    if options.programs == "named":
        programs = messages.named()
    elif re.fullmatch(r"\d+:\d+", options.programs):
        first, count = map(int, options.programs.split(":"))
        programs = [messages.program(first + number) for number in range(count)]
    else:
        programs = json.loads(Path(options.programs).read_text())
    programs = [program for program in programs if re.search(options.only or "", program["id"]) and options.sdk in program.get("only", [options.sdk])]
    if options.begin:  # An upgrade stops the worker at a moment of its own.
        programs = [program for program in programs if "held" not in program and "stopping" not in program]
    results, started = [], time.monotonic()
    # A program with a time limit runs alone, so that the others can't slow it down, nor it them.
    alone = [[program] for program in programs if "seconds" in program]
    programs = [program for program in programs if "seconds" not in program]
    parts = [programs[number:number + options.batch] for number in range(0, len(programs), options.batch)] + alone
    batches = [Batch(options, part, number) for number, part in enumerate(parts)]
    if options.begin:
        options.begin.write_text(json.dumps([batch.begin() for batch in batches]) + "\n")
        return 0
    if options.end:
        batches = [Batch(options, begun["programs"], 0, begun["queue"]) for begun in json.loads(options.end.read_text())]
        for batch, begun in zip(batches, json.loads(options.end.read_text())):
            batch.errors, batch.before = begun["errors"], begun["before"]
    for batch in batches:
        done = batch.end() if options.end else batch.run()
        results += done
        for result in done:
            if result["wrong"]:
                print(f"FAIL {result['id']}: {result['wrong']}\n     {' '.join(result['events'][-7:])}", flush=True)
                for line in result.get("worker", [])[-1:]:
                    print(f"     {line[-400:]}", flush=True)
            elif "known" in result:
                print(f"KNOWN {result['id']}: {result['known']}", flush=True)
    bad = sum(bool(result["wrong"]) for result in results)
    print(f"{len(results) - bad} of {len(results)} programs passed in {time.monotonic() - started:.0f} s")
    if options.report:
        options.report.write_text(json.dumps(results, indent=1) + "\n")
    return 1 if bad or not results else 0


if __name__ == "__main__":
    raise SystemExit(main())
