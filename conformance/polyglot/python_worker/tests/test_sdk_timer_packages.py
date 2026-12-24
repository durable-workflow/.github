"""How sdk-timers.sh replaces the Server under open runs, with a docker that only writes down its calls."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


CURRENT = {"php": "2.5.2", "python": "2.6.0", "rust": "3.5.5"}

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
versions = {runtime: os.environ.get("DURABLE_WORKFLOW_" + runtime.upper() + "_SDK_VERSION")
            for runtime in ("php", "python", "rust")}
record = {"args": args, "versions": versions,
          "application": os.environ.get("POLYGLOT_TIMER_APPLICATION"),
          "server": os.environ["DURABLE_SERVER_IMAGE"]}
with open(os.environ["FAKE_DOCKER_LOG"], "a") as stream:
    stream.write(json.dumps(record) + "\n")
if args[:2] == ["image", "inspect"]:
    if args[2] == os.environ["DURABLE_SERVER_IMAGE"]:
        print("[]")
        sys.exit(0)
    sys.exit(1)
if "run" not in args:
    sys.exit(0)
if any(script in args for script in ("/app/scripts/sdk_timers.py", "/app/scripts/sdk_activity_upgrades.py")):
    print(json.dumps({"phase": args[-2], "scenario": args[-1]}))
elif "php-same-workflow-worker" in args:
    print(json.dumps({"sdk_version": versions["php"], "reference": "constructed"}))
elif "python-workflow-worker" in args:
    print(json.dumps({"sdk_version": versions["python"]}))
elif "rust-workflow-worker" in args:
    version = versions["rust"]
    if os.environ.get("FAKE_WRONG_PACKAGE"):
        version = "9.9.9"
    print(json.dumps({"sdk_identity": "durable-workflow-rust/" + version}))
'''


@unittest.skipUnless(shutil.which("bash") and shutil.which("python3"), "runner control requires bash and Python 3")
class ServerUpgradeRunnerTest(unittest.TestCase):
    def run_control(self, *, wrong_package=False, targets=None, allow_empty=False, mode="--sdk-application-upgrades"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = root / "docker"
            docker.write_text(FAKE_DOCKER)
            docker.chmod(0o755)
            log = root / "commands.jsonl"
            environment = {**os.environ, "PATH": f"{root}:{os.environ['PATH']}",
                "FAKE_DOCKER_LOG": str(log), "SDK_TIMERS_COMPOSE_PROJECT_NAME": "owned-server-upgrade",
                "DURABLE_SERVER_IMAGE": "server:constructed", "DURABLE_PREVIOUS_SERVER_IMAGE": "server:previous",
                "DURABLE_WORKFLOW_CLI_VERSION": "0.0.1",
                "DURABLE_WORKFLOW_WORKFLOW_VERSION": "0.0.1", "DURABLE_WORKFLOW_WATERLINE_VERSION": "0.0.1",
                "DURABLE_WORKFLOW_PHP_SDK_PIN": "durable-workflow/sdk:2.5.2@target-reference"}
            for runtime, version in (CURRENT if targets is None else targets).items():
                environment[f"DURABLE_WORKFLOW_{runtime.upper()}_SDK_VERSION"] = version
            if wrong_package:
                environment["FAKE_WRONG_PACKAGE"] = "1"
            result = subprocess.run(["bash", "scripts/sdk-timers.sh", mode],
                cwd=Path(__file__).parents[2], env=environment, capture_output=True, text=True, timeout=15)
            if not allow_empty:
                self.assertTrue(log.exists(), result.stderr or result.stdout)
            records = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return result, records

    def observed(self, records, script="sdk_timers.py", *phases):
        return [record for record in records if f"/app/scripts/{script}" in record["args"]
                and (not phases or record["args"][-2] in phases)]

    def test_each_original_starts_on_the_previous_server_and_ends_on_the_current_one(self):
        result, records = self.run_control()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({json.dumps(record["versions"]) for record in records}, {json.dumps(CURRENT)})
        self.assertEqual(len([record for record in records if "build" in record["args"]]), 1)
        self.assertEqual([(record["args"][-2], record["args"][-1], record["server"], record["application"])
                          for record in self.observed(records, "sdk_timers.py", "start", "fired", "verify")], [
            (phase, name + suffix, server, application)
            for name in ("sdk-application-upgrade", "concurrent-sdk-application-upgrade")
            for phase, suffix, server, application in (
                ("start", "", "server:previous", "v1"), ("fired", "", "server:previous", "v1"),
                ("verify", "", "server:constructed", "v2"),
                ("start", "-fresh", "server:constructed", "v2"), ("verify", "-fresh", "server:constructed", "v2"))])
        self.assertTrue(any("down" in record["args"] for record in records))

    def test_the_update_views_are_checked_on_both_sides(self):
        _, records = self.run_control()
        self.assertEqual([(record["args"][-1], record["server"]) for record in records
                          if "/app/scripts/sdk_update_views.py" in record["args"]],
                         [("before_upgrade", "server:previous"), ("after_upgrade", "server:constructed")])

    def test_pending_activities_cross_the_servers_with_one_cold_replacement(self):
        result, records = self.run_control(mode="--sdk-activity-upgrades")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([(record["args"][-2], record["server"], record["application"])
                          for record in self.observed(records, "sdk_activity_upgrades.py")], [
            ("ready", "server:previous", "v1"), ("start", "server:previous", "v1"), ("retire", "server:previous", "v2"),
            ("ready", "server:constructed", "v2"), ("verify", "server:constructed", "v2"),
            ("start", "server:constructed", "v2"), ("verify", "server:constructed", "v2")])
        killed = [index for index, record in enumerate(records) if "kill" in record["args"]]
        self.assertEqual(len(killed), 1)
        self.assertLess(records.index(self.observed(records, "sdk_activity_upgrades.py", "start")[0]), killed[0])
        self.assertTrue(all(any(arg.endswith("activities/compose-sdk-upgrades.yml") for arg in record["args"])
                            for record in records if record["args"][0] == "compose"))
        self.assertTrue(any("down" in record["args"] for record in records))

    def test_a_mislabelled_package_refuses_before_any_original_and_still_cleans_up(self):
        for mode in ("--sdk-application-upgrades", "--sdk-activity-upgrades"):
            with self.subTest(mode=mode):
                result, records = self.run_control(wrong_package=True, mode=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.observed(records) or self.observed(records, "sdk_activity_upgrades.py"))
                self.assertTrue(any("down" in record["args"] for record in records))

    def test_a_missing_package_version_refuses_before_any_docker_operation(self):
        result, records = self.run_control(targets={**CURRENT, "rust": ""}, allow_empty=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(records, [])


if __name__ == "__main__":
    unittest.main()
