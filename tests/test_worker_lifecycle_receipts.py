import contextlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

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

    def test_provisional_release_preserves_the_only_application_attempt(self):
        case = receipts.PROVISIONAL
        document = example()
        row = document["cases"]["shutdown_deregistration"]
        document["cases"] = {case: row}
        row.pop("retry")
        row["replacement_attempt"]["number"] = 1
        row["release"] = {"attempt_id": "first", "owner": "original", "outcome": "released"}
        row["timeline_ms"] = dict(claim=1, sigterm=10, drain_started=11, reply_released=12,
                                  release_acknowledged=20, exit=30, replacement_started=40, outcome_recorded=50)
        row.update(max_attempts=1, activity_starts=1, scheduled_retries=0, exit_status=0)
        receipts.validate(document, FIXTURE, FAILURES, {case})

        for target, key, value, error in (
            (row["original_attempt"], "callbacks", 1, "original callback"),
            (row["replacement_attempt"], "number", 2, "attempt one"),
            (row["replacement_attempt"], "owner", "original", "distinct delivery"),
            (row["release"], "attempt_id", "second", "release acknowledgement"),
            (row["timeline_ms"], "release_acknowledged", 31, "out of order"),
            (row["terminal_outcomes"][0], "run_id", "different", "run identity"),
            (row, "activity_starts", 2, "wrong activity_starts"),
            (row, "scheduled_retries", 1, "wrong scheduled_retries"),
        ):
            with self.subTest(key=key), patch.dict(target, {key: value}), self.assertRaisesRegex(ValueError, error):
                receipts.validate(document, FIXTURE, FAILURES, {case})

    def provisional_expiry(self):
        document = example()
        row = document["cases"]["shutdown_expiry"]
        row.pop("retry")
        row["replacement_attempt"]["number"] = 1
        row["timeline_ms"] = dict(claim=1, process_stopped=10, replacement_started=11, outcome_recorded=10050)
        row.update(max_attempts=1, activity_starts=1, scheduled_retries=0)
        return document, row

    def test_unadmitted_expiry_preserves_the_only_application_attempt(self):
        case = receipts.PROVISIONAL_EXPIRY
        document, row = self.provisional_expiry()
        document["cases"] = {case: row}
        receipts.validate(document, FIXTURE, FAILURES, {case})

        for target, key, value, error in (
            (row["original_attempt"], "callbacks", 1, "entered the original callback"),
            (row["replacement_attempt"], "number", 2, "attempt one"),
            (row["replacement_attempt"], "callbacks", 2, "attempt one"),
            (row["replacement_attempt"], "owner", "original", "distinct delivery"),
            (row["terminal_outcomes"][0], "attempt_id", "first", "outcome changed attempt"),
            (row["terminal_outcomes"][0], "kind", "failed", "wrong durable terminal outcome"),
            (row["timeline_ms"], "replacement_started", 5, "out of order"),
            (row["timeline_ms"], "outcome_recorded", 2, "out of order"),
            (row, "max_attempts", 2, "single application attempt"),
            (row, "activity_starts", 2, "wrong activity_starts"),
            (row, "scheduled_retries", 1, "wrong scheduled_retries"),
            (row, "retry", {"attempt_id": "first", "activity_id": "synthetic", "reason": "lease_expired"},
             "neither released nor retried"),
            (row, "release", {"attempt_id": "first", "owner": "original", "outcome": "released"},
             "neither released nor retried"),
        ):
            with self.subTest(key=key), patch.dict(target, {key: value}), self.assertRaisesRegex(ValueError, error):
                receipts.validate(document, FIXTURE, FAILURES, {case})

    def test_provisional_matrix_replaces_both_v1_delivery_cells(self):
        self.assertEqual(len(receipts.PROVISIONAL_CASES), len(receipts.CASES))
        self.assertEqual(receipts.CASES - receipts.PROVISIONAL_CASES, {"shutdown_deregistration", "shutdown_expiry"})
        document, expiry = self.provisional_expiry()
        cases = document["cases"]
        release = cases.pop("shutdown_deregistration")
        release.pop("retry")
        release["replacement_attempt"]["number"] = 1
        release["release"] = {"attempt_id": "first", "owner": "original", "outcome": "released"}
        release["timeline_ms"] = dict(claim=1, sigterm=10, drain_started=11, reply_released=12,
                                      release_acknowledged=20, exit=30, replacement_started=40, outcome_recorded=50)
        release.update(max_attempts=1, activity_starts=1, scheduled_retries=0, exit_status=0)
        cases[receipts.PROVISIONAL] = release
        cases[receipts.PROVISIONAL_EXPIRY] = cases.pop("shutdown_expiry")
        receipts.validate(document, FIXTURE, FAILURES, receipts.PROVISIONAL_CASES)
        with self.assertRaisesRegex(ValueError, "missing or unexpected"):
            receipts.validate(document, FIXTURE, FAILURES)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "receipt.json"
            path.write_text(json.dumps(document))
            stdout = io.StringIO()
            with patch("sys.argv", ["check_receipts.py", str(path), "--provisional-matrix"]), \
                    contextlib.redirect_stdout(stdout):
                receipts.main()
            self.assertEqual(stdout.getvalue().strip(), "Passed 7 worker lifecycle cases")

    def test_wrong_observations_are_refused(self):
        changes = (
            ("sigterm_drain", lambda row: row.update(exit_status=1), "wrong exit_status"),
            ("sigterm_drain", lambda row: row["timeline_ms"].update(callback_started=1.0), "integer milliseconds"),
            ("sigterm_drain", lambda row: row["timeline_ms"].update(callback_started=-1), "integer milliseconds"),
            ("sigterm_drain", lambda row: row.update(run_id=""), "missing run or activity"),
            ("sigterm_drain", lambda row: row.update(activity_id=""), "missing run or activity"),
            ("sigterm_drain", lambda row: row["original_attempt"].update(id=""), "missing original attempt fence"),
            ("sigterm_drain", lambda row: row["original_attempt"].update(owner=""), "missing original attempt fence"),
            ("sigterm_drain", lambda row: row["original_attempt"].update(number=2), "expected original attempt one"),
            ("sigterm_drain", lambda row: row["original_attempt"].update(callbacks=True), "expected one original callback"),
            ("sigterm_drain", lambda row: row["original_attempt"].update(callbacks=0), "expected one original callback"),
            ("terminal_report", lambda row: row["terminal_outcomes"][0].update(kind="cancelled"), "wrong durable terminal outcome"),
            ("terminal_report", lambda row: row["terminal_outcomes"][0].update(kind="completed"), "wrong durable terminal outcome"),
            ("terminal_report", lambda row: row["terminal_outcomes"][0].update(activity_id="other"), "outcome changed activity"),
            ("terminal_report", lambda row: row["terminal_outcomes"][0].update(attempt_id="other"), "outcome changed attempt"),
            ("terminal_report", lambda row: row["terminal_outcomes"][0].update(exception_type="other"), "recorded failure changed exception_type"),
            ("terminal_report", lambda row: row["terminal_outcomes"][0].update(non_retryable=False), "recorded failure changed non_retryable"),
            ("terminal_report", lambda row: row["retry_policy"].update(max_attempts=1), "wrong terminal retry policy"),
            ("cancellation_latency", lambda row: row["budget_ms"].pop("callback_cleanup_timeout_ms"), "invalid cancellation budget"),
            ("cancellation_latency", lambda row: row["budget_ms"].update(extra=0), "invalid cancellation budget"),
            ("cancellation_latency", lambda row: row["budget_ms"].update(callback_cleanup_timeout_ms=0.1), "invalid cancellation budget"),
            ("shutdown_deregistration", lambda row: row["retry"].update(activity_id="other"), "retry changed activity"),
            ("shutdown_deregistration", lambda row: row["retry"].update(attempt_id="other"), "retry changed original attempt"),
            ("fenced_worker_release", lambda row: row["original_attempt"].update(callbacks=0), "release did not follow a running original callback"),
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
        for target, field, value, error in (
            ("sdk", "sha256", "latest", "SHA-256"),
            ("sdk", "name", "", "missing artifact identity"),
            ("runtime", "version", None, "missing artifact identity"),
        ):
            with self.subTest(target=target, field=field), self.assertRaisesRegex(ValueError, error):
                document = example()
                document[target][field] = value
                receipts.validate(document, FIXTURE, FAILURES)

    def test_schema_version_is_required(self):
        document = example()
        document["schema"] = "other/v1"
        with self.assertRaisesRegex(ValueError, "unknown lifecycle receipt schema"):
            receipts.validate(document, FIXTURE, FAILURES)

    def test_reusing_a_run_is_refused(self):
        document = example()
        document["cases"]["terminal_report"]["run_id"] = "sigterm_drain"
        with self.assertRaisesRegex(ValueError, "fresh run"):
            receipts.validate(document, FIXTURE, FAILURES)

    def test_cli_normalizes_failures_and_identifies_the_case(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "receipt.json"
            args = ["check_receipts.py", str(path), "--case", "terminal_report"]
            document = example()
            terminal = document["cases"]["terminal_report"]
            document["cases"] = {"terminal_report": terminal}
            path.write_text(json.dumps(document))
            stdout = io.StringIO()
            with patch("sys.argv", args), contextlib.redirect_stdout(stdout):
                receipts.main()
            self.assertEqual(stdout.getvalue().strip(), "Passed 1 worker lifecycle cases")

            terminal["terminal_outcomes"].append(terminal["terminal_outcomes"][0])
            path.write_text(json.dumps(document))
            stderr = io.StringIO()
            with patch("sys.argv", args), contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    receipts.main()
            self.assertEqual(raised.exception.code, 1)
            self.assertTrue(stderr.getvalue().startswith("terminal_report:"))
