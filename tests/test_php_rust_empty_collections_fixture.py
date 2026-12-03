from __future__ import annotations

import base64
import io
import unittest

import avro.io
import avro.schema

from tests.test_go_php_map_echo_fixture import GOLDEN, PAYLOADS, read_json

FIXTURE = PAYLOADS / "php-rust-empty-collections-v1.json"


def avro_datum(value):
    if value is None:
        branch = None
    elif isinstance(value, str):
        branch = {"string": value}
    elif isinstance(value, list):
        branch = {"items": [avro_datum(item) for item in value]}
    elif isinstance(value, dict):
        branch = {"entries": {key: avro_datum(value[key]) for key in sorted(value)}}
    else:
        raise ValueError("fixture value must be null, a string, a list or a map")
    return {"value": branch}


class PhpRustEmptyCollectionsFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        golden = read_json(GOLDEN / "avro-value-v1-golden.json")
        cls.prefix = bytes.fromhex(golden["magic_hex"] + golden["fingerprint"])
        cls.value_schema = avro.schema.parse(
            (GOLDEN / "durable_workflow.protocol.Value.v1.avsc").read_text(encoding="utf-8")
        )

    def check_frame(self, fixture):
        stream = io.BytesIO()
        avro.io.DatumWriter(self.value_schema).write(
            avro_datum(fixture["arguments"]), avro.io.BinaryEncoder(stream)
        )
        frame = base64.b64decode(fixture["wire_base64"], validate=True)
        self.assertEqual(self.prefix + stream.getvalue(), frame)

    def test_canonical_activity_argument_frame(self):
        fixture = read_json(FIXTURE)
        self.assertEqual(fixture["schema"], "durable-workflow.php-rust-empty-collections.v1")
        self.assertEqual(
            fixture["arguments"],
            [[], {}, None, {"042": "padded", "42": "answer"}, {"list": [], "map": {}, "none": None}],
        )
        self.check_frame(fixture)

    def test_empty_list_map_and_null_have_distinct_wire_branches(self):
        for position, replacement in ((0, {}), (1, None), (2, [])):
            fixture = read_json(FIXTURE)
            fixture["arguments"][position] = replacement
            with self.subTest(position=position), self.assertRaises(AssertionError):
                self.check_frame(fixture)

    def test_expected_receiver_bindings_distinguish_types_and_keys(self):
        fixture = read_json(FIXTURE)
        expected = fixture["expected"]
        self.assertEqual(expected["untyped_kinds"], ["list", "map", "null", "map", "map"])
        self.assertEqual(expected["rust"]["bound_arguments"], [{}, *fixture["arguments"][1:]])
        self.assertEqual(expected["php"]["array_parameter"], [])
        self.assertEqual(expected["php"]["numeric_array_keys"], ["042", 42])
        self.assertEqual(expected["php"]["numeric_map_pairs"], list(map(list, fixture["arguments"][3].items())))

    def test_nonempty_list_refusal_is_a_valid_list_frame(self):
        fixture = read_json(FIXTURE)
        refusal = fixture["nonempty_list_as_map"]
        self.assertEqual(refusal["rust_error"], "avro_value_type_mismatch")
        self.assertEqual(refusal["value"], ["item"])
        self.check_frame({"arguments": refusal["value"], "wire_base64": refusal["wire_base64"]})


if __name__ == "__main__":
    unittest.main()
