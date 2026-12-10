"""The closed CI entry points refuse anything outside their fixed steps."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT.parents[1] / ".github" / "workflows"
SPEC = importlib.util.spec_from_file_location("conformance_ci", ROOT / "scripts" / "ci.py")
ci = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ci)


def run_lines(source: str) -> list[str]:
    """Workflow lines with each folded `run: >-` block joined into one line."""
    lines, joined = source.splitlines(), []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.rstrip().endswith("run: >-"):
            indent = len(line) - len(line.lstrip())
            parts = []
            while index < len(lines) and len(lines[index]) - len(lines[index].lstrip()) > indent:
                parts.append(lines[index].strip())
                index += 1
            line = line.rstrip()[:-2] + " ".join(parts)
        joined.append(line)
    return joined


class CiEntryTest(unittest.TestCase):
    def run_step(self, *argv: str) -> tuple[int, str]:
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            return ci.main(list(argv)), error.getvalue()

    def test_unknown_steps_and_experiments_refuse(self) -> None:
        self.assertEqual(2, self.run_step("bash")[0])
        self.assertEqual(2, self.run_step("experiment", "resolve-current-artifacts")[0])
        self.assertEqual(2, self.run_step("experiment", "--unknown", "x", "polyglot")[0])
        self.assertEqual(2, self.run_step("cleanup-activity-recovery", "everything")[0])

    def test_temporary_paths_stay_inside_the_runner_temp_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"RUNNER_TEMP": temp}):
            self.assertEqual(str(Path(temp) / "proof"), ci.runner_temp("proof"))
            for name in ("", "../proof", "a/b", ".hidden"):
                with self.subTest(name=name), self.assertRaises(ci.Usage):
                    ci.runner_temp(name)

    def test_experiment_passes_arguments_and_temporary_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, {"RUNNER_TEMP": temp}), \
                mock.patch.object(ci.subprocess, "run") as run:
            run.return_value.returncode = 0
            code, _ = self.run_step("experiment", "--temp-env", "RESULT=proof", "--temp-result-dir", "recovery",
                                    "sdk-activity-recovery", "--go-preview")
        self.assertEqual(0, code)
        command, = run.call_args.args
        self.assertEqual([str(ROOT / "scripts" / "sdk-activity-recovery.sh"), "--go-preview",
                          "--result-dir", str(Path(temp) / "recovery")], command)
        self.assertEqual(str(Path(temp) / "proof"), run.call_args.kwargs["env"]["RESULT"])

    def test_every_workflow_step_names_a_known_entry_point(self) -> None:
        used = set()
        for path in WORKFLOWS.glob("*.yml"):
            for line in run_lines(path.read_text()):
                if "conformance/polyglot/scripts/ci.py " in line:
                    words = line.split("ci.py ", 1)[1].split()
                    used.add(words[0])
                    if words[0] == "experiment":
                        rest = words[1:]
                        while rest[0].startswith("--"):
                            rest = rest[2:]
                        self.assertIn(rest[0], ci.EXPERIMENTS)
        self.assertEqual(set(ci.STEPS), used)


if __name__ == "__main__":
    unittest.main()
