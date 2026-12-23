"""The histories of runs that go on after an upgrade are the ones their README describes."""

import json
import re
import unittest
from pathlib import Path

FOLDER = Path(__file__).resolve().parents[1] / "conformance/continued-runs"


class ContinuedRuns(unittest.TestCase):
    def test_every_file_is_described(self):
        readme = (FOLDER / "README.md").read_text(encoding="utf-8")
        files = sorted(path.name for path in FOLDER.glob("*.json"))
        self.assertTrue(files)
        self.assertEqual(sorted(re.findall(r"\]\(([^)]+\.json)\)", readme)), files)

    def test_the_scope_stands_before_the_signal_that_led_to_it(self):
        export = json.loads((FOLDER / "scope-after-signal.json").read_text(encoding="utf-8"))
        self.assertFalse(export["history_complete"])
        events = [(event["type"], event["payload"].get("sequence")) for event in export["history_events"]]
        table = re.findall(
            r"^\| \d+ \| `(\w+)` \| (?:(\d+) )?\|$", (FOLDER / "README.md").read_text(encoding="utf-8"), re.MULTILINE
        )
        self.assertEqual(events, [(kind, int(sequence) if sequence else None) for kind, sequence in table])
        self.assertLess(events.index(("CancellationScopeOpened", 2)), events.index(("SignalApplied", 1)))
        payloads = {event["type"]: event["payload"] for event in export["history_events"]}
        self.assertEqual(
            payloads["TimerScheduled"]["cancellation_scope_id"], payloads["CancellationScopeOpened"]["scope_id"]
        )

    def test_a_step_is_open_after_each_event_that_the_readme_names(self):
        export = json.loads((FOLDER / "changed-options.json").read_text(encoding="utf-8"))
        kinds = [event["type"] for event in export["history_events"]]
        self.assertEqual(len(kinds), 14)
        self.assertEqual(
            [kinds[position - 1] for position in (3, 6, 9, 12)],
            ["ActivityScheduled", "ChildWorkflowScheduled", "TimerScheduled", "TimerScheduled"],
        )
        self.assertEqual(kinds[-1], "WorkflowCompleted")


if __name__ == "__main__":
    unittest.main()
