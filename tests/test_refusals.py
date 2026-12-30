"""Which refusals of the Server count as a mistake of the worker (conformance/cancellation-matrix/refusals.py)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "conformance" / "cancellation-matrix"))
from refusals import Crossings, logged, reason, unexplained  # noqa: E402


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

    def test_the_cause_counts_where_the_server_names_one(self) -> None:
        answer = {"reason": "task_not_leased", "refused_reason": "cancellation_requested"}
        self.assertEqual(reason(answer), "cancellation_requested")
        self.assertEqual(logged([f"failed to complete workflow task 01M: server returned 409: {answer}"]), ["log: cancellation_requested"])
        self.assertEqual(unexplained(["log: cancellation_requested", "log: task_not_leased"], False), ["log: task_not_leased"])

    def test_a_refused_heartbeat_only_says_that_the_lease_is_over(self) -> None:
        line = "httpx.HTTPStatusError: Client error '409 Conflict' for url 'http://127.0.0.1:1/api/worker/workflow-tasks/01M/{}'"
        help_line = "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/409"
        beat, other = logged([line.format("heartbeat"), help_line]), logged([line.format("complete"), help_line])
        self.assertEqual((unexplained(beat, True), unexplained(beat, False)), ([], ["log: heartbeat"]))
        self.assertEqual(len(unexplained(other, True)), 1)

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

    def test_a_heartbeat_can_cross_the_end_of_its_own_task(self) -> None:
        for beat_began, beat_answered, first in ((1.5, 2.5, "end"), (2.1, 2.2, "end"), (0.5, 1.5, "beat")):
            crossings = Crossings([])
            steps = {"end": lambda: crossings.ended(("a", 1), 1, 2), "beat": lambda: crossings.refused(("a", 1), beat_began, beat_answered, "late")}
            for step in (first, "beat" if first == "end" else "end"):
                steps[step]()
            self.assertEqual(crossings.conflicts, [], first)

    def test_a_heartbeat_after_the_end_or_of_another_attempt_counts(self) -> None:
        crossings = Crossings([])
        crossings.ended(("a", 1), 1, 2)
        crossings.refused(("a", 1), 2.6, 2.7, "after")
        crossings.refused(("a", 2), 1.5, 2.2, "other")
        crossings.refused(("b", 1), 0.1, 0.2, "before")
        crossings.ended(("b", 1), 1, 2)
        self.assertEqual(crossings.conflicts, ["after", "other", "before"])


if __name__ == "__main__":
    unittest.main()
