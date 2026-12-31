"""A run that lost its worker may end in another way only for a listed reason."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "conformance/cancellation-matrix"))
import lost_worker  # noqa: E402

BEFORE = ["ScopeCancellationRequested:first", "TimerScheduled:first", "TimerFired:timer", "RepairRequested:lost", "ActivityScheduled:lost"]
AFTER = ["ActivityCancelled:open", "CancellationScopeDelivered:lost", "WorkflowCompleted:lost"]
PREPARED, STARTED = "CancellationScopeDeliveryPrepared:lost", "ActivityStarted:next"


def explained(*events: str) -> bool:
    """Whether the lost worker is why the open member was stopped late. An event is its type and its task, one each second."""
    history = [{"event_type": kind, "payload": {"task": {"id": task}}, "timestamp": f"2026-12-31T14:18:{second:02}.000000Z"}
               for second, (kind, task) in enumerate(event.split(":") for event in events)]
    gone = lost_worker.seconds(history[0]["timestamp"]) + 0.5
    result = {"killed": True, "gone_at": gone, "histories": {"run": history}, "wrong": ["the open member wasn't stopped before the next activity"]}
    return lost_worker.reason(result) is not None


class StoppedWithTheNextStep(unittest.TestCase):
    def test_the_next_activity_starts_after_or_during_the_stop(self) -> None:
        self.assertTrue(explained(*BEFORE, PREPARED, *AFTER))
        self.assertTrue(explained(*BEFORE, PREPARED, STARTED, *AFTER))
        self.assertTrue(explained(*BEFORE, STARTED, PREPARED, "ActivityCompleted:next", *AFTER))

    def test_other_ends_stay_unexplained(self) -> None:
        self.assertFalse(explained(*BEFORE, STARTED, *AFTER), "the stop was never prepared")
        self.assertFalse(explained(*BEFORE, STARTED, PREPARED, *AFTER[1:]), "the open member goes on")
        self.assertFalse(explained(*BEFORE, "CancellationScopeDeliveryPrepared:later", *AFTER), "another task stopped it")
        self.assertFalse(explained(*BEFORE, "ActivityScheduled:lost", PREPARED, *AFTER), "two activities came first")
        self.assertFalse(explained(BEFORE[0], "WorkflowTaskCompleted:other", *BEFORE[1:], PREPARED, *AFTER), "another worker had a task before")


class OnlyLocalAttempt(unittest.TestCase):
    def known(self, *, attempts: int = 1, waited: float = 0.5, began: int = 0) -> bool:
        """The worker is gone after a second, and the attempt's lease ends after 40."""
        at = "2026-12-31T14:18:{:09.6f}Z".format
        activity = {"activity_execution_id": "a", "activity_type": "matrix.local", "local_activity": True}
        history = [{"event_type": "ActivityStarted", "timestamp": at(began), "payload": {**activity, "attempt_number": 1, "lease_expires_at": at(40)}},
                   {"event_type": "ActivityFailed", "timestamp": at(40 + waited), "payload": {**activity, "activity": {"retry_policy": {"max_attempts": attempts}}}}]
        wrong = ["the cleanup's activity ran 0 times", "the Server refused workflow-tasks/*/local-activities/recover: local_activity_previous_attempt_live"]
        return lost_worker.reason({"killed": True, "gone_at": lost_worker.seconds(at(1)), "histories": {"run": history}, "wrong": wrong}) is not None

    def test_it_fails_when_its_lease_is_over(self) -> None:
        self.assertTrue(self.known())

    def test_other_failures_stay_unexplained(self) -> None:
        self.assertFalse(self.known(attempts=2), "it had another attempt")
        self.assertFalse(self.known(waited=12), "the next worker waited longer than the lease")
        self.assertFalse(self.known(waited=-5), "the Server ended it before its lease was over")
        self.assertFalse(self.known(began=2), "it began after the loss")


if __name__ == "__main__":
    unittest.main()
