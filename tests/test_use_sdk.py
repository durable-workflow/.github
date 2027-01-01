"""Every suite that an SDK needs for a release installs the version that use_sdk.py wrote, and the one result tells the truth."""

import base64
import hashlib
import io
import json
import os
import re
import shutil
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
import install_worker  # noqa: E402
import no_longer_fails  # noqa: E402
import release_suites  # noqa: E402
import use_sdk  # noqa: E402

COMMIT = "a" * 40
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

    def test_a_job_that_tested_another_version_makes_it_red(self):
        used = [use_sdk.IN_USE, f"go 1.36.0 from {COMMIT}"]
        text, good = release_suites.installed("go", COMMIT, {"a": [used], "b": [["another notice", "x"], used]})
        self.assertTrue(good)
        self.assertEqual(f"All 2 jobs tested go 1.36.0 from {COMMIT}.", text)
        for wrong in ([], [["another notice", "x"]], [[use_sdk.IN_USE, f"go 1.35.0 from {COMMIT}"]], [used, [use_sdk.IN_USE, f"php 3.78.0 from {COMMIT}"]]):
            with self.subTest(wrong):
                text, good = release_suites.installed("go", COMMIT, {"a": [used], "b": wrong})
                self.assertFalse(good)
                self.assertIn("\n- b: ", text)
        for sdk, source in (("go", "b" * 40), ("php", COMMIT)):
            self.assertFalse(release_suites.installed(sdk, source, {"a": [used]})[1])
        self.assertFalse(release_suites.installed("go", COMMIT, {})[1])

    def test_the_result_reads_the_notices_of_the_run(self):
        def gh(command: list[str], **_) -> subprocess.CompletedProcess:
            path = command[3]
            lines = {"repos/o/r/actions/runs/7/jobs": [[1, "a"], [2, "b"]],
                     "repos/o/r/check-runs/1/annotations": [[use_sdk.IN_USE, f"rust 6.26.0 from {COMMIT}"], [no_longer_fails.TITLE, "rust, x passes"]],
                     "repos/o/r/check-runs/2/annotations": second}[path]
            return subprocess.CompletedProcess(command, 0, "".join(json.dumps(line) + "\n" for line in lines))

        for second, code, title in (([[use_sdk.IN_USE, f"rust 6.26.0 from {COMMIT}"]], 0, "every suite passed"), ([], 1, "not ready for a release")):
            with self.subTest(title), tempfile.TemporaryDirectory() as folder, redirect_stdout(io.StringIO()), mock.patch.object(subprocess, "run", gh), mock.patch.dict(os.environ, {
                    "SDK": "rust", "SOURCE": COMMIT, "NEEDS": json.dumps(dict.fromkeys(SUITES, {"result": "success"})), "GITHUB_REPOSITORY": "o/r",
                    "GITHUB_RUN_ID": "7", "GITHUB_STEP_SUMMARY": f"{folder}/summary"}):
                self.assertEqual(code, release_suites.main())
                summary = Path(folder, "summary").read_text()
                self.assertTrue(summary.startswith(f"## rust {COMMIT}: {title}\n"))
                self.assertIn("\n- rust, x passes\n", summary)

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


class Install(unittest.TestCase):
    """use_sdk.py on a copy of the manifests. Package managers and registries are stand-ins."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for sdk in use_sdk.MANIFESTS:
            for manifest in use_sdk.manifests_of(sdk, PINS[f"sdk-{sdk}"])[0]:
                copy = self.root / manifest.relative_to(use_sdk.ROOT)
                copy.parent.mkdir(parents=True, exist_ok=True)
                for file in (manifest, manifest.with_name("package-lock.json"), manifest.with_name("composer.lock")):
                    if file.exists():
                        shutil.copy(file, copy.parent)
        self.tuple = self.root / "tuple.json"
        shutil.copy(use_sdk.TUPLE, self.tuple)
        self.commands = []

    def use(self, sdk: str, source: str, *, run=None, read=None, **environment: str) -> tuple[list[Path], str]:
        """Runs the script and returns the manifests that it should have changed, and its output."""
        def ran(*command: str, cwd: Path, **_) -> str:
            self.commands.append(command)
            return (run and run(command, cwd)) or ""

        with (mock.patch.multiple(use_sdk, ROOT=self.root, TUPLE=self.tuple, run=ran, read=read), mock.patch.object(sys, "argv", ["use_sdk.py", sdk, source]),
              mock.patch.dict(os.environ, environment), redirect_stdout(io.StringIO()) as said):
            manifests = use_sdk.manifests_of(sdk, PINS[f"sdk-{sdk}"])[0]
            self.assertTrue(manifests)
            use_sdk.main()
        return manifests, said.getvalue()

    def pins(self) -> tuple[dict, str | None]:
        pins = json.loads(self.tuple.read_text())
        return pins["artifacts"], pins.get("unpublished")

    def test_go(self):
        version = "v1.36.1-0.20270101000000-aaaaaaaaaaaa"
        manifests, said = self.use("go", COMMIT, run=lambda command, _: json.dumps({"Version": version}) if "download" in command else None, GITHUB_ACTIONS="true")
        for manifest in manifests:
            self.assertIn(f"require go.durable-workflow.com/sdk {version}\n", manifest.read_text())
        self.assertEqual(len(manifests), self.commands.count(("go", "mod", "tidy")))
        self.assertEqual(({**PINS, "sdk-go": version[1:]}, "go"), self.pins())
        self.assertTrue(said.startswith(f"::notice title={use_sdk.IN_USE}::go {version[1:]} from {COMMIT}\n"))

    def test_php(self):
        about = {"name": "durable-workflow/sdk", "extra": {"durable-workflow": {"product-train": "99.1.0"}}}
        manifests, _ = self.use("php", COMMIT, read=lambda url: json.dumps(about).encode() if f"/{COMMIT}/" in url else None)
        for manifest in manifests:
            content = json.loads(manifest.read_text())
            package = content["repositories"][0]["package"]
            self.assertEqual(("99.1.0", COMMIT), (package["version"], package["dist"]["reference"]))
            self.assertIn(content["require"]["durable-workflow/sdk"][:1], ("^", "9"))
        self.assertEqual("99.1.0", self.pins()[0]["sdk-php"])
        self.assertTrue(any(command[:3] == ("composer", "update", "durable-workflow/sdk:99.1.0") for command in self.commands))

    def test_python(self):
        checksum = hashlib.sha256(b"wheel").hexdigest()

        def run(command, cwd):
            if command[0] == "gh" or "wheel" in command:
                (cwd / "durable_workflow-99.1.0-py3-none-any.whl").write_bytes(b"wheel")

        manifests, _ = self.use("python", f"5:{checksum}", run=run)
        for manifest in manifests:
            text = manifest.read_text()
            self.assertTrue((manifest.parent / "durable_workflow-99.1.0-py3-none-any.whl").exists())
            self.assertRegex(text, rf"(?m)^(\./durable_workflow-99\.1\.0\S+\.whl|--find-links \.\ndurable-workflow==99\.1\.0 \\\n    --hash=sha256:{checksum})$")
        self.assertEqual(({**PINS, "sdk-python": "99.1.0"}, "python"), self.pins())

    def test_python_from_a_commit_builds_the_same_wheel_file(self):
        self.use("python", COMMIT, run=lambda command, cwd: (cwd / "durable_workflow-99.1.0-py3-none-any.whl").write_bytes(b"wheel") and None if "wheel" in command else None)
        self.assertIn(("git", "fetch", "--quiet", "--depth", "1", "https://github.com/durable-workflow/sdk-python", COMMIT), self.commands)
        self.assertEqual("99.1.0", self.pins()[0]["sdk-python"])

    def test_rust(self):
        found = json.dumps({"packages": [{"name": "serde", "version": "1.0.0"}, {"name": "durable-workflow", "version": "99.1.0"}]})
        manifests, _ = self.use("rust", COMMIT, run=lambda *_: found)
        for manifest in manifests:
            self.assertIn(f'durable-workflow = {{ git = "https://github.com/durable-workflow/sdk-rust", rev = "{COMMIT}" }}\n', manifest.read_text())
        self.assertEqual("99.1.0", self.pins()[0]["sdk-rust"])

    def test_typescript(self):
        def run(command, cwd):
            if "pack" in command:
                (cwd / "sdk.tgz").write_bytes(b"package")
            return json.dumps({"version": "99.1.0"}) if command[0] == "tar" else None

        manifests, _ = self.use("typescript", COMMIT, run=run)
        integrity = "sha512-" + base64.b64encode(hashlib.sha512(b"package").digest()).decode()
        locks = 0
        for manifest in manifests:
            needs, lock = json.loads(manifest.read_text())["dependencies"]["@durable-workflow/sdk"], manifest.with_name("package-lock.json")
            self.assertEqual("99.1.0" if lock.exists() else "file:sdk.tgz", needs)
            if lock.exists():
                locks += 1
                package = json.loads(lock.read_text())["packages"]["node_modules/@durable-workflow/sdk"]
                self.assertEqual(("99.1.0", "file:sdk.tgz", integrity), (package["version"], package["resolved"], package["integrity"]))
        self.assertTrue(locks)
        self.assertEqual("99.1.0", self.pins()[0]["sdk-typescript"])

    def test_a_published_version_moves_the_pin(self):
        pypi = {"urls": [{"packagetype": "bdist_wheel", "digests": {"sha256": "c" * 64}}]}
        npm = {"version": "99.1.0", "dist": {"tarball": "https://registry.npmjs.org/x.tgz", "integrity": "sha512-x"}}
        rust = json.dumps({"packages": [{"name": "durable-workflow", "version": "99.1.0"}]})
        for sdk, run, read, line in (
                ("go", lambda command, _: json.dumps({"Version": "v99.1.0"}) if "download" in command else None, None, "require go.durable-workflow.com/sdk v99.1.0\n"),
                ("php", None, None, '"durable-workflow/sdk": "'), ("python", None, lambda _: json.dumps(pypi), "durable-workflow==99.1.0"),
                ("rust", lambda *_: rust, None, 'durable-workflow = "=99.1.0"\n'), ("typescript", None, lambda _: json.dumps(npm), '"@durable-workflow/sdk": "99.1.0"')):
            with self.subTest(sdk):
                manifests, said = self.use(sdk, "99.1.0", run=run, read=read)
                for manifest in manifests:
                    self.assertIn(line, manifest.read_text())
                self.assertEqual(("99.1.0", None), (self.pins()[0][f"sdk-{sdk}"], self.pins()[1]))
                self.assertIn(f"{sdk} 99.1.0 from 99.1.0\n", said)

    def test_main_is_looked_up_once_and_never_for_a_release(self):
        name = yaml.safe_load((WORKFLOWS / "release-suites.yml").read_text())["name"]
        with self.assertRaisesRegex(SystemExit, "give the commit"):
            self.use("go", "main", GITHUB_WORKFLOW=name)
        self.assertEqual([], self.commands)
        answers = {"ls-remote": f"{COMMIT}\trefs/heads/main\n", "mod": json.dumps({"Version": "v1.0.0"})}
        self.use("go", "main", run=lambda command, _: answers.get(command[1]), GITHUB_WORKFLOW="Another")
        self.assertIn(("go", "mod", "download", "-json", f"go.durable-workflow.com/sdk@{COMMIT}"), self.commands)

    def test_the_worker_of_a_suite_is_installed_from_its_manifest(self):
        for sdk, starts in (("go", "{}/worker"), ("php", "php -d xdebug.mode=off {}/worker.php"), ("python", "{0}/venv/bin/python {0}/worker.py"),
                            ("rust", "{}/target/release/some-worker"), ("typescript", "node {}/worker.mts")):
            with self.subTest(sdk), mock.patch.object(install_worker.subprocess, "run") as run:
                source = self.root / "workers" / sdk
                source.mkdir(parents=True)
                (source / "Cargo.toml").write_text('[package]\nname = "some-worker"\n')
                (source / "venv").mkdir()
                worker = self.root / "installed" / sdk
                self.assertEqual(starts.format(worker), install_worker.install_worker(source, worker.parent))
                self.assertEqual([worker] * len(run.mock_calls), [call.kwargs["cwd"] for call in run.mock_calls])
                self.assertTrue(run.called and (worker / "Cargo.toml").exists() and not (worker / "venv").exists())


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
