"""Runs the programs of messages.py with one SDK's worker against a real Server.

python3 message_run.py --worker COMMAND --sdk go [--programs named|FROM:COUNT|FILE] [--cache N]

A run passes if its workflow read every message exactly once, and those of each name in their order.
One worker runs a batch of programs at once. A failure prints the program's ID, for a random one its seed.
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
from refusals import logged, unexplained, without_late_reports  # noqa: E402
from run import Failed, Worker, end_workers_when_stopped, replays_whole  # noqa: E402

WORKFLOW = "matrix.messages"
OPEN = {"pending", "running", "waiting"}
NAMES = (*messages.SIGNALS, *messages.STREAMS)
CLEANUP_SECONDS = 600
# Programs that go wrong every time, by SDK: what the worker says then, the proxy about a held or stopping program, or
# history as the reason of a failure, and the issue. One that passes, or fails in another way, isn't excused.
KNOWN: dict[str, dict[str, tuple[str, str]]] = {}
# How long a stopping worker is busy with its last activity, and how soon another worker has to go on with the other runs.
BUSY_SECONDS, SOON_SECONDS = 12, 4
# The frame of an encrypted value. The Server takes it without opening it.
ENCRYPTED = "wwELpww/1sMRygIseGNoYWNoYTIwcG9seTEzMDUtaWV0ZgprZXktMTAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
HELD_REQUESTS = {
    "prepare": r"/cancellation-scopes/prepare$", "deliver": r"/cancellation-scopes/deliver$",
    "start": r"/activity-tasks/[^/]+/(admit|complete)$", "result": r"/activity-tasks/[^/]+/complete$",
    "heartbeat": r"/activity-tasks/[^/]+/heartbeat$",
}


class Batch:
    def __init__(self, options, programs: list[dict], number: int, queue: str | None = None):
        self.options, self.programs = options, programs
        self.queue = queue or f"messages-{options.sdk}-{os.getpid()}-{number}"
        self.errors: dict[str, str] = {}
        self.requests: list[str] = []  # of a held program, which runs alone: what the proxy passed on, and the answers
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
        kind = WORKFLOW + ".declared" if self.options.sdk == "go" else WORKFLOW
        self.cp.start(kind, self.id(program), self.queue, self.input(program=text))

    def unfit(self, workflow: str, name: str) -> None:
        """TypeScript declares only the names of signals, so a wrong type fits. It can't open an encrypted value."""
        if self.options.sdk == "typescript":
            self.cp.t.post(f"/workflows/{workflow}/signal/{name}", {"input": {"codec": "avro", "blob": ENCRYPTED}})
        else:
            self.cp.signal(workflow, name, self.input(value="not a number"))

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
            elif kind == "unfit":
                self.unfit(workflow, name)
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
        # What names a program in the worker's output. Some lines have only the ID of a workflow task.
        names = [{self.id(program), result["run"], *((event["payload"].get("task") or {}).get("id") for event in result.get("history", []))} - {"", None}
                 for program, result in zip(self.programs, results)]
        for index, (program, result) in enumerate(zip(self.programs, results)):
            reasons = [str(event["payload"].get("failure_reason")) for event in result.get("history", [])]
            if result["id"].startswith("stopping."):
                reasons += result["events"]
            # A line that names no program counts for all of them.
            others = set().union(*names[:index], *names[index + 1:]) - names[index]
            another = re.compile(rf"\b(?:{'|'.join(map(re.escape, others)) or '(?!)'})\b")
            refused = unexplained(logged(without_late_reports([line for line in worker.output if not another.search(line)])), "held" in program or "stopping" in program)
            if "CooperativeCancellationRequested" in result["events"]:
                # Go's log leaves out that the run was cancelled while the worker had the task.
                refused = [refusal for refusal in refused if refusal != "log: task_not_leased"]
            if refused and not result["wrong"]:
                result["wrong"] = f"the Server refused {', '.join(refused[:3])}"
            if not result["wrong"]:
                result.pop("history", None)
            else:
                result["log"] = [line for line in worker.output if line.strip() != "ready"]
                result["requests"] = [line for line in self.requests if not re.search(r"/(status|heartbeat) 200$", line)][-20:]
                result["worker"] = [line for line in worker.output if self.id({"id": result["id"]}) in line or result["run"] in line][-3:]
            says, issue = KNOWN.get(self.options.sdk, {}).get(result["id"], ("", ""))
            if says and not result["wrong"]:
                result["wrong"] = f"it passed: take it off the list of known faults ({issue})"
            elif says and re.match(r"it (stands still|ended without a report)|\S+ started \d+ times$|another worker went on only after \d+ s$|the activity failed after \d+ s without having run$", result["wrong"]) and any(says in line for line in [*result["worker"], *self.requests, *reasons]):
                result |= {"known": f"{result['wrong']}, {says}: {issue}", "wrong": ""}
        return results

    def judge(self, program: dict, deadline: float) -> dict:
        workflow, result = self.id(program), {"id": program["id"], "wrong": "", "run": "", "events": []}
        try:
            while True:
                shown = self.cp.describe(workflow)
                if shown.get("status") not in OPEN or time.monotonic() > deadline:
                    status, result["run"] = shown.get("status"), shown["run_id"]
                    events = self.cp.history(workflow, result["run"])
                    break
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
        elif status in OPEN:
            result["wrong"] = f"it stands still ({status})"
        elif not reports:
            result["wrong"] = f"it ended without a report ({status})"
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
            if took > program.get("seconds", took):
                wrong.append(f"the worker took {took:.0f} s, not {program['seconds']}")
            rejected = [event["payload"]["rejection_reason"] for event in events if event["event_type"] == "SignalRejected"]
            unfit = sum(one["kind"] == "unfit" for one in program["sends"])
            if unfit and rejected != ["invalid_signal_arguments"] * unfit:
                wrong.append(f"rejected signals: {rejected}")
            wrong = wrong or replays_whole(self.cp, self.options.worker, self.queue, workflow, result["run"])
            result["wrong"] = ", ".join(wrong)
        return result


def parse(event: dict) -> datetime:
    return datetime.fromisoformat((event.get("timestamp") or event["recorded_at"]).replace("Z", "+00:00"))


def activity(payload: dict) -> str | None:
    return payload.get("activity_type") or (payload.get("activity") or {}).get("activity_type")


def arguments(payload: dict) -> dict:
    value = avro.decode_envelope(payload.get("arguments") or payload["activity"]["arguments"])[0]
    return json.loads(value["text"] if isinstance(value, dict) else value)


def main() -> int:
    end_workers_when_stopped()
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
    options = parser.parse_args()
    if options.programs == "named":
        programs = messages.named()
    elif re.fullmatch(r"\d+:\d+", options.programs):
        first, count = map(int, options.programs.split(":"))
        programs = [messages.program(first + number) for number in range(count)]
    else:
        programs = json.loads(Path(options.programs).read_text())
    programs = [program for program in programs if re.search(options.only or "", program["id"]) and options.sdk in program.get("only", [options.sdk])]
    results, started = [], time.monotonic()
    # A program with a time limit runs alone, so that the others can't slow it down, nor it them.
    alone = [[program] for program in programs if "seconds" in program]
    programs = [program for program in programs if "seconds" not in program]
    parts = [programs[number:number + options.batch] for number in range(0, len(programs), options.batch)] + alone
    batches = [Batch(options, part, number) for number, part in enumerate(parts)]
    for batch in batches:
        done = batch.run()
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
