from __future__ import annotations

import copy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from jsonschema import Draft202012Validator, ValidationError

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "conformance" / "cross-release-replay"
SETS = CORPUS.relative_to(ROOT) / "sets"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def validator(name):
    schema = read_json(CORPUS / name)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def check_file(path, digest):
    if not path.is_file():
        raise ValueError(f"missing history file {path.name}")
    if sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"history checksum mismatch for {path.name}")


def check_set(directory, document, policy, schema):
    schema.validate(document)
    artifact = document["artifact"]
    key = (document["sdk"], document["package_key"], artifact["version"], document["runtime"]["backend"])
    if tuple(directory.parts[-4:]) != key:
        raise ValueError("set path does not match the exact package, version and backend")
    predecessor = document["predecessor"]
    if predecessor is not None:
        if any(predecessor[field] != artifact[field] for field in ("registry", "package")):
            raise ValueError("predecessor must identify the same registry package")
        if predecessor["version"] == artifact["version"]:
            raise ValueError("predecessor must name an earlier release")
        prior_path = directory.parent.parent / predecessor["version"] / directory.name / "manifest.json"
        if not prior_path.is_file():
            raise ValueError("missing retained predecessor set")
        if read_json(prior_path)["artifact"] != predecessor:
            raise ValueError("predecessor artifact differs from retained provenance")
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
        if sequence != sorted(set(sequence)) or not sequence[0] < checkpoint < sequence[-1]:
            raise ValueError(f"expected ordered decisions on both sides of checkpoint in {name}")
    for name, control in document["controls"].items():
        check_file(directory / "controls" / f"{name}.json", control["sha256"])
        expected = control["expected"]
        if expected["recorded"] == expected["replayed"]:
            raise ValueError(f"the {name} control must change the command type")


def git(repository, *args):
    return subprocess.check_output(["git", "-C", str(repository), *args], text=True).strip()


def protect_published_sets(repository, base):
    for name in git(repository, "diff", "--name-only", base, "--", str(SETS)).splitlines():
        set_path = Path(name).relative_to(SETS)
        if len(set_path.parts) < 5:
            continue
        manifest = SETS.joinpath(*set_path.parts[:4], "manifest.json")
        if git(repository, "ls-tree", base, "--", str(manifest)):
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
        bootstraps = set()
        for path in retained:
            document = read_json(path)
            check_set(path.parent, document, self.policy, self.set_schema)
            if document["predecessor"] is None:
                key = (document["sdk"], document["package_key"], document["runtime"]["backend"])
                self.assertNotIn(key, bootstraps, f"duplicate first set for {key}")
                bootstraps.add(key)

    def sample(self, directory):
        payload = {"codec": "avro", "blob": "wwHioz3/VYAiNwA="}
        activity = {
            "sequence": 1, "command_type": "schedule_activity",
            "authored": {"activity_type": "fixture", "arguments": payload, "options": {}},
        }
        timer = {
            "sequence": 2, "command_type": "start_timer",
            "authored": {"delay_seconds": 1},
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
                    {"index": 2, "history_sequence": 4, "commands": [timer]},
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
            missing = copy.deepcopy(original)
            missing["predecessor"] = {**original["artifact"], "version": "5.3.0"}
            with self.assertRaisesRegex(ValueError, "missing retained predecessor"):
                check_set(directory, missing, self.policy, self.set_schema)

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


if __name__ == "__main__":
    unittest.main()
