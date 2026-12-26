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


class Known(unittest.TestCase):
    def check(self, fault: str, expected: bool, case: known.Case, kind: str = "late", detail: str = "") -> None:
        entry = known.explain([{"fault": fault}], case, kind, detail)
        self.assertEqual(entry is not None, expected)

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
