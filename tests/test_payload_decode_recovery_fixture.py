from __future__ import annotations

import base64
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import avro.io
import avro.schema
from jsonschema import Draft202012Validator, ValidationError

from conformance.payloads.verify_native_external_integrity import EVIDENCE_SCHEMA, main, verify_evidence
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

    def validate_codec_variant(self, payload, codec_error):
        if codec_error == "unsupported_payload_codec":
            if payload["codec"] == "avro":
                raise ValueError("the declared codec is supported")
            return

        if payload["codec"] != "avro":
            raise ValueError("an Avro framing or fingerprint fault requires the Avro codec")

        frame = payload["blob"]
        raw = base64.b64decode(frame, validate=True)
        if codec_error == "unknown_writer_fingerprint":
            if len(raw) < len(self.prefix) or not raw.startswith(self.prefix[:2]) or raw.startswith(self.prefix):
                raise ValueError("the frame must declare a different writer fingerprint")
            return

        if codec_error == "invalid_avro_payload":
            if not raw.startswith(self.prefix):
                raise ValueError("invalid Avro fixture must use the known writer fingerprint")
            try:
                self.decode_frame(frame)
            except Exception:
                return
            raise ValueError("the frame is a readable Avro Value")

        raise ValueError("an inline binding mismatch requires a binding")

    def validate_fixture(self, fixture):
        self.validator.validate(fixture)
        cases = fixture["cases"]
        ids = [case["id"] for case in cases]
        if not EVENTS.keys() <= set(ids) or len(set(ids)) != len(ids):
            raise ValueError("the corpus must contain each required fault boundary exactly once")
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
            if case["id"] in EVENTS and (case["boundary"], fault["event_type"], sequence) != EVENTS[case["id"]]:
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
            if "external_object" in case:
                if repair["action"] != "restore_external_payload" or fault["failure"]["codec_error"] != "external_payload_sha256_mismatch":
                    raise ValueError("external control must repair storage after a digest failure")
                self.validate_external(case, payload)
            elif "binding" in case:
                binding = case["binding"]
                if repair["action"] != "compatible_worker" or fault["failure"]["codec_error"] != "value_kind_mismatch":
                    raise ValueError("inline control must recover with the compatible payload binding")
                if payload != recovered or golden["kind"] != binding["compatible_kind"] or golden["kind"] == binding["incompatible_kind"]:
                    raise ValueError("inline recovery must preserve the original incompatible Avro value")
            else:
                self.validate_codec_variant(payload, fault["failure"]["codec_error"])
            if "source_fixture" in case:
                original = read_json(PAYLOADS / case["source_fixture"])
                if types != original["expected"]["recovery"]["history"]:
                    raise ValueError("the suite changed an existing fixture's history inventory")

    def test_all_boundaries_and_repair(self):
        self.validate_fixture(read_json(FIXTURE))

    def test_refuse_inconsistent_histories_and_repairs(self):
        mutations = (
            ("required fault boundary exactly once", lambda doc: doc["cases"].__setitem__(0, doc["cases"][1])),
            ("native integer sequence", lambda doc: doc["cases"][2]["expected_fault"]["failure"].update(sequence=7.0)),
            ("native integer sequence", lambda doc: doc["cases"][0].update(fault_checkpoint_sequence=4)),
            ("history sequence must be contiguous", lambda doc: doc["cases"][0]["history"][0].update(sequence=2)),
            ("wrong history boundary", lambda doc: doc["cases"][1]["expected_fault"]["failure"].update(sequence=3)),
            ("event carrying the payload", lambda doc: doc["cases"][0]["history"][4].update(type="ActivityStarted")),
            ("preserve the entire recorded prefix", lambda doc: doc["cases"][3]["repair"].update(preserve_history_through=4)),
            ("exactly one successful completion", lambda doc: doc["cases"][3]["history"][-1].update(type="TimerFired")),
            ("recovered bytes differ", lambda doc: doc["cases"][1]["repair"]["recovered_payload"].update(blob="AA==")),
            ("external control must repair storage", lambda doc: doc["cases"][4]["repair"].update(action="compatible_worker")),
            ("inline control must recover", lambda doc: doc["cases"][0]["expected_fault"]["failure"].update(codec_error="invalid_avro_payload")),
            ("preserve the original incompatible Avro value", lambda doc: doc["cases"][1]["history"][3]["payload"].update(blob="AA==")),
            ("preserve the original incompatible Avro value", lambda doc: doc["cases"][1]["binding"].update(compatible_kind="long")),
            ("changed an existing fixture", lambda doc: doc["cases"][0]["history"][1].update(type="TimerScheduled")),
        )
        for index, (error, mutate) in enumerate(mutations):
            document = read_json(FIXTURE)
            mutate(document)
            with self.subTest(index=index, error=error), self.assertRaisesRegex(ValueError, error):
                self.validate_fixture(document)

    def test_refuse_invalid_fencing_and_failure_shape(self):
        mutations = (
            lambda doc: doc["cases"][0]["expected_fault"].update(run_open=False),
            lambda doc: doc["cases"][0]["expected_fault"]["failure"].pop("codec_error"),
            lambda doc: doc["repeated_faults"].update(reject_stale_attempt=False),
            lambda doc: doc["repeated_faults"]["native_backoff"].update(minimum_second_attempt_delay_ms=0),
            lambda doc: doc["repeated_faults"]["native_backoff"].update(expected_fault_counts=[1, 1]),
            lambda doc: doc["repeated_faults"]["embedded_repair_hold"].update(automatic_retry=True),
        )
        for index, mutate in enumerate(mutations):
            document = read_json(FIXTURE)
            mutate(document)
            with self.subTest(index=index), self.assertRaises(ValidationError):
                self.validate_fixture(document)

    def test_refuse_external_controls_that_do_not_isolate_integrity(self):
        # A different base64 spelling can have the same decoded bytes through
        # unused padding bits. It must still represent a different Avro value.
        original = read_json(FIXTURE)["cases"][4]["external_object"]["after_repair"]
        equivalent = original[:-3] + "B=="
        self.assertEqual(base64.b64decode(equivalent), base64.b64decode(original))
        mutations = (
            ("mismatch at the original size", lambda case: case["external_object"].update(before_repair="AA==")),
            ("corrupt object unexpectedly matches", lambda case: case["external_object"].update(before_repair=original)),
            ("restored object does not match", lambda case: case["external_object"].update(after_repair=equivalent)),
            ("change the value while preserving Avro framing", lambda case: case["external_object"].update(before_repair=equivalent)),
            ("differs from the expected recovered value", lambda case: case["repair"]["recovered_payload"].update(blob=equivalent)),
        )
        for error, mutate in mutations:
            case = read_json(FIXTURE)["cases"][4]
            mutate(case)
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.validate_external(case, case["history"][4]["payload"])

    def test_refuse_invalid_avro_frames(self):
        raw = base64.b64decode(self.golden["map_keys_0_1"]["wire_base64"])
        mutations = (
            ("unexpected Avro single-object prefix", b"\x00" + raw[1:]),
            ("trailing Avro payload bytes", raw + b"\x00"),
        )
        for error, frame in mutations:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.decode_frame(base64.b64encode(frame).decode("ascii"))

    def test_add_codec_level_control_without_a_golden_input(self):
        unknown = self.prefix[:2] + b"fixture!" + b"\x00"
        invalid_union = self.prefix + b"\x7e"
        for reason, codec, frame in (
            ("unsupported_payload_codec", "example-codec", "AA=="),
            ("invalid_avro_payload", "avro", base64.b64encode(invalid_union).decode("ascii")),
            ("invalid_avro_payload", "avro", base64.b64encode(self.prefix).decode("ascii")),
            ("unknown_writer_fingerprint", "avro", base64.b64encode(unknown).decode("ascii")),
        ):
            fixture = read_json(FIXTURE)
            case = deepcopy(fixture["cases"][0])
            case["id"] = reason
            del case["binding"], case["source_fixture"]
            case["history"][4]["payload"] = {"codec": codec, "blob": frame}
            case["expected_fault"]["failure"]["codec_error"] = reason
            fixture["cases"].append(case)
            with self.subTest(reason=reason):
                self.validate_fixture(fixture)

    def test_hash_fault_requires_an_object_and_a_history_reference(self):
        for missing in ("object", "reference"):
            fixture = read_json(FIXTURE)
            case = deepcopy(fixture["cases"][4])
            case["id"] = "additional_hash_fault"
            if missing == "object":
                del case["external_object"]
            else:
                case["history"][4]["payload"] = {"codec": "avro", "blob": "AA=="}
            fixture["cases"].append(case)
            with self.subTest(missing=missing), self.assertRaises(ValidationError):
                self.validate_fixture(fixture)

    def test_additional_hash_fault_checks_the_object_bytes(self):
        fixture = read_json(FIXTURE)
        case = deepcopy(fixture["cases"][4])
        case["id"] = "additional_hash_fault"
        case["external_object"]["after_repair"] = case["external_object"]["before_repair"]
        fixture["cases"].append(case)
        with self.assertRaisesRegex(ValueError, "restored object does not match"):
            self.validate_fixture(fixture)

    def test_additional_codec_fault_must_match_the_bytes(self):
        good = self.golden["map_keys_0_1"]["wire_base64"]
        unknown = base64.b64encode(self.prefix[:2] + b"fixture!" + b"\x00").decode("ascii")
        for reason, codec, frame, error in (
            ("unsupported_payload_codec", "avro", good, "declared codec is supported"),
            ("invalid_avro_payload", "avro", good, "readable Avro Value"),
            ("invalid_avro_payload", "avro", unknown, "known writer fingerprint"),
            ("invalid_avro_payload", "example-codec", "AA==", "requires the Avro codec"),
            ("unknown_writer_fingerprint", "avro", good, "different writer fingerprint"),
            ("value_kind_mismatch", "avro", good, "requires a binding"),
        ):
            fixture = read_json(FIXTURE)
            case = deepcopy(fixture["cases"][0])
            case["id"] = reason
            del case["binding"], case["source_fixture"]
            case["history"][4]["payload"] = {"codec": codec, "blob": frame}
            case["expected_fault"]["failure"]["codec_error"] = reason
            fixture["cases"].append(case)
            with self.subTest(reason=reason, error=error), self.assertRaisesRegex(ValueError, error):
                self.validate_fixture(fixture)


class NativeExternalIntegrityEvidenceTest(unittest.TestCase):
    def report(self):
        case = next(case for case in read_json(FIXTURE)["cases"] if case["id"] == "external_payload")
        failure = case["expected_fault"]["failure"]
        reference = case["history"][failure["sequence"] - 1]["payload"]["external_storage"]
        changed = case["external_object"]["before_repair"].encode("utf-8")
        return {
            "schema": "durable-workflow.native-external-integrity-evidence/v1",
            "case_id": "external_payload",
            "failure": {**failure, "source_codec_error": "external_payload_integrity_mismatch"},
            "proof": {
                "reference": reference,
                "envelope_codec": "avro",
                "object_size_bytes": len(changed),
                "object_sha256": sha256(changed).hexdigest(),
            },
        }

    def test_accept_digest_fault_for_the_same_object_reference_and_size(self):
        Draft202012Validator.check_schema(read_json(EVIDENCE_SCHEMA))
        verify_evidence(self.report())

    def test_cli_checks_a_file_with_the_real_schema_and_fixture(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            report = self.report()
            for error in (None, "codec", "object_size", "duplicate"):
                candidate = deepcopy(report)
                if error == "codec":
                    candidate["proof"]["envelope_codec"] = "other-codec"
                if error == "object_size":
                    candidate["proof"]["object_size_bytes"] = 1
                body = json.dumps(candidate)
                if error == "duplicate":
                    body = body.replace('"case_id":', '"case_id": "external_payload", "case_id":')
                path.write_text(body, encoding="utf-8")
                with self.subTest(error=error), patch("sys.argv", ["verify-native-integrity", str(path)]):
                    with patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
                        if error is None:
                            main()
                        else:
                            with self.assertRaises(SystemExit) as expected:
                                main()
                            self.assertEqual(expected.exception.code, 1)

    def test_refuse_changed_size_digest_reference_and_sequence(self):
        for error, mutate in (
            ("object size differs", lambda proof: proof.update(object_size_bytes=1)),
            ("digest differs", lambda proof: proof.update(object_sha256=proof["reference"]["sha256"])),
            ("reference differs", lambda proof: proof["reference"].update(sha256=proof["object_sha256"])),
            ("reference differs", lambda proof: proof["reference"].update(size_bytes=1)),
        ):
            report = self.report()
            mutate(report["proof"])
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                verify_evidence(report)
        for sequence in (4, 5.0):
            report = self.report()
            report["failure"]["sequence"] = sequence
            with self.subTest(sequence=sequence), self.assertRaisesRegex(ValueError, "fault sequence differs"):
                verify_evidence(report)

    def test_refuse_missing_raw_code_unrelated_codec_and_reference(self):
        for mutate in (
            lambda report: report["failure"].pop("source_codec_error"),
            lambda report: report["proof"].update(envelope_codec="other-codec"),
            lambda report: report["proof"]["reference"].update(codec="other-codec"),
            lambda report: report["proof"]["reference"].update(uri="fixture://payloads/different"),
            lambda report: report.update(case_id="other_payload"),
        ):
            report = self.report()
            mutate(report)
            with self.assertRaises(ValidationError):
                verify_evidence(report)
