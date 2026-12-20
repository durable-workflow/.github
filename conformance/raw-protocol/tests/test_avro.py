"""Cross-check the raw client's codec against the shared vectors."""

from __future__ import annotations

import base64
import json
import unittest
from pathlib import Path

from rawproto import avro

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = ROOT / "tests" / "fixtures" / "avro-value-v1" / "avro-value-v1-golden.json"
FRAMING = ROOT / "conformance" / "payloads" / "avro-value-framing-v1.json"
AVRO_JSON = ROOT / "conformance" / "payloads" / "avro-json-value-v2.json"
SCHEMA = ROOT / "tests" / "fixtures" / "avro-value-v1" / "durable_workflow.protocol.Value.v1.avsc"


def _golden_value(case):
    kind = case["kind"]
    if kind == "null":
        return None
    if kind == "long":
        return int(case["value"])
    if kind == "double":
        return float(case["value"])
    if kind == "bytes":
        return base64.b64decode(case["value_base64"])
    if "value" in case:
        return case["value"]
    raise KeyError(case["name"])


class GoldenVectors(unittest.TestCase):
    def setUp(self):
        self.golden = json.loads(GOLDEN.read_text())

    def test_fingerprint_matches_the_published_schema(self):
        self.assertEqual(avro.FINGERPRINT.hex(), self.golden["fingerprint"])
        self.assertEqual(avro.MAGIC.hex(), self.golden["magic_hex"])
        published = json.loads(SCHEMA.read_text())
        self.assertEqual(published["name"], "Value")

    def test_every_case_decodes_and_scalars_reencode_byte_for_byte(self):
        for case in self.golden["cases"]:
            with self.subTest(case["name"]):
                value = avro.decode(case["wire_base64"])
                self.assertEqual(avro.encode(value), case["wire_base64"])
                if case["kind"] not in ("array", "map"):
                    expected = _golden_value(case)
                    self.assertEqual(value, expected)
                    self.assertIs(type(value), type(expected))

    def test_alternate_map_orders_decode_to_the_same_value(self):
        for case in self.golden["alternate_map_orders"]:
            values = [avro.decode(blob) for blob in case["wire_base64"]]
            self.assertTrue(all(v == values[0] for v in values))

    def test_malformed_frames_are_refused_with_their_code(self):
        for case in self.golden["malformed_frames"]:
            with self.subTest(case["name"]), self.assertRaises(avro.CodecError) as caught:
                avro.decode(case["wire_base64"])
            self.assertEqual(caught.exception.code, case["error"], case["name"])


class MapKeys(unittest.TestCase):
    def test_a_repeated_binary_key_keeps_its_last_value(self):
        # {"a": 1, "a": 2} as one map block, written by hand: no encoder writes it.
        frame = avro.HEADER + bytes([0x0E, 0x04, 0x02, ord("a"), 0x04, 0x02, 0x02, ord("a"), 0x04, 0x04, 0x00])
        self.assertEqual(avro.decode_frame(frame), {"a": 2})

    def test_the_fingerprint_is_the_wire_bytes(self):
        frame = base64.b64decode(avro.encode(None))
        self.assertEqual(frame[2:10].hex(), "e2a33dff55802237")
        self.assertEqual(int.from_bytes(frame[2:10], "little"), 0x37228055FF3DA3E2)


class FramingVectors(unittest.TestCase):
    def test_framing_rule(self):
        fixture = json.loads(FRAMING.read_text())
        for case in fixture["valid"]:
            with self.subTest(case["id"]):
                value = avro.decode(case["wire_base64"])
                self.assertEqual(value, avro.from_avro_json(json.loads(case["avro_json"])))
                self.assertEqual(avro.encode(value), case["wire_base64"])
        for case in fixture["invalid"]:
            with self.subTest(case["id"]), self.assertRaises(avro.CodecError) as caught:
                avro.decode(case["wire_base64"])
            self.assertEqual(caught.exception.code, case["error"])


class AvroJsonVectors(unittest.TestCase):
    def test_binary_and_avro_json_agree(self):
        fixture = json.loads(AVRO_JSON.read_text())
        for case in fixture["valid"]:
            with self.subTest(case["id"]):
                value = avro.decode(case["wire_base64"])
                expected = avro.from_avro_json(json.loads(case["avro_json"]))
                self.assertEqual(repr(value), repr(expected) if not isinstance(value, dict) else repr(value))
                self.assertEqual(value, expected)


class EncoderPolicy(unittest.TestCase):
    def test_refusals(self):
        for value, code in [
            (2**63, "integer_overflow"),
            (float("nan"), "non_finite_float"),
            (float("inf"), "non_finite_float"),
            ({1: "x"}, "invalid_map_key"),
            (object(), "unsupported_value_type"),
        ]:
            with self.subTest(code), self.assertRaises(avro.CodecError) as caught:
                avro.encode(value)
            self.assertEqual(caught.exception.code, code)

    def test_distinct_branches(self):
        self.assertNotEqual(avro.encode(7), avro.encode(7.0))
        self.assertNotEqual(avro.encode("a"), avro.encode(b"a"))
        self.assertNotEqual(avro.encode([]), avro.encode({}))
        self.assertNotEqual(avro.encode(None), avro.encode([]))

    def test_round_trip(self):
        value = {"z": [1, 2.5, None, True, b"\x00\xff", "hé"], "a": {"": -1}}
        self.assertEqual(avro.decode(avro.encode(value)), value)

    def test_unknown_codec_fails_closed(self):
        for env in ({"codec": "json", "blob": "e30="}, {"blob": avro.encode(1)}, "raw"):
            with self.subTest(env), self.assertRaises(avro.CodecError) as caught:
                avro.decode_envelope(env)
            self.assertEqual(caught.exception.code, "unsupported_payload_codec")


if __name__ == "__main__":
    unittest.main()
