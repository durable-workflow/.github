from __future__ import annotations

import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

ROOT = Path(__file__).resolve().parents[1] / "conformance"


def read_json(path: str):
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def check_failure_reference(fixture, failures):
    reference = fixture["terminal_report"]["shutdown_case"]
    shutdown_cases = {case["id"]: case for case in failures["shutdown_cases"]}
    if reference not in shutdown_cases:
        raise ValueError("unknown failure shutdown case")

    application_id = shutdown_cases[reference]["application_case"]
    cases = {case["id"]: case for case in failures["application_cases"]}
    if application_id not in cases:
        raise ValueError("unknown application failure case")
    failure = cases[application_id]
    if not failure["input"]["wrappers"] or not failure["expected"]["non_retryable"]:
        raise ValueError("shutdown case must preserve a wrapped non-retryable failure")


class WorkerLifecycleFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = read_json("lifecycle/worker-lifecycle-v1.schema.json")
        Draft202012Validator.check_schema(schema)
        cls.validator = Draft202012Validator(schema)

    def test_canonical_cases(self):
        fixture = read_json("lifecycle/worker-lifecycle-v1.json")
        self.validator.validate(fixture)
        check_failure_reference(fixture, read_json("failures/failure-envelope-v1.json"))

    def test_lifecycle_outcome_mutations_are_refused(self):
        mutations = (
            lambda doc: doc["sigterm_drain"].update(exit_limit_ms=30001),
            lambda doc: doc["sigterm_drain"]["expected"].update(new_polls_after_drain_starts=1),
            lambda doc: doc["shutdown_delivery"].update(max_attempts=1),
            lambda doc: doc["shutdown_delivery"]["expected"].update(deregistration_retry_reason="worker_lost"),
            lambda doc: doc["worker_lease_loss"]["expected"].update(stale_report="accepted"),
            lambda doc: doc["terminal_report"]["expected"].update(scheduled_retries=1),
            lambda doc: doc["terminal_report"]["retry_policy"].update(max_attempts=1),
            lambda doc: doc["terminal_report"]["retry_policy"]["non_retryable_error_types"].append("ledger.period_closed"),
            lambda doc: doc["cancellation_latency"]["expected_observation"].update(can_continue=True),
            lambda doc: doc["cancellation_latency"]["callback_stop_budget"].remove("callback_cleanup_timeout_ms"),
        )
        for index, mutate in enumerate(mutations):
            fixture = read_json("lifecycle/worker-lifecycle-v1.json")
            mutate(fixture)
            with self.subTest(index=index), self.assertRaises(ValidationError):
                self.validator.validate(fixture)

    def test_failure_reference_must_resolve_to_wrapped_non_retryable_failure(self):
        fixture = read_json("lifecycle/worker-lifecycle-v1.json")
        failures = read_json("failures/failure-envelope-v1.json")
        fixture["terminal_report"]["shutdown_case"] = "absent"
        with self.assertRaisesRegex(ValueError, "unknown failure shutdown case"):
            check_failure_reference(fixture, failures)

        fixture = read_json("lifecycle/worker-lifecycle-v1.json")
        failures["shutdown_cases"][0]["application_case"] = failures["application_cases"][0]["id"]
        with self.assertRaisesRegex(ValueError, "wrapped non-retryable"):
            check_failure_reference(fixture, failures)


if __name__ == "__main__":
    unittest.main()
