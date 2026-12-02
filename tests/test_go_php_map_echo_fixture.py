from __future__ import annotations

import base64
import io
import json
import unittest
from pathlib import Path

import avro.io
import avro.schema
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
PAYLOADS = ROOT / "conformance" / "payloads"
GOLDEN = ROOT / "tests" / "fixtures" / "avro-value-v1"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class GoPhpMapEchoFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture_schema = read_json(PAYLOADS / "go-php-map-echo-v1.schema.json")
        Draft202012Validator.check_schema(fixture_schema)
        cls.validator = Draft202012Validator(fixture_schema)
        source = read_json(GOLDEN / "avro-value-v1-golden.json")
        cls.golden_cases = {case["name"]: case for case in source["cases"]}
        cls.prefix = bytes.fromhex(source["magic_hex"] + source["fingerprint"])
        cls.value_schema = avro.schema.parse(
            (GOLDEN / "durable_workflow.protocol.Value.v1.avsc").read_text(encoding="utf-8")
        )

    def validate_fixture(self, fixture):
        self.validator.validate(fixture)
        entries = fixture["input"]["entries"]
        if len({key for key, _ in entries}) != len(entries):
            raise ValueError("duplicate input map key")

        golden_name = fixture["expected"]["avro_golden_case"]
        golden = self.golden_cases.get(golden_name)
        if golden is None or golden["kind"] != fixture["expected"]["go_result_kind"]:
            raise ValueError("unknown Avro map golden case")

        datum = {
            "value": {
                "entries": {
                    key: {"value": {"string": value}}
                    for key, value in sorted(entries, key=lambda entry: entry[0].encode("utf-8"))
                }
            }
        }
        body = io.BytesIO()
        avro.io.DatumWriter(self.value_schema).write(datum, avro.io.BinaryEncoder(body))
        expected = base64.b64decode(golden["wire_base64"], validate=True)
        if self.prefix + body.getvalue() != expected:
            raise ValueError("map entries differ from the pinned Avro golden frame")

    def test_canonical_fixture_matches_pinned_wire_bytes(self):
        self.validate_fixture(read_json(PAYLOADS / "go-php-map-echo-v1.json"))

    def test_invalid_entries_and_golden_reference_are_refused(self):
        controls = (
            ("duplicate input map key", lambda doc: doc["input"]["entries"].append(["0", "duplicate"])),
            ("unknown Avro map golden case", lambda doc: doc["expected"].update(avro_golden_case="absent")),
            ("differ from the pinned Avro golden frame", lambda doc: doc["input"]["entries"][0].__setitem__(1, "changed")),
            ("differ from the pinned Avro golden frame", lambda doc: doc["input"]["entries"].append(["2", "two"])),
        )
        for index, (error, mutate) in enumerate(controls):
            fixture = read_json(PAYLOADS / "go-php-map-echo-v1.json")
            mutate(fixture)
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, error):
                self.validate_fixture(fixture)


if __name__ == "__main__":
    unittest.main()
