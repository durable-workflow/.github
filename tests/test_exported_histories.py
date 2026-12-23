"""The checksums of the exported histories, by the rules in their README."""

import hashlib
import json
import unittest
from pathlib import Path

FOLDER = Path(__file__).resolve().parents[1] / "conformance/exported-histories"


def until_3_76(value):
    """The form that Servers 3.0 to 3.76.0 compute the checksum over."""
    if isinstance(value, list):
        return [until_3_76(item) for item in value]
    if isinstance(value, dict):
        if sorted(value) == sorted(str(index) for index in range(len(value))):
            return [until_3_76(value[str(index)]) for index in range(len(value))]
        return {key: until_3_76(item) for key, item in value.items()}
    return value


def checksum(value):
    # These files hold no float that Python writes differently, such as 1e25.
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class ExportedHistories(unittest.TestCase):
    def test_the_checksum_covers_the_documented_form(self):
        files = sorted(FOLDER.glob("server-*.json"))
        self.assertEqual(len(files), 4)
        for path in files:
            with self.subTest(path.name):
                text = path.read_text(encoding="utf-8")
                self.assertIn('"empty_map": {}', text)
                export = json.loads(text)
                expected = export.pop("integrity")["checksum"]
                self.assertEqual(checksum(until_3_76(export) if "3.76.0" in path.name else export), expected)
                self.assertNotEqual(checksum(export), checksum(until_3_76(export)))


if __name__ == "__main__":
    unittest.main()
