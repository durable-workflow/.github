"""Which refusals of the Server count as a mistake of the worker (conformance/refusals.py)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "conformance"))
from refusals import logged, unexplained  # noqa: E402


class RefusalsTest(unittest.TestCase):
    def test_the_reason_is_read_from_every_sdks_log(self) -> None:
        for line in (
            'level=ERROR status=409 error="complete activity at http://127.0.0.1:1: HTTP 409 (stale_attempt)"',
            "ERROR activity task 01M outcome resend: ServerError: server returned 409 reason='stale_attempt'",
            "failed to complete activity task 01M: server returned 409: {'outcome': 'ignored', 'reason': 'stale_attempt'}",
            'error=the Server refused the task with HTTP 409 Conflict: {"message":"no","reason":"stale_attempt"}',
        ):
            self.assertEqual(logged([line]), ["log: stale_attempt"], line)
        self.assertEqual(logged(["it took 409 ms", "port 14091"]), [])
        self.assertEqual(logged(["HTTP 409"]), ["log: HTTP 409"])

    def test_only_a_disturbance_explains_that_another_attempt_has_the_task(self) -> None:
        lost, over = "activity-tasks/*/complete: stale_attempt", "activity-tasks/*/complete: run_cancelled"
        wrong = "workflow-tasks/*/cancellation-scopes/checkpoint: cancellation_scope_checkpoint_mismatch"
        self.assertEqual(unexplained([lost, over, wrong], True), [wrong])
        self.assertEqual(unexplained([lost, over, wrong], False), [lost, wrong])
        self.assertEqual(unexplained(["log: HTTP 409"], True), ["log: HTTP 409"])

    def test_a_scope_that_waits_for_its_child_is_no_mistake(self) -> None:
        waits = "workflow-tasks/*/cancellation-scopes/deliver: cancellation_scope_child_completion_not_established"
        elsewhere = waits.replace("deliver", "checkpoint")
        other = waits.replace("child_completion_not_established", "mismatch")
        self.assertEqual(unexplained([waits, elsewhere, other], False), [elsewhere, other])


if __name__ == "__main__":
    unittest.main()
