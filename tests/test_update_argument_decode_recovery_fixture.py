from __future__ import annotations

import unittest

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from tests.test_activity_result_decode_recovery_fixture import GOLDEN, PAYLOADS, read_document

FIXTURE = PAYLOADS / "update-argument-decode-recovery-v1.json"


class UpdateArgumentDecodeRecoveryFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = read_document(FIXTURE.with_suffix(".schema.json"))
        Draft202012Validator.check_schema(schema)
        cls.validator = Draft202012Validator(schema)
        cls.golden_cases = {case["name"]: case for case in read_document(GOLDEN)["cases"]}

    def validate_fixture(self, fixture):
        self.validator.validate(fixture)
        expected = fixture["expected"]
        given = fixture["input"]
        recovery = expected["recovery"]
        for name in ("committed_history", "missing_handler"):
            fault = expected[name]
            sequence = fault["failure"]["sequence"]
            if type(sequence) is not int:
                raise ValueError("workflow-task failure sequence must be an integer JSON number")
            if recovery["history"][sequence - 1] != fault["event"]:
                raise ValueError("fault must identify the committed update's argument event")
        source = self.golden_cases.get(given["argument_golden_case"])
        result = self.golden_cases.get(recovery["result_field_golden_case"])
        if source is None or result is None:
            raise ValueError("unknown Avro golden case")
        if source["kind"] != given["compatible_field_kind"] or source["kind"] == given["incompatible_field_kind"]:
            raise ValueError("golden frame must distinguish the two update receiver bindings")
        if result["wire_base64"] != source["wire_base64"]:
            raise ValueError("recovered field must have the original Avro frame")

    def test_canonical_fixture(self):
        self.validate_fixture(read_document(FIXTURE))

    def test_refuses_different_failure_or_recovery_contracts(self):
        controls = (
            lambda doc: doc["expected"]["claimed_input"].update(command="fail_workflow"),
            lambda doc: doc["expected"]["claimed_input"].update(exception_type="payload_type_mismatch"),
            lambda doc: doc["expected"]["claimed_input"].update(message_policy="decoder_diagnostic"),
            lambda doc: doc["expected"]["claimed_input"].update(workflow_task_faults=1),
            lambda doc: doc["expected"]["committed_history"]["failure"].update(sequence=4),
            lambda doc: doc["expected"]["committed_history"]["failure"].update(reason="recorded_command_detail_mismatch"),
            lambda doc: doc["expected"]["committed_history"].update(update_commands=1),
            lambda doc: doc["expected"]["missing_handler"]["failure"].update(reason="recorded_command_detail_mismatch"),
            lambda doc: doc["expected"]["missing_handler"].update(run_open=False),
            lambda doc: doc["expected"]["recovery"].update(same_run=False),
            lambda doc: doc["expected"]["recovery"]["history"].insert(8, "UpdateApplied"),
        )
        for index, mutate in enumerate(controls):
            fixture = read_document(FIXTURE)
            mutate(fixture)
            with self.subTest(index=index), self.assertRaises(ValidationError):
                self.validate_fixture(fixture)

    def test_golden_references_require_the_same_distinguishable_value(self):
        for error, argument, result in (
            ("unknown Avro", "absent", "long_max"),
            ("unknown Avro", "long_max", "absent"),
            ("distinguish", "map_keys_0_1", "map_keys_0_1"),
            ("original Avro frame", "long_max", "long_min"),
        ):
            fixture = read_document(FIXTURE)
            fixture["input"]["argument_golden_case"] = argument
            fixture["expected"]["recovery"]["result_field_golden_case"] = result
            with self.subTest(argument=argument, result=result), self.assertRaisesRegex(ValueError, error):
                self.validate_fixture(fixture)

    def test_failure_sequences_use_the_native_integer_representation(self):
        for name in ("committed_history", "missing_handler"):
            fixture = read_document(FIXTURE)
            fixture["expected"][name]["failure"]["sequence"] = 7.0
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "integer JSON number"):
                self.validate_fixture(fixture)
