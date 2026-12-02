from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from scripts.regression_corpus import CorpusError, _worker_replay_clock

ROOT = Path(__file__).resolve().parents[1]
CASE = ROOT / "conformance/replay-clock"
_SPEC = importlib.util.spec_from_file_location("replay_clock_run", CASE / "run.py")
assert _SPEC is not None
assert _SPEC.loader is not None
run = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(run)


def _micros(text: str) -> int:
    delta = datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ") - datetime(1970, 1, 1)
    return delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds


class ReplayClockConformanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.vectors = run.load_vectors()

    def observations(self, binding: str) -> dict[str, dict[str, object]]:
        return {case["id"]: run.expected_for(self.vectors, binding, case["id"]) for case in self.vectors["cases"]}

    def test_vectors_are_internally_consistent(self) -> None:
        ids = [case["id"] for case in self.vectors["cases"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(run.BINDINGS), set(self.vectors["requires_newer_than"]))
        run_id = self.vectors["workflow"]["run_id"]
        deadline = _micros(self.vectors["workflow"]["deadline_at"])
        fired = [event["recorded_at"] for event in self.vectors["history"] if event["event_type"] == "TimerFired"]
        self.assertEqual(2, len(fired))
        self.assertLess(_micros(fired[0]), deadline)
        self.assertGreaterEqual(_micros(fired[1]), deadline)
        for case in self.vectors["cases"]:
            expected = case["expected"]
            self.assertTrue(expected["repeated_reads_equal"])
            self.assertEqual(fired, expected["timer_reads"])
            self.assertEqual(fired[-1], expected["after_timer"])
            self.assertEqual(
                _micros(expected["after_timer"]) - _micros(expected["after_activity"]),
                expected["elapsed_microseconds"],
            )
            carrier = case.get("replay_clock")
            if case["id"] == "carrier":
                # Only a carrier for this run whose source matches ordinary history is adopted.
                self.assertEqual(_worker_replay_clock(carrier, case["id"])["workflow_run_id"], run_id)
                self.assertEqual(carrier["started_at"].replace("Z", ""), expected["entry"].replace("Z", ""))
            else:
                self.assertIsNone(expected["entry"])
        for binding, overrides in self.vectors["binding_overrides"].items():
            self.assertIn(binding, run.BINDINGS)
            self.assertLessEqual(set(overrides) - {"_note"}, set(ids))

    def test_unproved_carriers_are_exactly_the_documented_refusals(self) -> None:
        cases = {case["id"]: case.get("replay_clock") for case in self.vectors["cases"]}
        with self.assertRaises(CorpusError):
            _worker_replay_clock(cases["carrier-low-precision"], "low-precision")
        self.assertNotEqual(self.vectors["workflow"]["run_id"], cases["carrier-for-another-run"]["workflow_run_id"])
        self.assertEqual(cases["redrive-source-on-ordinary-history"]["source"], "redrive_replayed_started_at")
        self.assertNotIn("no-carrier", {key for key, value in cases.items() if value is not None})

    def test_matching_observations_pass_and_every_drift_is_reported(self) -> None:
        for binding in run.BINDINGS:
            self.assertEqual([], run.compare(self.vectors, binding, self.observations(binding)))
        drifted = self.observations("python")
        drifted["carrier"]["entry"] = "2026-11-01T00:00:00.123456Z"
        mismatches = run.compare(self.vectors, "python", drifted)
        self.assertEqual(1, len(mismatches))
        self.assertIn("python/carrier/entry", mismatches[0])
        missing = self.observations("rust")
        del missing["no-carrier"]
        self.assertTrue(run.compare(self.vectors, "rust", missing))
        early = self.observations("php")
        early["carrier"]["timer_reads"] = early["carrier"]["timer_reads"][:1]
        self.assertIn("php/carrier/timer_reads", run.compare(self.vectors, "php", early)[0])

    def test_embedded_keeps_the_started_event_time_only_where_documented(self) -> None:
        embedded = self.observations("embedded-worker-protocol")
        self.assertEqual("2026-11-01T00:00:00.000000Z", embedded["carrier"]["entry"])
        self.assertEqual(self.vectors["history"][0]["recorded_at"], embedded["no-carrier"]["entry"])
        self.assertTrue(run.compare(self.vectors, "python", embedded))

    def test_releases_without_the_carrier_are_not_yet_released(self) -> None:
        for binding, last in self.vectors["requires_newer_than"].items():
            self.assertFalse(run.released(self.vectors, binding, last))
            major, minor, patch = run.version_tuple(last)
            self.assertTrue(run.released(self.vectors, binding, f"{major}.{minor}.{patch + 1}"))
        for invalid in ("2.24", "v2.24.0", "2.24.0-rc1", "latest"):
            with self.assertRaises(ValueError):
                run.version_tuple(invalid)

    def test_vectors_file_is_canonical_json(self) -> None:
        for path in run.CASES.values():
            text = path.read_text(encoding="utf-8")
            self.assertEqual(json.dumps(json.loads(text), indent=2) + "\n", text)
        text = (CASE / "vectors-v1.json").read_text(encoding="utf-8")
        self.assertEqual(copy.deepcopy(self.vectors), json.loads(text))

    def test_grouped_child_vectors_are_internally_consistent(self) -> None:
        grouped = run.load_vectors(run.CASES["grouped-child"])
        self.assertEqual("durable-workflow.replay-clock-grouped-child-conformance/v1", grouped["schema"])
        self.assertEqual(set(run.BINDINGS), set(grouped["requires_newer_than"]))
        self.assertFalse(run.released(grouped, "python", "2.28.0"))
        self.assertTrue(run.released(grouped, "python", "2.29.0"))
        ids = [case["id"] for case in grouped["cases"]]
        self.assertEqual(["carrier", "no-carrier"], ids)
        run_id = grouped["workflow"]["run_id"]
        for case in grouped["cases"]:
            expected = case["expected"]
            self.assertTrue(expected["repeated_reads_equal"])
            self.assertTrue(expected["repeated_after_distinct_equal"])
            self.assertTrue(expected["repeated_after_tie_equal"])
            self.assertEqual(
                _micros(expected["after_tie_group"]) - _micros(expected["after_distinct_group"]),
                expected["elapsed_microseconds"],
            )
            carrier = case.get("replay_clock")
            if case["id"] == "carrier":
                self.assertEqual(_worker_replay_clock(carrier, case["id"])["workflow_run_id"], run_id)
                self.assertEqual(carrier["started_at"], expected["entry"])
            else:
                self.assertIsNone(expected["entry"])
        for binding in ("python", "rust", "php"):
            observed = {case["id"]: run.expected_for(grouped, binding, case["id"]) for case in grouped["cases"]}
            self.assertEqual([], run.compare(grouped, binding, observed))

    def test_embedded_grouped_clock_requires_canonical_time_and_preserves_legacy_time(self) -> None:
        grouped = run.load_vectors(run.CASES["grouped-child"])
        binding = "embedded-worker-protocol"
        observed = {case["id"]: run.expected_for(grouped, binding, case["id"]) for case in grouped["cases"]}
        self.assertEqual([], run.compare(grouped, binding, observed))

        observed["carrier"]["after_tie_group"] = observed["carrier"]["legacy_after_tie_group"]
        del observed["no-carrier"]["legacy_after_tie_group"]
        mismatches = run.compare(grouped, binding, observed)
        self.assertEqual(2, len(mismatches))
        self.assertIn("embedded-worker-protocol/carrier/after_tie_group", mismatches[0])
        self.assertIn("embedded-worker-protocol/no-carrier/legacy_after_tie_group", mismatches[1])


    def test_mixed_group_requires_the_first_authored_time_on_a_canonical_tie(self) -> None:
        vectors = run.load_vectors(run.CASES["mixed-group"])
        case = "authored-order-tie"
        self.assertEqual("durable-workflow.replay-clock-mixed-group-conformance/v1", vectors["schema"])
        self.assertEqual(set(run.BINDINGS), set(vectors["requires_newer_than"]))
        self.assertEqual(
            ["ActivityScheduled", "TimerScheduled", "ActivityCompleted", "TimerFired"],
            [event["event_type"] for event in vectors["history"]],
        )
        for binding in run.BINDINGS:
            expected = run.expected_for(vectors, binding, case)
            self.assertEqual("2026-01-01T00:00:05.123100Z", expected["time"])
            self.assertEqual([], run.compare(vectors, binding, {case: expected}))
            self.assertTrue(run.compare(vectors, binding, {case: None}))
            self.assertTrue(run.compare(vectors, binding, {case: dict(expected, time=None)}))
        embedded = run.expected_for(vectors, "embedded-worker-protocol", case)
        self.assertEqual("2026-01-01T00:00:05.123400Z", embedded["legacy_time"])

    def test_selection_reads_the_recorded_decision_not_a_later_loser(self) -> None:
        vectors = run.load_vectors(run.CASES["selection"])
        case = "loser-completes-later"
        self.assertEqual("durable-workflow.replay-clock-selection-conformance/v1", vectors["schema"])
        self.assertEqual(set(run.BINDINGS), set(vectors["requires_newer_than"]))
        history = vectors["history"]
        self.assertEqual(
            ["ActivityScheduled", "ActivityScheduled", "ActivityCompleted", "SelectionResolved", "ActivityCompleted"],
            [event["event_type"] for event in history],
        )
        decision = history[3]
        self.assertEqual(history[2]["id"], decision["payload"]["resolution_event_id"])
        self.assertLess(_micros(decision["recorded_at"]), _micros(history[4]["recorded_at"]))
        for binding in run.BINDINGS:
            expected = run.expected_for(vectors, binding, case)
            self.assertEqual("first", expected["winner"])
            self.assertEqual(decision["recorded_at"], expected["time"])
            self.assertEqual([], run.compare(vectors, binding, {case: expected}))
            self.assertTrue(run.compare(vectors, binding, {case: dict(expected, time=history[4]["recorded_at"])}))
            self.assertTrue(run.compare(vectors, binding, {case: dict(expected, time=None)}))
        embedded = run.expected_for(vectors, "embedded-worker-protocol", case)
        self.assertEqual(decision["recorded_at"], embedded["legacy_time"])

    def test_condition_waits_keep_the_prior_value_and_timeouts_read_the_fire(self) -> None:
        vectors = run.load_vectors(run.CASES["condition"])
        case = "satisfied-keeps-prior-timeout-reads-fire"
        self.assertEqual("durable-workflow.replay-clock-condition-conformance/v1", vectors["schema"])
        self.assertEqual(set(run.BINDINGS), set(vectors["requires_newer_than"]))
        rows = {event["id"]: event for event in vectors["history"]}
        decision = rows["selection-decision"]["recorded_at"]
        native_fire = rows["condition-2-timer-fired"]["recorded_at"]
        core_fire = rows["condition-3-timer-fired"]["recorded_at"]
        self.assertEqual(core_fire, rows["condition-3-timed-out"]["recorded_at"])
        self.assertNotEqual(rows["condition-4-timer-fired"]["recorded_at"], rows["condition-4-timed-out"]["recorded_at"])
        self.assertNotIn("condition-2-timed-out", rows)
        for binding in run.BINDINGS:
            expected = run.expected_for(vectors, binding, case)
            self.assertEqual([True, False, False, False, True], expected["results"])
            self.assertEqual(decision, expected["after_satisfied"])
            self.assertEqual(native_fire, expected["after_native_timeout"])
            self.assertEqual(core_fire, expected["after_late_timeout"])
            self.assertEqual(core_fire, expected["after_second_satisfied"])
            self.assertEqual([], run.compare(vectors, binding, {case: expected}))
            for wrong in (rows["condition-1-satisfied"]["recorded_at"], None):
                self.assertTrue(run.compare(vectors, binding, {case: dict(expected, after_satisfied=wrong)}))
            self.assertTrue(run.compare(vectors, binding, {
                case: dict(expected, after_late_timeout=rows["condition-4-timed-out"]["recorded_at"])}))
        legacy = run.expected_for(vectors, "embedded-worker-protocol", case)["legacy"]
        self.assertEqual(rows["condition-1-satisfied"]["recorded_at"], legacy[1])

    def test_satisfied_signal_waits_keep_the_prior_value(self) -> None:
        vectors = run.load_vectors(run.CASES["signal"])
        case = "satisfied-signal-keeps-prior"
        self.assertEqual("durable-workflow.replay-clock-signal-conformance/v1", vectors["schema"])
        self.assertEqual(["rust", "embedded-worker-protocol"], vectors["bindings"])
        rows = {event["id"]: event for event in vectors["history"]}
        decision = rows["selection-decision"]["recorded_at"]
        expected = run.expected_for(vectors, "rust", case)
        self.assertEqual([decision] * 3, [expected["after_selection"], expected["after_first_signal"],
                                          expected["after_second_signal"]])
        self.assertEqual([], run.compare(vectors, "rust", {case: expected}))
        self.assertTrue(run.compare(vectors, "rust", {
            case: dict(expected, after_first_signal=rows["signal-1-applied"]["recorded_at"])}))
        embedded = run.expected_for(vectors, "embedded-worker-protocol", case)
        self.assertEqual(decision, embedded["after_first_signal"])
        self.assertEqual(decision, embedded["after_second_signal"])
        self.assertEqual(rows["signal-2-applied"]["recorded_at"], embedded["legacy"][2])
        result = run.evaluate(vectors, "python", "2.31.0", None, Path("."))
        self.assertEqual("not_applicable", result["status"])


class ConditionResolutionConformanceTest(unittest.TestCase):
    """The condition wait resolution clock case (.github#525)."""

    def setUp(self) -> None:
        self.vectors = run.load_vectors(run.CASES["condition-resolution"])
        self.cases = {case["id"]: case for case in self.vectors["cases"]}

    def _live(self, case_id: str) -> dict[str, object]:
        """A recorded case as the live observation its run produced."""
        case = self.cases[case_id]
        prefix = self.vectors["binding_identity"]["python"]["occurrence_prefix"]
        history = copy.deepcopy(case["history"])
        for event in history:
            ordinal = event["payload"].pop("condition_wait_occurrence_ordinal", None)
            if ordinal is not None:
                event["payload"]["condition_wait_occurrence_id"] = f"{prefix}{ordinal}"
        result = run.expected_for(self.vectors, "python", case_id)
        return {"result": result, "offline_result": copy.deepcopy(result), "history": history}

    def _scenario(self, scenario_id: str) -> dict[str, object]:
        return next(s for s in self.vectors["live"]["scenarios"] if s["id"] == scenario_id)

    def test_vectors_follow_the_resolution_rule(self) -> None:
        self.assertEqual("durable-workflow.replay-clock-condition-resolution-conformance/v1", self.vectors["schema"])
        self.assertEqual(set(run.BINDINGS), set(self.vectors["requires_newer_than"]))
        self.assertEqual(len(self.cases), len(self.vectors["cases"]))
        for case_id, case in self.cases.items():
            self.assertIn(case["workflow"], self.vectors["workflow"]["types"])
            self.assertLessEqual(set(case["bindings"]), set(run.BINDINGS))
            expected = case["expected"]
            self.assertTrue(expected["repeated_reads_equal"])
            self.assertEqual(expected["after"], expected["echoed"], case_id)
            settled = [e for e in case["history"] if e["event_type"] == "ConditionWaitSatisfied"][-1]["payload"]
            if "condition_wait_resolution_clock" not in settled and case["workflow"] == "timer-pass":
                # The concurrent branch's timer fire is the value the wait keeps.
                fired = next(e for e in case["history"] if e["event_type"] == "TimerFired")
                self.assertEqual(fired["recorded_at"], expected["after"], case_id)
            elif "condition_wait_resolution_clock" not in settled:
                self.assertEqual(expected["before"], expected["after"], case_id)
            elif run._clock(settled) is None:
                self.assertIsNone(expected["after"], case_id)
            else:
                self.assertEqual(settled["condition_wait_resolution_clock"]["resolved_at"], expected["after"], case_id)
                self.assertNotEqual(expected["before"], expected["after"], case_id)
        for binding in run.BINDINGS:
            observed = {case_id: run.expected_for(self.vectors, binding, case_id)
                        for case_id in run.applicable_cases(self.vectors, binding)}
            self.assertEqual([], run.compare(self.vectors, binding, observed))

    def test_each_required_case_is_recorded(self) -> None:
        for required in ("marked-signal", "false-wake", "timed-false-wake", "legacy-unmarked", "timer-task-confirms",
                         "bare-confirmation", "fired-then-live", "invalid-schema", "invalid-instant", "ordered-update"):
            self.assertIn(required, self.cases)
        legacy = self.cases["legacy-unmarked"]["history"]
        self.assertFalse(any("condition_wait_resolution_clock_policy" in e["payload"] for e in legacy))
        timer = self.cases["timer-task-confirms"]["history"]
        kinds = [e["event_type"] for e in timer]
        satisfied = kinds.index("ConditionWaitSatisfied")
        self.assertEqual(1, kinds.count("ConditionWaitSatisfied"))
        self.assertEqual("TimerFired", kinds[satisfied - 1])
        self.assertIn("SignalReceived", kinds[satisfied + 1:])

    def test_a_drifted_binding_is_reported(self) -> None:
        observed = {case_id: run.expected_for(self.vectors, "php", case_id)
                    for case_id in run.applicable_cases(self.vectors, "php")}
        observed["marked-signal"] = dict(observed["marked-signal"], after=observed["marked-signal"]["before"])
        observed["invalid-schema"] = dict(observed["invalid-schema"], after=observed["invalid-schema"]["before"])
        mismatches = run.compare(self.vectors, "php", observed)
        self.assertEqual(2, len(mismatches))
        self.assertIn("php/marked-signal/after", mismatches[0])

    def test_live_runs_pass_only_with_identical_reads(self) -> None:
        spec = self.vectors["workflow"]
        for scenario_id in ("marked-signal", "false-wake", "timed-false-wake", "fired-then-live",
                            "bare-confirmation", "ordered-update"):
            observed = self._live(scenario_id)
            self.assertEqual([], run._check_scenario(spec, self._scenario(scenario_id), observed), scenario_id)
            drifted = copy.deepcopy(observed)
            drifted["offline_result"]["after"] = drifted["result"]["before"]
            self.assertTrue(run._check_scenario(spec, self._scenario(scenario_id), drifted))
            first_execution = copy.deepcopy(observed)
            first_execution["result"]["echoed"] = first_execution["result"]["before"]
            first_execution["offline_result"] = first_execution["result"]
            self.assertTrue(run._check_scenario(spec, self._scenario(scenario_id), first_execution))

    def test_a_reopen_outside_the_original_timeout_is_reported(self) -> None:
        spec = self.vectors["workflow"]
        observed = self._live("timed-false-wake")
        history = observed["history"]
        opening = next(e for e in history if e["event_type"] == "ConditionWaitOpened")
        noise = next(i for i, e in enumerate(history) if e["payload"].get("signal_name") == spec["noise_signal"])
        for remaining, accepted in ((spec["timed_wait_timeout_seconds"], True), (0, True),
                                    (spec["timed_wait_timeout_seconds"] + 1, False), (-1, False)):
            reopened = copy.deepcopy(observed)
            reopen = copy.deepcopy(opening)
            reopen["payload"]["timeout_seconds"] = remaining
            reopened["history"].insert(noise + 1, reopen)
            problems = run._check_scenario(spec, self._scenario("timed-false-wake"), reopened)
            self.assertEqual(accepted, not problems, (remaining, problems))
            self.assertIn("reopen(timeout_seconds=", run._summary({"timed-false-wake": reopened})
                          ["timed-false-wake"]["false_wake"])

    def test_a_late_or_clocked_confirmation_fails_the_live_checks(self) -> None:
        spec = self.vectors["workflow"]
        observed = self._live("fired-then-live")
        # The fired wait no longer counts as open, so the live wait gets its candidate.
        settled = next(e for e in observed["history"] if e["event_type"] == "ConditionWaitSatisfied")
        del settled["payload"]["condition_wait_resolution_clock"]
        self.assertTrue(run._check_scenario(spec, self._scenario("fired-then-live"), observed))
        missing = run.check_live(self.vectors, "rust", {})
        self.assertEqual(len(run.live_scenarios(self.vectors, "rust")), len(missing))

    def test_live_scenarios_name_known_workflows_and_profiles(self) -> None:
        live = self.vectors["live"]
        ids = [scenario["id"] for scenario in live["scenarios"]]
        self.assertEqual(len(ids), len(set(ids)))
        for scenario in live["scenarios"]:
            self.assertIn(scenario["workflow"], self.vectors["workflow"]["types"])
            self.assertIn(scenario["native_profile"], live["native_profiles"])
            self.assertLessEqual(set(scenario["bindings"]), set(run.LIVE_BINDINGS))
            for step in scenario["steps"]:
                self.assertIn(step["kind"], {"signal", "update", "await_event"})
        self.assertEqual({"DW_ORDERED_CONDITION_WAIT_AUTHORING": "1"}, live["native_profiles"]["ordered"])
        python = {s["id"] for s in run.live_scenarios(self.vectors, "python")}
        self.assertNotIn("two-waits", python)
        self.assertNotIn("timer-pass", python)

    def test_the_artifact_tuple_pins_exact_commits_or_releases(self) -> None:
        artifacts = run.load_artifacts(CASE / "condition-resolution-artifacts.json")
        self.assertEqual({"native", *run.BINDINGS}, set(artifacts))
        for entry in artifacts.values():
            if "commit" in entry:
                self.assertRegex(entry["commit"], r"^[0-9a-f]{40}$")
            elif "image" in entry:
                self.assertRegex(entry["image"], r"@sha256:[0-9a-f]{64}$")
            else:
                self.assertRegex(entry["version"], r"^\d+\.\d+\.\d+$")
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(SystemExit):
            run.load_artifacts(Path(directory) / "condition-resolution-artifacts.json")
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(run, "ARTIFACTS", (Path(directory).resolve() / "artifacts.json",)):
            path = Path(directory) / "artifacts.json"
            for invalid in ({"python": {"repository": "durable-workflow/sdk-python", "commit": "main"}},
                            {"python": {"version": "latest"}},
                            {"native": {"image": "durableworkflow/server:latest"}},
                            {"go": {"version": "1.0.0"}}):
                path.write_text(json.dumps(invalid), encoding="utf-8")
                with self.assertRaises((SystemExit, ValueError)):
                    run.load_artifacts(path)
            path.write_text(json.dumps({"python": {"version": "2.32.0"}, "native": {
                "image": "durableworkflow/server@sha256:" + "0" * 64}}), encoding="utf-8")
            self.assertEqual("2.32.0", run.load_artifacts(path)["python"]["version"])

    def test_live_containers_join_the_native_namespace_without_ports(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout='{"observations": {}}\n', stderr="")
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(run.subprocess, "run", return_value=completed) as docker:
            run._run_binding("python", "9.9.9", None, Path(directory), prefix="test-prefix",
                             vectors_file="vectors-condition-resolution-v1.json", live=("test-native", "default"))
        command = docker.call_args.args[0]
        self.assertEqual("container:test-native", command[command.index("--network") + 1])
        self.assertNotIn("-p", command)
        self.assertTrue(command[-1].endswith(f"--live {run.LIVE_URL} default"))

class ReplayClockRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.vectors = run.load_vectors()
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_containers_use_a_private_scratch_mount_not_a_shared_temporary_directory(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout='{"observations": {}}\n', stderr="")
        with mock.patch.object(run.subprocess, "run", return_value=completed) as docker:
            run._run_binding("python", "9.9.9", None, self.work, prefix="test-prefix")
        command = docker.call_args.args[0]
        self.assertEqual(["docker", "run", "--rm", "--init"], command[:4])
        self.assertTrue(command[command.index("--name") + 1].startswith("test-prefix-python-"))
        scratch = command[command.index("--tmpfs") + 1]
        self.assertTrue(scratch.startswith("/scratch:"))
        self.assertIn("mode=0700", scratch)
        self.assertIn("HOME=/scratch", command)
        self.assertNotIn("/tmp", command[-1])

    def test_a_crashed_binding_is_recorded_as_an_error_and_the_run_continues(self) -> None:
        failed = subprocess.CompletedProcess([], 125, stdout="", stderr="no such image")
        garbage = subprocess.CompletedProcess([], 0, stdout="not json\n", stderr="")
        with mock.patch.object(run.subprocess, "run", side_effect=[failed, garbage]):
            crashed = run.evaluate(self.vectors, "python", "9.9.9", None, self.work)
            unparsable = run.evaluate(self.vectors, "python", "9.9.9", None, self.work)
        self.assertEqual("error", crashed["status"])
        self.assertIn("no such image", crashed["error"])
        self.assertEqual("error", unparsable["status"])

    def test_a_matching_report_passes_and_an_old_release_is_not_run(self) -> None:
        observations = {case["id"]: run.expected_for(self.vectors, "python", case["id"])
                        for case in self.vectors["cases"]}
        report = {"observations": observations, "sdk_version": "9.9.9"}
        with mock.patch.object(run, "_run_binding", return_value=report):
            self.assertEqual("pass", run.evaluate(self.vectors, "python", "9.9.9", None, self.work)["status"])
        with mock.patch.object(run, "_run_binding") as never:
            last = self.vectors["requires_newer_than"]["python"]
            result = run.evaluate(self.vectors, "python", last, None, self.work)
        never.assert_not_called()
        self.assertEqual("not_yet_released", result["status"])

    def test_selection_refuses_unknown_bindings_and_inexact_versions(self) -> None:
        with mock.patch.dict(run.os.environ, {"DW_PYTHON_SDK_VERSION": "latest"}), self.assertRaises(SystemExit):
            run._selected("python", {})
        with self.assertRaises(SystemExit):
            run._selected("go", {})
        with mock.patch.dict(run.os.environ, {"DW_PYTHON_SDK_VERSION": "9.9.9"}):
            self.assertEqual([("python", "9.9.9", None)], run._selected("python", {}))


if __name__ == "__main__":
    unittest.main()
