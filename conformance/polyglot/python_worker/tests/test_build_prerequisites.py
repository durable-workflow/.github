"""Build trust order for the Python worker image and its pinned source."""

from __future__ import annotations

import re
import shlex
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT.parents[1] / ".github" / "workflows"
DOCKERFILE = ROOT / "python_worker" / "Dockerfile"
PYTHON_PARENT = "python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df"
CENTRAL_COMMIT = "18783be6bef737cc778e4c7282a8797e39daa61a"
GUARD = "/bin/sh /usr/local/share/sample-app/require-fixed-bookworm-apt.sh"
PACKAGE_OPERATION = r"\bapt-get\s+(?:update|upgrade|install|purge)\b"


def instructions(source: str):
    pending = ""
    for line in source.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        instruction = pending + line
        pending = ""
        operation, _, argument = instruction.partition(" ")
        yield operation, argument.strip()


def guarded_managers(source: str) -> None:
    for operation, argument in instructions(source):
        if operation != "RUN":
            continue
        for boundary in re.finditer(PACKAGE_OPERATION, argument):
            assert argument.rfind(GUARD, 0, boundary.start()) >= 0, "Package operation precedes the guard"
            assert argument.startswith(GUARD) or argument.startswith("set -eux;"), "Guard refusal does not stop the RUN"


class PythonWorkerBuildTest(unittest.TestCase):
    source = DOCKERFILE.read_text()

    def test_every_package_operation_requires_its_own_earlier_guard(self) -> None:
        guarded_managers(self.source)
        for operation, argument in instructions(self.source):
            if operation == "RUN" and re.search(PACKAGE_OPERATION, argument):
                with self.subTest(run=argument[:60]), self.assertRaisesRegex(AssertionError, "precedes"):
                    guarded_managers("RUN " + argument.replace(GUARD, "true"))

    def test_python_parent_and_source_copy_precede_the_first_run(self) -> None:
        self.assertEqual(("FROM", PYTHON_PARENT), next(instructions(self.source)))
        self.assertLess(self.source.index("COPY .central-apt-source/docker/apt/"), self.source.index("\nRUN "))
        self.assertLess(self.source.index(GUARD), self.source.index("apt-get update"))
        self.assertLess(self.source.index("prepare-trust.py"), self.source.index("apt-get update"))

    def test_old_pip_has_only_an_offline_bootstrap_before_qualified_dependency_requests(self) -> None:
        producer = self.source.index("build-pip.py /tmp/sample-app-python-wheels")
        offline = self.source.index("--no-index --no-deps --upgrade")
        effective = self.source.index("verify-python-trust.py --pip-only")
        dependencies = self.source.index('"durable-workflow==${DURABLE_WORKFLOW_PYTHON_SDK_VERSION}"')
        self.assertLess(producer, offline)
        self.assertLess(offline, effective)
        self.assertLess(effective, dependencies)
        self.assertNotIn("--seed", self.source)
        self.assertIn('--cert "$SSL_CERT_FILE"', self.source)

    def test_cli_download_is_https_only(self) -> None:
        logical = self.source.replace("\\\n", " ")
        commands = [shlex.split(re.split(r"&&|;|\n", logical[match.start():], maxsplit=1)[0])
                    for match in re.finditer(r"\bcurl\s+(?=-)", logical)]
        commands = [arguments for arguments in commands if "https://durable-workflow.com/install.sh" in arguments]
        self.assertTrue(commands)
        for arguments in commands:
            for option in ("--proto", "--proto-redir"):
                self.assertEqual("=https", arguments[arguments.index(option) + 1])

    def test_callers_check_out_the_same_public_source_without_credentials(self) -> None:
        callers = [path for path in sorted(WORKFLOWS.glob("*.yml"))
                   if "conformance/polyglot/scripts/" in path.read_text()]
        self.assertGreaterEqual(len(callers), 11)
        for path in callers:
            source = path.read_text()
            if "name: Check out the accepted central build source" not in source:
                continue
            with self.subTest(workflow=path.name):
                marker = "name: Check out the accepted central build source"
                block = source.split(marker, 1)[1].split("\n      - ", 1)[0]
                self.assertIn("repository: durable-workflow/.github", block)
                self.assertIn("ref: " + CENTRAL_COMMIT, block)
                self.assertIn("path: conformance/polyglot/.central-apt-source", block)
                self.assertIn("persist-credentials: false", block)
        preparation = (ROOT / "scripts" / "prepare-apt-build-source.sh").read_text()
        self.assertIn(CENTRAL_COMMIT, preparation)
        self.assertIn("credential.helper=", preparation)
        self.assertIn("env -i", preparation)
        self.assertIn("sha256sum --check --strict", preparation)


if __name__ == "__main__":
    unittest.main()
