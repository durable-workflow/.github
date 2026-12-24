"""The issue for a failed nightly run names what repeats each failure."""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "conformance/cancellation-matrix"))
import messages  # noqa: E402
import report_failures  # noqa: E402


class NightlyFailures(unittest.TestCase):
    def test_a_failure_comes_with_its_seed_and_its_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, results in {
                "messages-20811300-300-100": [{"id": messages.program(20811342)["id"], "wrong": "it stands still\n(waiting)"}, {"id": "r20811343", "wrong": ""}],
                "upgrade-20811600-180-100": [{"id": "r20811732", "wrong": "row 3 changed"}],
                "messages-named-0": [{"id": "race.a", "wrong": "a: [1, 0] of 2"}],
                "values": [{"id": "keyword.pad", "wrong": "x came `back`"}, {"id": "memo.map", "wrong": ""}],
            }.items():
                Path(directory, f"{name}.json").write_text(json.dumps(results))
            failed = report_failures.failures(Path(directory))
        text = report_failures.text("rust", failed, "https://example.test/run")
        self.assertEqual(4, len(failed))
        self.assertIn("`message_run.py --sdk rust --programs 20811732:1 --cache 100`, first with `--begin FILE`", text)
        self.assertIn("`r20811342`: `it stands still (waiting)`\n  `message_run.py --sdk rust --programs 20811342:1 --cache 100`", text)
        self.assertIn("`message_run.py --sdk rust --programs named --only '^race.a$' --cache 0`", text)
        self.assertIn("`x came 'back'`\n  `value_run.py --sdk rust --only '^keyword.pad$'`", text)
        self.assertNotIn("20811343", text)

    def test_a_long_list_is_cut(self):
        failed = [{"report": "messages-1-60-0", "id": f"r{number}", "wrong": "it stands still"} for number in range(25)]
        text = report_failures.text("go", failed, "https://example.test/run")
        self.assertEqual(20, text.count("--programs"))
        self.assertIn("and 5 more", text)

    def test_only_a_finished_run_of_the_last_day_counts(self):
        now = datetime(2026, 12, 25, 6, tzinfo=timezone.utc)
        old = {"createdAt": "2026-12-24T03:20:00Z", "status": "completed", "url": "old"}
        new = {"createdAt": "2026-12-25T03:20:00Z", "status": "completed", "url": "new"}
        self.assertEqual("new", report_failures.last_night([old, new], now)["url"])
        for runs in ([], [old], [old, {**new, "status": "in_progress"}]):
            with self.subTest(runs=runs), self.assertRaises(SystemExit):
                report_failures.last_night(runs, now)

    def test_other_jobs_that_failed_get_an_issue_too(self):
        run = {"url": "https://example.test/run"}
        jobs = [{"name": "Messages (Go)", "conclusion": "failure"}, {"name": "Messages (PHP)", "conclusion": "failure"},
                {"name": "Messages (Rust)", "conclusion": "success"}, {"name": "Cancellation matrix (TypeScript)", "conclusion": "timed_out"}]
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "messages-go").mkdir()
            Path(directory, "messages-go/values.json").write_text(json.dumps([{"id": "keyword.pad", "wrong": "x"}]))
            issues = report_failures.report(Path(directory), run, jobs)
        self.assertEqual(["A nightly program fails with the Go SDK", "The nightly cancellation matrix fails"], [title for title, _ in issues])
        # PHP's job failed without a report, for example while it was built.
        self.assertTrue(issues[1][1].endswith("- Messages (PHP)\n- Cancellation matrix (TypeScript)"))


if __name__ == "__main__":
    unittest.main()
