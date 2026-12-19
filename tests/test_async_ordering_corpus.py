from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = ROOT / "conformance" / "async-ordering"
CORPUS = CORPUS_DIR / "scenarios-v1.json"
SCHEMA = CORPUS_DIR / "scenarios-v1.schema.json"
README = CORPUS_DIR / "README.md"

BINDINGS = ["go", "php", "python", "rust", "typescript"]
REQUIRED_COVERAGE = {
    "promise_all",
    "promise_all_settled",
    "promise_race",
    "promise_any",
    "cancellation",
    "try_finally",
    "dependency_upgrade_await",
    "unhandled_rejection",
}
# The steps that take the next authored sequence, and the event that records each step.
SEQUENCED = {"schedule_activity", "start_timer", "request_scope_cancellation", "cancellation-scopes/open"}
RECORDED_BY = {
    "schedule_activity": "ActivityScheduled",
    "start_timer": "TimerScheduled",
    "request_scope_cancellation": "ScopeCancellationRequested",
    "cancel_selection_operation": "SelectionOperationCancelled",
    "complete_workflow": "WorkflowCompleted",
    "fail_workflow": "WorkflowFailed",
    "cancellation-scopes/open": "CancellationScopeOpened",
    "cancellation-scopes/deliver": "CancellationScopeDelivered",
}
SCHEDULED_EVENTS = {"ActivityScheduled", "TimerScheduled", "CancellationScopeOpened", "ScopeCancellationRequested"}
TERMINAL = {"complete_workflow", "fail_workflow"}
ALL_GROUP = {
    "activity": ("parallel-activities", "activity"),
    "timer": ("parallel-timers", "timer"),
    "mixed": ("parallel-calls", "mixed"),
}
GROUP_ID = re.compile(
    r"^(parallel-activities|parallel-timers|parallel-calls|select-calls):([1-9][0-9]*):([1-9][0-9]*)$"
)
STATUS_LABEL = {"expressible": "expressible", "legacy_shape": "legacy shape", "not_expressible": "not expressible"}


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def step_name(step):
    return step["command"]["type"] if step["kind"] == "command" else step["route"]


def member_kind(command):
    return "activity" if command["type"] == "schedule_activity" else "timer"


def frame_fields(fields):
    return {
        key: value
        for key, value in fields.items()
        if key.startswith("parallel_group_") or key.startswith("selection_member_")
    }


class AsyncOrderingCorpusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = read_json(SCHEMA)
        Draft202012Validator.check_schema(schema)
        cls.validator = Draft202012Validator(schema)
        cls.corpus = read_json(CORPUS)
        cls.pairs = {tuple(sorted(pair)) for pair in cls.corpus["selection_member_pairs"]}

    def test_corpus_matches_schema(self):
        errors = sorted(self.validator.iter_errors(self.corpus), key=lambda error: list(error.path))
        self.assertEqual([], [f"{error.json_path}: {error.message}" for error in errors])

    def test_scenarios_are_unique_and_cover_every_required_behaviour(self):
        ids = [scenario["id"] for scenario in self.corpus["scenarios"]]
        self.assertEqual(len(ids), len(set(ids)))
        types = [scenario["workflow"]["type"] for scenario in self.corpus["scenarios"]]
        self.assertEqual([f"corpus.async-ordering.{scenario_id}" for scenario_id in ids], types)
        covered = {behaviour for scenario in self.corpus["scenarios"] for behaviour in scenario["covers"]}
        self.assertLessEqual(REQUIRED_COVERAGE, covered)
        self.assertTrue(any("upgrade" in scenario for scenario in self.corpus["scenarios"]))

    def test_bindings_list_every_sdk_in_reader_order(self):
        for scenario in self.corpus["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                self.assertEqual(BINDINGS, list(scenario["bindings"]))
                for name, binding in scenario["bindings"].items():
                    if binding["status"] == "not_expressible":
                        self.assertIn("notes", binding, name)
                self.assertNotEqual("not_expressible", scenario["bindings"]["typescript"]["status"])

    def test_histories_are_contiguous(self):
        for scenario in self.corpus["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                history = scenario["history"]
                self.assertEqual("WorkflowStarted", history[0]["event_type"])
                for position, event in enumerate(history, start=1):
                    self.assertEqual(position, event["sequence"])
                    self.assertEqual(f"event-{position}", event["id"])

    def test_turns_are_ordered_prefixes_ending_at_the_outcome(self):
        for scenario in self.corpus["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                turns = scenario["turns"]
                cuts = [turn["history_through"] for turn in turns]
                self.assertEqual(1, cuts[0])
                self.assertEqual(sorted(set(cuts)), cuts)
                self.assertLessEqual(cuts[-1], len(scenario["history"]))
                steps = [step for turn in turns for step in turn["steps"]]
                expected = scenario["expected"]
                if expected["outcome"] == "refused":
                    self.assertEqual([], steps)
                    self.assertEqual("refused", scenario["native_admission"])
                    continue
                self.assertEqual("admitted", scenario["native_admission"])
                for step in steps[:-1]:
                    self.assertNotIn(step_name(step), TERMINAL)
                final = steps[-1]["command"]
                if expected["outcome"] == "completed":
                    self.assertEqual("complete_workflow", final["type"])
                    self.assertEqual(expected["result"], final["result"])
                    self.assertEqual(expected["result"], scenario["history"][-1]["payload"]["output"])
                else:
                    self.assertEqual("fail_workflow", final["type"])
                    self.assertEqual(expected["message"], final["message"])

    def test_the_terminal_turn_sees_every_settlement(self):
        # The worker decides the terminal step from the history it was given,
        # so nothing after that prefix may settle an operation. Only records
        # of the turn's own steps and the cancellations they cause can follow.
        settling = {"ActivityCompleted", "ActivityFailed", "TimerFired", "SelectionResolved"}
        for scenario in self.corpus["scenarios"]:
            if scenario["expected"]["outcome"] == "refused":
                continue
            with self.subTest(scenario=scenario["id"]):
                through = scenario["turns"][-1]["history_through"]
                late = [event["id"] for event in scenario["history"][through:] if event["event_type"] in settling]
                self.assertEqual([], late, "the terminal turn is cut before these settlements")

    def test_authored_sequences_are_contiguous(self):
        for scenario in self.corpus["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                numbered = []
                for turn in scenario["turns"]:
                    for step in turn["steps"]:
                        if step_name(step) in SEQUENCED:
                            numbered.append(step["sequence"])
                        elif step["kind"] == "command":
                            self.assertIsNone(step["sequence"], step_name(step))
                self.assertEqual(list(range(1, len(numbered) + 1)), numbered)

    def test_every_step_is_recorded_inside_its_turn_in_order(self):
        for scenario in self.corpus["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                history = scenario["history"]
                turns = scenario["turns"]
                produced = set()
                for index, turn in enumerate(turns):
                    end = turns[index + 1]["history_through"] if index + 1 < len(turns) else len(history)
                    cursor = turn["history_through"]
                    for step in turn["steps"]:
                        position = self.find_recording(history, step, cursor, end)
                        self.assertIsNotNone(position, f"{step_name(step)} at turn {index + 1} is not recorded")
                        produced.add(position)
                        cursor = position
                for event in history:
                    if event["event_type"] in SCHEDULED_EVENTS:
                        self.assertIn(event["sequence"], produced, f"{event['id']} has no step")

    def find_recording(self, history, step, start, end):
        """Return the first history position in (start, end] that records step."""
        name = step_name(step)
        for event in history[start:end]:
            if event["event_type"] == RECORDED_BY[name] and self.records(event["payload"], step):
                return event["sequence"]
        return None

    def records(self, payload, step):
        if step["kind"] == "route":
            matches = payload.get("sequence") == step["sequence"] and payload.get("scope_id") == step["scope_id"]
            if step["route"] == "cancellation-scopes/open":
                return matches and payload.get("shield_parent") == step["shield_parent"]
            return matches and payload.get("call_kind") == step["call_kind"]
        command = step["command"]
        kind = command["type"]
        if kind == "schedule_activity":
            return (
                payload.get("sequence") == step["sequence"]
                and payload.get("activity_type") == command["activity_type"]
                and frame_fields(payload) == frame_fields(command)
                and payload.get("activity", {}).get("cancellation_scope_id") == command.get("cancellation_scope_id")
            )
        if kind == "start_timer":
            return (
                payload.get("sequence") == step["sequence"]
                and payload.get("delay_seconds") == command["delay_seconds"]
                and frame_fields(payload) == frame_fields(command)
                and payload.get("cancellation_scope_id") == command.get("cancellation_scope_id")
            )
        if kind == "request_scope_cancellation":
            return (
                payload.get("sequence") == step["sequence"]
                and payload.get("scope_id") == command["scope_id"]
                and payload.get("reason") == command.get("reason")
            )
        if kind == "cancel_selection_operation":
            fields = [
                "selection_group_id",
                "member_key",
                "member_index",
                "member_base_sequence",
                "member_size",
                "operation_kind",
                "operation_identity",
            ]
            return all(payload.get(field) == command[field] for field in fields)
        if kind == "complete_workflow":
            return payload.get("output") == command["result"]
        return payload.get("message") == command["message"]

    def test_group_frames_are_well_formed(self):
        for scenario in self.corpus["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                groups = {}
                for turn in scenario["turns"]:
                    for step in turn["steps"]:
                        if step["kind"] != "command" or "parallel_group_id" not in step["command"]:
                            continue
                        command = step["command"]
                        path = command["parallel_group_path"]
                        self.assertEqual(frame_fields(command), {**path[-1], "parallel_group_path": path})
                        match = GROUP_ID.match(command["parallel_group_id"])
                        self.assertIsNotNone(match, command["parallel_group_id"])
                        base, size = int(match.group(2)), int(match.group(3))
                        self.assertEqual(base, command["parallel_group_base_sequence"])
                        self.assertEqual(size, command["parallel_group_size"])
                        self.assertEqual(step["sequence"], base + command["parallel_group_index"])
                        groups.setdefault(command["parallel_group_id"], []).append(command)
                for group_id, members in groups.items():
                    self.assertEqual(
                        list(range(members[0]["parallel_group_size"])),
                        [member["parallel_group_index"] for member in members],
                        group_id,
                    )
                    kinds = {member_kind(member) for member in members}
                    if group_id.startswith("select-calls:"):
                        self.check_selection(scenario, members, kinds)
                    else:
                        prefix, kind = ALL_GROUP[kinds.pop()] if len(kinds) == 1 else ALL_GROUP["mixed"]
                        self.assertTrue(group_id.startswith(prefix + ":"), group_id)
                        self.assertEqual({kind}, {member["parallel_group_kind"] for member in members})
                        self.assertEqual(1, len({member["parallel_group_policy"] for member in members}))
                        self.assertNotIn("parallel_group_mode", members[0])

    def check_selection(self, scenario, members, kinds):
        self.assertEqual(2, len(members))
        self.assertNotIn("parallel_group_policy", members[0])
        pair = tuple(sorted(member["selection_member_kind"] for member in members))
        self.assertIn(pair, self.pairs)
        self.assertEqual(kinds, {member["selection_member_kind"] for member in members})
        for member in members:
            self.assertEqual("select", member["parallel_group_mode"])
            self.assertEqual(member["parallel_group_index"], member["selection_member_index"])
            self.assertEqual(
                member["parallel_group_base_sequence"] + member["parallel_group_index"],
                member["selection_member_base_sequence"],
            )
        keys = {member["selection_member_key"] for member in members}
        resolved = [
            event["payload"]
            for event in scenario["history"]
            if event["event_type"] == "SelectionResolved"
            and event["payload"]["selection_group_id"] == members[0]["parallel_group_id"]
        ]
        self.assertEqual(1, len(resolved))
        self.assertIn(resolved[0]["member_key"], keys)
        resolution = int(resolved[0]["resolution_event_id"].removeprefix("event-"))
        self.assertEqual(
            resolved[0]["resolution_event_type"],
            scenario["history"][resolution - 1]["event_type"],
        )

    def test_refused_selection_shapes_are_outside_the_admitted_pairs(self):
        for scenario in self.corpus["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                if scenario["native_admission"] != "refused":
                    continue
                races = [
                    statement["do"]["race"]
                    for statement in scenario["shape"]
                    if isinstance(statement.get("do"), dict) and "race" in statement["do"]
                ]
                self.assertEqual(1, len(races))
                kinds = tuple(sorted("activity" if "activity" in member else "timer" for _, member in races[0]))
                self.assertNotIn(kinds, self.pairs)

    def test_upgrade_refusals_name_a_recorded_event(self):
        for scenario in self.corpus["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                upgrade = scenario.get("upgrade")
                if not upgrade or "refusal" not in upgrade:
                    continue
                refusal = upgrade["refusal"]
                recorded = [
                    event
                    for event in scenario["history"]
                    if event["event_type"] == refusal["recorded_event_type"]
                    and event["payload"].get("sequence") == refusal["at_sequence"]
                ]
                self.assertEqual(1, len(recorded))
                self.assertIn("dependency_upgrade_await", scenario["covers"])

    def test_readme_catalog_lists_every_scenario_with_its_bindings(self):
        rows = {}
        text = README.read_text(encoding="utf-8")
        catalog = text.split("\n## Scenarios\n", 1)[1].split("\n## ", 1)[0]
        for line in catalog.splitlines():
            match = re.match(r"^\| `([a-z0-9-]+)` \|(.*)\|$", line)
            if match:
                rows[match.group(1)] = [cell.strip() for cell in match.group(2).split("|")]
        self.assertEqual([scenario["id"] for scenario in self.corpus["scenarios"]], list(rows))
        for scenario in self.corpus["scenarios"]:
            with self.subTest(scenario=scenario["id"]):
                statuses = [STATUS_LABEL[scenario["bindings"][name]["status"]] for name in BINDINGS[:4]]
                self.assertEqual(statuses, rows[scenario["id"]][1:])


if __name__ == "__main__":
    unittest.main()
