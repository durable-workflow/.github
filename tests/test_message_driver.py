"""The driver of the message programs accepts that a run has ended before `open`, and still finds a run that ended too early."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "conformance/cancellation-matrix"))
import message_run  # noqa: E402

# No step waits for the last message, `open`. The run has to read `a` and `s`.
PROGRAM = message_run.messages.program(20812685)


class EndedRun:
    """A Server whose run has completed before the last message, and reported what it read."""

    def __init__(self, read: dict, status: str = "completed", refusal: str = "run_not_active"):
        self.read, self.status, self.refusal, self.opened = read, status, refusal, 0
        self.t = SimpleNamespace(post=lambda *_: None)

    def signal(self, workflow, name, arguments, **_):
        if name == "open":
            self.opened += 1
            raise message_run.ProtocolError("POST", "/signal/open", 409, {"reason": self.refusal})

    def update(self, *_, **__):
        pass

    def describe(self, _):
        return {"status": self.status, "run_id": "run-1"}

    def history(self, *_):
        report = {"activity_type": "matrix.report", "arguments": message_run.avro.envelope([json.dumps(self.read)])}
        return [{"event_type": kind, "recorded_at": "2026-12-25T00:00:00Z", "payload": payload}
                for kind, payload in (("WorkflowStarted", {}), ("ActivityScheduled", report), ("WorkflowCompleted", {}))]


def judged(server: EndedRun) -> str:
    batch = message_run.Batch(SimpleNamespace(sdk="python", server="http://127.0.0.1:1", token="", worker="", cache=0, wait=1), [PROGRAM], 0)
    batch.cp = server
    batch.each(lambda program: batch.send(program, [one | {"gap_ms": 0} for one in program["sends"]]), [PROGRAM])
    assert server.opened == 1
    with mock.patch.object(message_run, "replays_whole", return_value=[]):
        return batch.judge(PROGRAM, 0)["wrong"]


class LateOpen(unittest.TestCase):
    ALL = {"a": [0], "b": [], "s": [0], "t": [], "updates": 1}

    def test_a_run_that_read_everything_may_end_before_open(self):
        self.assertEqual("", judged(EndedRun(self.ALL)))

    def test_a_run_that_ended_one_message_too_early_is_red(self):
        self.assertEqual("a: [] of 1", judged(EndedRun({**self.ALL, "a": []})))
        self.assertEqual("s: [] of 1", judged(EndedRun({**self.ALL, "s": []})))
        self.assertEqual("updates: 0 of 1", judged(EndedRun({**self.ALL, "updates": 0})))

    def test_a_run_that_failed_is_red(self):
        self.assertEqual("the run is failed", judged(EndedRun(self.ALL, status="failed")))

    def test_another_refusal_of_open_is_red(self):
        self.assertIn("workflow_not_found", judged(EndedRun(self.ALL, refusal="workflow_not_found")))


class KnownPrograms(unittest.TestCase):
    """A program on the list is only excused if it fails in the way that the list says."""

    def result(self, wrong: str, line: str, sdk: str = "typescript", program: str = "held.killed-deliver", reason: str = "") -> dict:
        batch = message_run.Batch(SimpleNamespace(sdk=sdk, server="http://127.0.0.1:1", token="", cache=0, wait=1), [{"id": program}], 0)
        history = [{"event_type": "ActivityRetryScheduled", "payload": {"failure_reason": reason}}]
        batch.judge = lambda *_: {"id": program, "wrong": wrong, "run": "run-1", "events": [], "history": history}
        return batch.until_closed(SimpleNamespace(output=[f"run-1 {line}"], stop=lambda: None), lambda _: None)[0]

    def test_only_the_listed_failure_is_known(self):
        entry = ("update_not_answered", "https://github.com/durable-workflow/sdk-typescript/issues/216")
        with mock.patch.object(message_run, "KNOWN", {"typescript": {"held.killed-deliver": entry}}):
            known = self.result("it stands still (waiting)", "HTTP 409 (update_not_answered)")
            self.assertEqual("", known["wrong"])
            self.assertIn("sdk-typescript/issues/216", known["known"])
            self.assertEqual("it stands still (waiting)", self.result("it stands still (waiting)", "HTTP 500")["wrong"])
            self.assertEqual("it stands still (waiting)", self.result("it stands still (waiting)", "HTTP 409 (update_not_answered)", "go")["wrong"])
            self.assertEqual("a: [] of 1", self.result("a: [] of 1", "HTTP 409 (update_not_answered)")["wrong"])
            self.assertIn("take it off", self.result("", "")["wrong"])

    def test_an_activity_of_a_shield_may_only_start_again_for_the_listed_reason(self):
        again, program = "matrix.beating started 5 times", "held.shielded-heartbeat"
        with mock.patch.object(message_run, "KNOWN", {"rust": {program: ("lease_expired", "https://github.com/durable-workflow/server/issues/2227")}}):
            self.assertIn("server/issues/2227", self.result(again, "", "rust", program, "lease_expired")["known"])
            self.assertEqual(again, self.result(again, "", "rust", program, "the card is closed")["wrong"])
            self.assertEqual(again, self.result(again, "", "go", program, "lease_expired")["wrong"])


class RefusedRequests(unittest.TestCase):
    """A refusal in the worker's log belongs to the program that the line names."""

    def wrong(self, line: str) -> list[str]:
        batch = message_run.Batch(SimpleNamespace(sdk="rust", server="http://127.0.0.1:1", token="", cache=0, wait=1), [{"id": "r1"}, {"id": "r12"}], 0)
        batch.judge = lambda program, _: {"id": program["id"], "wrong": "", "run": f"run-{program['id']}", "events": [], "history": [
            {"event_type": "UpdateApplied", "payload": {"task": {"id": f"task-{program['id']}"}}}]}
        worker = SimpleNamespace(output=[f"{line} HTTP 409 (update_not_answered)"], stop=lambda: None)
        return [result["wrong"] for result in batch.until_closed(worker, lambda _: None)]

    def test_a_line_counts_for_the_program_it_names(self):
        refused = "the Server refused log: update_not_answered"
        for name in ("run-r12", "task-r12"):
            self.assertEqual(["", refused], self.wrong(name))
        self.assertEqual([refused, ""], self.wrong("task-r1."))

    def test_a_line_that_names_none_counts_for_all(self):
        self.assertEqual(["the Server refused log: update_not_answered"] * 2, self.wrong("task-r3"))


if __name__ == "__main__":
    unittest.main()
