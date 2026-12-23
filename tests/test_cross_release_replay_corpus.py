from __future__ import annotations

import copy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from jsonschema import Draft202012Validator, ValidationError
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "conformance" / "cross-release-replay"
SETS = CORPUS.relative_to(ROOT) / "sets"
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
HOST_PATH = re.compile(
    r"(?:(?<![\w:/])|(?<=file://))/"
    r"(?:home|Users|tmp|root|private/(?:tmp|var)|var/(?:tmp|folders|lib/jenkins)|"
    r"workspace|workspaces|mnt|runner)/"
    r"|(?<!\w)[a-z]:[\\/](?:Users|Temp|Windows|a|workspace|workspaces|runner)[\\/]",
    re.IGNORECASE,
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def validator(name):
    schema = read_json(CORPUS / name)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def check_file(path, digest):
    if not path.is_file():
        raise ValueError(f"missing history file {path.name}")
    body = path.read_bytes()
    if sha256(body).hexdigest() != digest:
        raise ValueError(f"history checksum mismatch for {path.name}")
    if contains_host_path(json.loads(body)):
        raise ValueError(f"local absolute path in retained history {path.name}")


def contains_host_path(value):
    if isinstance(value, str):
        return HOST_PATH.search(value) is not None
    if isinstance(value, dict):
        return any(contains_host_path(key) or contains_host_path(item) for key, item in value.items())
    if isinstance(value, list):
        return any(map(contains_host_path, value))
    return False


def version_order(artifact):
    registry = artifact["registry"]
    raw = artifact["version"]
    if registry in ("pypi", "packagist"):
        version = Version(raw)
        return version, not version.is_prerelease
    value = raw.removeprefix("v") if registry == "go-module-proxy" else raw
    match = SEMVER.fullmatch(value)
    if match is None:
        raise ValueError(f"invalid registry version {raw}")
    major, minor, patch, prerelease = match.groups()
    identifiers = tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in prerelease.split(".")
    ) if prerelease else ()
    stable = prerelease is None
    return (int(major), int(minor), int(patch), stable, identifiers), stable


def check_predecessor(document):
    predecessor = document["predecessor"]
    if predecessor is None:
        return
    artifact = document["artifact"]
    if any(predecessor[field] != artifact[field] for field in ("registry", "package")):
        raise ValueError("predecessor must identify the same registry package")
    prior_order, stable = version_order(predecessor)
    if not stable or prior_order >= version_order(artifact)[0]:
        raise ValueError("predecessor must name an earlier stable registry version")


def check_one_set_per_package(manifests):
    kept = {}
    for path in manifests:
        package = (path.parts[-5], path.parts[-4], path.parts[-2])
        if package in kept:
            raise ValueError(f"only the newest release keeps a set, remove {kept[package]} or {path.parts[-3]}")
        kept[package] = path.parts[-3]


def terminal_command(terminal):
    match terminal["status"]:
        case "completed":
            return "complete_workflow", "result", terminal["result"]
        case "failed":
            return "fail_workflow", "failure_type", terminal["failure"]["type"]
        case "continued_as_new":
            return "continue_as_new", "arguments", terminal["arguments"]


def check_set(directory, document, policy, schema):
    schema.validate(document)
    artifact = document["artifact"]
    key = (document["sdk"], document["package_key"], artifact["version"], document["runtime"]["backend"])
    if tuple(directory.parts[-4:]) != key:
        raise ValueError("set path does not match the exact package, version and backend")
    check_predecessor(document)
    for name, case in document["cases"].items():
        family, _, variant = name.partition("@")
        if policy["golden_family"][family] != case["golden_family"] or (variant or "default") != case["variant"]:
            raise ValueError(f"wrong golden family or variant for {name}")
        check_file(directory / f"{name}.json", case["sha256"])
        decisions = case["decisions"]
        if [decision["index"] for decision in decisions] != list(range(1, len(decisions) + 1)):
            raise ValueError(f"non-contiguous decision indices in {name}")
        sequence = [decision["history_sequence"] for decision in decisions]
        checkpoint = case["checkpoint_history_sequence"]
        if sequence != sorted(set(sequence)) or not sequence[0] < checkpoint <= sequence[-1]:
            raise ValueError(f"expected ordered decisions before and from the checkpoint in {name}")
        command = decisions[-1]["commands"][-1]
        kind, field, value = terminal_command(case["terminal"])
        if command["command_type"] != kind or command["authored"].get(field) != value:
            raise ValueError(f"terminal outcome differs from the last authored command in {name}")
    for name, control in document["controls"].items():
        check_file(directory / "controls" / f"{name}.json", control["sha256"])
        expected = control["expected"]
        if expected["recorded"] == expected["replayed"]:
            raise ValueError(f"the {name} control must change the command type")


def git(repository, *args):
    return subprocess.check_output(["git", "-C", str(repository), *args], text=True).strip()


def protect_published_sets(repository, base):
    for name in git(repository, "diff", "--name-only", "--no-renames", base, "--", str(SETS)).splitlines():
        set_path = Path(name).relative_to(SETS)
        if len(set_path.parts) < 5:
            continue
        manifest = SETS.joinpath(*set_path.parts[:4], "manifest.json")
        # A newer release's set replaces the whole set. Nothing else may change it.
        if git(repository, "ls-tree", base, "--", str(manifest)) and (repository / manifest.parent).exists():
            raise ValueError(f"published replay set is immutable: {manifest.parent}")


class CrossReleaseReplayCorpusTest(unittest.TestCase):
    def setUp(self):
        self.policy = read_json(CORPUS / "manifest.json")
        self.policy_schema = validator("manifest.schema.json")
        self.set_schema = validator("set-manifest.schema.json")

    def test_policy_and_retained_sets(self):
        self.policy_schema.validate(self.policy)
        if base := os.environ.get("CROSS_RELEASE_REPLAY_BASE"):
            protect_published_sets(ROOT, base)
        retained = sorted((CORPUS / "sets").glob("*/*/*/*/manifest.json"))
        check_one_set_per_package(retained)
        for path in retained:
            check_set(path.parent, read_json(path), self.policy, self.set_schema)

    def sample(self, directory):
        payload = {"codec": "avro", "blob": "wwHioz3/VYAiNwA="}
        activity = {
            "sequence": 1, "command_type": "schedule_activity",
            "authored": {"activity_type": "fixture", "arguments": payload, "options": {}},
        }
        complete = {
            "sequence": None, "command_type": "complete_workflow",
            "authored": {"result": payload},
        }
        body = b'{"synthetic": true}\n'
        digest = sha256(body).hexdigest()
        cases = {}
        directory.mkdir(parents=True)
        for family in self.policy["families"]:
            (directory / f"{family}.json").write_bytes(body)
            cases[family] = {
                "golden_family": self.policy["golden_family"][family], "variant": "default", "sha256": digest,
                "checkpoint_history_sequence": 3,
                "decisions": [
                    {"index": 1, "history_sequence": 2, "commands": [activity]},
                    {"index": 2, "history_sequence": 4, "commands": [complete]},
                ],
                "terminal": {"status": "completed", "result": payload},
            }
        (directory / "controls").mkdir()
        (directory / "controls" / "reorder-after-restart.json").write_bytes(body)
        return {
            "schema": "durable-workflow.cross-release-replay-set.v1",
            "sdk": "rust",
            "package_key": "durable-workflow",
            "artifact": {
                "registry": "crates.io", "package": "durable-workflow",
                "version": "5.4.0", "artifact_sha256": "a" * 64,
            },
            "source_revision": "c" * 40,
            "predecessor": None,
            "runtime": {"kind": "native", "backend": "sqlite", "version": "3.35.0", "image_index": "sha256:" + "d" * 64},
            "cases": cases,
            "controls": {"reorder-after-restart": {"sha256": digest, "expected": {
                "type": "workflow_history_shape_mismatch", "history_sequence": 4,
                "recorded": "schedule_activity", "replayed": "start_timer",
            }}},
        }

    def test_missing_and_changed_history_are_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "rust" / "durable-workflow" / "5.4.0" / "sqlite"
            document = self.sample(directory)
            check_set(directory, document, self.policy, self.set_schema)
            path = directory / "single-activity.json"
            path.unlink()
            with self.assertRaisesRegex(ValueError, "missing history file"):
                check_set(directory, document, self.policy, self.set_schema)
            path.write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "history checksum mismatch"):
                check_set(directory, document, self.policy, self.set_schema)

    def test_single_activity_completes_after_its_checkpoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "rust" / "durable-workflow" / "5.4.0" / "sqlite"
            document = self.sample(directory)
            path = directory / "single-activity.json"
            case = document["cases"]["single-activity"]
            payload = case["terminal"]["result"]
            history = [
                {"sequence": 1, "type": "WorkflowStarted"},
                {"sequence": 2, "type": "ActivityScheduled", "payload": {"sequence": 1, "arguments": payload}},
                {"sequence": 3, "type": "ActivityCompleted", "payload": {"sequence": 1, "result": payload}},
                {"sequence": 4, "type": "WorkflowCompleted", "payload": {"output": payload}},
            ]
            path.write_text(json.dumps({"history_events": history}))
            case["sha256"] = sha256(path.read_bytes()).hexdigest()
            case["decisions"][0]["history_sequence"] = 1
            case["decisions"][1]["history_sequence"] = 3
            check_set(directory, document, self.policy, self.set_schema)

    def test_exports_and_controls_refuse_private_host_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "rust" / "durable-workflow" / "5.4.0" / "sqlite"
            document = self.sample(directory)
            export = directory / "single-activity.json"
            for trace in (
                "#0 /home/build/project/src/app.php(7)",
                "/tmp/fixture/app.php", "/root/project/app.php", "/Users/build/app.php",
                "file:///private/tmp/sdk/app.php", "D:\\a\\project\\src\\app.php",
                "C:\\Users\\build\\app.php", "/workspace/project/app.php",
            ):
                with self.subTest(trace=trace):
                    export.write_text(json.dumps({"failure": {"stack_trace": trace}}))
                    document["cases"]["single-activity"]["sha256"] = sha256(export.read_bytes()).hexdigest()
                    with self.assertRaisesRegex(ValueError, "local absolute path"):
                        check_set(directory, document, self.policy, self.set_schema)
            export.write_text(json.dumps({"failure": {
                "stack_trace": "#0 /app/fixture/app.php(7)",
                "guide": "https://example.invalid/home/help",
            }}))
            document["cases"]["single-activity"]["sha256"] = sha256(export.read_bytes()).hexdigest()
            check_set(directory, document, self.policy, self.set_schema)
            control = directory / "controls" / "reorder-after-restart.json"
            control.write_text(json.dumps({"failure": ["#0 /private/var/build/app.php(7)"]}))
            document["controls"]["reorder-after-restart"]["sha256"] = sha256(control.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "local absolute path"):
                check_set(directory, document, self.policy, self.set_schema)

    def test_mismatched_path_decisions_and_shape_control_are_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "rust" / "durable-workflow" / "5.4.0" / "sqlite"
            original = self.sample(directory)
            tests = (
                ("exact package, version and backend", lambda entry: entry["runtime"].update(backend="pgsql")),
                ("golden family or variant", lambda entry: entry["cases"]["single-activity"].update(variant="ab")),
                ("golden family or variant", lambda entry: entry["cases"]["single-activity"].update(golden_family="wait-condition")),
                ("ordered decisions", lambda entry: entry["cases"]["single-activity"]["decisions"][0].update(history_sequence=5)),
                ("ordered decisions", lambda entry: entry["cases"]["single-activity"].update(checkpoint_history_sequence=5)),
                ("change the command type", lambda entry: entry["controls"]["reorder-after-restart"]["expected"].update(replayed="schedule_activity")),
                ("terminal outcome differs", lambda entry: entry["cases"]["single-activity"]["terminal"].update(result={"codec": "avro", "blob": "YQ=="})),
            )
            for expected, change in tests:
                with self.subTest(expected=expected):
                    document = copy.deepcopy(original)
                    change(document)
                    with self.assertRaisesRegex(ValueError, expected):
                        check_set(directory, document, self.policy, self.set_schema)

    def test_predecessor_identity_and_registry_order(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "rust" / "durable-workflow" / "5.4.0" / "sqlite"
            document = self.sample(directory)
            prior = {**document["artifact"], "version": "5.3.1"}
            document["predecessor"] = prior
            check_set(directory, document, self.policy, self.set_schema)
            for fields, expected in (
                ({"package": "other"}, "same registry package"),
                ({"version": "5.10.0"}, "earlier stable registry version"),
                ({"version": "5.3.0-rc.1"}, "earlier stable registry version"),
            ):
                document["predecessor"] = {**prior, **fields}
                with self.assertRaisesRegex(ValueError, expected):
                    check_set(directory, document, self.policy, self.set_schema)

    def test_only_the_newest_release_keeps_a_set(self):
        root = SETS / "rust/durable-workflow"
        manifests = [root / "5.4.0/sqlite/manifest.json", root / "5.4.0/pgsql/manifest.json"]
        check_one_set_per_package(manifests)
        with self.assertRaisesRegex(ValueError, "remove 5.4.0 or 5.3.1"):
            check_one_set_per_package([*manifests, root / "5.3.1/sqlite/manifest.json"])

    def test_unknown_cases_and_missing_identity_are_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "rust" / "durable-workflow" / "5.4.0" / "sqlite"
            original = self.sample(directory)
            for change in (
                lambda document: document["cases"].update(unknown=document["cases"]["single-activity"]),
                lambda document: document["controls"].update(unknown=document["controls"]["reorder-after-restart"]),
                lambda document: document.pop("predecessor"),
                lambda document: document["artifact"].pop("artifact_sha256"),
                lambda document: document["cases"]["single-activity"]["decisions"][0]["commands"][0].pop("sequence"),
            ):
                document = copy.deepcopy(original)
                change(document)
                with self.assertRaises(ValidationError):
                    check_set(directory, document, self.policy, self.set_schema)

    def test_fixture_version_must_be_a_positive_integer(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "rust" / "durable-workflow" / "5.4.0" / "sqlite"
            document = self.sample(directory)
            for version in (1, 2):
                check_set(directory, {**document, "fixture_version": version}, self.policy, self.set_schema)
            for version in (None, True, "2", 0, -1, 1.5):
                with self.subTest(version=version), self.assertRaises(ValidationError):
                    check_set(directory, {**document, "fixture_version": version}, self.policy, self.set_schema)

    def test_a_published_set_cannot_be_changed(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary)
            git(repository, "init", "-q")
            manifest = repository / SETS / "rust/durable-workflow/5.4.0/sqlite/manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text("{}")
            git(repository, "add", ".")
            git(repository, "-c", "user.name=Corpus Test", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "record set")
            base = git(repository, "rev-parse", "HEAD")
            protect_published_sets(repository, base)
            manifest.write_text('{"changed":true}')
            with self.assertRaisesRegex(ValueError, "published replay set is immutable"):
                protect_published_sets(repository, base)
            manifest.unlink()
            manifest.parent.rmdir()
            protect_published_sets(repository, base)


if __name__ == "__main__":
    unittest.main()
