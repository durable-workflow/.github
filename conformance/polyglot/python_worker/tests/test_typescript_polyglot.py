"""Contracts for the TypeScript polyglot scenario, its SDK pin and its directions."""

from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = ROOT.parents[1]
WORKFLOW = REPOSITORY / ".github" / "workflows" / "sdk-typescript-polyglot.yml"
TYPESCRIPT = ROOT / "typescript_worker"
PIN = TYPESCRIPT / "sdk-typescript.commit"
NODE_PARENT = re.compile(r"^FROM node:24@sha256:[0-9a-f]{64}(?: AS sdk)?$", re.MULTILINE)
PEERS = ("go", "php", "python", "rust")


def pinned_commit() -> str:
    return PIN.read_text().strip()


class TypescriptSdkPinTest(unittest.TestCase):
    def test_pin_is_one_full_commit(self) -> None:
        self.assertRegex(PIN.read_text(), r"^[0-9a-f]{40}\n$")

    def test_pin_lives_only_in_the_pin_file(self) -> None:
        commit = pinned_commit()
        tracked = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=REPOSITORY, capture_output=True, check=True, timeout=30,
        ).stdout.decode().split("\0")
        holders = [name for name in tracked if name and (REPOSITORY / name).is_file()
                   and commit in (REPOSITORY / name).read_text(errors="ignore")]
        self.assertEqual(["conformance/polyglot/typescript_worker/sdk-typescript.commit"], holders)

    def test_image_builds_the_pinned_commit_and_installs_only_its_tarball(self) -> None:
        dockerfile = (TYPESCRIPT / "Dockerfile").read_text()
        self.assertEqual(2, len(NODE_PARENT.findall(dockerfile)))
        for expected in (
            "COPY sdk-typescript.commit /pin/sdk-typescript.commit",
            "https://github.com/durable-workflow/sdk-typescript.git \"$commit\"",
            'test "$(git rev-parse HEAD)" = "$commit"',
            "npm ci --ignore-scripts",
            "sh test/consumers/pack.sh",
            "sha256sum --check --strict",
            "npm install --ignore-scripts",
        ):
            self.assertIn(expected, dockerfile)
        manifest = json.loads((TYPESCRIPT / "package.json").read_text())
        self.assertEqual({"@durable-workflow/sdk": "file:vendor/durable-workflow-sdk.tgz"}, manifest["dependencies"])
        self.assertNotIn("devDependencies", manifest)


class TypescriptDirectionsTest(unittest.TestCase):
    def test_every_peer_serves_both_typescript_directions(self) -> None:
        sources = {
            "go": (ROOT / "go_worker" / "matrix" / "binary.go").read_text(),
            "php": (ROOT / "php_worker" / "worker.php").read_text(),
            "python": (ROOT / "python_workflow" / "workflow.py").read_text()
            + (ROOT / "python_worker" / "activities.py").read_text(),
            "rust": (ROOT / "rust_worker" / "src" / "main.rs").read_text(),
        }
        for runtime, source in sources.items():
            with self.subTest(runtime=runtime):
                self.assertIn(f'polyglot.{runtime}-to-typescript.binary-type-roundtrip', source)
                self.assertIn('polyglot.to-typescript.binary-echo', source)
                self.assertIn(f'polyglot.typescript-to-{runtime}.binary-echo', source)
        main_go = (ROOT / "go_worker" / "matrix" / "main.go").read_text()
        self.assertIn("registerTypescriptRoundtrip(&main)", main_go)
        self.assertIn('"polyglot-to-go"', main_go)

    def test_typescript_sources_cover_every_direction(self) -> None:
        shared = (TYPESCRIPT / "src" / "shared.ts").read_text()
        driver = (TYPESCRIPT / "src" / "driver.ts").read_text()
        worker = (TYPESCRIPT / "src" / "worker.ts").read_text()
        for runtime in PEERS:
            self.assertIn(f"'polyglot.typescript-to-{runtime}.binary-echo'", shared)
        self.assertIn("'polyglot.typescript.PolyglotWorkflow'", shared)
        self.assertIn("'polyglot.to-typescript.binary-echo'", shared)
        self.assertIn("['go', 'php', 'python', 'rust', 'typescript']", worker)
        for direction in ("typescript_client_to_php_workflow", "typescript_client_to_typescript_workflow",
                          "python_client_to_typescript_workflow"):
            self.assertIn(direction, driver)
        self.assertIn("process.exitCode = failed ? 1 : 0", driver)


class TypescriptScenarioWiringTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        output = subprocess.run([str(ROOT / "scripts" / "resolve-current-artifacts.sh")],
                                capture_output=True, text=True, check=True, timeout=30).stdout
        artifacts = dict(line.split("=", 1) for line in output.splitlines() if line)
        rendered = subprocess.run(
            ["docker", "compose", "-f", str(ROOT / "docker-compose.yml"),
             "-f", str(ROOT / "docker-compose.typescript.yml"), "config", "--format", "json"],
            env={**os.environ, **artifacts, "COMPOSE_PROJECT_NAME": "typescript-contract",
                 "DURABLE_WORKFLOW_GO_SDK_VERSION": "0.0.0"},
            capture_output=True, text=True, check=True, timeout=60,
        ).stdout
        cls.services = json.loads(rendered)["services"]

    def test_overlay_runs_typescript_roles_on_their_own_queues(self) -> None:
        workflow = self.services["typescript-workflow-worker"]["environment"]
        activity = self.services["typescript-activity-worker"]["environment"]
        client = self.services["typescript-client"]
        self.assertEqual("workflow", workflow["POLYGLOT_TYPESCRIPT_MODE"])
        self.assertEqual("activity", activity["POLYGLOT_TYPESCRIPT_MODE"])
        for environment in (workflow, activity, client["environment"]):
            self.assertEqual("polyglot-typescript", environment["POLYGLOT_TYPESCRIPT_TASK_QUEUE"])
            self.assertEqual("polyglot-to-typescript", environment["POLYGLOT_TO_TYPESCRIPT_TASK_QUEUE"])
        self.assertEqual(["node", "src/driver.ts"], client["command"])
        self.assertEqual(str(TYPESCRIPT), self.services["typescript-workflow-worker"]["build"]["context"])

    def test_runner_and_ci_run_the_scenario(self) -> None:
        script = (ROOT / "scripts" / "sdk-typescript.sh").read_text()
        for expected in ("docker-compose.typescript.yml", "typescript_workflow_client.py", "typescript-client",
                         "down --volumes --remove-orphans", "sdk-typescript.commit"):
            self.assertIn(expected, script)
        workflow = WORKFLOW.read_text()
        self.assertIn("run: python3 -I conformance/polyglot/scripts/ci.py experiment sdk-typescript\n", workflow)
        self.assertIn("permissions:\n  contents: read\n", workflow)


if __name__ == "__main__":
    unittest.main()
