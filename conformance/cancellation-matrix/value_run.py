"""Runs the cases of values.py with one SDK's worker against a real Server.

python3 value_run.py --worker COMMAND --sdk go [--only REGEX]

The workflow `matrix.values` sets the value, sleeps for a second and waits for the signal `done`. Then the worker is
replaced by a new one, which has nothing in memory and replays each run from its start. A case passes if the run ends as
it should and the value came back as it was sent. The new worker also
answers a query on each closed run, for which it replays the run to its end.

A workflow records the message of a failed local activity as it first saw it. A replay has to see the same.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "raw-protocol")]

import values  # noqa: E402
from message_run import OPEN  # noqa: E402
from rawproto import avro  # noqa: E402
from rawproto.client import ControlPlane  # noqa: E402
from rawproto.http import ProtocolError, Transport  # noqa: E402
from run import Failed, Worker, replays_whole  # noqa: E402

# The search attribute of each place, and its type on the Server. Not every SDK declares the type itself.
ATTRIBUTES = {"string": ("MatrixText", "text"), "keyword": ("MatrixKeyword", "keyword"), "keywords": ("MatrixTags", "keyword_list"), "float": ("MatrixRatio", "double")}

MILLISECOND = timedelta(milliseconds=1)


class Case:
    def __init__(self, options, queue: str, case: dict):
        self.options, self.case, self.queue = options, case, queue
        self.workflow, self.place, self.value = f"{queue}-{case['id']}", case["place"], case["value"]
        self.cp = ControlPlane(Transport(options.server, options.token))
        self.wrong, self.stuck, self.answer, self.run = "", "", None, None
        if "nested" in case:
            # The arguments are a list, and Go sends a struct in it. A side effect has only its result.
            around = (case["place"] != "side_effect") + (options.sdk == "go")
            self.case = case = {**case, "levels": values.DEEPEST - around}
            self.value = nested(case["nested"], case["levels"])
        # `too_late` still runs when the time for the cleanup is over.
        self.cleanup = 4 if self.place == "ending" and self.value["how"] == "too_late" else 20

    def input(self, name: str, value) -> list:
        """Go takes one struct, the others take the value itself."""
        return [{name: value}] if self.options.sdk == "go" else [value]

    def start(self) -> None:
        given, limits = self.input("case", json.dumps({key: self.case[key] for key in ("place", "value", "nested", "levels") if key in self.case})), {}
        if self.place == "ending" and self.value["by"] == "limit":
            limits = {"execution_timeout_seconds": 8 + self.cleanup, "timeout_cleanup_seconds": self.cleanup}
        for _ in range(80):
            try:
                self.cp.start("matrix.values", self.workflow, self.queue, given, **limits)
                return
            except ProtocolError as error:  # The Server only promises a cleanup once a worker has registered.
                if error.reason != "timeout_cleanup_not_supported":
                    raise
                time.sleep(0.25)
        raise Failed("the worker never registered")

    def act(self) -> None:
        """What a client does while the workflow waits for it."""
        if self.place == "signal":
            self.cp.signal(self.workflow, "value", self.input("value", self.value))
        elif self.place.startswith("fits_"):
            self.cp.signal(self.workflow, self.place, self.input("value", self.value))
        elif self.place == "message":
            self.message(self.value)
        elif self.place in ("update", "update_error"):
            self.answer = self.update("value" if self.place == "update" else "fail", self.value)
        elif self.place == "clock":
            self.until(lambda kinds: "ConditionWaitOpened" in kinds, 20)
            opened = next(datetime.fromisoformat(event["timestamp"]).timestamp() for event in self.events() if event["event_type"] == "ConditionWaitOpened")
            for what, after, text in self.case["steps"]:
                time.sleep(max(0, opened + after - time.time()))
                if what == "signal":
                    self.cp.signal(self.workflow, "value", self.input("value", text))
                else:
                    self.update("value", text)
        elif self.case["id"] == "race.after_group":
            # Before the group has started, the signal would decide the race without it.
            self.until(lambda kinds: kinds.count("ChildWorkflowScheduled") == 2, 20)
            self.cp.signal(self.workflow, "value", self.input("value", "go"))
        elif self.place == "open_wait":
            # Nothing ends the wait before the scope's activity has run, or had the time to.
            if not self.until(lambda kinds: "ActivityCompleted" in kinds, 15):
                self.stuck = "the scope didn't open while the wait was open"
            if self.value == "message":
                self.message("go")
            else:
                self.cp.signal(self.workflow, "value", self.input("value", "go"))
        elif self.place == "cancel_reason":
            self.until(lambda kinds: any(kind.endswith("WaitOpened") for kind in kinds), 20)
            self.cp.cancel(self.workflow, self.value)
        elif self.place == "ending":
            if not self.until(lambda kinds: "TimerScheduled" in kinds, 20):
                self.wrong = "the workflow never waited"
            elif self.value["by"] == "cancel":
                self.cp.cancel(self.workflow, "withdrawn", cleanup_timeout_seconds=self.cleanup)

    def message(self, value) -> None:
        self.cp.t.post(f"/workflows/{self.workflow}/message-streams/values/messages", {"message_id": "m1", "input": avro.envelope(self.input("value", value))})

    def update(self, name: str, value) -> dict:
        for _ in range(80):  # An update of a run without a worker's first task is refused until then.
            try:
                return self.cp.update(self.workflow, name, self.input("value", value), timeout=30)[1]
            except ProtocolError as error:
                if not re.search("contract_pending|unknown_update", str(error)):
                    return {"error": str(error)}
                time.sleep(0.25)
        raise Failed("the Server never took the update")

    def events(self) -> list[dict]:
        events = self.cp.history(self.workflow, self.cp.describe(self.workflow)["run_id"])
        if self.place == "ending" and self.value["where"] == "child":
            started = next((event["payload"] for event in events if event["event_type"] == "ChildRunStarted"), None)
            return self.cp.history(started["child_workflow_instance_id"], started["child_workflow_run_id"]) if started else []
        return events

    def until(self, check, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check([event["event_type"] for event in self.events()]):
                return True
            time.sleep(0.5)
        return False

    def halfway(self) -> None:
        """Waits until the workflow has set the value and waits for `done`."""
        if self.place == "ending":
            return
        def there(kinds: list[str]) -> bool:
            return "TimerFired" in kinds and any(kind.endswith("WaitOpened") for kind in kinds[kinds.index("TimerFired"):])
        if not self.until(there, 40) and self.cp.describe(self.workflow)["status"] in OPEN:
            self.wrong = "it stood still before the worker was replaced"

    def finish(self) -> None:
        if self.place != "ending" and self.cp.describe(self.workflow)["status"] in OPEN:
            self.cp.signal(self.workflow, "done", self.input("value", ""))
        deadline = time.monotonic() + 40
        while (shown := self.cp.describe(self.workflow))["status"] in OPEN and time.monotonic() < deadline:
            time.sleep(0.5)
        self.run = shown["run_id"]
        events = self.cp.history(self.workflow, self.run)
        if shown["status"] in OPEN:
            self.wrong = self.wrong or "it stood still after the worker was replaced"
            self.cp.terminate(self.workflow)
        else:
            self.wrong = self.judge(shown["status"], events)

    def query(self) -> None:
        """The answer needs the whole run once more, also for a run that ended as it should."""
        if self.wrong:
            return
        answer = self.cp.query(self.workflow, "trace", self.input("value", nested(self.case["nested"], values.DEEPEST - 2) if "nested" in self.case else ""), timeout=40)[1]
        said = answer["result"] if isinstance(answer.get("result"), list) else avro.decode_envelope(answer.get("result_envelope") or answer["result"])
        if said != ["replayed"]:
            self.wrong = f"the query on the closed run answered {json.dumps(said)[:300]}"
        else:
            self.wrong = ", ".join(replays_whole(self.cp, self.options.worker, self.queue, self.workflow, self.run))

    def ending(self) -> str:
        """Compares the outcome that the Server recorded for the cleanup. A child of a cancelled run is an ordinary cancelled run."""
        last = self.events()[-1]
        limit = self.value["by"] == "limit" and self.value["where"] != "child"
        if last["event_type"] != ("WorkflowTimedOut" if limit else "WorkflowCancelled"):
            return f"the run ended with {last['event_type']}: {last['payload'].get('message', '')[:300]}"
        want = values.ENDINGS[self.value["how"]]
        if self.value["how"] == "wraps" and self.options.sdk == "go":
            want = "completed"
        got = (last["payload"].get("timeout_cleanup" if limit else "cancellation_cleanup") or {}).get("outcome")
        # A cancelled run says `deadline_expired`.
        return "" if (got or "").removeprefix("deadline_") == want else f"the cleanup counts as {got}, not {want}"

    def judge(self, status: str, events: list[dict]) -> str:
        if self.place == "ending":
            return self.ending()
        last, sent, back = events[-1]["payload"], self.value, self.case.get("back", self.value)
        ends = {"workflow_error": "failed", "cancel_reason": "cancelled"}.get(self.place, "completed")
        if status != ends:
            return f"the run is {status}: {last.get('message', '')[:300]}"
        if self.place == "workflow_error":
            return named(last.get("message"), sent)
        if self.place == "cancel_reason":
            return same((last.get("reason") or "").strip(), sent.strip())
        seen = json.loads(result(last))
        if self.case["id"] in values.REFUSES.get(self.options.sdk, ()):
            return "" if seen.get("refused") else f"the SDK took it: {seen}"
        if "refused" in seen:
            return f"the SDK refused it: {seen['refused']}"
        if "nested" in self.case:
            return self.deepest(seen["value"], events)
        if self.place.endswith(("_error", "_type")):
            if self.place == "update_error":
                # The client's error quotes the Server's answer, so the text itself is checked in the history.
                recorded = [event["payload"].get("message") for event in events if event["event_type"] == "UpdateCompleted"]
                return named((self.answer or {}).get("error") or json.dumps(self.answer), "") or named(recorded[0] if len(recorded) == 1 else None, sent)
            if self.place.startswith("local_") and seen["live"] != seen["value"]:
                return f"the workflow first saw {short(seen['live'])}, and {short(seen['value'])} in the replay"
            # An SDK may refuse a type that is too long, with an error of its own.
            return named(seen["value"], "" if self.case["id"] == "local_type.long" else sent)
        if self.place == "open_wait":
            return self.stuck or same(seen["value"], "in the scope")
        if self.place == "clock":
            return self.clock(*seen["value"], events)
        if self.place == "scope_reason":
            return same((seen["value"] or "").strip(), sent.strip())
        if self.place == "memo" or self.place in ATTRIBUTES:
            recorded = [event["payload"] for event in events if event["event_type"] == ("MemoUpserted" if self.place == "memo" else "SearchAttributesUpserted")]
            if len(recorded) != 1:
                return f"it was recorded {len(recorded)} times"
            entries = avro.decode_envelope(recorded[0]["entries"]) if self.place == "memo" else recorded[0]["attributes"]
            return same(entries.get("value" if self.place == "memo" else ATTRIBUTES[self.place][0]), back)
        if self.place == "update" and (wrong := same(result(self.answer), sent)):
            return f"the update's answer: {wrong}"
        return same(seen["value"], back)

    def deepest(self, levels: int, events: list[dict]) -> str:
        """The workflow counted the levels that came back. History has to hold the deepest payload there is."""
        if levels != self.case["levels"]:
            return f"{levels} levels came back for {self.case['levels']}"
        if self.place == "update" and (answered := depth(result(self.answer))) != levels:
            return f"the update's answer has {answered} levels, not {levels}: {json.dumps(self.answer)[:400]}"
        if self.place == "message":  # The Server keeps a message inside another payload.
            return ""
        recorded = {recorded_depth(envelope) for event in events for envelope in envelopes(event["payload"])}
        return "" if values.DEEPEST in recorded else f"the payloads in history have {sorted(recorded)} levels, none has {values.DEEPEST}"

    def clock(self, first: list, again: list, events: list[dict]) -> str:
        """`first` is what the workflow read before the replay: the time before and after the wait, and whether the condition was true."""
        if first != again:
            return f"the workflow first read {first}, and {again} in the replay"
        (before, after), true = map(datetime.fromisoformat, first[:2]), first[2]
        steps = self.case["steps"]
        if len(steps) < 2 and true != bool(steps) or "noise" in self.case["id"] and not true:
            return f"the condition was {true}"
        at = lambda event: datetime.fromisoformat(event["timestamp"])
        # The first event of each type belongs to this wait. Later the workflow sleeps and waits for `done`.
        name = "ConditionWaitSatisfied" if true else "TimerFired"
        end = next((index for index, event in enumerate(events) if event["event_type"] == name), None)
        if end is None:
            return f"the condition was {true}, and the history has no {name}"
        if true:
            arrived = [at(event) for event in events[:end] if event["event_type"] in ("SignalReceived", "UpdateAccepted")]
            # The first `go` makes the condition true. What arrives after it may already meet the task that sees it.
            least, most = arrived[[text for _, _, text in steps].index("go")], at(events[end])
        else:
            # After a time limit it is the time when the timer fired, not the time from before the wait.
            least = most = at(events[end])
            if least < before + timedelta(seconds=self.value):
                return f"the time limit of {self.value} s ended after {least - before}"
        # JavaScript's clock has milliseconds.
        if not least - MILLISECOND <= after <= most + MILLISECOND:
            return f"after the wait it was {after}, not between {least} and {most}"
        return ""


def nested(kind: str, levels: int):
    value = None
    for _ in range(levels):
        value = {"k": value} if kind == "maps" else [value]
    return value


def depth(value) -> int:
    levels, layer = 0, [value]
    while layer := [entry for entry in layer if isinstance(entry, (list, dict))]:
        layer, levels = [inner for entry in layer for inner in (entry.values() if isinstance(entry, dict) else entry)], levels + 1
    return levels


def recorded_depth(envelope: dict) -> int:
    """The Server also keeps a signal's arguments inside a map of its own, one level deeper than the limit."""
    try:
        return depth(avro.decode_envelope(envelope))
    except avro.CodecError:
        return values.DEEPEST + 1


def envelopes(payload) -> list[dict]:
    found, open_values = [], [payload]
    while open_values:
        value = open_values.pop()
        if isinstance(value, dict) and value.get("codec") == "avro" and "blob" in value:
            found.append(value)
        elif isinstance(value, (list, dict)):
            open_values += value.values() if isinstance(value, dict) else value
    return found


def result(payload: dict):
    value = payload.get("output", payload.get("result"))
    if value is None:  # The Server shows a value that nests deeper than readers of JSON go only in its envelope.
        value = payload.get("result_envelope")
    return avro.decode_envelope(value) if isinstance(value, dict) and "blob" in value else value


def same(got, sent) -> str:
    # In JSON text, 2.0 is 2 for JavaScript and Go.
    return "" if isinstance(got, bool) == isinstance(sent, bool) and got == sent else f"{json.dumps(got)[:200]} came back for {json.dumps(sent)[:200]}"


def short(text) -> str:
    return repr(text) if len(repr(text)) < 100 else f"{text[:30]!r}... ({len(text)} characters)"


def named(message: str | None, sent: str) -> str:
    """An error has the message that it was raised with, or one that names it.

    An SDK may leave out NULs and what is over 4 KB, but it may not write a NUL as other characters.
    """
    if want := sent.replace("\0", "").strip()[:4_000]:
        got = (message or "").replace("\0", "")
        changed = "\0" in sent and re.search(r"\\(0|x00|u0000)|\u2400|\ufffd", got)
        return f"the message is {short(message)}, not {short(sent)}" if changed or want not in got else ""
    return "" if (message or "").strip() else "the error has no message"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default=os.environ.get("DW_SERVER_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--token", default=os.environ.get("DW_AUTH_TOKEN", ""))
    parser.add_argument("--worker", type=shlex.split, required=True, help="the command that starts the SDK's worker")
    parser.add_argument("--sdk", required=True, choices=("go", "php", "python", "rust", "typescript"))
    parser.add_argument("--only", default="", help="a regular expression for the IDs")
    parser.add_argument("--report", type=Path)
    options = parser.parse_args()
    sys.setrecursionlimit(20_000)  # for values.DEEPEST
    queue, began = f"values-{options.sdk}-{os.getpid()}", time.monotonic()
    cases = [Case(options, queue, case) for case in values.cases()
             if re.search(options.only, case["id"]) and options.sdk in case.get("sdks", (options.sdk,))]

    def each(action: str) -> None:
        def one(case: Case) -> None:
            try:
                getattr(case, action)()
            except (Failed, ProtocolError, OSError, KeyError, TypeError, ValueError) as error:
                case.wrong = case.wrong or f"{action}: {type(error).__name__}: {str(error)[:300]}"
        with ThreadPoolExecutor(4 if action == "query" else 24) as pool:  # The Server queues only a few queries.
            list(pool.map(one, cases))

    for name, kind in ATTRIBUTES.values():
        try:
            Transport(options.server, options.token).post("/search-attributes", {"name": name, "type": kind})
        except ProtocolError as error:
            if "exists" not in str(error):
                raise
    logs = []
    for actions in (("start", "act", "halfway"), ("finish", "query")):
        worker = Worker(options.worker, options.server, options.token, queue, 0, {})
        try:
            for action in actions:
                each(action)
        finally:
            worker.stop()
            logs += worker.output
    known = values.KNOWN.get(options.sdk, {})
    for case in cases:
        says, issue = known.get(case.case["id"], ("", ""))
        if says and says in case.wrong:
            print(f"KNOWN {case.case['id']}: {case.wrong} ({issue})")
            case.wrong = ""
        elif says and not case.wrong:
            case.wrong = f"it passed: take it off the list of known faults ({issue})"
    failed = [case for case in cases if case.wrong]
    for case in failed:
        print(f"FAIL {case.case['id']}: {case.wrong}")
        for line in [line for line in logs if f"{case.workflow}\"" in line or case.workflow + " " in line or case.run and case.run in line][-2:]:
            print("     ", line[:600])
    if options.report:
        options.report.write_text(json.dumps([{"id": case.case["id"], "wrong": case.wrong} for case in cases], indent=1) + "\n", encoding="utf-8")
    print(f"{len(cases) - len(failed)} of {len(cases)} values passed in {time.monotonic() - began:.0f} s")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
