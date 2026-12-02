from __future__ import annotations

import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from tests.test_failure_envelope_fixtures import unique_keys

ROOT = Path(__file__).resolve().parents[1]
PAYLOADS = ROOT / "conformance" / "payloads"
FIXTURE = PAYLOADS / "activity-result-decode-recovery-v1.json"
GOLDEN = ROOT / "tests" / "fixtures" / "avro-value-v1" / "avro-value-v1-golden.json"


def read_document(path: Path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)


class ActivityResultDecodeRecoveryFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = read_document(FIXTURE.with_suffix(".schema.json"))
        Draft202012Validator.check_schema(schema)
        cls.validator = Draft202012Validator(schema)
        cls.golden_cases = {case["name"]: case for case in read_document(GOLDEN)["cases"]}

    def validate_fixture(self, fixture):
        self.validator.validate(fixture)
        if type(fixture["expected"]["fault"]["failure"]["sequence"]) is not int:
            raise ValueError("workflow-task failure sequence must be an integer JSON number")
        given = fixture["input"]
        recovered = fixture["expected"]["recovery"]
        source = self.golden_cases.get(given["activity_result_golden_case"])
        result = self.golden_cases.get(recovered["result_golden_case"])
        if source is None or result is None:
            raise ValueError("unknown Avro golden case")
        if source["kind"] != given["compatible_result_kind"] or source["kind"] == given["incompatible_result_kind"]:
            raise ValueError("golden frame does not distinguish compatible and incompatible binding kinds")
        if result["wire_base64"] != source["wire_base64"]:
            raise ValueError("recovered Avro result differs from the original frame")

    def test_canonical_fixture(self):
        self.validate_fixture(read_document(FIXTURE))

    def test_wrong_fault_scope_and_recovery_history_are_refused(self):
        controls = (
            lambda doc: doc["expected"]["fault"].update(scope="workflow_run"),
            lambda doc: doc["expected"]["fault"]["failure"].update(sequence=4),
            lambda doc: doc["expected"]["fault"]["failure"].update(sequence="5"),
            lambda doc: doc["expected"]["fault"]["failure"].update(reason="unsupported_value_type"),
            lambda doc: doc["expected"]["fault"]["failure"].pop("reason"),
            lambda doc: doc["expected"]["fault"].update(run_status="failed"),
            lambda doc: doc["expected"]["recovery"].update(same_run=False),
            lambda doc: doc["expected"]["recovery"].update(activity_invocations=2),
            lambda doc: doc["expected"]["recovery"]["history"].insert(5, "ActivityScheduled"),
            lambda doc: doc["expected"]["recovery"]["history"].__setitem__(-1, "WorkflowFailed"),
        )
        for index, mutate in enumerate(controls):
            fixture = read_document(FIXTURE)
            mutate(fixture)
            with self.subTest(index=index), self.assertRaises(ValidationError):
                self.validate_fixture(fixture)

    def test_golden_references_preserve_the_type_and_bytes(self):
        controls = (
            ("unknown Avro golden case", "absent", "map_keys_0_1"),
            ("unknown Avro golden case", "map_keys_0_1", "absent"),
            ("does not distinguish", "long_7", "long_7"),
            ("differs from the original frame", "map_keys_0_1", "nested"),
        )
        for expected, source, result in controls:
            fixture = read_document(FIXTURE)
            fixture["input"]["activity_result_golden_case"] = source
            fixture["expected"]["recovery"]["result_golden_case"] = result
            with self.subTest(source=source, result=result), self.assertRaisesRegex(ValueError, expected):
                self.validate_fixture(fixture)

    def test_failure_sequence_uses_the_native_integer_representation(self):
        fixture = read_document(FIXTURE)
        fixture["expected"]["fault"]["failure"]["sequence"] = 5.0
        with self.assertRaisesRegex(ValueError, "integer JSON number"):
            self.validate_fixture(fixture)
