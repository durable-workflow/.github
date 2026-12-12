from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("failure_causes", ROOT / "conformance/failures/causes/run.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
FIXTURE = runner.load_fixture()


def exception(non_retryable):
    return {"type": "ledger.limit_exceeded", "message": "The ledger limit was exceeded", "code": 0,
            "non_retryable": non_retryable, "details": dict(runner.DETAILS),
            "details_payload_codec": "avro", "causes": deepcopy(FIXTURE["causes"])}


def envelope():
    retry = {"retry_after_attempt": 1, "exception": exception(False),
             "retry_policy": {"non_retryable_error_types": ["ledger.storage_busy"]},
             "activity": {"exception": {"type": "ledger.limit_exceeded"}}}
    failure = {"attempt_number": 2, "non_retryable": True, "exception": exception(True), "activity": {}}
    return {
        "schema": runner.ENVELOPE_SCHEMA, "schema_version": 1,
        "integrity": {"checksum": "0" * 64},
        "replay_body": {"workflow": {"run_id": "run"}, "exported_at": "now", "history_events": [
            {"type": "ActivityScheduled", "payload": {}},
            {"type": "ActivityRetryScheduled", "payload": retry},
            {"event_type": "ActivityFailed", "payload": failure},
            {"type": "WorkflowCompleted", "payload": {}},
        ]},
    }


class FailureCausesPairwiseTest(unittest.TestCase):
    def test_fixture_measures_its_encoded_bytes(self):
        self.assertEqual(runner.encoded_bytes(FIXTURE["causes"]), 173)

    def test_accepts_the_retained_retry_and_terminal_events(self):
        body = runner.check_envelope(envelope(), "run", FIXTURE)
        self.assertEqual(body["workflow"]["run_id"], "run")

    def test_absent_retry_flag_means_retryable(self):
        document = envelope()
        del document["replay_body"]["history_events"][1]["payload"]["exception"]["non_retryable"]
        runner.check_envelope(document, "run", FIXTURE)

    def test_rejects_changed_envelopes_and_events(self):
        def events(document):
            return document["replay_body"]["history_events"]

        changes = (
            (lambda d: d.update(extra=True), "four-member"),
            (lambda d: d.update(schema_version=2), "envelope revision"),
            (lambda d: d["replay_body"]["workflow"].update(run_id="other"), "run identity"),
            (lambda d: events(d).pop(1), "one ActivityRetryScheduled"),
            (lambda d: events(d).append(deepcopy(events(d)[2])), "one ActivityFailed"),
            (lambda d: events(d)[1]["payload"]["exception"]["causes"].reverse(), "ActivityRetryScheduled causes"),
            (lambda d: events(d)[2]["payload"]["exception"]["causes"].pop(), "ActivityFailed causes"),
            (lambda d: events(d)[2]["payload"]["exception"].pop("causes"), "ActivityFailed causes"),
            (lambda d: events(d)[1]["payload"]["exception"].update(non_retryable=True), "ActivityRetryScheduled flag"),
            (lambda d: events(d)[2]["payload"]["exception"].update(type="ledger.storage_busy"), "outer exception"),
            (lambda d: events(d)[2]["payload"]["exception"]["details"].update(blob="AA=="), "Avro details"),
            (lambda d: events(d)[2]["payload"].update(attempt_number=3), "terminal attempt"),
            (lambda d: events(d)[1]["payload"]["retry_policy"].update(non_retryable_error_types=[]), "retry policy"),
            (lambda d: events(d)[1]["payload"]["activity"]["exception"].update(causes=[]), "snapshot copied"),
        )
        for change, message in changes:
            with self.subTest(message=message):
                document = envelope()
                change(document)
                with self.assertRaisesRegex(RuntimeError, message):
                    runner.check_envelope(document, "run", FIXTURE)

    def test_export_bodies_compare_without_export_time(self):
        first = envelope()["replay_body"]
        second = {**deepcopy(first), "exported_at": "later"}
        self.assertEqual(runner.without_export_time(first), runner.without_export_time(second))

    def test_adapters_need_an_absolute_command_and_version(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "adapters.json"
            executable = str(Path(__file__).resolve())
            path.write_text(json.dumps({"php": {"argv": [executable], "version": "1"},
                                        "rust": {"argv": [executable], "version": "2"}}))
            self.assertEqual(set(runner.load_adapters(path)), {"php", "rust"})
            for adapters in (
                {"php": {"argv": [executable], "version": "1"}},
                {"php": {"argv": ["php"], "version": "1"}, "rust": {"argv": [executable], "version": "2"}},
                {"php": {"argv": [executable]}, "rust": {"argv": [executable], "version": "2"}},
                {"java": {"argv": [executable], "version": "1"}, "rust": {"argv": [executable], "version": "2"}},
            ):
                path.write_text(json.dumps(adapters))
                with self.assertRaises(ValueError):
                    runner.load_adapters(path)

    def test_receipt_requires_every_cell_and_the_full_replay_grid(self):
        adapters = {"php": {"version": "1"}, "rust": {"version": "2"}}
        pairs = [("php", "rust"), ("rust", "php")]
        receipt = {**runner.receipt_identity("image", "sha256:id", "abc", adapters, pairs), "pairs": {}}
        grid = ["php->php", "php->rust", "rust->php", "rust->rust"]
        for producer, consumer in pairs:
            receipt["pairs"][f"{producer}->{consumer}"] = {
                "caught": runner.expected_catch(FIXTURE), "export_replay": list(grid)}
        runner.validate_receipt(receipt, FIXTURE)
        for change, message in (
            (lambda r: r["pairs"].pop("php->rust"), "differ from the selection"),
            (lambda r: r["pairs"].update({"php->rust": {"error": "boom"}}), "php->rust failed"),
            (lambda r: r["pairs"]["rust->php"]["export_replay"].pop(), "replay grid"),
            (lambda r: r["pairs"]["rust->php"]["caught"]["causes"].pop(), "catch"),
        ):
            with self.subTest(message=message):
                changed = deepcopy(receipt)
                change(changed)
                with self.assertRaisesRegex(RuntimeError, message):
                    runner.validate_receipt(changed, FIXTURE)


if __name__ == "__main__":
    unittest.main()
