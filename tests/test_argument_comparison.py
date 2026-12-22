"""The shared argument comparison cases hold what they say, and the reference follows them."""

from __future__ import annotations

import json
import struct
import sys
import unittest
from pathlib import Path
from typing import Any

CONFORMANCE = Path(__file__).resolve().parents[1] / "conformance"
sys.path[:0] = [str(CONFORMANCE / "codec-differential"), str(CONFORMANCE / "argument-comparison")]

import avro_frame  # noqa: E402
import compare  # noqa: E402

CASES = json.loads((CONFORMANCE / "argument-comparison/cases-v1.json").read_text(encoding="utf-8"))["cases"]


def readable(value: dict[str, Any]) -> Any:
    ((kind, content),) = value.items()
    if kind == "long":
        return int(content)
    if kind == "double":
        return struct.unpack(">d", bytes.fromhex(content))[0]
    if kind == "bytes":
        return {"bytes": content}
    if kind == "array":
        return [readable(item) for item in content]
    if kind == "map":
        return {key: readable(item) for key, item in content}
    return content


class ArgumentComparisonTest(unittest.TestCase):
    def test_every_case(self) -> None:
        self.assertEqual(len(CASES), len({case["name"] for case in CASES}))
        for case in CASES:
            with self.subTest(case["name"]):
                recorded, current = (avro_frame.decode_blob(case[f"{side}_blob"]) for side in ("recorded", "current"))
                # As text, so that 2 and 2.0, or true and 1, stay different.
                self.assertEqual(json.dumps(readable(recorded)), json.dumps(case["recorded"]))
                self.assertEqual(json.dumps(readable(current)), json.dumps(case["current"]))
                self.assertEqual(compare.differences(recorded, current), case["differences"])
                self.assertEqual(compare.differences(current, recorded), case["differences"])


if __name__ == "__main__":
    unittest.main()
