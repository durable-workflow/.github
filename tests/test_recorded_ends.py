"""The recorded ends are what their README says, with a valid checksum."""

import json
import unittest
from pathlib import Path

from tests.test_exported_histories import checksum

FOLDER = Path(__file__).resolve().parents[1] / "conformance/recorded-ends"
ENDS = {"complete": "WorkflowCompleted", "fail": "WorkflowFailed", "continue": "WorkflowContinuedAsNew"}


class RecordedEnds(unittest.TestCase):
    def test_each_file_ends_as_its_name_says(self):
        self.assertEqual({path.stem for path in FOLDER.glob("*.json")}, set(ENDS))
        for name, end in ENDS.items():
            with self.subTest(name):
                export = json.loads((FOLDER / f"{name}.json").read_text(encoding="utf-8"))
                expected = export.pop("integrity")["checksum"]
                self.assertEqual(checksum(export), expected)
                last = export["replay_body"]["history_events"][-1]
                self.assertEqual(last["type"], end)
                if name == "fail":
                    self.assertEqual(last["payload"]["exception_type"], "Refused")


if __name__ == "__main__":
    unittest.main()
