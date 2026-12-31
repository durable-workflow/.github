"""Strict reference reader for Durable Workflow Avro payload blobs.

The codec differential check uses this reader as an independent sixth
decoder, and the fixture validator uses it to check every shared blob's
framing. It follows the published contract rather than any SDK's code:

* the blob is canonical standard base64 (RFC 4648 section 4) with padding,
  no whitespace and zero padding bits;
* the frame is the Avro single-object magic ``c301``, the 8-byte
  CRC-64-AVRO fingerprint, and exactly one datum, with no bytes after it;
* the plain Value datum has the fixed ``durable_workflow.protocol.Value``
  branches; doubles are finite and strings and map keys are valid UTF-8;
* a decoder reads arrays and maps nested up to 1,024 levels and refuses more;
* a protected Value frame is a complete ``ProtectedValue`` record. A plain
  decoder refuses it with ``payload_envelope_unsupported``.

Decoded values use the harness's canonical tagged form: ``{"null": None}``,
``{"boolean": b}``, ``{"long": "<decimal>"}``, ``{"double": "<16 hex digits
of the IEEE 754 bits>"}``, ``{"bytes": "<hex>"}``, ``{"string": s}``,
``{"array": [...]}`` and ``{"map": [[key, value], ...]}`` in wire order.
"""

from __future__ import annotations

import base64
import binascii
import math
import re
import struct
import sys
from dataclasses import dataclass
from typing import Any

MAGIC = b"\xc3\x01"
VALUE_FINGERPRINT = bytes.fromhex("e2a33dff55802237")
PROTECTED_FINGERPRINT = bytes.fromhex("0ba70c3fd6c311ca")
HEADER_LENGTH = 10
PROTECTED_ALGORITHM = b"xchacha20poly1305-ietf"
PROTECTED_KEY_ID = re.compile(rb"[A-Za-z0-9._:-]{1,128}")

FRAMING = "invalid_payload_framing"
TRUNCATED = "truncated Avro datum"
UNSUPPORTED_SCHEMA = "unsupported_payload_schema"
ENVELOPE_UNSUPPORTED = "payload_envelope_unsupported"
BLOCK_COUNT = "avro_block_count_exceeds_input"

# The most levels of arrays and maps that an SDK's decoder reads.
MAX_LEVELS = 1024
# Reading and comparing a Value takes up to three Python frames for each level.
sys.setrecursionlimit(max(sys.getrecursionlimit(), 10_000))

BRANCHES = ("null", "boolean", "long", "double", "bytes", "string", "array", "map")
_BASE64 = re.compile(r"[A-Za-z0-9+/]*={0,2}")


class FrameError(ValueError):
    """A blob refused by the reference reader, with its contract code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class Protected:
    """The fields of a well-formed protected Value frame."""

    key_id: str
    nonce: bytes
    ciphertext: bytes


def strict_base64(blob: str) -> bytes:
    """Decode canonical standard base64 text, refusing every other spelling."""
    if not isinstance(blob, str) or blob == "":
        raise FrameError(FRAMING, "Avro payload is empty")
    if len(blob) % 4 or not _BASE64.fullmatch(blob):
        raise FrameError(FRAMING, "payload blob is not canonical padded standard base64")
    try:
        raw = base64.b64decode(blob, validate=True)
    except binascii.Error as error:
        raise FrameError(FRAMING, f"payload blob is not base64: {error}") from None
    if base64.b64encode(raw).decode("ascii") != blob:
        raise FrameError(FRAMING, "payload blob has non-zero base64 padding bits")
    return raw


def frame_kind(frame: bytes) -> str:
    """``value`` or ``protected`` for a frame header, or refuse it."""
    if len(frame) < HEADER_LENGTH or frame[:2] != MAGIC:
        raise FrameError(FRAMING, "expected Avro single-object magic c301")
    fingerprint = frame[2:HEADER_LENGTH]
    if fingerprint == VALUE_FINGERPRINT:
        return "value"
    if fingerprint == PROTECTED_FINGERPRINT:
        return "protected"
    raise FrameError(UNSUPPORTED_SCHEMA, f"unknown CRC-64-AVRO fingerprint {fingerprint.hex()}")


def decode_blob(blob: str) -> dict[str, Any]:
    """Decode a plain Value blob as an SDK's untyped decoder must."""
    frame = strict_base64(blob)
    if frame_kind(frame) == "protected":
        read_protected(frame)
        raise FrameError(ENVELOPE_UNSUPPORTED, "protected Value frames are not plain Values")
    value, levels = _read(frame)
    if levels > MAX_LEVELS:
        raise FrameError(FRAMING, f"Avro Value nesting exceeds {MAX_LEVELS} levels")
    return value


def read_value(frame: bytes) -> dict[str, Any]:
    """Read a complete Value frame, also one with more levels than a decoder reads."""
    return _read(frame)[0]


def _read(frame: bytes) -> tuple[dict[str, Any], int]:
    reader = _Reader(frame, HEADER_LENGTH)
    value = reader.value()
    reader.end()
    return value, reader.levels


def read_protected(frame: bytes) -> Protected:
    """Read a protected frame's record strictly; every fault is envelope_unsupported."""
    reader = _Reader(frame, HEADER_LENGTH)
    try:
        version = reader.long()
        algorithm = reader.raw_bytes()
        key_id = reader.raw_bytes()
        nonce = reader.raw_bytes()
        ciphertext = reader.raw_bytes()
        reader.end()
    except FrameError:
        raise FrameError(ENVELOPE_UNSUPPORTED, "invalid protected Value v1 frame") from None
    if (
        version != 1
        or algorithm != PROTECTED_ALGORITHM
        or not PROTECTED_KEY_ID.fullmatch(key_id)
        or len(nonce) != 24
        or len(ciphertext) < 16
    ):
        raise FrameError(ENVELOPE_UNSUPPORTED, "invalid protected Value v1 frame")
    return Protected(key_id.decode("ascii"), nonce, ciphertext)


class _Reader:
    def __init__(self, data: bytes, pos: int) -> None:
        self.data = data
        self.pos = pos
        self.levels = 0

    def remaining(self) -> int:
        return len(self.data) - self.pos

    def end(self) -> None:
        if self.remaining():
            raise FrameError(FRAMING, f"{self.remaining()} trailing bytes after the Avro datum")

    def byte(self) -> int:
        if self.pos >= len(self.data):
            raise FrameError(FRAMING, TRUNCATED)
        value = self.data[self.pos]
        self.pos += 1
        return value

    def long(self) -> int:
        shift = 0
        accumulated = 0
        while True:
            byte = self.byte()
            if shift == 63 and byte > 1:
                raise FrameError(FRAMING, "Avro long exceeds 64 bits")
            accumulated |= (byte & 0x7F) << shift
            if byte < 0x80:
                return (accumulated >> 1) ^ -(accumulated & 1)
            shift += 7

    def raw_bytes(self) -> bytes:
        length = self.long()
        if length < 0:
            raise FrameError(FRAMING, f"negative Avro length {length}")
        if length > self.remaining():
            raise FrameError(FRAMING, TRUNCATED)
        start = self.pos
        self.pos += length
        return self.data[start:self.pos]

    def text(self) -> str:
        try:
            return self.raw_bytes().decode("utf-8")
        except UnicodeDecodeError:
            raise FrameError(FRAMING, "Avro string is not valid UTF-8") from None

    def block_header(self) -> tuple[int, int | None]:
        """An array or map block's item count and, for a sized block, its byte size."""
        count = self.long()
        if count >= 0:
            return count, None
        size = self.long()
        if size < 0 or size > self.remaining():
            raise FrameError(FRAMING, f"Avro block size {size} exceeds the remaining input")
        return -count, size

    def blocks(self, read_item) -> list[Any]:
        items: list[Any] = []
        while True:
            count, size = self.block_header()
            if count == 0:
                return items
            if count > self.remaining():
                raise FrameError(BLOCK_COUNT, f"Avro block count {count} exceeds the remaining input")
            start = self.pos
            for _ in range(count):
                items.append(read_item())
            if size is not None and self.pos - start != size:
                raise FrameError(FRAMING, f"Avro block declared {size} bytes but its items used {self.pos - start}")

    def value(self, level: int = 1) -> dict[str, Any]:
        branch = self.long()
        if not 0 <= branch < len(BRANCHES):
            raise FrameError(FRAMING, f"invalid Value union branch {branch}")
        name = BRANCHES[branch]
        if name == "null":
            return {"null": None}
        if name == "boolean":
            byte = self.byte()
            if byte > 1:
                raise FrameError(FRAMING, f"invalid Avro boolean byte 0x{byte:02x}")
            return {"boolean": byte == 1}
        if name == "long":
            return {"long": str(self.long())}
        if name == "double":
            if self.remaining() < 8:
                raise FrameError(FRAMING, TRUNCATED)
            bits = self.data[self.pos:self.pos + 8]
            self.pos += 8
            if not math.isfinite(struct.unpack("<d", bits)[0]):
                raise FrameError(FRAMING, "Avro Value doubles must be finite")
            return {"double": bits[::-1].hex()}
        if name == "bytes":
            return {"bytes": self.raw_bytes().hex()}
        if name == "string":
            return {"string": self.text()}
        self.levels = max(self.levels, level)
        if name == "array":
            return {"array": self.blocks(lambda: self.value(level + 1))}
        return {"map": self.blocks(lambda: [self.text(), self.value(level + 1)])}


def canonical_equal(left: Any, right: Any) -> bool:
    """Whether two canonical values are the same Avro datum.

    Avro maps are unordered, so map entries compare by key. A map that repeats
    a key keeps its last value, as every SDK decoder does.
    """
    return normalize(left) == normalize(right)


def normalize(value: Any) -> Any:
    if not isinstance(value, dict) or len(value) != 1:
        return ("invalid", repr(value))
    (kind, item), = value.items()
    if kind == "array" and isinstance(item, list):
        return ("array", tuple(normalize(element) for element in item))
    if kind == "map" and isinstance(item, list):
        entries: dict[bytes, Any] = {}
        for entry in item:
            if not (isinstance(entry, list) and len(entry) == 2 and isinstance(entry[0], str)):
                return ("invalid", repr(value))
            entries[entry[0].encode("utf-8", "surrogatepass")] = normalize(entry[1])
        return ("map", tuple(sorted(entries.items())))
    if kind in ("long", "double", "bytes", "string", "boolean", "null"):
        return (kind, item)
    return ("invalid", repr(value))
