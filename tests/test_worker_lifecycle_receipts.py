import importlib.util
import json
from pathlib import Path
import unittest

LIFECYCLE = Path(__file__).resolve().parents[1] / "conformance" / "lifecycle"
spec = importlib.util.spec_from_file_location("check_receipts", LIFECYCLE / "check_receipts.py")
receipts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receipts)
FIXTURE = json.loads((LIFECYCLE / "worker-lifecycle-v1.json").read_text())
FAILURES = json.loads((LIFECYCLE.parent / "failures" / "failure-envelope-v1.json").read_text())


def example():
    cases = {}
    for case in receipts.CASES:
        original = {"id": "first", "owner": "original", "number": 1, "callbacks": 1}
        outcome = {"run_id": case, "activity_id": "synthetic", "attempt_id": "first", "kind": "completed"}
        row = {"run_id": case, "activity_id": "synthetic", "original_attempt": original, "terminal_outcomes": [outcome]}
        cases[case] = row

    row = cases["sigterm_drain"]
    row.update(exit_status=0, new_polls_after_drain_starts=0)
    row["timeline_ms"] = dict(callback_started=1, sigterm=10, drain_started=11, outcome_recorded=100, exit=104)

    for case, reason in (
        ("shutdown_deregistration", "worker_deregistered"),
        ("shutdown_expiry", "lease_expired"),
        ("fenced_worker_release", "worker_lost"),
        ("stale_report", "lease_expired"),
    ):
        row = cases[case]
        row["terminal_outcomes"][0]["attempt_id"] = "second"
        row["replacement_attempt"] = {"id": "second", "owner": "replacement", "number": 2, "callbacks": 1}
        row["retry"] = {"activity_id": "synthetic", "attempt_id": "first", "reason": reason, "recorded": True}

    row = cases["shutdown_deregistration"]
    row["original_attempt"]["callbacks"] = 0
    row["timeline_ms"] = dict(claim=2, sigterm=10, reply_released=13, deregistered=14, retry=19)
    row = cases["shutdown_expiry"]
    row["original_attempt"]["callbacks"] = 0
    row["timeline_ms"] = dict(claim=1, process_stopped=10, lease_expired=300100, retry=301000)
    cases["stale_report"]["stale_report"] = {"attempt_id": "first", "recorded": False}

    row = cases["terminal_report"]
    row["terminal_outcomes"][0].update(kind="failed", exception_type="ledger.period_closed", non_retryable=True)
    row["retry_policy"] = {"max_attempts": 2, "non_retryable_error_types": []}
    row["scheduled_retries"] = 0
    row["timeline_ms"] = dict(outcome_selected=2, sigterm=12, report_released=14, outcome_recorded=20)

    row = cases["cancellation_latency"]
    row["terminal_outcomes"][0]["kind"] = "cancelled"
    row["timeline_ms"] = dict(callback_started=1, request_accepted=100, canonical_delivery=130, callback_stopped=331)
    row["observation"] = dict(cancel_requested=True, can_continue=False)
    row["budget_ms"] = dict(observation_interval_ms=250, observation_request_timeout_ms=1000, callback_cleanup_timeout_ms=100)

    return {
        "schema": receipts.SCHEMA,
        "sdk": {"name": "sdk-test", "version": "1.0.0", "sha256": "1" * 64},
        "runtime": {"name": "native-test", "version": "1.0.0", "sha256": "2" * 64},
        "cases": cases,
    }


class WorkerLifecycleReceiptTest(unittest.TestCase):
    def test_complete_receipt(self):
        receipts.validate(example(), FIXTURE, FAILURES)

    def test_partial_receipt_requires_explicit_selection(self):
        document = example()
        document["cases"] = {"sigterm_drain": document["cases"]["sigterm_drain"]}
        with self.assertRaisesRegex(ValueError, "missing or unexpected"):
            receipts.validate(document, FIXTURE, FAILURES)
        receipts.validate(document, FIXTURE, FAILURES, {"sigterm_drain"})

    def test_wrong_observations_are_refused(self):
        changes = (
            ("sigterm_drain", lambda row: row["timeline_ms"].update(exit=31000), "exit budget"),
            ("sigterm_drain", lambda row: row.update(new_polls_after_drain_starts=1), "new_polls"),
            ("sigterm_drain", lambda row: row["terminal_outcomes"].clear(), "unpack"),
            ("terminal_report", lambda row: row["terminal_outcomes"][0].update(non_retryable=False), "non_retryable"),
            ("terminal_report", lambda row: row.update(scheduled_retries=1), "retried"),
            ("terminal_report", lambda row: row["retry_policy"].update(max_attempts=1), "retry policy"),
            ("terminal_report", lambda row: row["timeline_ms"].update(report_released=1), "out of order"),
            ("cancellation_latency", lambda row: row["timeline_ms"].update(callback_stopped=5000), "callback-stop"),
            ("cancellation_latency", lambda row: row["observation"].update(can_continue=True), "canonical observation"),
            ("shutdown_deregistration", lambda row: row["retry"].update(reason="worker_lost"), "recovery reason"),
            ("shutdown_expiry", lambda row: row["terminal_outcomes"][0].update(run_id="another-run"), "run identity"),
            ("shutdown_expiry", lambda row: row["original_attempt"].update(callbacks=1), "held poll"),
            ("stale_report", lambda row: row["stale_report"].update(recorded=True), "refusal"),
            ("fenced_worker_release", lambda row: row["retry"].update(recorded=False), "was not accepted"),
            ("fenced_worker_release", lambda row: row["replacement_attempt"].update(number=1), "replacement fence"),
        )
        for case, change, error in changes:
            with self.subTest(case=case, error=error), self.assertRaisesRegex(ValueError, error):
                document = example()
                change(document["cases"][case])
                receipts.validate(document, FIXTURE, FAILURES)

    def test_artifact_identity_is_required(self):
        document = example()
        document["sdk"]["sha256"] = "latest"
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            receipts.validate(document, FIXTURE, FAILURES)

    def test_reusing_a_run_is_refused(self):
        document = example()
        document["cases"]["terminal_report"]["run_id"] = "sigterm_drain"
        with self.assertRaisesRegex(ValueError, "fresh run"):
            receipts.validate(document, FIXTURE, FAILURES)
