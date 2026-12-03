from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError


DIRECTORY = Path(__file__).resolve().parent
EVIDENCE_SCHEMA = DIRECTORY / "native-external-integrity-evidence-v1.schema.json"
FIXTURE = DIRECTORY / "payload-decode-recovery-v1.json"


def parse_json(content: str):
    def unique_fields(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError("duplicate JSON field")
            fields[key] = value
        return fields

    return json.loads(content, object_pairs_hook=unique_fields)


def verify_evidence(report):
    Draft202012Validator(parse_json(EVIDENCE_SCHEMA.read_text(encoding="utf-8"))).validate(report)
    fixture = parse_json(FIXTURE.read_text(encoding="utf-8"))
    case = next(case for case in fixture["cases"] if case["id"] == "external_payload")
    fault = case["expected_fault"]["failure"]
    sequence = fault["sequence"]
    reference = case["history"][sequence - 1]["payload"]["external_storage"]
    corrupt_bytes = case["external_object"]["before_repair"].encode("utf-8")
    expected_digest = sha256(corrupt_bytes).hexdigest()
    failure = report["failure"]
    proof = report["proof"]

    if type(failure["sequence"]) is not int or failure["sequence"] != sequence:
        raise ValueError("fault sequence differs from the fixture")
    if proof["reference"] != reference or type(proof["reference"]["size_bytes"]) is not int:
        raise ValueError("observed reference differs from the fixture")
    size = proof["object_size_bytes"]
    if type(size) is not int or size != reference["size_bytes"] or size != len(corrupt_bytes):
        raise ValueError("observed object size differs from the fixture")
    if proof["object_sha256"] != expected_digest or expected_digest == reference["sha256"]:
        raise ValueError("observed digest differs from the substituted fixture object")


def main():
    parser = argparse.ArgumentParser(description="Verify the Native digest-fault alias against the shared fixture.")
    parser.add_argument("evidence", type=argparse.FileType("r", encoding="utf-8"))
    args = parser.parse_args()
    try:
        verify_evidence(parse_json(args.evidence.read()))
    except ValidationError as error:
        field = ".".join(map(str, error.absolute_path)) or "report"
        parser.exit(1, f"Invalid integrity evidence at {field}.\n")
    except OSError:
        parser.exit(1, "Could not read the integrity evidence.\n")
    except ValueError as error:
        parser.exit(1, f"Invalid integrity evidence: {error}.\n")
    print("Native external integrity evidence passed.")


if __name__ == "__main__":
    main()
