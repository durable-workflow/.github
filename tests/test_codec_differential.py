"""The codec differential check's reference reader, corpus, comparison and fixture validator."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "conformance/codec-differential"
sys.path.insert(0, str(HARNESS))

import avro_frame  # noqa: E402
import corpus  # noqa: E402
import run  # noqa: E402
import validate  # noqa: E402

FRAMING = ROOT / "conformance/payloads/avro-value-framing-v1.json"
GOLDEN = ROOT / "tests/fixtures/avro-value-v1/avro-value-v1-golden.json"
PROTECTION = ROOT / "conformance/payload-protection/vectors-v1.json"
HEADER = bytes.fromhex("c301e2a33dff55802237")
OLD_LATE_CHILD = "wwHioz3/VYAiNwoQbGF0ZS1jaGlsZA=="


def blob(datum: bytes) -> str:
    return base64.b64encode(HEADER + datum).decode()


class ReferenceReaderTest(unittest.TestCase):
    def test_framing_vectors(self):
        document = json.loads(FRAMING.read_text())
        self.assertEqual({"string", "long", "bytes", "map", "array"},
                         {next(iter(avro_frame.decode_blob(case["wire_base64"]))) for case in document["valid"]})
        self.assertEqual({"string": "late-child"}, avro_frame.decode_blob(document["valid"][0]["wire_base64"]))
        self.assertIn(OLD_LATE_CHILD, [case["wire_base64"] for case in document["invalid"]])
        for case in document["invalid"]:
            with self.subTest(case=case["id"]):
                with self.assertRaises(avro_frame.FrameError) as refused:
                    avro_frame.decode_blob(case["wire_base64"])
                self.assertEqual(case["error"], refused.exception.code)
                frame = base64.b64decode(case["wire_base64"].strip() + "==")
                reader = avro_frame._Reader(frame, avro_frame.HEADER_LENGTH)
                if case["cause"] == "base64_text":
                    self.assertEqual(frame, base64.b64decode(document["valid"][0]["wire_base64"]))
                elif case["cause"] == "trailing_bytes":
                    reader.value()
                    self.assertEqual(case["trailing_bytes"], reader.remaining())
                else:
                    with self.assertRaisesRegex(avro_frame.FrameError, "truncated"):
                        reader.value()

    def test_golden_vectors(self):
        document = json.loads(GOLDEN.read_text())
        for case in document["cases"]:
            with self.subTest(case=case["name"]):
                avro_frame.decode_blob(case["wire_base64"])
        for case in document["malformed_frames"]:
            with self.subTest(case=case["name"]), self.assertRaises(avro_frame.FrameError) as refused:
                avro_frame.decode_blob(case["wire_base64"])
            self.assertEqual(case["error"], refused.exception.code)

    def test_protected_frames(self):
        vector = json.loads(PROTECTION.read_text())["vectors"][0]
        frame = avro_frame.strict_base64(vector["outer_single_object_base64"])
        self.assertEqual("protected", avro_frame.frame_kind(frame))
        self.assertEqual(vector["key_id"], avro_frame.read_protected(frame).key_id)
        with self.assertRaises(avro_frame.FrameError) as refused:
            avro_frame.decode_blob(vector["outer_single_object_base64"])
        self.assertEqual("payload_envelope_unsupported", refused.exception.code)
        with self.assertRaises(avro_frame.FrameError) as refused:
            avro_frame.read_protected(frame + b"\x00")
        self.assertEqual("payload_envelope_unsupported", refused.exception.code)

    def test_canonical_values(self):
        self.assertEqual({"double": "8000000000000000"},
                         avro_frame.decode_blob(blob(b"\x06" + bytes.fromhex("0000000000000080"))))
        self.assertEqual({"long": "-9223372036854775808"},
                         avro_frame.decode_blob("wwHioz3/VYAiNwT///////////8B"))
        self.assertEqual({"bytes": "010203"}, avro_frame.decode_blob(blob(bytes([0x08, 0x06, 1, 2, 3]))))
        sized_block = bytes([0x0c, 0x03, 0x08, 0x04, 0x02, 0x04, 0x04, 0x00])
        self.assertEqual({"array": [{"long": "1"}, {"long": "2"}]}, avro_frame.decode_blob(blob(sized_block)))

    def test_refusals(self):
        for name, value, code in (
            ("non-canonical bits", "wwHioz3/VYAiNwB=", "invalid_payload_framing"),
            ("newline", "wwHioz3/VYAiNwA=\n", "invalid_payload_framing"),
            ("unpadded", "wwHioz3/VYAiNwA", "invalid_payload_framing"),
            ("boolean byte", blob(b"\x02\x02"), "invalid_payload_framing"),
            ("branch", blob(b"\x10"), "invalid_payload_framing"),
            ("wide long", blob(b"\x04" + b"\xff" * 9 + b"\x02"), "invalid_payload_framing"),
            ("block count", blob(b"\x0c\x14\x00"), "avro_block_count_exceeds_input"),
            ("block size", blob(bytes([0x0c, 0x03, 0x06, 0x04, 0x02, 0x04, 0x04, 0x00])), "invalid_payload_framing"),
            ("fingerprint", "wwEdoz3/VYAiNwA=", "unsupported_payload_schema"),
        ):
            with self.subTest(name=name), self.assertRaises(avro_frame.FrameError) as refused:
                avro_frame.decode_blob(value)
            self.assertEqual(code, refused.exception.code)

    def test_map_equality_ignores_order_and_keeps_the_last_duplicate(self):
        left = {"map": [["b", {"long": "1"}], ["a", {"null": None}]]}
        right = {"map": [["a", {"null": None}], ["b", {"long": "1"}]]}
        self.assertTrue(avro_frame.canonical_equal(left, right))
        duplicate = {"map": [["a", {"long": "1"}], ["a", {"long": "2"}]]}
        self.assertTrue(avro_frame.canonical_equal(duplicate, {"map": [["a", {"long": "2"}]]}))
        self.assertFalse(avro_frame.canonical_equal({"long": "1"}, {"double": "3ff0000000000000"}))
        self.assertFalse(avro_frame.canonical_equal({"array": []}, {"map": []}))


class CorpusTest(unittest.TestCase):
    def test_finds_frames_hex_and_declared_refusals(self):
        document = {
            "history": [{"payload": {"codec": "avro", "blob": "wwHioz3/VYAiNwQO"}}],
            "inner_hex": "c301e2a33dff5580223700",
            "malformed": [{"wire_base64": "JSUl", "error": "invalid_payload_framing"}],
            "text": "not a blob",
            "other_base64": "AAAA",
        }
        found = sorted(corpus.find_blobs(document))
        self.assertEqual([
            ("/history/0/payload/blob", "wwHioz3/VYAiNwQO", None),
            ("/inner_hex", "wwHioz3/VYAiNwA=", None),
            ("/malformed/0/wire_base64", "JSUl", "invalid_payload_framing"),
        ], found)

    def test_probes_are_refused_by_the_reference(self):
        accepted = corpus.Case(id="blob-0001", blob="wwHioz3/VYAiNwA=")
        refused = corpus.Case(id="blob-0002", blob=OLD_LATE_CHILD)
        probes = corpus.derive([accepted, refused])
        self.assertEqual(set(corpus.PROBES), {probe.probe for probe in probes})
        self.assertTrue(all(probe.derived_from == "blob-0001" for probe in probes))
        spellings = {probe.probe: probe.blob for probe in probes}
        self.assertEqual("wwHioz3/VYAiNwB=", spellings["base64-noncanonical-bits"])
        self.assertEqual("wwHioz3/VYAiNwA", spellings["base64-unpadded"])
        for probe in probes:
            with self.subTest(probe=probe.probe), self.assertRaises(avro_frame.FrameError):
                avro_frame.decode_blob(probe.blob)


class ValidatorTest(unittest.TestCase):
    def test_shared_fixtures_are_well_formed_and_match_their_schemas(self):
        result = validate.validate(validate.DEFAULT_ROOTS)
        self.assertEqual([], result["problems"])
        self.assertGreater(result["blobs"], 200)
        self.assertGreaterEqual(result["refusal_vectors"], 27)
        self.assertGreater(result["schema_documents"], 100)

    def write(self, root: Path, name: str, document: dict) -> None:
        (root / name).write_text(json.dumps(document))

    def test_reports_malformed_blobs_wrong_refusals_and_schema_violations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write(root, "groups.json", {"cases": [{"result": {"codec": "avro", "blob": OLD_LATE_CHILD}}]})
            # The same bytes as a declared refusal vector elsewhere don't excuse the payload above.
            self.write(root, "framing.json", {"invalid": [{"wire_base64": OLD_LATE_CHILD,
                                                           "error": "invalid_payload_framing"}]})
            self.write(root, "vectors.json", {"invalid": [
                {"wire_base64": "wwHioz3/VYAiNwA=", "error": "invalid_payload_framing"},
                {"wire_base64": "wwEdoz3/VYAiNwA=", "error": "invalid_payload_framing"},
            ]})
            self.write(root, "thing.schema.json", {
                "type": "object", "required": ["fixture_schema", "count"],
                "properties": {"fixture_schema": {"const": "example.thing/v1"}, "count": {"type": "integer"}},
            })
            self.write(root, "thing.json", {"fixture_schema": "example.thing/v1", "count": "seven"})
            problems = validate.validate([("example", root)])["problems"]
        self.assertEqual(4, len(problems), problems)
        self.assertIn("example:groups.json#/cases/0/result/blob: malformed blob: invalid_payload_framing: "
                      "2 trailing bytes", "\n".join(problems))
        self.assertIn("but the frame is well formed", "\n".join(problems))
        self.assertIn("refused with unsupported_payload_schema", "\n".join(problems))
        self.assertIn("example:thing.json#/count: does not match example:thing.schema.json", "\n".join(problems))


def accept(value):
    return {"accepted": True, "value": value}


def refuse(code="invalid_payload_framing"):
    return {"accepted": False, "code": code, "message": code}


class CompareTest(unittest.TestCase):
    KNOWN = [{"probe": "base64-trailing-newline", "accepted_by": ["go", "php"], "issue": "https://example.invalid/1"}]

    def outcome(self, cases, **overrides):
        voters = [*run.SDKS, run.REFERENCE]
        outcomes = {voter: {} for voter in voters}
        for case in cases:
            for voter in voters:
                outcomes[voter][case.id] = overrides.get(voter, {}).get(case.id) or overrides["default"][case.id]
        return run.compare(cases, outcomes, self.KNOWN)

    def test_agreement_with_reordered_maps(self):
        case = corpus.Case(id="a", blob="x")
        sorted_map = accept({"map": [["a", {"null": None}], ["b", {"null": None}]]})
        wire_order = accept({"map": [["b", {"null": None}], ["a", {"null": None}]]})
        result = self.outcome([case], default={"a": sorted_map}, python={"a": wire_order})
        self.assertEqual([], result["failures"])

    def test_a_lenient_sdk_fails_the_check(self):
        case = corpus.Case(id="a", blob=OLD_LATE_CHILD)
        result = self.outcome([case], default={"a": refuse()}, php={"a": accept({"string": "late-chi"})})
        self.assertEqual([{"case": "a", "kind": "accept_refuse_split", "accepted": ["php"],
                           "refused": {sdk: "invalid_payload_framing"
                                       for sdk in ("go", "python", "reference", "rust", "typescript")}}],
                         result["failures"])

    def test_different_values_fail_the_check(self):
        case = corpus.Case(id="a", blob="x")
        result = self.outcome([case], default={"a": accept({"long": "7"})}, rust={"a": accept({"double": "401c000000000000"})})
        self.assertEqual(["value_mismatch"], [failure["kind"] for failure in result["failures"]])

    def test_untyped_refusals_fail_and_code_differences_are_reported(self):
        case = corpus.Case(id="a", blob="x")
        result = self.outcome([case], default={"a": refuse()}, typescript={"a": refuse(run.UNTYPED)},
                              php={"a": refuse("unsupported_payload_schema")})
        self.assertEqual(["untyped_refusal"], [failure["kind"] for failure in result["failures"]])
        self.assertEqual(1, len(result["code_differences"]))

    def test_recorded_divergences(self):
        probe = corpus.Case(id="b+base64-trailing-newline", blob="x\n", derived_from="b", probe="base64-trailing-newline")
        result = self.outcome([probe], default={probe.id: refuse()}, go={probe.id: accept({"null": None})})
        self.assertEqual([], result["failures"])
        self.assertEqual({"base64-trailing-newline": ["go"]}, result["known"])
        self.assertEqual(self.KNOWN, result["stale_known"])
        result = self.outcome([probe], default={probe.id: refuse()}, python={probe.id: accept({"null": None})})
        self.assertEqual(["accept_refuse_split"], [failure["kind"] for failure in result["failures"]])
        fixture = corpus.Case(id="c", blob="x\n")
        result = self.outcome([fixture], default={"c": refuse()}, go={"c": accept({"null": None})})
        self.assertEqual(["accept_refuse_split"], [failure["kind"] for failure in result["failures"]])

    def test_recorded_fixture_divergence(self):
        location = corpus.Location("conformance", "payloads/x.json", "/invalid/0/wire_base64", "invalid_payload_framing")
        case = corpus.Case(id="d", blob="x\n", locations=[location])
        known = [{"location": location.label(), "accepted_by": ["go"], "issue": "https://example.invalid/2"}]
        voters = [*run.SDKS, run.REFERENCE]
        outcomes = {voter: {"d": accept({"null": None}) if voter == "go" else refuse()} for voter in voters}
        result = run.compare([case], outcomes, known)
        self.assertEqual([], result["failures"])
        self.assertEqual({location.label(): ["go"]}, result["known"])

    def test_recorded_divergences_name_their_issue(self):
        cases, _ = corpus.collect(validate.DEFAULT_ROOTS)
        labels = {location.label() for case in cases for location in case.locations}
        for entry in run.load_known_divergences():
            if "probe" in entry:
                self.assertIn(entry["probe"], corpus.PROBES)
            else:
                self.assertIn(entry["location"], labels)
            self.assertLessEqual(set(entry["accepted_by"]), set(run.SDKS))
            self.assertRegex(entry["issue"], r"^https://github\.com/durable-workflow/[^/]+/issues/\d+$")


class DriversTest(unittest.TestCase):
    def test_every_driver_pins_one_published_version(self):
        versions = run.pinned_versions()
        self.assertEqual(set(run.SDKS), set(versions))
        for sdk in run.SDKS:
            self.assertRegex(versions[sdk], r"^\d+\.\d+\.\d+$")
            self.assertTrue((run.DRIVERS / sdk / "Dockerfile").is_file())
            self.assertRegex(run.image_tag(sdk), rf"^durable-workflow-codec-differential-{sdk}:[0-9a-f]{{16}}$")

    def test_base_images_are_pinned_by_digest(self):
        for dockerfile in sorted(run.DRIVERS.glob("*/Dockerfile")):
            for line in dockerfile.read_text().splitlines():
                if line.startswith("FROM ") and line.split()[1] != "scratch":
                    self.assertRegex(line.split()[1], r"@sha256:[0-9a-f]{64}$", f"{dockerfile}: {line}")

    def test_workflow_runs_on_shared_fixture_changes_and_nightly(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/codec-differential.yml").read_text())
        triggers = workflow[True]
        for event in ("push", "pull_request"):
            self.assertIn("conformance/**", triggers[event]["paths"])
        self.assertTrue(triggers["schedule"])
        self.assertEqual({"contents": "read"}, workflow["permissions"])
        self.assertEqual(["differential"], list(workflow["jobs"]))


if __name__ == "__main__":
    unittest.main()
