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

from scripts.regression_corpus import _golden_history_fixture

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


def check_rebaseline(directory, document):
    """A re-baselined set restarts a chain after the newest retained set."""
    artifact = document["artifact"]
    candidate_order, stable = version_order(artifact)
    if not stable:
        raise ValueError("a re-baseline must be a stable registry version")
    previous = document["rebaseline"]["previous_set"]
    package = directory.parent.parent
    previous_path = package / previous / directory.name / "manifest.json"
    if not previous_path.is_file():
        raise ValueError("a re-baseline must name a retained earlier set")
    identity = ("registry", "package")
    previous_artifact = read_json(previous_path)["artifact"]
    if any(previous_artifact[field] != artifact[field] for field in identity) or previous_artifact["version"] != previous:
        raise ValueError("a re-baseline must name a set of the same registry package")
    previous_order, _ = version_order(previous_artifact)
    if previous_order >= candidate_order:
        raise ValueError("a re-baseline must follow the set it names")
    for path in package.glob(f"*/{directory.name}/manifest.json"):
        retained = read_json(path)["artifact"]
        if all(retained[field] == artifact[field] for field in identity):
            retained_order, _ = version_order(retained)
            if previous_order < retained_order < candidate_order:
                raise ValueError("a re-baseline must follow the newest retained set")


def check_predecessor(directory, document):
    predecessor = document["predecessor"]
    if predecessor is None:
        if "rebaseline" in document:
            check_rebaseline(directory, document)
        return
    artifact = document["artifact"]
    candidate_order, _ = version_order(artifact)
    identity = ("registry", "package")
    if any(predecessor[field] != artifact[field] for field in identity):
        raise ValueError("predecessor must identify the same registry package")
    prior_order, stable = version_order(predecessor)
    if not stable or prior_order >= candidate_order:
        raise ValueError("predecessor must name an earlier stable registry version")
    package = directory.parent.parent
    prior_path = package / predecessor["version"] / directory.name / "manifest.json"
    if not prior_path.is_file():
        raise ValueError("missing retained predecessor set")
    prior_document = read_json(prior_path)
    if prior_document["artifact"] != predecessor:
        raise ValueError("predecessor artifact differs from retained provenance")
    if document.get("fixture_version", 1) < prior_document.get("fixture_version", 1):
        raise ValueError("fixture version precedes the retained predecessor's fixture version")
    for path in package.glob(f"*/{directory.name}/manifest.json"):
        retained = read_json(path)["artifact"]
        if all(retained[field] == artifact[field] for field in identity):
            retained_order, stable = version_order(retained)
            if stable and prior_order < retained_order < candidate_order:
                raise ValueError("a newer eligible predecessor set is already retained")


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
    check_predecessor(directory, document)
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
            if document["predecessor"] is None and "rebaseline" not in document:
                key = (document["sdk"], document["package_key"], document["runtime"]["backend"])
                self.assertNotIn(key, bootstraps, f"duplicate first set for {key}")
                bootstraps.add(key)

    def test_retained_go_version_marker_goldens_match_the_portable_exports(self):
        directory = CORPUS / "families/go/v0.4.0/sqlite/version-marker"
        fixture = read_json(directory / "golden.json")
        self.assertEqual(fixture["fixture_schema"], "durable-workflow.golden-history.v1")
        self.assertEqual(fixture["source"]["runtime"], "sdk-go")
        self.assertEqual(fixture["source"]["version"], "v0.4.0")
        self.assertEqual([case["name"] for case in fixture["cases"]],
                         ["version-marker-legacy", "version-marker-patched"])
        for case, version in zip(fixture["cases"], (-1, 1), strict=True):
            with self.subTest(case=case["name"]):
                path = directory / f"{case['name']}.json"
                check_file(path, case["portable_export_sha256"])
                bundle = read_json(path)
                self.assertEqual(bundle["schema_version"], 3)
                self.assertTrue(bundle["history_complete"])
                events = bundle["history_events"]
                marker = next(event for event in events if event["type"] == "VersionMarkerRecorded")
                self.assertEqual(case["history"][0]["payload"]["version"], version)
                self.assertEqual(marker["payload"]["version"], version)
                self.assertEqual(events[case["checkpoint_history_sequence"] - 1]["type"], "SignalWaitOpened")
                self.assertEqual(events[-1]["type"], "WorkflowCompleted")
                self.assertEqual(bundle["payloads"]["output"]["data"], case["expected"]["output"]["blob"])

    def test_go_behavior_flag_observations_match_published_exports(self):
        root = CORPUS / "families/go/v0.18.0/sqlite/behavior-flags"
        receipt = read_json(root / "observations.json")
        self.assertEqual(receipt["fixture_schema"], "durable-workflow.go-behavior-flag-reader.v1")
        self.assertEqual(receipt["source"]["server_version"], "3.46.0")
        versions = {"v0.16.0", "v0.17.0", "v0.18.0"}
        self.assertEqual(set(receipt["readers"]), versions)
        for reader in receipt["readers"].values():
            self.assertRegex(reader["source_revision"], r"^[0-9a-f]{40}$")
            self.assertRegex(reader["module_sum"], r"^h1:[A-Za-z0-9+/]{43}=$")
        expected = {
            "ordinary": (None, []),
            "known": ("go.timer-ceil-v1", [1, 2]),
            "unknown": ("go.fixture-future-order", [1]),
        }
        cases = {case["state"]: case for case in receipt["cases"]}
        self.assertEqual(len(receipt["cases"]), len(expected))
        self.assertEqual(set(cases), set(expected))
        for state, (flag, delays) in expected.items():
            with self.subTest(state=state):
                case = cases[state]
                self.assertEqual(case["export"], f"behavior-flags@{state}.json")
                path = root / case["export"]
                check_file(path, case["sha256"])
                bundle = read_json(path)
                self.assertEqual(bundle["schema_version"], 3)
                self.assertTrue(bundle["history_complete"])
                self.assertEqual(bundle["workflow"]["status"], "completed")
                self.assertEqual(bundle["workflow"]["source_runtime"], "standalone_server")
                events = bundle["history_events"]
                marker = [e for e in events if e["type"] == "SdkBehaviorFlagsActivated"]
                if flag is None:
                    self.assertEqual(marker, [])
                    self.assertIsNone(case["marker_payload"])
                else:
                    event, = marker
                    self.assertEqual(event["sequence"], 3)
                    payload = event["payload"]
                    self.assertEqual(payload, case["marker_payload"])
                    self.assertEqual(payload["effective_history_sequence"], event["sequence"])
                    self.assertEqual(payload["added_sdk_behavior_flags"], [flag])
                recorded_delays = [
                    e["payload"]["delay_seconds"] for e in events if e["type"] == "TimerScheduled"
                ]
                self.assertEqual(recorded_delays, delays)
                self.assertEqual(case["timer_delays"], delays)
                self.assertEqual(set(case["readers"]), versions)
                for version, observation in case["readers"].items():
                    unsupported = state == "unknown" or (state == "known" and version == "v0.16.0")
                    mode = "offline-unsupported" if unsupported else f"offline-{state}"
                    self.assertEqual(observation["mode"], mode)
                    self.assertEqual(observation["workflow_callbacks"], 0 if unsupported else 1)

    def test_retained_go_release_goldens_match_the_portable_exports(self):
        root = CORPUS / "families/go/v0.7.0/sqlite"
        expected = {
            "single-activity": ("ActivityCompleted", ("ActivityScheduled", "ActivityCompleted"), "Hello, replay!"),
            "signal-wait": ("SignalWaitOpened", ("SignalWaitOpened", "SignalReceived", "SignalApplied"), "replay signal"),
            "condition-timeout": ("ConditionWaitOpened", ("ConditionWaitOpened", "TimerScheduled", "TimerFired"), "timed out"),
            "update-wait": (
                "UpdateAccepted",
                ("SignalWaitOpened", "UpdateAccepted", "UpdateApplied", "UpdateCompleted", "SignalReceived", "SignalApplied"),
                "replay update",
            ),
        }
        seen = set()
        for path in sorted(root.glob("*/golden.json")):
            fixture = read_json(path)
            evidence = _golden_history_fixture(fixture, str(path), require_single_case=False)
            self.assertEqual(len(evidence), len(fixture["cases"]))
            source = fixture["source"]
            self.assertEqual((source["runtime"], source["version"]), ("sdk-go", "v0.7.0"))
            for case in fixture["cases"]:
                name = case["name"]
                with self.subTest(case=name):
                    self.assertNotIn(name, seen)
                    seen.add(name)
                    self.assertEqual(case["family"], self.policy["golden_family"][name])
                    self.assertEqual(path.parent.name, case["family"])
                    export = path.parent / f"{name}.json"
                    check_file(export, case["portable_export_sha256"])
                    bundle = read_json(export)
                    self.assertEqual(bundle["schema_version"], 2)
                    self.assertTrue(bundle["history_complete"])
                    events = bundle["history_events"]
                    self.assertEqual(events[0]["payload"]["workflow_type"], case["workflow_type"])
                    checkpoint, projected_types, outcome = expected[name]
                    self.assertEqual(events[case["checkpoint_history_sequence"] - 1]["type"], checkpoint)
                    self.assertEqual(tuple(event["event_type"] for event in case["history"]), projected_types)
                    projection = [
                        {"event_type": event["type"], "payload": {
                            key: value for key, value in event["payload"].items() if key != "task"
                        }}
                        for event in events if event["type"] in projected_types
                    ]
                    self.assertEqual(case["history"], projection)
                    self.assertEqual(events[-1]["type"], "WorkflowCompleted")
                    self.assertEqual(case["expected"]["result"], outcome)
                    self.assertEqual(bundle["payloads"]["output"]["data"], case["expected"]["output"]["blob"])
        self.assertEqual(seen, set(expected))

    def test_retained_go_saga_golden_matches_the_bootstrap_set(self):
        path = CORPUS / "families/go/v0.8.0/sqlite/saga-compensation/golden.json"
        fixture = read_json(path)
        self.assertEqual(len(_golden_history_fixture(fixture, str(path), require_single_case=True)), 1)
        case, = fixture["cases"]
        export = CORPUS / "sets/go/durable-workflow-sdk/v0.8.0/sqlite/saga-compensation.json"
        self.assertEqual(CORPUS / case["portable_export"], export)
        check_file(export, case["portable_export_sha256"])
        bundle = read_json(export)
        events = bundle["history_events"]
        event_types = ("ChildWorkflowScheduled", "ChildRunFailed", "ActivityScheduled", "ActivityCompleted")
        self.assertEqual(tuple(event["event_type"] for event in case["history"]), event_types)
        recorded_events = [event for event in events if event["type"] in event_types]
        for golden, recorded in zip(case["history"], recorded_events, strict=True):
            self.assertEqual(golden["event_type"], recorded["type"])
            self.assertEqual(golden["payload"], {key: recorded["payload"][key] for key in golden["payload"]})
        self.assertEqual(events[case["checkpoint_history_sequence"] - 1]["type"], "ChildRunFailed")
        self.assertEqual(events[-1]["type"], "WorkflowCompleted")
        self.assertEqual(case["expected"]["output"]["blob"], bundle["payloads"]["output"]["data"])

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
            package = Path(temporary) / "rust" / "durable-workflow"
            directory = package / "5.4.0" / "sqlite"
            document = self.sample(directory)
            prior = {**document["artifact"], "version": "5.3.1"}
            document["predecessor"] = prior.copy()
            earlier_path = package / prior["version"] / "sqlite" / "manifest.json"
            earlier_path.parent.mkdir(parents=True)
            earlier_path.write_text(json.dumps({"artifact": prior}))
            check_set(directory, document, self.policy, self.set_schema)
            for fields, expected in (
                ({"package": "other"}, "same registry package"),
                ({"artifact_sha256": "b" * 64}, "differs from retained provenance"),
                ({"version": "5.10.0"}, "earlier stable registry version"),
                ({"version": "5.3.0-rc.1"}, "earlier stable registry version"),
            ):
                document["predecessor"] = {**prior, **fields}
                with self.assertRaisesRegex(ValueError, expected):
                    check_set(directory, document, self.policy, self.set_schema)
            between = {**prior, "version": "5.3.10"}
            between_path = package / between["version"] / "sqlite" / "manifest.json"
            between_path.parent.mkdir(parents=True)
            between_path.write_text(json.dumps({"artifact": between}))
            document["predecessor"] = prior
            with self.assertRaisesRegex(ValueError, "newer eligible predecessor"):
                check_set(directory, document, self.policy, self.set_schema)

    def test_rebaseline_restarts_a_chain_after_the_newest_retained_set(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "rust" / "durable-workflow"
            directory = package / "5.4.0" / "sqlite"
            document = self.sample(directory)
            reason = "The intermediate releases have no retained sets on one runtime."
            document["rebaseline"] = {"previous_set": "5.1.0", "reason": reason}
            with self.assertRaisesRegex(ValueError, "retained earlier set"):
                check_set(directory, document, self.policy, self.set_schema)
            previous = {**document["artifact"], "version": "5.1.0"}
            previous_path = package / "5.1.0" / "sqlite" / "manifest.json"
            previous_path.parent.mkdir(parents=True)
            previous_path.write_text(json.dumps({"artifact": previous}))
            check_set(directory, document, self.policy, self.set_schema)

            with self.assertRaises(ValidationError):
                check_set(directory, {**document, "predecessor": previous}, self.policy, self.set_schema)
            with self.assertRaises(ValidationError):
                check_set(directory, {**document, "rebaseline": {"previous_set": "5.1.0"}},
                          self.policy, self.set_schema)
            previous_path.write_text(json.dumps({"artifact": {**previous, "package": "other"}}))
            with self.assertRaisesRegex(ValueError, "same registry package"):
                check_set(directory, document, self.policy, self.set_schema)
            previous_path.write_text(json.dumps({"artifact": previous}))
            newer = {**previous, "version": "5.2.0"}
            newer_path = package / "5.2.0" / "sqlite" / "manifest.json"
            newer_path.parent.mkdir(parents=True)
            newer_path.write_text(json.dumps({"artifact": newer}))
            with self.assertRaisesRegex(ValueError, "newest retained set"):
                check_set(directory, document, self.policy, self.set_schema)
            later = package / "5.0.0" / "sqlite"
            with self.assertRaisesRegex(ValueError, "follow the set it names"):
                check_set(later, {**self.sample(later), "artifact": {**document["artifact"], "version": "5.0.0"},
                                  "rebaseline": {"previous_set": "5.1.0", "reason": reason}},
                          self.policy, self.set_schema)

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

    def test_fixture_version_defaults_to_one_and_accepts_a_newer_fixture(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "rust" / "durable-workflow"
            directory = package / "5.4.0" / "sqlite"
            document = self.sample(directory)
            prior = {**document["artifact"], "version": "5.3.1"}
            document["predecessor"] = prior
            earlier_path = package / prior["version"] / "sqlite" / "manifest.json"
            earlier_path.parent.mkdir(parents=True)
            earlier_path.write_text(json.dumps({"artifact": prior}))
            for version in (1, 2):
                with self.subTest(version=version):
                    document["fixture_version"] = version
                    check_set(directory, document, self.policy, self.set_schema)

            earlier_path.write_text(json.dumps({"artifact": prior, "fixture_version": 2}))
            check_set(directory, document, self.policy, self.set_schema)
            with self.assertRaisesRegex(ValueError, "fixture version precedes"):
                check_set(directory, {**document, "fixture_version": 1}, self.policy, self.set_schema)
            del document["fixture_version"]
            with self.assertRaisesRegex(ValueError, "fixture version precedes"):
                check_set(directory, document, self.policy, self.set_schema)

    def test_fixture_version_must_be_a_positive_integer(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "rust" / "durable-workflow" / "5.4.0" / "sqlite"
            document = self.sample(directory)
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


if __name__ == "__main__":
    unittest.main()
