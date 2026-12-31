"""Run the Python SDK's Avro Value decoder over a corpus of payload blobs.

Prints each outcome in the codec differential harness format.
"""

import json
import re
import struct
import sys

from durable_workflow import serializer

CODE = re.compile(r"^([a-z][a-z0-9_]*)(?::|$)")


def canonical(value):
    if value is None:
        return {"null": None}
    if isinstance(value, bool):
        return {"boolean": value}
    if isinstance(value, int):
        return {"long": str(value)}
    if isinstance(value, float):
        return {"double": struct.pack(">d", value).hex()}
    if isinstance(value, (bytes, bytearray)):
        return {"bytes": bytes(value).hex()}
    if isinstance(value, str):
        return {"string": value}
    if isinstance(value, list):
        return {"array": [canonical(item) for item in value]}
    if isinstance(value, dict):
        return {"map": [[key, canonical(item)] for key, item in value.items()]}
    raise TypeError(f"unexpected decoded Python value {type(value).__name__}")


def main() -> int:
    if len(sys.argv) != 1:
        print("usage: decode.py < CORPUS.json", file=sys.stderr)
        return 2
    # A Value can have 1,024 levels.
    sys.setrecursionlimit(10_000)
    corpus = json.load(sys.stdin)
    results = []
    for case in corpus["cases"]:
        try:
            value = serializer.decode(case["blob"], "avro")
        except Exception as error:  # noqa: BLE001 - every refusal is recorded
            message = str(error)
            match = CODE.match(message)
            code = match.group(1) if match else getattr(error, "reason", None) or "untyped_error"
            results.append({
                "id": case["id"],
                "accepted": False,
                "code": code,
                "message": f"{type(error).__name__}: {message}",
            })
        else:
            results.append({"id": case["id"], "accepted": True, "value": canonical(value)})
    print(json.dumps({"sdk": "python", "results": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
