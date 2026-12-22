"""Offline checks of the scenario registry and the known-failures list."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from rawproto.scenarios import SCENARIOS

HERE = Path(__file__).resolve().parent.parent


class RegistryTest(unittest.TestCase):
    def test_every_scenario_has_at_least_two_orderings(self):
        self.assertGreaterEqual(len(SCENARIOS), 15)
        for scenario in SCENARIOS.values():
            with self.subTest(scenario=scenario.name):
                self.assertGreaterEqual(len(scenario.orderings), 2)
                self.assertTrue(scenario.docs, "each scenario names the docs it is derived from")

    def test_known_failures_name_real_orderings_and_server_issues(self):
        data = json.loads((HERE / "known-failures.json").read_text())
        self.assertEqual(data["schema"], "durable-workflow.raw-protocol-known-failures/v1")
        seen = set()
        for entry in data["known_failures"]:
            with self.subTest(ordering=entry["ordering"]):
                scenario, ordering = entry["ordering"].split("/")
                self.assertIn(ordering, SCENARIOS[scenario].orderings)
                self.assertRegex(entry["issue"], r"^https://github\.com/durable-workflow/server/issues/\d+$")
                self.assertNotIn(entry["ordering"], seen)
                seen.add(entry["ordering"])


if __name__ == "__main__":
    unittest.main()
