"""Contracts for the featured polyglot topology, its command and its tuple."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT.parents[1] / ".github" / "workflows" / "polyglot-validation.yml"


def resolved_artifacts(**overrides: str) -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("SAMPLE_APP_")}
    environment.update(overrides)
    output = subprocess.run(
        [str(ROOT / "scripts" / "resolve-current-artifacts.sh")],
        env=environment, capture_output=True, text=True, check=True, timeout=30,
    ).stdout
    return dict(line.split("=", 1) for line in output.splitlines())


class PolyglotTopologyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tuple = json.loads((ROOT / "qualified-artifact-tuple.json").read_text())
        cls.artifacts = resolved_artifacts()
        rendered = subprocess.run(
            ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"), "config", "--format", "json"],
            env={**os.environ, **cls.artifacts, "COMPOSE_PROJECT_NAME": "polyglot-contract"},
            capture_output=True, text=True, check=True, timeout=60,
        ).stdout
        cls.services = json.loads(rendered)["services"]

    def test_tuple_drives_every_public_runtime(self) -> None:
        artifacts = self.tuple["artifacts"]
        self.assertEqual("durable-workflow.conformance.polyglot-qualified-artifact-tuple", self.tuple["schema"])
        self.assertEqual(["cli", "sdk-go", "sdk-php", "sdk-python", "sdk-rust", "sdk-typescript", "server", "waterline",
                          "workflow"], sorted(artifacts))
        go_mod = (ROOT / "go_worker" / "go.mod").read_text().splitlines()
        self.assertIn(f"require go.durable-workflow.com/sdk v{artifacts['sdk-go']}", go_mod)
        self.assertEqual(self.tuple["serverImage"], self.artifacts["DURABLE_SERVER_IMAGE"])
        self.assertEqual(artifacts["sdk-php"], self.artifacts["DURABLE_WORKFLOW_PHP_SDK_VERSION"])
        self.assertEqual(artifacts["sdk-python"], self.artifacts["DURABLE_WORKFLOW_PYTHON_SDK_VERSION"])
        self.assertEqual(artifacts["sdk-rust"], self.artifacts["DURABLE_WORKFLOW_RUST_SDK_VERSION"])
        self.assertEqual(artifacts["sdk-typescript"], self.artifacts["DURABLE_WORKFLOW_TYPESCRIPT_SDK_VERSION"])
        typescript = json.loads((ROOT / "typescript_worker" / "package.json").read_text())
        self.assertEqual(artifacts["sdk-typescript"], typescript["dependencies"]["@durable-workflow/sdk"])
        self.assertEqual(f"durable-workflow/sdk:{artifacts['sdk-php']}", self.artifacts["DURABLE_WORKFLOW_PHP_SDK_PIN"])

    def test_resolver_rejects_prerelease_overrides(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError) as refused:
            resolved_artifacts(SAMPLE_APP_RUST_SDK_VERSION="5.0.0-rc.1")
        self.assertIn("must be a stable", refused.exception.stderr)

    def test_native_server_runs_without_published_ports_or_helper_processes(self) -> None:
        server = self.services["server"]
        self.assertNotIn("ports", server)
        self.assertEqual(["8080"], server["expose"])
        self.assertEqual(["mysql"], list(server["depends_on"]))
        self.assertEqual("token", server["environment"]["DW_AUTH_DRIVER"])
        self.assertIn("/api/ready", server["healthcheck"]["test"][3])
        for service in ("bootstrap", "scheduler", "timer-queue", "redis"):
            self.assertNotIn(service, self.services)

    def test_waterline_host_is_self_contained_and_reads_the_server_api(self) -> None:
        waterline = self.services["waterline"]
        self.assertEqual(str(ROOT / "waterline"), waterline["build"]["context"])
        self.assertEqual("service", waterline["environment"]["WATERLINE_BACKEND"])
        self.assertEqual("http://server:8080", waterline["environment"]["WATERLINE_SERVER_ENDPOINT"])
        composer = json.loads((ROOT / "waterline" / "composer.lock").read_text())
        locked = {package["name"]: package["version"] for package in composer["packages"]}
        self.assertEqual(self.tuple["artifacts"]["sdk-php"], locked["durable-workflow/sdk"])
        self.assertEqual(self.tuple["artifacts"]["workflow"], locked["durable-workflow/workflow"])
        self.assertEqual(self.tuple["artifacts"]["waterline"], locked["durable-workflow/waterline"])

    def test_featured_workflow_routes_php_to_python_and_rust(self) -> None:
        worker = (ROOT / "php_worker" / "worker.php").read_text()
        environment = self.services["polyglot-workflow-worker"]["environment"]
        for name in ("'polyglot.PolyglotWorkflow'", "'polyglot.php-to-python.tally'", "'polyglot.php-to-rust.receipt'"):
            self.assertIn(name, worker)
        self.assertEqual("polyglot-workflow", environment["POLYGLOT_WORKFLOW_TASK_QUEUE"])
        self.assertEqual("polyglot-php-to-python", environment["POLYGLOT_PHP2PY_TASK_QUEUE"])
        self.assertEqual("polyglot-to-rust", environment["POLYGLOT_TO_RUST_TASK_QUEUE"])

    def test_documented_command_runs_one_journey_and_cleans_up(self) -> None:
        script = (ROOT / "scripts" / "polyglot.sh").read_text()
        for expected in ("scripts/resolve-current-artifacts.sh", "polyglot-workflow-worker", "python-activity-worker",
                         "rust-activity-worker", "pull --policy missing server", "run --rm --no-deps demo",
                         "down --volumes --remove-orphans"):
            self.assertIn(expected, script)
        workflow = WORKFLOW.read_text()
        self.assertIn("run: python3 -I conformance/polyglot/scripts/ci.py experiment polyglot\n", workflow)
        self.assertIn("run: python3 -I conformance/polyglot/scripts/ci.py experiment polyglot down\n", workflow)


if __name__ == "__main__":
    unittest.main()
