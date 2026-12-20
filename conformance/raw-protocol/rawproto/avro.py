"""Avro Value codec written from the published codec contract.

Sources:
- https://durable-workflow.com/docs/polyglot/avro-value-protocol/
- https://durable-workflow.com/schemas/v2/durable_workflow.protocol.Value.v1.avsc
- docs/architecture/polyglot-codec-roundtrip.md in durable-workflow/workflow
- the Avro 1.11 specification (binary encoding, single-object encoding,
  CRC-64-AVRO fingerprint over the Parsing Canonical Form)

Python mapping: None, bool, int, float, bytes, str, list, dict[str, ...].
"""

from __future__ import annotations

import base64
import binascii
import math
import re
import struct

MAGIC = b"\xc3\x01"

# Parsing Canonical Form of durable_workflow.protocol.Value v1. The published
# .avsc is already canonical: full names, no docs, fields in order.
CANONICAL_SCHEMA = (
    '{"name":"durable_workflow.protocol.Value","type":"record","fields":[{"name":"value","type":["null",'
    '{"name":"durable_workflow.protocol.BooleanValue","type":"record","fields":[{"name":"boolean","type":"boolean"}]},'
    '{"name":"durable_workflow.protocol.LongValue","type":"record","fields":[{"name":"long","type":"long"}]},'
    '{"name":"durable_workflow.protocol.DoubleValue","type":"record","fields":[{"name":"double","type":"double"}]},'
    '{"name":"durable_workflow.protocol.BytesValue","type":"record","fields":[{"name":"bytes","type":"bytes"}]},'
    '{"name":"durable_workflow.protocol.StringValue","type":"record","fields":[{"name":"string","type":"string"}]},'
    '{"name":"durable_workflow.protocol.ArrayValue","type":"record","fields":[{"name":"items","type":'
    '{"type":"array","items":"durable_workflow.protocol.Value"}}]},'
    '{"name":"durable_workflow.protocol.MapValue","type":"record","fields":[{"name":"entries","type":'
    '{"type":"map","values":"durable_workflow.protocol.Value"}}]}]}]}'
)

_EMPTY = 0xC15D213AA4D7A795
_TABLE: list[int] = []
for _i in range(256):
    _fp = _i
    for _ in range(8):
        _fp = (_fp >> 1) ^ (_EMPTY & -(_fp & 1))
    _TABLE.append(_fp)


def crc64_avro(data: bytes) -> int:
    """CRC-64-AVRO, as defined by the Avro specification's schema fingerprints."""
    fp = _EMPTY
    for byte in data:
        fp = (fp >> 8) ^ _TABLE[(fp ^ byte) & 0xFF]
    return fp


# The frame carries the CRC-64-AVRO value least significant byte first. The
# published fingerprint e2a33dff55802237 is those eight bytes in wire order.
FINGERPRINT = struct.pack("<Q", crc64_avro(CANONICAL_SCHEMA.encode()))
HEADER = MAGIC + FINGERPRINT

NULL, BOOLEAN, LONG, DOUBLE, BYTES, STRING, ARRAY, MAP = range(8)
LONG_MIN, LONG_MAX = -(2**63), 2**63 - 1
MAX_DEPTH = 1024
MAX_VALUES = 1_048_576


class CodecError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


# --------------------------------------------------------------- encoding


def _zigzag(n: int) -> bytes:
    z = (n << 1) ^ (n >> 63)
    z &= 0xFFFFFFFFFFFFFFFF
    out = bytearray()
    while z > 0x7F:
        out.append((z & 0x7F) | 0x80)
        z >>= 7
    out.append(z)
    return bytes(out)


def _encode_value(value, out: bytearray, depth: int) -> None:
    if value is None:
        out += _zigzag(NULL)
    elif isinstance(value, bool):
        out += _zigzag(BOOLEAN) + (b"\x01" if value else b"\x00")
    elif isinstance(value, int):
        if not LONG_MIN <= value <= LONG_MAX:
            raise CodecError("integer_overflow", str(value))
        out += _zigzag(LONG) + _zigzag(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise CodecError("non_finite_float", repr(value))
        out += _zigzag(DOUBLE) + struct.pack("<d", value)
    elif isinstance(value, bytes):
        out += _zigzag(BYTES) + _zigzag(len(value)) + value
    elif isinstance(value, str):
        raw = value.encode("utf-8")
        out += _zigzag(STRING) + _zigzag(len(raw)) + raw
    elif isinstance(value, list | tuple):
        if depth >= MAX_DEPTH:
            raise CodecError("invalid_payload_framing", "nesting too deep")
        out += _zigzag(ARRAY)
        if value:
            out += _zigzag(len(value))
            for item in value:
                _encode_value(item, out, depth + 1)
        out += b"\x00"
    elif isinstance(value, dict):
        if depth >= MAX_DEPTH:
            raise CodecError("invalid_payload_framing", "nesting too deep")
        out += _zigzag(MAP)
        if value:
            for key in value:
                if not isinstance(key, str):
                    raise CodecError("invalid_map_key", repr(key))
            keys = sorted(value, key=lambda k: k.encode("utf-8"))
            out += _zigzag(len(keys))
            for key in keys:
                raw = key.encode("utf-8")
                out += _zigzag(len(raw)) + raw
                _encode_value(value[key], out, depth + 1)
        out += b"\x00"
    else:
        raise CodecError("unsupported_value_type", type(value).__name__)


def encode_frame(value) -> bytes:
    out = bytearray(HEADER)
    _encode_value(value, out, 0)
    return bytes(out)


def encode(value) -> str:
    """Encode one Value as the canonical base64 blob of a single-object frame."""
    return base64.b64encode(encode_frame(value)).decode("ascii")


def envelope(value) -> dict:
    return {"codec": "avro", "blob": encode(value)}


# --------------------------------------------------------------- decoding


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        self.values = 0

    def remaining(self) -> int:
        return len(self.data) - self.pos

    def take(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise CodecError("invalid_payload_framing", "datum cut short")
        chunk = self.data[self.pos : self.pos + n]
        self.pos += n
        return chunk

    def long(self) -> int:
        shift = 0
        z = 0
        while True:
            if self.pos >= len(self.data):
                raise CodecError("invalid_payload_framing", "varint cut short")
            b = self.data[self.pos]
            self.pos += 1
            z |= (b & 0x7F) << shift
            if not b & 0x80:
                break
            shift += 7
            if shift >= 70:
                raise CodecError("invalid_payload_framing", "varint too long")
        if z > 0xFFFFFFFFFFFFFFFF:
            raise CodecError("invalid_payload_framing", "varint overflows 64 bits")
        return (z >> 1) ^ -(z & 1)

    def count(self) -> int:
        self.values += 1
        if self.values > MAX_VALUES:
            raise CodecError("avro_value_limit_exceeded")
        return self.values

    def block_count(self) -> int:
        n = self.long()
        if n < 0:
            n = -n
            self.long()  # block size in bytes
        if n > self.remaining():
            raise CodecError("avro_block_count_exceeds_input")
        return n

    def value(self, depth: int):
        branch = self.long()
        if branch == NULL:
            return None
        if branch == BOOLEAN:
            b = self.take(1)[0]
            if b not in (0, 1):
                raise CodecError("invalid_payload_framing", "boolean byte")
            return b == 1
        if branch == LONG:
            return self.long()
        if branch == DOUBLE:
            number = struct.unpack("<d", self.take(8))[0]
            if not math.isfinite(number):
                raise CodecError("invalid_payload_framing", "non-finite double")
            return number
        if branch == BYTES:
            return self.take(self.long())
        if branch == STRING:
            try:
                return self.take(self.long()).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise CodecError("invalid_payload_framing", "string is not UTF-8") from exc
        if branch in (ARRAY, MAP):
            if depth >= MAX_DEPTH:
                raise CodecError("invalid_payload_framing", "nesting too deep")
            if branch == ARRAY:
                items = []
                while n := self.block_count():
                    for _ in range(n):
                        self.count()
                        items.append(self.value(depth + 1))
                return items
            entries: dict = {}
            while n := self.block_count():
                for _ in range(n):
                    self.count()
                    try:
                        key = self.take(self.long()).decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise CodecError("invalid_payload_framing", "map key is not UTF-8") from exc
                    # A repeated key keeps its last value, as every SDK decoder and Native do
                    # (avro-value-protocol "Map keys"). Only Avro JSON refuses it (duplicate_map_key).
                    entries[key] = self.value(depth + 1)
            return entries
        # A new branch comes with a new fingerprint, so an unknown branch under
        # the v1 fingerprint is damage (golden vector invalid_union_branch).
        raise CodecError("invalid_payload_framing", f"unknown branch {branch}")


_B64 = re.compile(r"^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$")


def decode_frame(frame: bytes):
    if len(frame) < len(HEADER) or frame[:2] != MAGIC:
        raise CodecError("invalid_payload_framing", "missing single-object magic")
    if frame[2:10] != FINGERPRINT:
        raise CodecError("unsupported_payload_schema", frame[2:10].hex())
    reader = _Reader(frame[10:])
    reader.count()
    value = reader.value(0)
    if reader.remaining():
        raise CodecError("invalid_payload_framing", f"{reader.remaining()} trailing bytes")
    return value


def decode(blob: str):
    """Decode a canonical base64 blob. Any other spelling is refused."""
    if not isinstance(blob, str) or not _B64.match(blob):
        raise CodecError("invalid_payload_framing", "not canonical base64")
    try:
        frame = base64.b64decode(blob, validate=True)
    except binascii.Error as exc:
        raise CodecError("invalid_payload_framing", "base64") from exc
    if base64.b64encode(frame).decode("ascii") != blob:
        raise CodecError("invalid_payload_framing", "non-canonical base64 padding bits")
    return decode_frame(frame)


def decode_envelope(env):
    if not isinstance(env, dict):
        raise CodecError("unsupported_payload_codec", f"not an envelope: {type(env).__name__}")
    codec = env.get("codec")
    if codec != "avro":
        raise CodecError("unsupported_payload_codec", repr(codec))
    return decode(env.get("blob"))


# --------------------------------------------------------------- Avro JSON


_PREFIX = "durable_workflow.protocol."
_BRANCH_FIELDS = {
    "BooleanValue": "boolean",
    "LongValue": "long",
    "DoubleValue": "double",
    "BytesValue": "bytes",
    "StringValue": "string",
    "ArrayValue": "items",
    "MapValue": "entries",
}


def from_avro_json(datum):
    """Convert a Value written in the Avro JSON encoding to a Python value."""
    if not isinstance(datum, dict) or set(datum) != {"value"}:
        raise CodecError("invalid_payload_framing", "not a Value record")
    union = datum["value"]
    if union is None:
        return None
    if not isinstance(union, dict) or len(union) != 1:
        raise CodecError("invalid_payload_framing", "bad union")
    (name, record), = union.items()
    short = name.removeprefix(_PREFIX)
    field = _BRANCH_FIELDS.get(short)
    if field is None or not name.startswith(_PREFIX) or set(record) != {field}:
        raise CodecError("unsupported_payload_schema", name)
    inner = record[field]
    if short == "BytesValue":
        return inner.encode("latin-1")
    if short == "ArrayValue":
        return [from_avro_json(x) for x in inner]
    if short == "MapValue":
        return {k: from_avro_json(v) for k, v in inner.items()}
    if short == "LongValue" and (isinstance(inner, bool) or not isinstance(inner, int)):
        raise CodecError("invalid_payload_framing", "long")
    if short == "DoubleValue":
        return float(inner)
    return inner
