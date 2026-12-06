from __future__ import annotations

import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

FIXTURES = Path(__file__).resolve().parents[1] / "conformance" / "failures"
# Workflow's pinned Avro golden vectors are linked in the fixture README.
GOLDEN_DETAILS = {"long_7": "wwHioz3/VYAiNwQO"}
REQUIRED_RUNTIME_CASES = {
    ("ActivityCancelled", None),
    ("ActivityTimedOut", "schedule_to_start"),
    ("ActivityTimedOut", "start_to_close"),
    ("ActivityTimedOut", "schedule_to_close"),
    ("ActivityTimedOut", "heartbeat"),
    ("WorkflowCancelled", None),
    ("WorkflowTimedOut", "execution_timeout"),
    ("WorkflowTimedOut", "run_timeout"),
}


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def load_document(name):
    path = FIXTURES / name
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)


def load_fixture():
    return load_document("failure-envelope-v1.json")


def validate_semantics(fixture):
    applications = fixture["application_cases"]
    runtime = fixture["runtime_cases"]
    shutdown = fixture["shutdown_cases"]
    case_ids = [case["id"] for case in applications + runtime + shutdown]
    if len(case_ids) != len(set(case_ids)):
        raise ValueError("duplicate case ID")

    application_ids = {case["id"] for case in applications}
    for case in shutdown:
        if case["application_case"] not in application_ids:
            raise ValueError("unknown shutdown application case")

    nested_retry_flags = set()
    for case in applications:
        given = case["input"]
        expected = case["expected"]
        wrappers = given.get("classified_wrappers", [])
        outer_non_retryable = any(wrapper["non_retryable"] for wrapper in wrappers)
        if wrappers:
            nested_retry_flags.add((given["non_retryable"], outer_non_retryable))
        if any(given[field] != expected[field] for field in ("exception_type", "message")) or (
            expected["non_retryable"] != (given["non_retryable"] or outer_non_retryable)
        ):
            raise ValueError("expected application classification differs from input and wrappers")
        for wrapper in wrappers:
            golden_name = wrapper["details_golden_case"]
            if golden_name is not None and golden_name not in GOLDEN_DETAILS:
                raise ValueError("unknown Avro golden case in classified wrapper")

        golden_name = given["details_golden_case"]
        details = None
        if golden_name is not None:
            if golden_name not in GOLDEN_DETAILS:
                raise ValueError("unknown Avro golden case")
            details = {"codec": "avro", "blob": GOLDEN_DETAILS[golden_name]}
        if expected["details"] != details:
            raise ValueError("expected details differ from the referenced Avro golden frame")

    if not any(
        case["input"]["wrappers"]
        and case["input"]["non_retryable"]
        and not case["input"].get("classified_wrappers")
        for case in applications
    ):
        raise ValueError("missing wrapped non-retryable case")
    if not {(False, True), (True, False)} <= nested_retry_flags:
        raise ValueError("missing nested retry-flag cases")

    outcomes = {
        (case["history"]["event_type"], case["history"]["payload"].get("timeout_kind"))
        for case in runtime
    }
    if outcomes != REQUIRED_RUNTIME_CASES:
        raise ValueError("missing required runtime outcome")


class FailureEnvelopeFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = load_document("failure-envelope-v1.schema.json")
        Draft202012Validator.check_schema(schema)
        cls.validator = Draft202012Validator(schema)

    def test_canonical_fixture(self):
        fixture = load_fixture()
        self.validator.validate(fixture)
        validate_semantics(fixture)

    def test_portable_activity_causes_fixture(self):
        fixture = load_document("activity-failure-causes-v1.json")
        self.assertEqual(fixture["fixture_schema"], "durable-workflow.activity-failure-causes-fixture/v1")
        base = next(
            case for case in load_fixture()["application_cases"]
            if case["id"] == fixture["application_case"]
        )
        self.assertEqual(base["expected"]["details"], {"codec": "avro", "blob": GOLDEN_DETAILS["long_7"]})
        causes = fixture["causes"]
        self.assertEqual([cause["type"] for cause in causes], ["ledger.storage_busy", "ledger.connection_reset"])
        self.assertEqual([set(cause) for cause in causes], [{"type", "message"}] * 2)
        self.assertEqual(fixture["nested_type_in_retry_policy"], causes[0]["type"])
        self.assertNotEqual(fixture["nested_type_in_retry_policy"], base["expected"]["exception_type"])
        encoded = json.dumps(causes, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertEqual(len(encoded), fixture["encoded_causes_bytes"])
        self.assertEqual(
            fixture["attempts"],
            [
                {"report_non_retryable": False, "expected_event": "ActivityRetryScheduled"},
                {"report_non_retryable": True, "expected_event": "ActivityFailed"},
            ],
        )

    def test_duplicate_json_keys_are_refused(self):
        with self.assertRaisesRegex(ValueError, "duplicate JSON key 'type'"):
            json.loads('{"classification":{"type":"object","type":"object"}}', object_pairs_hook=unique_keys)

    def test_invalid_runtime_outcomes_are_refused_by_schema(self):
        invalid_cases = [
            ("activity_schedule_to_start", {}, None),
            (
                "activity_schedule_to_start",
                {"timeout_kind": "execution_timeout"},
                {"outcome": "timed_out", "timeout_kind": "execution_timeout"},
            ),
            ("activity_schedule_to_start", None, {"outcome": "cancelled", "timeout_kind": None}),
            ("activity_schedule_to_start", None, {"outcome": "timed_out", "timeout_kind": "start_to_close"}),
            ("activity_cancelled", {"timeout_kind": "heartbeat"}, None),
            (
                "workflow_execution_timeout",
                {"timeout_kind": "heartbeat"},
                {"outcome": "timed_out", "timeout_kind": "heartbeat"},
            ),
        ]
        for case_id, payload, expected in invalid_cases:
            fixture = load_fixture()
            case = next(case for case in fixture["runtime_cases"] if case["id"] == case_id)
            if payload is not None:
                case["history"]["payload"] = payload
            if expected is not None:
                case["expected"] = expected
            with self.subTest(case=case), self.assertRaises(ValidationError):
                self.validator.validate(fixture)

    def test_nested_wrapper_must_be_a_classified_object(self):
        fixture = load_fixture()
        case = next(case for case in fixture["application_cases"] if case["id"] == "outer_classification_stops_retry")
        case["input"]["classified_wrappers"] = ["unclassified wrapper text"]
        with self.assertRaises(ValidationError):
            self.validator.validate(fixture)

    def test_nested_failure_expectations_are_checked(self):
        controls = (
            ("outer_classification_stops_retry", {"non_retryable": False}, "classification differs"),
            ("retryable_outer_classification_keeps_inner_stop", {"non_retryable": False}, "classification differs"),
            (
                "outer_classification_stops_retry",
                {"exception_type": "billing.outcome_final"},
                "classification differs",
            ),
            (
                "outer_classification_stops_retry",
                {"details": {"codec": "avro", "blob": GOLDEN_DETAILS["long_7"]}},
                "referenced Avro golden frame",
            ),
        )
        for case_id, fields, error in controls:
            fixture = load_fixture()
            case = next(case for case in fixture["application_cases"] if case["id"] == case_id)
            case["expected"].update(fields)
            with self.subTest(case_id=case_id, fields=fields):
                self.validator.validate(fixture)
                with self.assertRaisesRegex(ValueError, error):
                    validate_semantics(fixture)

    def test_invalid_references_and_inventory_are_refused(self):
        controls = (
            (
                "unknown shutdown application case",
                lambda doc: doc["shutdown_cases"][0].update(application_case="absent"),
            ),
            ("duplicate case ID", lambda doc: doc["application_cases"].append(doc["application_cases"][0])),
            (
                "unknown Avro golden case",
                lambda doc: doc["application_cases"][0]["input"].update(details_golden_case="absent"),
            ),
            (
                "referenced Avro golden frame",
                lambda doc: doc["application_cases"][0]["expected"]["details"].update(blob="AAAA"),
            ),
            ("missing required runtime outcome", lambda doc: doc["runtime_cases"].pop()),
            (
                "missing wrapped non-retryable case",
                lambda doc: doc["application_cases"][1]["input"].update(wrappers=[]),
            ),
            (
                "classification differs",
                lambda doc: doc["application_cases"][1]["expected"].update(non_retryable=False),
            ),
        )
        for error, mutate in controls:
            fixture = load_fixture()
            mutate(fixture)
            with self.subTest(error=error):
                self.validator.validate(fixture)
                with self.assertRaisesRegex(ValueError, error):
                    validate_semantics(fixture)


if __name__ == "__main__":
    unittest.main()
