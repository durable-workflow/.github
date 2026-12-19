"""Collect the Avro payload blobs in shared fixtures and derive probes from them.

A blob is any JSON string that is base64 text of bytes starting with the
single-object magic ``c301``, any lowercase hex string of such bytes, and any
``blob`` or ``wire_base64`` string in an object that declares an ``error``
(a refusal vector, whatever its bytes). Identical blobs are decoded once and
keep every location they were found at.

Each blob the reference reader accepts also yields probes that no conforming
decoder may accept: the frame with one zero byte appended, the frame without
its last byte, and three non-canonical base64 spellings of the same bytes.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

import avro_frame

SKIPPED_FILES = {"package-lock.json", "composer.lock"}
SKIPPED_DIRECTORIES = {"node_modules", ".git"}
BLOB_KEYS = {"blob", "wire_base64"}
_HEX_FRAME = re.compile(r"c301(?:[0-9a-f]{2}){8,}")
_BASE64_TEXT = re.compile(r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?")

# Probes derived from each accepted blob, and the bytes or text each one sends.
PROBES = (
    "trailing-zero-byte",
    "truncated-last-byte",
    "base64-noncanonical-bits",
    "base64-trailing-newline",
    "base64-unpadded",
)


@dataclass
class Location:
    source: str
    file: str
    pointer: str
    declared_error: str | None = None

    def label(self) -> str:
        return f"{self.source}:{self.file}#{self.pointer}"


@dataclass
class Case:
    id: str
    blob: str
    locations: list[Location] = field(default_factory=list)
    derived_from: str | None = None
    probe: str | None = None

    def declared_errors(self) -> set[str]:
        return {location.declared_error for location in self.locations if location.declared_error}


def json_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*.json")):
        relative = path.relative_to(root)
        if path.name in SKIPPED_FILES or SKIPPED_DIRECTORIES.intersection(relative.parts):
            continue
        yield path


def _pointer(parts: list[str]) -> str:
    return "".join("/" + part.replace("~", "~0").replace("/", "~1") for part in parts)


def _frame_text(value: str) -> str | None:
    """The base64 blob for a string that holds a single-object frame, if any."""
    if _HEX_FRAME.fullmatch(value):
        return base64.b64encode(bytes.fromhex(value)).decode("ascii")
    if len(value) < 4 or not _BASE64_TEXT.fullmatch(value):
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except binascii.Error:
        return None
    return value if raw[:2] == avro_frame.MAGIC else None


def find_blobs(document: Any) -> Iterator[tuple[str, str, str | None]]:
    """Yield ``(json_pointer, blob, declared_error)`` for every blob in a document."""

    def walk(node: Any, parts: list[str], parent: Any) -> Iterator[tuple[str, str, str | None]]:
        if isinstance(node, dict):
            for key, value in node.items():
                yield from walk(value, [*parts, str(key)], node)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                yield from walk(value, [*parts, str(index)], node)
        elif isinstance(node, str):
            found = _string_blob(node, parts[-1] if parts else "", parent)
            if found is not None:
                yield _pointer(parts), *found

    yield from walk(document, [], None)


def _string_blob(node: str, key: str, parent: Any) -> tuple[str, str | None] | None:
    """A string's blob and declared refusal: frame text, or any text a refusal vector declares."""
    declared = None
    if isinstance(parent, dict) and key in BLOB_KEYS and isinstance(parent.get("error"), str):
        declared = parent["error"]
    blob = _frame_text(node)
    if blob is None and declared is not None:
        blob = node
    return None if blob is None else (blob, declared)


def collect(roots: list[tuple[str, Path]]) -> tuple[list[Case], list[str]]:
    """Every distinct blob under the labelled roots, and files that are not JSON."""
    cases: dict[str, Case] = {}
    unreadable: list[str] = []
    for source, root in roots:
        for path in json_files(root):
            relative = path.relative_to(root).as_posix()
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                unreadable.append(f"{source}:{relative}: {error}")
                continue
            for pointer, blob, declared in find_blobs(document):
                case = cases.get(blob)
                if case is None:
                    case = cases[blob] = Case(id=f"blob-{len(cases) + 1:04d}", blob=blob)
                case.locations.append(Location(source, relative, pointer, declared))
    return list(cases.values()), unreadable


def probe_blob(blob: str, probe: str) -> str | None:
    """The probe's spelling of an accepted blob, or None when it does not apply."""
    raw = base64.b64decode(blob, validate=True)
    if probe == "trailing-zero-byte":
        return base64.b64encode(raw + b"\x00").decode("ascii")
    if probe == "truncated-last-byte":
        return base64.b64encode(raw[:-1]).decode("ascii") if len(raw) > 1 else None
    if probe == "base64-noncanonical-bits":
        # Set the lowest padding bit of the last data character.
        padding = len(blob) - len(blob.rstrip("="))
        if padding == 0:
            return None
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
        last = len(blob) - padding - 1
        return blob[:last] + alphabet[alphabet.index(blob[last]) | 1] + blob[last + 1:]
    if probe == "base64-trailing-newline":
        return blob + "\n"
    if probe == "base64-unpadded":
        stripped = blob.rstrip("=")
        return stripped if stripped != blob else None
    raise ValueError(f"unknown probe {probe}")


def derive(cases: list[Case]) -> list[Case]:
    """Probes for every case the reference reader accepts as a frame."""
    derived: list[Case] = []
    for case in cases:
        try:
            frame = avro_frame.strict_base64(case.blob)
            if avro_frame.frame_kind(frame) == "protected":
                avro_frame.read_protected(frame)
            else:
                avro_frame.read_value(frame)
        except avro_frame.FrameError:
            continue
        for probe in PROBES:
            blob = probe_blob(case.blob, probe)
            if blob is not None:
                derived.append(Case(id=f"{case.id}+{probe}", blob=blob, derived_from=case.id, probe=probe))
    return derived
