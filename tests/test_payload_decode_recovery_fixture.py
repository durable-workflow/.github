from __future__ import annotations

import base64
from hashlib import sha256
import io
import json
from pathlib import Path
import unittest

import avro.io
import avro.schema
from jsonschema import Draft202012Validator, ValidationError

from tests.test_failure_envelope_fixtures import unique_keys


ROOT = Path(__file__).resolve().parents[1]
PAYLOADS = ROOT / "conformance" / "payloads"
FIXTURE = PAYLOADS / "payload-decode-recovery-v1.json"
GOLDEN = ROOT / "tests" / "fixtures" / "avro-value-v1"

EVENTS = {
    "activity_result": ("activity_result", "ActivityCompleted", 5),
    "signal_input": ("signal_input", "SignalReceived", 4),
    "update_input": ("committed_update_input", "UpdateAccepted", 7),
    "child_result": ("child_workflow_result", "ChildRunCompleted", 5),
    "external_payload": ("external_payload_integrity", "ActivityCompleted", 5),
}


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)


class PayloadDecodeRecoveryFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = read_json(FIXTURE.with_suffix(".schema.json"))
        Draft202012Validator.check_schema(schema)
        cls.validator = Draft202012Validator(schema)
        source = read_json(GOLDEN / "avro-value-v1-golden.json")
        cls.golden = {case["name"]: case for case in source["cases"]}
        cls.prefix = bytes.fromhex(source["magic_hex"] + source["fingerprint"])
        value_schema = avro.schema.parse(
            (GOLDEN / "durable_workflow.protocol.Value.v1.avsc").read_text(encoding="utf-8")
        )
        cls.reader = avro.io.DatumReader(value_schema)

    def decode_frame(self, frame):
        raw = base64.b64decode(frame, validate=True)
        if not raw.startswith(self.prefix):
            raise ValueError("unexpected Avro single-object prefix")
        source = io.BytesIO(raw[len(self.prefix):])
        datum = self.reader.read(avro.io.BinaryDecoder(source))
        if source.read(1):
            raise ValueError("trailing Avro payload bytes")
        return datum

    def validate_external(self, case, payload):
        reference = payload["external_storage"]
        before = case["external_object"]["before_repair"]
        after = case["external_object"]["after_repair"]
        if len(before.encode()) != reference["size_bytes"] or len(after.encode()) != reference["size_bytes"]:
            raise ValueError("external control must isolate a SHA-256 mismatch at the original size")
        if sha256(before.encode()).hexdigest() == reference["sha256"]:
            raise ValueError("corrupt object unexpectedly matches the history reference")
        if sha256(after.encode()).hexdigest() != reference["sha256"]:
            raise ValueError("restored object does not match the original history reference")
        if self.decode_frame(before) == self.decode_frame(after):
            raise ValueError("external control must change the value while preserving Avro framing")
        if after != case["repair"]["recovered_payload"]["blob"]:
            raise ValueError("restored object differs from the expected recovered value")

    def validate_fixture(self, fixture):
        self.validator.validate(fixture)
        cases = fixture["cases"]
        if {case["id"] for case in cases} != set(EVENTS):
            raise ValueError("the corpus must contain each of the five fault boundaries")
        for case in cases:
            history = case["history"]
            fault = case["expected_fault"]
            repair = case["repair"]
            sequence = fault["failure"]["sequence"]
            recorded = case["fault_checkpoint_sequence"]
            if type(sequence) is not int or sequence < 1 or sequence > recorded:
                raise ValueError("the failure must point to a native integer sequence in the recorded prefix")
            if [event["sequence"] for event in history] != list(range(1, len(history) + 1)):
                raise ValueError("history sequence must be contiguous")
            if (case["boundary"], fault["event_type"], sequence) != EVENTS[case["id"]]:
                raise ValueError("failure is bound to the wrong history boundary")
            affected = history[sequence - 1]
            if affected["type"] != fault["event_type"] or [event for event in history if "payload" in event] != [affected]:
                raise ValueError("failure sequence must name the event carrying the payload")
            types = [event["type"] for event in history]
            if repair["preserve_history_through"] != recorded or recorded >= len(types):
                raise ValueError("repair must preserve the entire recorded prefix")
            if types[-1] != "WorkflowCompleted" or types.count("WorkflowCompleted") != 1:
                raise ValueError("history must end with exactly one successful completion")

            payload = affected["payload"]
            recovered = repair["recovered_payload"]
            golden = self.golden[recovered["golden_case"]]
            if recovered["blob"] != golden["wire_base64"]:
                raise ValueError("recovered bytes differ from the pinned Avro value")
            if case["id"] == "external_payload":
                if repair["action"] != "restore_external_payload" or fault["codec_error"] != "external_payload_sha256_mismatch":
                    raise ValueError("external control must repair storage after a digest failure")
                self.validate_external(case, payload)
            else:
                binding = case["binding"]
                if repair["action"] != "compatible_worker" or fault["codec_error"] != "unsupported_value_type":
                    raise ValueError("inline control must recover with the compatible payload binding")
                if payload != recovered or golden["kind"] != binding["compatible_kind"] or golden["kind"] == binding["incompatible_kind"]:
                    raise ValueError("inline recovery must preserve the original incompatible Avro value")
            if "source_fixture" in case:
                original = read_json(PAYLOADS / case["source_fixture"])
                if types != original["expected"]["recovery"]["history"]:
                    raise ValueError("the suite changed an existing fixture's history inventory")

    def test_all_boundaries_and_repair(self):
        self.validate_fixture(read_json(FIXTURE))

    def test_refuse_unsafe_fault_and_recovery_claims(self):
        mutations = (
            lambda doc: doc["cases"][0]["expected_fault"].update(run_open=False),
            lambda doc: doc["cases"][1]["expected_fault"]["failure"].update(sequence=3),
            lambda doc: doc["cases"][2]["expected_fault"]["failure"].update(sequence=7.0),
            lambda doc: doc["cases"][3]["repair"].update(preserve_history_through=4),
            lambda doc: doc["cases"][4]["external_object"].update(before_repair=doc["cases"][4]["external_object"]["after_repair"]),
            lambda doc: doc["cases"][4]["external_object"].update(after_repair=doc["cases"][4]["external_object"]["before_repair"]),
            lambda doc: doc["repeated_faults"].update(reject_stale_attempt=False),
        )
        for index, mutate in enumerate(mutations):
            document = read_json(FIXTURE)
            mutate(document)
            with self.subTest(index=index), self.assertRaises((ValidationError, ValueError)):
                self.validate_fixture(document)
