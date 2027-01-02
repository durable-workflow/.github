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


class RanAgain(unittest.TestCase):
    def known(self, *, began: tuple = (30,), printed: tuple = ("local kept", "== the new worker", "local kept"), left: str = "workflow") -> bool:
        """The worker is gone after a second."""
        at = "2026-12-31T14:18:{:09.6f}Z".format
        history = [{"event_type": "ActivityStarted", "timestamp": at(each), "payload": {"activity_type": "matrix.held"}} for each in began]
        wrong = ["these activities ran: ['local kept', 'local kept'], not ['local kept']"]
        return lost_worker.reason({"killed": True, "gone_at": lost_worker.seconds(at(1)), "histories": {"run": history}, "wrong": wrong,
                                   "worker": list(printed), "left": [{"kind": left}]}) is not None

    def test_the_next_worker_runs_what_was_never_reported(self) -> None:
        self.assertTrue(self.known())

    def test_other_second_runs_stay_unexplained(self) -> None:
        self.assertFalse(self.known(began=(0.5,)), "the Server knew of it")
        self.assertFalse(self.known(began=(30, 31)), "history has it twice")
        self.assertFalse(self.known(printed=("== the new worker", "local kept", "local kept")), "the same worker ran it twice")
        self.assertFalse(self.known(left="activity"), "the lost worker had no workflow task")


class HeldPastTheLease(unittest.TestCase):
    def known(self, *, back: int = 302, moment: str = "during_delivery", left: str = "activity", delivered: int = 1, refused: int = 1) -> bool:
        """The scope's cancellation is requested after 2 seconds, and `prepare` is held until the lost activity is back."""
        def at(second: float) -> str:
            return f"2026-12-31T14:{18 + int(second) // 60}:{second % 60:09.6f}Z"

        kinds = [(2, "CancellationScopeRequested"), (back, "ActivityRetryScheduled"), (back + 1, "CancellationScopeDeliveryPrepared"),
                 *[(back + 2, "CancellationScopeDelivered")] * delivered, (back + 3, "WorkflowCompleted")]
        history = [{"event_type": kind, "timestamp": at(second), "payload": {"activity_type": "matrix.step"}} for second, kind in kinds]
        wrong = ["the Server refused workflow-tasks/*/cancellation-scopes/prepare: cancellation_scope_workflow_claim_mismatch"] * refused
        return lost_worker.reason({"case": {"moment": moment}, "histories": {"run": history}, "wrong": wrong,
                                   "left": [{"kind": left, "type": "matrix.step member"}]}) is not None

    def test_the_worker_has_lost_the_task_while_the_case_held_its_request(self) -> None:
        self.assertTrue(self.known())

    def test_other_refusals_stay_unexplained(self) -> None:
        self.assertFalse(self.known(back=40), "the lease still ran")
        self.assertFalse(self.known(moment="open"), "the case held nothing")
        self.assertFalse(self.known(left="workflow"), "the lost worker had no activity")
        self.assertFalse(self.known(delivered=0), "the cancellation never came")
        self.assertFalse(self.known(delivered=2), "it came twice")
        self.assertFalse(self.known(refused=2), "the worker tried again without a task")


if __name__ == "__main__":
    unittest.main()
