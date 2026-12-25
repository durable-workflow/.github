"""A finding of the operator check is a known fault only if it's exactly that one, in the release that has it."""

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "conformance/operator-events"), str(ROOT / "conformance/cancellation-matrix")]
import judge  # noqa: E402
import known  # noqa: E402
import report_failures  # noqa: E402

PINS = json.loads((ROOT / "conformance/polyglot/qualified-artifact-tuple.json").read_text())["artifacts"]


def event(seconds: float, name: str, **payload) -> dict:
    return {"event_type": name, "recorded_at": datetime.fromtimestamp(seconds, timezone.utc).isoformat(), "payload": payload}


def step(seconds: float, phase: str, worker: str = "w1", name: str = "check", run: str = "r") -> dict:
    return {"t": seconds, "phase": phase, "worker": worker, "step": name, "id": run}


def operator(seconds: float, name: str, worker: str | None = None) -> dict:
    return {"t": seconds, "event": name, **({"worker": worker} if worker else {})}


class Known(unittest.TestCase):
    def check(self, fault: str, expected: bool, case: known.Case, kind: str = "late", detail: str = "") -> None:
        entry = known.explain([{"fault": fault}], case, kind, detail)
        self.assertEqual(entry is not None, expected)

    def test_a_stopping_worker_keeps_a_task(self):
        def case(stop=99.0, repaired=113.0, late=13.5, child=False):
            history = [event(80, "WorkflowStarted"), event(100, "TimerFired"), event(repaired, "RepairRequested"), event(repaired, "WorkflowCompleted")]
            own = [event(80, "WorkflowStarted"), event(repaired, "WorkflowCompleted")] if child else history
            return known.Case([operator(stop, "SIGTERM", "w1")], 12, {"id": "r", "late": late}, own, {"r-1": history} if child else {})

        fault = "stopping_worker_keeps_a_task"
        self.check(fault, True, case())
        self.check(fault, True, case(child=True))
        self.check(fault, False, case(stop=90))  # the worker had stopped long before
        self.check(fault, False, case(stop=101))  # no worker had been asked to stop yet
        self.check(fault, False, case(repaired=140))  # longer than a worker takes to stop
        self.check(fault, False, case(late=30))  # late for something else too
        self.check(fault, False, case(), kind="stands still")

    def test_a_local_activity_is_dropped(self):
        def case(stop=102.0, worker="w1", late=13.0):
            steps = [step(100, "start"), step(104, "end"), step(114, "start", "w2"), step(118, "end", "w2")]
            history = [event(100, "TimerFired"), event(114, "RepairRequested"), event(118, "WorkflowCompleted")]
            return known.Case([operator(stop, "SIGTERM", worker)], 12, {"id": "r", "late": late}, history, {}, steps)

        fault, detail = "local_activity_dropped", "check of r on w1 and 14.0 seconds later on w2"
        self.check(fault, True, case(), "ran twice", detail)
        self.check(fault, True, case(worker=None), "ran twice", detail)
        self.check(fault, True, case())
        self.check(fault, False, case(worker="w3"), "ran twice", detail)  # another worker stopped
        self.check(fault, False, case(stop=110), "ran twice", detail)  # the activity had ended by then
        self.check(fault, False, case(), "ran twice", detail.replace("check", "refund"))
        self.check(fault, False, case(late=40))

    def test_a_frozen_worker_gives_up(self):
        def case(ended=203.0):
            return known.Case([operator(120, "SIGSTOP", "w1"), operator(200, "SIGCONT", "w1")], worker="w1", ended=ended)

        fault, kind = "frozen_worker_gives_up", "worker ended by itself"
        detail = "exit code 1: the Server answers again\nError: transport error: error sending request for url (http://127.0.0.1:18080/api/worker/workflow-tasks/01M/complete)\n"
        self.check(fault, True, case(), kind, detail)
        self.check(fault, False, case(ended=260), kind, detail)
        self.check(fault, False, case(), kind, detail.replace("exit code 1", "exit code 101"))
        self.check(fault, False, case(), kind, detail + "thread 'main' panicked\n")

    def test_a_frozen_worker_keeps_an_activity(self):
        def case(frozen=(95, 180), late=300.0, ran=False):
            history = [event(100, "ActivityStarted", activity_execution_id="a"), event(400.1, "ActivityRetryScheduled", activity_execution_id="a"), event(402, "WorkflowCompleted")]
            steps = [step(100.1, "start", name="pack-1")] if ran else []
            return known.Case([operator(frozen[0], "SIGSTOP", "w1"), operator(frozen[1], "SIGCONT", "w1")], 200, {"id": "r", "late": late}, history, {}, steps)

        fault = "frozen_worker_keeps_an_activity"
        self.check(fault, True, case())
        self.check(fault, False, case(frozen=(110, 180)))  # nobody was frozen when the Server gave it out
        self.check(fault, False, case(ran=True))  # a worker had it
        self.check(fault, False, case(late=520))

    def test_a_frozen_worker_loses_an_activity(self):
        def case(frozen=(99.4, 180), started=400.1, late=300.0):
            history = [event(100, "ActivityScheduled", activity_execution_id="a"), event(started, "ActivityStarted", activity_execution_id="a"), event(402, "WorkflowCompleted")]
            return known.Case([operator(frozen[0], "SIGSTOP", "w1"), operator(frozen[1], "SIGCONT", "w1")], 200, {"id": "r", "late": late}, history)

        fault = "frozen_worker_loses_an_activity"
        self.check(fault, True, case())
        self.check(fault, False, case(), "stands still")
        self.check(fault, False, case(frozen=(90, 180)))  # frozen too long before that
        self.check(fault, False, case(frozen=(101, 180)))  # nobody was frozen when it was scheduled
        self.check(fault, False, case(frozen=(99.4, 110)))  # too short to lose the registration
        self.check(fault, False, case(started=360))  # another wait than the lease
        self.check(fault, False, case(late=520))
        self.assertEqual([entry["part"] for entry in known.LISTED if entry["fault"] == fault], ["sdk-go"])

    def test_a_result_is_lost(self):
        def case(outcome="not_delivered", ended=100.0):
            history = [event(90, "ActivityScheduled", activity_execution_id="a"), event(ended, "ActivityCompleted", activity_execution_id="a"),
                       event(100.2, "CooperativeCancellationRequested"), event(101, "WorkflowCancelled", cancellation_cleanup={"outcome": outcome})]
            return known.Case([], 150, {"id": "r", "status": "cancelled"}, sorted(history, key=known.at))

        fault, kind = "result_lost", "refund missing"
        self.check(fault, True, case(), kind, "refund")
        self.check(fault, False, case("completed"), kind, "refund")  # the workflow got the cancellation
        self.check(fault, False, case(ended=100.5), kind, "refund")
        self.check(fault, False, case(), kind, "refund-hotel")

    def test_a_scope_is_never_delivered(self):
        def case(status="waiting", delivered=False, now=200):
            history = [event(100, "CancellationScopeRequested", scope_id="s"), *([event(101, "CancellationScopeDelivered", scope_id="s")] if delivered else [])]
            return known.Case([operator(now, "no more events")], 90, {"id": "r", "status": status}, history)

        fault = "scope_never_delivered"
        self.check(fault, True, case(), "stands still")
        self.check(fault, True, case(), "refund missing", "refund, ship")
        self.check(fault, False, case(delivered=True), "stands still")
        self.check(fault, False, case(status="completed"), "refund missing", "refund, ship")
        self.check(fault, False, case(now=120), "stands still")

    def test_an_entry_goes_with_its_version(self):
        for entry in known.LISTED:
            with self.subTest(entry["issue"]):
                self.assertIn(entry["fault"], known.FAULTS)
                self.assertEqual(entry["version"], PINS[entry["part"]], "remove this entry from known-faults.json: the pinned release is a newer one")

    def test_only_a_release_has_known_faults(self):
        self.assertEqual(known.listed({"sdk-rust": "", "server": ""}), [])
        self.assertEqual(known.listed({"sdk-rust": "0.0.1", "server": "0.0.1"}), [])


class Change(unittest.TestCase):
    """The customer changes the order while its first activity runs. The workflow cancels the scope of that activity."""

    RUN = {"id": "r", "kind": "change", "status": "completed", "output": "kept", "started": 0, "asked": 5, "seconds": [10, 1, 1], "timer": 0}

    def came_too_late(self, *order: str) -> bool:
        return judge.came_too_late(self.RUN, [event(number, name) for number, name in enumerate(order)]) is not None

    def test_the_first_order_counts_if_it_was_done_before_the_workflow_could_cancel_it(self):
        self.assertTrue(self.came_too_late("UpdateApplied", "ActivityCompleted", "CancellationScopeRequested"))
        self.assertTrue(self.came_too_late("ActivityCompleted", "UpdateApplied"))
        self.assertFalse(self.came_too_late("UpdateApplied", "CancellationScopeRequested", "ActivityCompleted"))


class Night(unittest.TestCase):
    def test_the_night_names_the_findings_and_not_the_known_faults(self):
        run = {"url": "https://example.invalid/run"}
        finding = {"kind": "late", "what": "rolling-1-order", "detail": "20 seconds"}
        reports = {"python": [{"summary": {"scenario": "rolling", "seed": "2026-12-25"}, "findings": [finding], "known": [{"what": "rolling-2-order"}]}], "go": []}
        jobs = [{"name": "Python, replaced workers", "conclusion": "failure"}, {"name": "Go, frozen worker", "conclusion": "failure"}, {"name": "PHP, frozen worker", "conclusion": "success"}]
        issues = dict(report_failures.events_report(reports, run, jobs))
        text = issues["Nightly operator events have a finding with the Python SDK"]
        self.assertIn("rolling-1-order", text)
        self.assertIn("2026-12-25", text)
        self.assertNotIn("rolling-2-order", text)
        self.assertIn("- Go, frozen worker", issues["The nightly operator events fail"])
        self.assertNotIn("Python", issues["The nightly operator events fail"])


if __name__ == "__main__":
    unittest.main()
