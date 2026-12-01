"""Replay the shared replay-clock vectors through the installed Python SDK.

Reads one of the case's allowlisted vectors files (argv[1] may name it; it must
resolve to a vectors file beside this runner's directory) and prints one JSON
object mapping each case id to its observations. Times are UTC RFC 3339 with six
fractional digits and Z; an unavailable read is null.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from durable_workflow import ReplayClockUnavailable, workflow
from durable_workflow.testing import replay_history

CASE_DIR = Path(__file__).resolve().parent.parent
ALLOWED_VECTORS = {
    CASE_DIR / "vectors-v1.json",
    CASE_DIR / "vectors-grouped-child-v1.json",
    CASE_DIR / "vectors-mixed-group-v1.json",
    CASE_DIR / "vectors-selection-v1.json",
    CASE_DIR / "vectors-condition-v1.json",
}


def _vectors_path(argv: list[str]) -> Path:
    """Only the case's own vectors files are read; any other path is refused."""
    candidate = Path(argv[1]).resolve() if len(argv) > 1 else CASE_DIR / "vectors-v1.json"
    if candidate not in ALLOWED_VECTORS:
        raise SystemExit(f"vectors must be one of {sorted(str(p) for p in ALLOWED_VECTORS)}, got {argv[1]!r}")
    if not candidate.is_file():
        raise SystemExit(f"{candidate} is not a regular file")
    return candidate


VECTORS = json.loads(_vectors_path(sys.argv).read_text(encoding="utf-8"))
SCHEMA = VECTORS["schema"]
MIXED_GROUP_SCHEMA = "durable-workflow.replay-clock-mixed-group-conformance/v1"
SELECTION_SCHEMA = "durable-workflow.replay-clock-selection-conformance/v1"
CONDITION_SCHEMA = "durable-workflow.replay-clock-condition-conformance/v1"
SPEC = VECTORS["workflow"]


def _read(ctx: Any) -> str | None:
    try:
        value: datetime = ctx.replay_now()
    except ReplayClockUnavailable:
        return None
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@workflow.defn(name=SPEC["type"])
class ReplayClockConformance:
    def run(self, ctx: Any):  # type: ignore[no-untyped-def]
        if SCHEMA == CONDITION_SCHEMA:
            selected = yield ctx.select({
                member["key"]: ctx.schedule_activity(member["activity_type"], []) for member in SPEC["members"]
            })
            reads = [_read(ctx)]
            results = []
            for wait in SPEC["waits"]:
                results.append(bool((yield ctx.wait_condition(lambda: False, key=wait["key"],
                                                              timeout=wait["timeout_seconds"]))))
                reads.append(_read(ctx))
            names = ("after_selection", "after_satisfied", "after_native_timeout", "after_core_timeout",
                     "after_late_timeout", "after_second_satisfied")
            return {"winner": selected.key, "results": results, **dict(zip(names, reads, strict=True)),
                    "repeated_reads_equal": _read(ctx) == reads[-1]}
        if SCHEMA == SELECTION_SCHEMA:
            selected = yield ctx.select({
                member["key"]: ctx.schedule_activity(member["activity_type"], []) for member in SPEC["members"]
            })
            after = _read(ctx)
            return {"winner": selected.key, "time": after, "unchanged_prefix": _read(ctx) == after}
        if SCHEMA == MIXED_GROUP_SCHEMA:
            results = yield [ctx.schedule_activity(SPEC["activity_type"], []), ctx.start_timer(SPEC["timer_seconds"])]
            after = _read(ctx)
            return {"members": len(results), "time": after, "unchanged_prefix": _read(ctx) == after}
        entry = _read(ctx)
        repeated = _read(ctx) == entry
        if SCHEMA == "durable-workflow.replay-clock-grouped-child-conformance/v1":
            child_type = SPEC["child_workflow_type"]
            yield [ctx.start_child_workflow(child_type, [0]), ctx.start_child_workflow(child_type, [1])]
            after_distinct = _read(ctx)
            repeated_distinct = _read(ctx) == after_distinct
            yield [ctx.start_child_workflow(child_type, [2]), ctx.start_child_workflow(child_type, [3])]
            after_tie = _read(ctx)
            repeated_tie = _read(ctx) == after_tie
            return {
                "entry": entry,
                "repeated_reads_equal": repeated,
                "after_distinct_group": after_distinct,
                "repeated_after_distinct_equal": repeated_distinct,
                "after_tie_group": after_tie,
                "repeated_after_tie_equal": repeated_tie,
            }
        yield ctx.schedule_activity(SPEC["activity_type"], [])
        after_activity = _read(ctx)
        if after_activity is None:
            raise RuntimeError("The activity did not advance the replay clock")
        current = after_activity
        repeated = repeated and _read(ctx) == current
        timer_reads = []
        while current < SPEC["deadline_at"]:
            yield ctx.start_timer(SPEC["timer_seconds"])
            after_timer = _read(ctx)
            if after_timer is None or after_timer <= current:
                raise RuntimeError("The timer did not advance the replay clock")
            current = after_timer
            repeated = repeated and _read(ctx) == current
            timer_reads.append(current)
        return {"entry": entry, "repeated_reads_equal": repeated,
                "after_activity": after_activity, "after_timer": current, "timer_reads": timer_reads}


def _elapsed(start: str | None, end: str | None) -> int | None:
    if start is None or end is None:
        return None
    parse = lambda text: datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ")  # noqa: E731
    delta = parse(end) - parse(start)
    return delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds


observations: dict[str, Any] = {}
for case in VECTORS["cases"]:
    outcome = replay_history(
        ReplayClockConformance, VECTORS["history"], SPEC["input"], run_id=SPEC["run_id"],
        payload_codec=SPEC["payload_codec"], replay_clock_entry=case.get("replay_clock"),
    )
    try:
        commands = outcome.commands
        if len(commands) != 1 or type(commands[0]).__name__ != "CompleteWorkflow":
            raise SystemExit(f"{case['id']}: expected one CompleteWorkflow, got {commands!r}")
        result = dict(commands[0].result)
    finally:
        outcome.close()
    if SCHEMA == "durable-workflow.replay-clock-grouped-child-conformance/v1":
        result["elapsed_microseconds"] = _elapsed(result["after_distinct_group"], result["after_tie_group"])
    elif SCHEMA not in (MIXED_GROUP_SCHEMA, SELECTION_SCHEMA, CONDITION_SCHEMA):
        result["elapsed_microseconds"] = _elapsed(result["after_activity"], result["after_timer"])
    observations[case["id"]] = result

print(json.dumps({"binding": "python", "sdk_version": metadata.version("durable-workflow"),
                  "observations": observations}, sort_keys=True))
