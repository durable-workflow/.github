"""The driver of the message programs accepts that a run has ended before `open`, and still finds a run that ended too early."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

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
    batch = message_run.Batch(SimpleNamespace(sdk="python", server="http://127.0.0.1:1", token="", cache=0, wait=1), [PROGRAM], 0)
    batch.cp = server
    batch.each(lambda program: batch.send(program, [one | {"gap_ms": 0} for one in program["sends"]]), [PROGRAM])
    assert server.opened == 1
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


if __name__ == "__main__":
    unittest.main()
