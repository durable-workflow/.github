"""The codec differential check's reference reader, corpus, comparison and fixture validator."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def test_a_decoder_reads_1024_levels_and_a_fixture_can_have_more(self):
        for kind, opening, innermost in (("array", b"\x0c\x02", b"\x0c\x00"), ("map", b"\x0e\x02\x00", b"\x0e\x00")):
            for levels in (1024, 1025):
                with self.subTest(kind=kind, levels=levels):
                    frame = HEADER + opening * (levels - 1) + innermost + b"\x00" * (levels - 1)
                    value = avro_frame.read_value(frame)
                    printed = json.loads(json.dumps(value))
                    self.assertTrue(avro_frame.canonical_equal(value, printed))
                    text = base64.b64encode(frame).decode()
                    self.assertEqual([], validate.check_framing(
                        corpus.Case("blob-0001", text, [corpus.Location("server", "levels.json", "/a")])))
                    result = run.reference_result(corpus.Case("blob-0001", text))
                    self.assertEqual(levels == 1024, result["accepted"])
                    self.assertEqual(None if levels == 1024 else "invalid_payload_framing", result.get("code"))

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
        self.assertGreater(result["schema_documents"], 10)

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


class FakeDocker:
    """Stands in for the docker CLI: every decoder image answers like the reference reader."""

    def __init__(self, present: bool, output=None):
        self.present = present
        self.output = output
        self.commands: list[list[str]] = []

    def __call__(self, command, **options):
        self.commands.append(command)
        verb = command[1]
        if verb == "image":
            return subprocess.CompletedProcess(command, 0 if self.present else 1)
        if verb != "run":
            if verb == "save":
                Path(command[command.index("--output") + 1]).write_bytes(b"images")
            return subprocess.CompletedProcess(command, 0)
        output = self.output
        if output is None:
            sdk = command[command.index("--name") + 1].split("-")[-2]
            output = {"sdk": sdk, "results": [run.reference_result(corpus.Case(id=case["id"], blob=case["blob"]))
                                              for case in json.loads(options["input"])["cases"]]}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(output), stderr="")


class RunnerTest(unittest.TestCase):
    def run_main(self, docker: FakeDocker, *argv: str):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(run, "OUTPUT", Path(directory) / "out"), \
                mock.patch.object(run.subprocess, "run", docker), \
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(Path(directory) / "summary.md")}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            status = run.main(list(argv))
            report = json.loads((Path(directory) / "out" / "report.json").read_text())
            summary = (Path(directory) / "summary.md").read_text()
            archive = (Path(directory) / "out" / "images.tar").is_file()
        return status, report, summary, archive

    def test_builds_saves_and_runs_every_decoder(self):
        docker = FakeDocker(present=False)
        recorded = [{"probe": "base64-trailing-newline", "accepted_by": ["go"], "issue": "https://example.invalid/1"}]
        with mock.patch.object(run, "load_known_divergences", return_value=recorded):
            status, report, summary, archive = self.run_main(
                docker, "--save-images", "--container-prefix", "general-diffcodec")
        self.assertEqual(0, status, summary)
        self.assertTrue(archive)
        verbs = [command[1] for command in docker.commands]
        self.assertEqual(len(run.SDKS), verbs.count("build"))
        self.assertEqual(1, verbs.count("save"))
        names = [command[command.index("--name") + 1] for command in docker.commands if command[1] == "run"]
        self.assertEqual(len(run.SDKS), len(names))
        self.assertTrue(all(name.startswith("general-diffcodec-") for name in names))
        self.assertEqual([], report["comparison"]["failures"])
        self.assertEqual(report["blobs"] + report["probes"], len(report["cases"]))
        self.assertIn("# Codec differential", summary)
        # The fake SDKs refuse what the reference refuses, so every recorded divergence reads as stale.
        self.assertIn("is no longer accepted by every recorded SDK", summary)

    def test_reuses_present_images(self):
        docker = FakeDocker(present=True)
        status, _report, _summary, archive = self.run_main(docker)
        self.assertEqual(0, status)
        self.assertFalse(archive)
        self.assertNotIn("build", [command[1] for command in docker.commands])

    def test_refuses_unknown_container_prefixes_and_fixture_directories(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                run.main(["--container-prefix", "other"])
            with self.assertRaises(SystemExit):
                run.main(["--server-fixtures", str(ROOT / "README.md")])

    def test_driver_output_must_cover_every_case(self):
        docker = FakeDocker(present=True, output={"sdk": "go", "results": []})
        with mock.patch.object(run.subprocess, "run", docker):
            with self.assertRaisesRegex(RuntimeError, "exactly one result per case"):
                run.run_driver("go", "tag", "{}", "codec-differential", ["a"])
        docker.output = {"sdk": "go"}
        with mock.patch.object(run.subprocess, "run", docker):
            with self.assertRaisesRegex(RuntimeError, "unreadable output"):
                run.run_driver("go", "tag", "{}", "codec-differential", ["a"])
        failed = mock.Mock(return_value=subprocess.CompletedProcess([], 3, stdout="", stderr="boom"))
        with mock.patch.object(run.subprocess, "run", failed):
            with self.assertRaisesRegex(RuntimeError, "go decoder exited 3: boom"):
                run.run_driver("go", "tag", "{}", "codec-differential", ["a"])

    def test_summary_lists_disagreements_and_drift(self):
        report = {"versions": {sdk: "1.0.0" for sdk in run.SDKS}, "tuple_drift": ["go 1.0.0 (qualified tuple: 2.0.0)"],
                  "blobs": 1, "locations": 1, "probes": 0,
                  "validation": {"schema_documents": 0, "problems": ["x: malformed blob"]},
                  "comparison": {"failures": [{"case": "a", "kind": "value_mismatch", "values": {}}], "known": {},
                                 "stale_known": [], "code_differences": [{"case": "b"}],
                                 "warnings": [{"case": "c"}]}}
        summary = run.summarize(report)
        for text in ("qualified tuple: 2.0.0", "Fixture problem: x: malformed blob", "| `a` | value_mismatch |",
                     "Refusal codes differ for 1", "1 decodes raised runtime warnings"):
            self.assertIn(text, summary)

    def test_tuple_drift_compares_the_qualified_tuple(self):
        versions = run.pinned_versions()
        with tempfile.TemporaryDirectory() as directory:
            qualified = Path(directory) / "tuple.json"
            qualified.write_text(json.dumps({"artifacts": {run.TUPLE_NAMES["go"]: "0.0.1"}}))
            with mock.patch.object(run, "TUPLE", qualified):
                self.assertEqual([f"go {versions['go']} (qualified tuple: 0.0.1)"], run.tuple_drift(versions))
            with mock.patch.object(run, "TUPLE", Path(directory) / "missing.json"):
                self.assertEqual([], run.tuple_drift(versions))


class ValidatorCommandTest(unittest.TestCase):
    def test_command_reports_problems(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "bad.json").write_text("{not json")
            Path(directory, "broken.schema.json").write_text("{not json")
            Path(directory, "loop.schema.json").write_text(json.dumps(
                {"type": 7, "properties": {"fixture_schema": {"const": "example.loop/v1"}}}))
            Path(directory, "loop.json").write_text(json.dumps({"fixture_schema": "example.loop/v1"}))
            stderr = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(stderr):
                status = validate.main(["--root", f"example={directory}"])
        self.assertEqual(1, status)
        self.assertEqual(4, json.loads(stdout.getvalue())["problems"], stderr.getvalue())
        self.assertRegex(stderr.getvalue(), r"example:bad\.json: .*: not JSON")
        self.assertIn("broken.schema.json: unreadable schema", stderr.getvalue())
        self.assertIn("loop.schema.json: invalid schema", stderr.getvalue())

    def test_command_refuses_malformed_roots(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for value in ("no-separator", "=" + str(ROOT), "label=" + str(ROOT / "missing")):
                with self.assertRaises(SystemExit):
                    validate.main(["--root", value])


if __name__ == "__main__":
    unittest.main()
