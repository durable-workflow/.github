#!/usr/bin/env python3
"""Strict validator for shared fixtures.

Checks two things in every JSON file under the given roots:

* **Framing.** Every Avro payload blob is canonical base64 of one complete
  single-object frame: a plain Value or a protected Value, with no bytes
  left over. A blob in an object that declares an ``error`` is a refusal
  vector instead, and the reference reader must refuse it with that code.
* **Schema.** A document whose top-level ``fixture_schema`` or ``schema``
  names a published JSON Schema (one whose same property is that ``const``)
  validates against it. Schemas are found under the same roots.

    validate.py [--root LABEL=DIR]...

With no ``--root``, it checks this repository's ``conformance/`` directory and
the vendored Avro golden vectors.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import avro_frame  # noqa: E402
import corpus  # noqa: E402

REPOSITORY = HERE.parents[1]
DEFAULT_ROOTS = [
    ("conformance", REPOSITORY / "conformance"),
    ("golden", REPOSITORY / "tests" / "fixtures" / "avro-value-v1"),
]
IDENTIFIER_KEYS = ("fixture_schema", "schema")


def check_framing(case: corpus.Case) -> list[str]:
    """Problems with one blob at each place it appears, judged by the reference reader.

    The same bytes can be a refusal vector in one file and an ordinary payload
    in another, so each location is judged by what it declares.
    """
    try:
        frame = avro_frame.strict_base64(case.blob)
        if avro_frame.frame_kind(frame) == "protected":
            avro_frame.read_protected(frame)
        else:
            avro_frame.read_value(frame)
        refusal = None
    except avro_frame.FrameError as error:
        refusal = error
    problems = []
    for location in case.locations:
        declared = location.declared_error
        if declared is None and refusal is not None:
            problems.append(f"{location.label()}: malformed blob: {refusal}")
        elif declared is not None and refusal is None:
            problems.append(f"{location.label()}: refusal vector declares {declared} but the frame is well formed")
        elif declared is not None and declared != refusal.code:
            problems.append(f"{location.label()}: refusal vector declares {declared} "
                            f"but the frame is refused with {refusal.code}")
    return problems


def schemas(roots: list[tuple[str, Path]]) -> tuple[dict[tuple[str, str], tuple[str, dict]], list[str]]:
    """Published schemas keyed by (identifier property, const value)."""
    found: dict[tuple[str, str], tuple[str, dict]] = {}
    problems: list[str] = []
    for source, root in roots:
        for path in sorted(root.rglob("*.schema.json")):
            label = f"{source}:{path.relative_to(root).as_posix()}"
            try:
                schema = json.loads(path.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                problems.append(f"{label}: unreadable schema: {error}")
                continue
            for identity in _identities(schema):
                if identity in found:
                    problems.append(f"{label}: {identity[0]} {identity[1]!r} is also published by {found[identity][0]}")
                else:
                    found[identity] = (label, schema)
    return found, problems


def _identities(schema: Any) -> list[tuple[str, str]]:
    """The (identifier property, const value) pairs a schema pins."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return []
    rules = ((key, properties.get(key)) for key in IDENTIFIER_KEYS)
    return [(key, rule["const"]) for key, rule in rules
            if isinstance(rule, dict) and isinstance(rule.get("const"), str)]


def _read_document(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None  # reported by the blob collection


def _schema_problems(label: str, document: dict, schema_label: str, schema: dict) -> list[str]:
    """A document's problems against one checked schema."""
    from jsonschema import Draft202012Validator

    errors = sorted(Draft202012Validator(schema).iter_errors(document), key=lambda error: list(error.absolute_path))
    return [f"{label}#{corpus._pointer([str(part) for part in error.absolute_path])}: "
            f"does not match {schema_label}: {error.message}" for error in errors[:5]]


def check_schemas(roots: list[tuple[str, Path]]) -> tuple[list[str], int]:
    """Problems with documents that name a published schema, and how many were checked."""
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError

    published, problems = schemas(roots)
    for identity, (schema_label, schema) in list(published.items()):
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as error:
            problems.append(f"{schema_label}: invalid schema: {error.message}")
            del published[identity]
    checked = 0
    for source, root in roots:
        for path in corpus.json_files(root):
            document = None if path.name.endswith(".schema.json") else _read_document(path)
            if not isinstance(document, dict):
                continue
            label = f"{source}:{path.relative_to(root).as_posix()}"
            for key in IDENTIFIER_KEYS:
                schema_label, schema = published.get((key, document.get(key)), (None, None))
                if schema is not None:
                    checked += 1
                    problems.extend(_schema_problems(label, document, schema_label, schema))
    return problems, checked


def validate(roots: list[tuple[str, Path]]) -> dict[str, Any]:
    cases, unreadable = corpus.collect(roots)
    problems = [f"{name}: not JSON" for name in unreadable]
    for case in cases:
        problems.extend(check_framing(case))
    schema_problems, checked = check_schemas(roots)
    problems.extend(schema_problems)
    return {
        "blobs": len(cases),
        "refusal_vectors": sum(1 for case in cases if case.declared_errors()),
        "schema_documents": checked,
        "problems": problems,
    }


def parse_roots(values: list[str] | None) -> list[tuple[str, Path]]:
    if not values:
        return DEFAULT_ROOTS
    roots = []
    for value in values:
        label, separator, directory = value.partition("=")
        if not separator or not label or not Path(directory).is_dir():
            raise SystemExit(f"--root takes LABEL=DIRECTORY: {value!r}")
        roots.append((label, Path(directory)))
    return roots


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", action="append", help="LABEL=DIRECTORY to check (repeatable)")
    arguments = parser.parse_args(argv)
    result = validate(parse_roots(arguments.root))
    for problem in result["problems"]:
        print(problem, file=sys.stderr)
    print(json.dumps({key: value for key, value in result.items() if key != "problems"} | {
        "problems": len(result["problems"]),
    }))
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
