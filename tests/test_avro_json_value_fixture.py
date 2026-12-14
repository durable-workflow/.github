from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import re
import unittest
from pathlib import Path

import avro.io
import avro.schema

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "conformance" / "payloads" / "avro-json-value-v1.json"
FIXTURE_V2 = ROOT / "conformance" / "payloads" / "avro-json-value-v2.json"
SCHEMA = ROOT / "tests" / "fixtures" / "avro-value-v1" / "durable_workflow.protocol.Value.v1.avsc"
# Byte-for-byte copy of Server tests/Fixtures/Codec/avro-json-value-v1.json at
# dadc8e016634b5acc52d6dfe80f44b8ab234a5e8. SDKs vendor the same bytes.
FIXTURE_SHA256 = "4e92cd40b63e946b6761ea5ca8fc85257ebe92df7af665e1e52f803b1e7e606f"
# Byte-for-byte copy of Server tests/Fixtures/Codec/avro-json-value-v2.json at
# e40083a24c2a14d204fa54ec99d879b805beec06 (server#1794): map entries keep the
# JSON member order instead of UTF-8 key order.
FIXTURE_V2_SHA256 = "974c20d169f5c5927df2ef8f7da0d8cb62e35c403a589b6d3329d467e5361626"
PREFIX = bytes.fromhex("c301e2a33dff55802237")
NS = "durable_workflow.protocol."
BRANCHES = {
    NS + "BooleanValue": "boolean",
    NS + "LongValue": "long",
    NS + "DoubleValue": "double",
    NS + "BytesValue": "bytes",
    NS + "StringValue": "string",
    NS + "ArrayValue": "items",
    NS + "MapValue": "entries",
}
ERRORS = {"invalid_datum", "duplicate_map_key", "invalid_long", "invalid_double", "invalid_bytes"}
LONG = re.compile(r"-?(0|[1-9][0-9]*)")
SURROGATE = re.compile("[\ud800-\udfff]")


class Refused(ValueError):
    pass


class _Number:
    """A JSON number token kept as written, so long and double rules see the spelling."""

    def __init__(self, text: str):
        self.text = text


def _pairs(pairs):
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise Refused("duplicate_name")
    return dict(pairs)


def _refuse_constant(name):
    raise Refused(f"non-JSON constant {name}")


def _text(value, context):
    if not isinstance(value, str) or SURROGATE.search(value):
        raise Refused(f"invalid_datum: {context} is not a Unicode string")
    return value


def _value(node, depth=0, member_order=False):
    """Map one Avro JSON Value datum to an Apache Avro datum, refusing anything the schema does not allow.

    Map entries are written in UTF-8 key order (v1), or in JSON member order with
    ``member_order`` (v2).
    """
    if depth > 64 or not isinstance(node, dict) or set(node) != {"value"}:
        raise Refused("invalid_datum: Value record")
    union = node["value"]
    if union is None:
        return {"value": None}
    if not isinstance(union, dict) or len(union) != 1:
        raise Refused("invalid_datum: union")
    (branch, record), = union.items()
    field = BRANCHES.get(branch)
    if field is None or not isinstance(record, dict) or set(record) != {field}:
        raise Refused("invalid_datum: branch")
    datum = record[field]
    if field == "boolean":
        if not isinstance(datum, bool):
            raise Refused("invalid_datum: boolean")
    elif field == "long":
        if not isinstance(datum, _Number) or not LONG.fullmatch(datum.text):
            raise Refused("invalid_long")
        datum = int(datum.text)
        if not -(2**63) <= datum < 2**63:
            raise Refused("invalid_long")
    elif field == "double":
        if not isinstance(datum, _Number):
            raise Refused("invalid_double")
        datum = float(datum.text)
        if not math.isfinite(datum):
            raise Refused("invalid_double")
    elif field == "bytes":
        text = _text(datum, "bytes")
        if any(ord(char) > 0xFF for char in text):
            raise Refused("invalid_bytes")
        datum = text.encode("latin-1")
    elif field == "string":
        datum = _text(datum, "string")
    elif field == "items":
        if not isinstance(datum, list):
            raise Refused("invalid_datum: items")
        datum = [_value(item, depth + 1, member_order) for item in datum]
    else:
        if not isinstance(datum, dict):
            raise Refused("invalid_datum: entries")
        entries = datum.items()
        if not member_order:
            entries = sorted(entries, key=lambda entry: entry[0].encode("utf-8", "surrogatepass"))
        datum = {_text(key, "map key"): _value(item, depth + 1, member_order) for key, item in entries}
    return {"value": {field: datum}}


def parse(document: str, member_order: bool = False):
    try:
        tree = json.loads(
            document,
            object_pairs_hook=_pairs,
            parse_int=_Number,
            parse_float=_Number,
            parse_constant=_refuse_constant,
        )
    except json.JSONDecodeError as error:
        raise Refused(f"invalid JSON: {error}") from error
    return _value(tree, member_order=member_order)


def render(datum):
    """Canonical Avro JSON for an Apache Avro Value datum."""
    union = datum["value"]
    if union is None:
        return {"value": None}
    (field, inner), = union.items()
    branch = next(name for name, member in BRANCHES.items() if member == field)
    if field == "bytes":
        inner = inner.decode("latin-1")
    elif field == "items":
        inner = [render(item) for item in inner]
    elif field == "entries":
        inner = {key: render(item) for key, item in inner.items()}
    return {"value": {branch: {field: inner}}}


class AvroJsonValueFixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = FIXTURE.read_bytes()
        cls.fixture = json.loads(cls.raw)
        cls.schema = avro.schema.parse(SCHEMA.read_text(encoding="utf-8"))

    def encode(self, datum) -> bytes:
        body = io.BytesIO()
        avro.io.DatumWriter(self.schema).write(datum, avro.io.BinaryEncoder(body))
        return PREFIX + body.getvalue()

    def decode(self, wire: bytes):
        self.assertEqual(wire[: len(PREFIX)], PREFIX)
        return avro.io.DatumReader(self.schema).read(avro.io.BinaryDecoder(io.BytesIO(wire[len(PREFIX):])))

    def test_fixture_is_the_pinned_server_copy(self):
        self.assertEqual(hashlib.sha256(self.raw).hexdigest(), FIXTURE_SHA256)
        self.assertEqual(self.fixture["fixture_schema"], "durable-workflow.server-parity-avro-json-value/v1")
        self.assertEqual(self.fixture["protocol"], {"codec": "avro", "fingerprint": PREFIX[2:].hex()})
        ids = [case["id"] for case in self.fixture["valid"] + self.fixture["invalid"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual((len(self.fixture["valid"]), len(self.fixture["invalid"])), (26, 40))

    def test_readme_names_the_git_blob_every_sdk_copy_must_have(self):
        blob = hashlib.sha1(b"blob %d\0" % len(self.raw) + self.raw).hexdigest()
        readme = (FIXTURE.parent / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"git blob `{blob}`", readme)

    def test_valid_vectors_match_the_apache_binary_writer_in_both_directions(self):
        for case in self.fixture["valid"]:
            with self.subTest(case["id"]):
                wire = base64.b64decode(case["wire_base64"], validate=True)
                self.assertEqual(self.encode(parse(case["avro_json"])), wire)
                canonical = json.dumps(render(self.decode(wire)), ensure_ascii=False)
                self.assertEqual(self.encode(parse(canonical)), wire)
                self.assertEqual(parse(canonical), parse(case["avro_json"]))

    def test_invalid_vectors_are_refused(self):
        for case in self.fixture["invalid"]:
            with self.subTest(case["id"]):
                self.assertIn(case["error"], ERRORS)
                with self.assertRaises(Refused):
                    parse(case["avro_json"])

    def test_reference_reader_is_not_vacuous(self):
        controls = (
            ('{"value":{"durable_workflow.protocol.LongValue":{"long":7}}}', b"\x04\x0e"),
            ('{"value":{"durable_workflow.protocol.DoubleValue":{"double":-0.0}}}', b"\x06" + b"\x00" * 7 + b"\x80"),
            ('{"value":{"durable_workflow.protocol.BytesValue":{"bytes":"\\u00ff"}}}', b"\x08\x02\xff"),
        )
        for document, body in controls:
            with self.subTest(document):
                self.assertEqual(self.encode(parse(document)), PREFIX + body)
        long_case = next(case for case in self.fixture["valid"] if case["id"] == "long-above-2-to-53")
        self.assertNotEqual(
            self.encode(parse(long_case["avro_json"])),
            self.encode({"value": {"long": 2**53}}),
        )


def _map_orders(datum, out):
    """Collect each map's key order from an Apache Avro Value datum, depth first."""
    union = datum["value"]
    if union is None:
        return out
    (field, inner), = union.items()
    if field == "items":
        for item in inner:
            _map_orders(item, out)
    elif field == "entries":
        out.append(list(inner))
        for item in inner.values():
            _map_orders(item, out)
    return out


class AvroJsonValueV2FixtureTest(AvroJsonValueFixtureTest):
    """The v2 vectors: the same cases, with map entries in JSON member order (server#1794)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.raw = FIXTURE_V2.read_bytes()
        cls.fixture = json.loads(cls.raw)
        cls.v1 = json.loads(FIXTURE.read_bytes())

    def test_fixture_is_the_pinned_server_copy(self):
        self.assertEqual(hashlib.sha256(self.raw).hexdigest(), FIXTURE_V2_SHA256)
        self.assertEqual(self.fixture["fixture_schema"], "durable-workflow.server-parity-avro-json-value/v2")
        self.assertEqual(self.fixture["protocol"], {"codec": "avro", "fingerprint": PREFIX[2:].hex()})
        ids = [case["id"] for case in self.fixture["valid"] + self.fixture["invalid"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual((len(self.fixture["valid"]), len(self.fixture["invalid"])), (28, 40))

    def test_valid_vectors_match_the_apache_binary_writer_in_both_directions(self):
        for case in self.fixture["valid"]:
            with self.subTest(case["id"]):
                wire = base64.b64decode(case["wire_base64"], validate=True)
                self.assertEqual(self.encode(parse(case["avro_json"], member_order=True)), wire)
                rendered = json.dumps(render(self.decode(wire)), ensure_ascii=False)
                self.assertEqual(self.encode(parse(rendered, member_order=True)), wire)
                self.assertEqual(json.loads(rendered), json.loads(case["avro_json"]))

    def test_member_order_is_what_v2_pins(self):
        kept = next(case for case in self.fixture["valid"] if case["id"] == "map-member-order-kept")
        wire = base64.b64decode(kept["wire_base64"], validate=True)
        orders = _map_orders(self.decode(wire), [])
        self.assertTrue(any(order != sorted(order, key=lambda key: key.encode("utf-8")) for order in orders))
        self.assertNotEqual(self.encode(parse(kept["avro_json"])), wire)

    def test_v1_cases_are_kept_and_decode_equal(self):
        v2 = {case["id"]: case for case in self.fixture["valid"]}
        for case in self.v1["valid"]:
            with self.subTest(case["id"]):
                self.assertIn(case["id"], v2)
                self.assertEqual(
                    self.decode(base64.b64decode(v2[case["id"]]["wire_base64"])),
                    self.decode(base64.b64decode(case["wire_base64"])),
                )
        self.assertEqual(
            [case["id"] for case in self.fixture["invalid"]],
            [case["id"] for case in self.v1["invalid"]],
        )


if __name__ == "__main__":
    unittest.main()
