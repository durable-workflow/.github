"""Every suite that an SDK needs for a release installs the version that use_sdk.py wrote, and the one result tells the truth."""

import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
sys.path.insert(0, str(ROOT / "conformance"))
import no_longer_fails  # noqa: E402
import release_suites  # noqa: E402
import use_sdk  # noqa: E402

PINS = json.loads(use_sdk.TUPLE.read_text())["artifacts"]
SUITES = {name: job for name, job in yaml.safe_load((WORKFLOWS / "release-suites.yml").read_text())["jobs"].items() if name != "result"}


def steps(job: dict) -> list[dict]:
    return job.get("steps", [])


class ReleaseSuites(unittest.TestCase):
    def test_each_suite_gets_the_version_and_writes_it_in_every_job(self):
        for suite, call in SUITES.items():
            with self.subTest(suite):
                self.assertEqual(f"./.github/workflows/{suite}.yml", call["uses"])
                self.assertEqual({"sdk": "${{ inputs.sdk }}", "sdk_source": "${{ inputs.sdk_source }}"}, call["with"])
                workflow = yaml.safe_load((WORKFLOWS / f"{suite}.yml").read_text())
                for trigger in ("workflow_call", "workflow_dispatch"):
                    self.assertLessEqual({"sdk", "sdk_source"}, set(workflow[True][trigger]["inputs"]))
                # The job `server` builds an image of another Server, and installs no SDK.
                for name, job in ((name, job) for name, job in workflow["jobs"].items() if name != "server"):
                    uses = [step.get("uses", "") for step in steps(job)]
                    self.assertEqual(1, uses.count("./.github/actions/use-sdk"), name)
                    step = steps(job)[uses.index("./.github/actions/use-sdk")]
                    self.assertIn(step.get("if"), ("inputs.sdk_source", None), name)
                    self.assertIn(step["with"]["sdk"], ("${{ inputs.sdk }}", "${{ matrix.sdk }}"), name)
                    self.assertIn("inputs.sdk_source", step["with"]["source"], name)
                    # Right after the checkout, so that nothing is installed from the manifests before.
                    self.assertTrue(uses[uses.index("./.github/actions/use-sdk") - 1].startswith("actions/checkout@"), name)

    def test_every_suite_with_the_input_belongs_to_a_release(self):
        takes = {path.stem for path in WORKFLOWS.glob("*.yml") if "./.github/actions/use-sdk" in path.read_text()}
        self.assertEqual(takes, set(SUITES))

    def test_the_result_waits_for_every_suite(self):
        result = yaml.safe_load((WORKFLOWS / "release-suites.yml").read_text())["jobs"]["result"]
        self.assertEqual(set(SUITES), set(result["needs"]))
        self.assertEqual("always()", result["if"])
        for suite, call in SUITES.items():
            self.assertEqual("contains('php python rust', inputs.sdk)" if suite in release_suites.WITHOUT_GO_AND_TYPESCRIPT else None, call.get("if"), suite)

    def test_a_suite_that_failed_or_did_not_run_makes_it_red(self):
        passed = dict.fromkeys(SUITES, "success")
        go = {**passed, **dict.fromkeys(release_suites.WITHOUT_GO_AND_TYPESCRIPT, "skipped")}
        self.assertTrue(release_suites.outcome("rust", passed)[1])
        self.assertTrue(release_suites.outcome("go", go)[1])
        self.assertFalse(release_suites.outcome("rust", go)[1])
        for result in ("failure", "cancelled", "skipped"):
            with self.subTest(result):
                lines, good = release_suites.outcome("go", {**go, "lost-worker": result})
                self.assertFalse(good)
                self.assertIn(f"- lost-worker: **{result}**", lines)

    def test_the_inputs_reach_the_shell_as_variables(self):
        action = yaml.safe_load((ROOT / ".github/actions/use-sdk/action.yml").read_text())
        for run in [step["run"] for step in action["runs"]["steps"] if "run" in step]:
            self.assertNotIn("${{", run)
        for path in WORKFLOWS.glob("*.yml"):
            for job in yaml.safe_load(path.read_text())["jobs"].values():
                for step in steps(job):
                    self.assertNotRegex(step.get("run", ""), r"\$\{\{[^}]*inputs\.sdk", path.name)


class UseSdk(unittest.TestCase):
    def test_each_manifest_of_an_sdk_is_found(self):
        names = {"go": "go.durable-workflow.com/sdk v", "php": '"durable-workflow/sdk": "', "python": "durable-workflow==",
                 "rust": "durable-workflow = ", "typescript": '"@durable-workflow/sdk": "'}
        for sdk, (name, _) in use_sdk.MANIFESTS.items():
            found = use_sdk.manifests_of(sdk, PINS[f"sdk-{sdk}"])[0]
            # The fixtures in failures/ stay with the versions that recorded them.
            tracked = subprocess.run(["git", "ls-files", f"conformance/**/{name}"], cwd=ROOT, check=True, stdout=subprocess.PIPE, text=True).stdout.split()
            with self.subTest(sdk):
                self.assertEqual({ROOT / path for path in tracked if "/failures/" not in path and names[sdk] in (ROOT / path).read_text()}, set(found))

    def test_nothing_else_is_a_source(self):
        for sdk, source in (("go", "v1.35.0"), ("go", "a" * 39), ("go", "1:" + "a" * 64), ("python", "1:" + "a" * 63), ("python", "$(id)"),
                            ("python", "2.72.0; id"), ("rust", "feature"), ("java", "main"), ("typescript", "")):
            with self.subTest(sdk=sdk, source=source), mock.patch.object(sys, "argv", ["use_sdk.py", sdk, source]), self.assertRaises(SystemExit) as refused:
                use_sdk.main()
            self.assertTrue(refused.exception.code)

    def test_a_package_has_to_be_the_one_with_the_checksum(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(use_sdk, "run"):
            Path(folder, "a.whl").write_bytes(b"another one")
            with self.assertRaises(SystemExit):
                use_sdk.download("python", "1:" + "0" * 64, "dist", Path(folder))


class NoLongerFails(unittest.TestCase):
    def says(self, pins: dict) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(no_longer_fails, "TUPLE", Path(folder, "tuple.json")), redirect_stdout(io.StringIO()) as said:
            no_longer_fails.TUPLE.write_text(json.dumps(pins))
            return no_longer_fails.is_mistake("go", "the case x"), said.getvalue()

    def test_only_an_unpublished_version_may_have_fixed_a_listed_failure(self):
        for pins in ({}, {"unpublished": "php"}):
            self.assertEqual((True, "go, the case x passes: remove it from the list of known failures\n"), self.says(pins))
        mistake, said = self.says({"unpublished": "go"})
        self.assertFalse(mistake)
        self.assertRegex(said, rf"^::notice title={re.escape(no_longer_fails.TITLE)}::go, the case x passes")


if __name__ == "__main__":
    unittest.main()
