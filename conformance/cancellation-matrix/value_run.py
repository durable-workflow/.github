"""Runs the cases of values.py with one SDK's worker against a real Server.

python3 value_run.py --worker COMMAND --sdk go [--only REGEX]

The workflow `matrix.values` sets the value, sleeps for a second and waits for the signal `done`. Then the worker is
replaced by a new one, which has nothing in memory and replays each run from its start. A case passes if the run ends as
it should and the value came back as it was sent.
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
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "raw-protocol")]

import values  # noqa: E402
from message_run import OPEN  # noqa: E402
from rawproto import avro  # noqa: E402
from rawproto.client import ControlPlane  # noqa: E402
from rawproto.http import ProtocolError, Transport  # noqa: E402
from run import Failed, Worker  # noqa: E402

# The search attribute of each place, and its type on the Server. Not every SDK declares the type itself.
ATTRIBUTES = {"string": ("MatrixText", "text"), "keyword": ("MatrixKeyword", "keyword"), "keywords": ("MatrixTags", "keyword_list"), "float": ("MatrixRatio", "double")}


class Case:
    def __init__(self, options, queue: str, case: dict):
        self.options, self.case, self.queue = options, case, queue
        self.workflow, self.place, self.value = f"{queue}-{case['id']}", case["place"], case["value"]
        self.cp = ControlPlane(Transport(options.server, options.token))
        self.wrong, self.answer = "", None

    def input(self, name: str, value) -> list:
        """Go takes one struct, the others take the value itself."""
        return [{name: value}] if self.options.sdk == "go" else [value]

    def start(self) -> None:
        self.cp.start("matrix.values", self.workflow, self.queue, self.input("case", json.dumps({key: self.case[key] for key in ("place", "value")})))

    def act(self) -> None:
        """What a client does while the workflow waits for it."""
        if self.place == "signal":
            self.cp.signal(self.workflow, "value", self.input("value", self.value))
        elif self.place == "message":
            self.cp.t.post(f"/workflows/{self.workflow}/message-streams/values/messages", {"message_id": "m1", "input": avro.envelope(self.input("value", self.value))})
        elif self.place in ("update", "update_error"):
            name = "value" if self.place == "update" else "fail"
            for _ in range(80):  # An update of a run without a worker's first task is refused until then.
                try:
                    self.answer = self.cp.update(self.workflow, name, self.input("value", self.value), timeout=30)[1]
                    return
                except ProtocolError as error:
                    if not re.search("contract_pending|unknown_update", str(error)):
                        self.answer = {"error": str(error)}
                        return
                    time.sleep(0.25)
            raise Failed("the Server never took the update")
        elif self.place == "cancel_reason":
            self.until(lambda kinds: any(kind.endswith("WaitOpened") for kind in kinds), 20)
            self.cp.cancel(self.workflow, self.value)

    def events(self) -> list[dict]:
        return self.cp.history(self.workflow, self.cp.describe(self.workflow)["run_id"])

    def until(self, check, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check([event["event_type"] for event in self.events()]):
                return True
            time.sleep(0.5)
        return False

    def halfway(self) -> None:
        """Waits until the workflow has set the value and waits for `done`."""
        def there(kinds: list[str]) -> bool:
            return "TimerFired" in kinds and any(kind.endswith("WaitOpened") for kind in kinds[kinds.index("TimerFired"):])
        if not self.until(there, 40) and self.cp.describe(self.workflow)["status"] in OPEN:
            self.wrong = "it stood still before the worker was replaced"

    def finish(self) -> None:
        if self.cp.describe(self.workflow)["status"] in OPEN:
            self.cp.signal(self.workflow, "done", self.input("value", ""))
        deadline = time.monotonic() + 40
        while (shown := self.cp.describe(self.workflow))["status"] in OPEN and time.monotonic() < deadline:
            time.sleep(0.5)
        events = self.cp.history(self.workflow, shown["run_id"])
        if shown["status"] in OPEN:
            self.wrong = self.wrong or "it stood still after the worker was replaced"
            self.cp.terminate(self.workflow)
        else:
            self.wrong = self.judge(shown["status"], events)

    def judge(self, status: str, events: list[dict]) -> str:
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
        if self.place.endswith("_error"):
            text = seen["value"] if self.place != "update_error" else (self.answer or {}).get("error") or json.dumps(self.answer)
            return named(text, sent if self.place != "update_error" else "")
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


def result(payload: dict):
    value = payload.get("output", payload.get("result"))
    return avro.decode_envelope(value) if isinstance(value, dict) and "blob" in value else value


def same(got, sent) -> str:
    # In JSON text, 2.0 is 2 for JavaScript and Go.
    return "" if isinstance(got, bool) == isinstance(sent, bool) and got == sent else f"{json.dumps(got)[:200]} came back for {json.dumps(sent)[:200]}"


def named(message: str | None, sent: str) -> str:
    """An error has the message that it was raised with, or one that names it."""
    if sent.strip():
        return "" if sent.strip() in (message or "") else f"the message is {message!r}, not {sent!r}"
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
    queue, began = f"values-{options.sdk}-{os.getpid()}", time.monotonic()
    cases = [Case(options, queue, case) for case in values.cases() if re.search(options.only, case["id"])]

    def each(action: str) -> None:
        def one(case: Case) -> None:
            try:
                getattr(case, action)()
            except (Failed, ProtocolError, OSError, KeyError, TypeError, ValueError) as error:
                case.wrong = case.wrong or f"{action}: {type(error).__name__}: {str(error)[:300]}"
        with ThreadPoolExecutor(24) as pool:
            list(pool.map(one, cases))

    for name, kind in ATTRIBUTES.values():
        try:
            Transport(options.server, options.token).post("/search-attributes", {"name": name, "type": kind})
        except ProtocolError as error:
            if "exists" not in str(error):
                raise
    logs = []
    for actions in (("start", "act", "halfway"), ("finish",)):
        worker = Worker(options.worker, options.server, options.token, queue, 0, {})
        try:
            for action in actions:
                each(action)
        finally:
            worker.stop()
            logs += worker.output
    failed = [case for case in cases if case.wrong]
    for case in failed:
        print(f"FAIL {case.case['id']}: {case.wrong}")
        for line in [line for line in logs if case.workflow in line][-2:]:
            print("     ", line[:600])
    if options.report:
        options.report.write_text(json.dumps([{"id": case.case["id"], "wrong": case.wrong} for case in cases], indent=1) + "\n", encoding="utf-8")
    print(f"{len(cases) - len(failed)} of {len(cases)} values passed in {time.monotonic() - began:.0f} s")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
