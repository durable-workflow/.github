"""A listed failure counts only if it is that failure, and goes with the SDK version that has it."""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "conformance/cancellation-matrix"))
import ci  # noqa: E402
import run  # noqa: E402

KNOWN = json.loads((ROOT / "conformance/cancellation-matrix/known-failures.json").read_text())
CASE = {"id": "local.stopped_beating", "how": "stopped_beating"}
ENTRY = {"where": {"how": ["stopped_beating"]}, "says": ["these local activities ran: ['local 1', 'local 1']"], "ends": ["WorkflowCompleted"],
         "logged": "note worker.claim_aborted worker_shutdown"}


def twice(**other) -> dict:
    """What CI met: the worker gave its task away during a heartbeat."""
    return {"wrong": ["these local activities ran: ['local 1', 'local 1']"], "events": ["WorkflowStarted", "ActivityCompleted:matrix.held", "WorkflowCompleted"],
            "worker": ["local 1", "note worker.claim_aborted worker_shutdown", "local 1"], **other}


class KnownFailures(unittest.TestCase):
    def known(self, result: dict, case: dict = CASE) -> bool:
        return any(run.explains(entry, case, result) for entry in [ENTRY])

    def test_the_local_activity_that_ran_twice_is_known(self):
        self.assertTrue(self.known(twice()))

    def test_nothing_else_is(self):
        ran = twice()["wrong"][0]
        for name, result in {
            "passed": twice(wrong=[]),
            "without the log line": twice(worker=["local 1", "local 1"]),
            "with another end": twice(events=["WorkflowStarted", "WorkflowFailed"]),
            "three times": twice(wrong=["these local activities ran: ['local 1', 'local 1', 'local 1']"]),
            "with another complaint": twice(wrong=[ran, "history has the outcome of 2 local activities, not 1"]),
        }.items():
            with self.subTest(name):
                self.assertFalse(self.known(result))
        self.assertFalse(self.known(twice(), {**CASE, "how": "stopped_next"}))

    def test_a_failure_that_no_case_shows_has_to_go(self):
        shown, gone = {"known": ["issue"]}, {"known": []}
        self.assertEqual(run.fixed([{"issue": "issue"}], [gone, shown]), [])
        self.assertEqual(run.fixed([{"issue": "issue"}], [gone, gone]), ["issue"])
        self.assertEqual(run.fixed([{"issue": "issue", "sometimes": "why"}], [gone, gone]), [])

    def test_a_failure_that_shows_sometimes_has_a_reason_and_a_version(self):
        entries = [entry for by_sdk in KNOWN.values() if isinstance(by_sdk, dict) for entries in by_sdk.values() for entry in entries]
        for entry in entries + [entry for listed in KNOWN.values() if isinstance(listed, list) for entry in listed]:
            if "sometimes" in entry:
                self.assertGreater(len(str(entry["sometimes"])), 20, entry["issue"])
                self.assertIn("version", entry, entry["issue"])

    def test_an_entry_goes_with_its_version(self):
        for suite, by_sdk in KNOWN.items():
            for sdk, entries in by_sdk.items() if isinstance(by_sdk, dict) else []:
                for entry in entries:
                    if "version" in entry:
                        self.assertEqual(entry["version"], ci.PINS["artifacts"][f"sdk-{sdk}"], f"remove the entry in {suite} for {sdk} from known-failures.json: {entry['what']}")


if __name__ == "__main__":
    unittest.main()
