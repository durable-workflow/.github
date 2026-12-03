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
    CASE_DIR / "vectors-condition-resolution-v1.json",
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
RESOLUTION_SCHEMA = "durable-workflow.replay-clock-condition-resolution-conformance/v1"
SPEC = VECTORS["workflow"]


def _read(ctx: Any) -> str | None:
    try:
        value: datetime = ctx.replay_now()
    except ReplayClockUnavailable:
        return None
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")



def _resolution_workflows() -> dict[str, type]:
    """The condition-resolution scenarios this SDK can author (.github#525).

    Python authors durable steps only from ``run()`` and refuses the marked
    policy on selection members, so the concurrent ``timer-pass`` and
    ``two-waits`` scenarios are not applicable.
    """
    types, activity, key = SPEC["types"], SPEC["activity_type"], SPEC["condition_key"]

    @workflow.defn(name=types["signal"])
    class SignalWait:
        def __init__(self) -> None:
            self.approved = False

        @workflow.signal(SPEC["approve_signal"])
        def approve(self) -> None:
            self.approved = True

        @workflow.signal(SPEC["noise_signal"])
        def noise(self) -> None:
            pass

        def run(self, ctx: Any, activity_queue: str):  # type: ignore[no-untyped-def]
            yield ctx.schedule_activity(activity, ["anchor"], queue=activity_queue)
            before = _read(ctx)
            satisfied = yield ctx.wait_condition(lambda: self.approved, key=key)
            after = _read(ctx)
            repeated = _read(ctx) == after
            echoed = yield ctx.schedule_activity(activity, [after], queue=activity_queue)
            return {"before": before, "satisfied": bool(satisfied), "after": after, "echoed": echoed,
                    "repeated_reads_equal": repeated}

    @workflow.defn(name=types["timed-signal"])
    class TimedSignalWait:
        def __init__(self) -> None:
            self.approved = False

        @workflow.signal(SPEC["approve_signal"])
        def approve(self) -> None:
            self.approved = True

        @workflow.signal(SPEC["noise_signal"])
        def noise(self) -> None:
            pass

        def run(self, ctx: Any, activity_queue: str):  # type: ignore[no-untyped-def]
            yield ctx.schedule_activity(activity, ["anchor"], queue=activity_queue)
            before = _read(ctx)
            satisfied = yield ctx.wait_condition(lambda: self.approved, key=key,
                                                 timeout=SPEC["timed_wait_timeout_seconds"])
            after = _read(ctx)
            repeated = _read(ctx) == after
            echoed = yield ctx.schedule_activity(activity, [after], queue=activity_queue)
            return {"before": before, "satisfied": bool(satisfied), "after": after, "echoed": echoed,
                    "repeated_reads_equal": repeated}

    @workflow.defn(name=types["fired-then-live"])
    class FiredThenLive:
        def __init__(self) -> None:
            self.approved = False

        @workflow.signal(SPEC["approve_signal"])
        def approve(self) -> None:
            self.approved = True

        def run(self, ctx: Any, activity_queue: str):  # type: ignore[no-untyped-def]
            yield ctx.schedule_activity(activity, ["anchor"], queue=activity_queue)
            before = _read(ctx)
            fired = yield ctx.wait_condition(lambda: False, key=SPEC["fired_condition_key"],
                                             timeout=SPEC["fired_wait_timeout_seconds"])
            after_fired = _read(ctx)
            satisfied = yield ctx.wait_condition(lambda: self.approved, key=key)
            after = _read(ctx)
            repeated = _read(ctx) == after
            echoed = yield ctx.schedule_activity(activity, [after], queue=activity_queue)
            return {"before": before, "fired_satisfied": bool(fired), "after_fired": after_fired,
                    "satisfied": bool(satisfied), "after": after, "echoed": echoed,
                    "repeated_reads_equal": repeated}

    @workflow.defn(name=types["bare"])
    class BareConfirmation:
        def __init__(self) -> None:
            self.approved = False

        @workflow.signal(SPEC["approve_signal"])
        def approve(self) -> None:
            self.approved = True

        def run(self, ctx: Any, activity_queue: str):  # type: ignore[no-untyped-def]
            selected = yield ctx.select({
                "anchor": ctx.schedule_activity(activity, ["anchor"], queue=activity_queue),
                "loser": ctx.start_timer(SPEC["loser_timer_seconds"]),
            })
            before = _read(ctx)
            satisfied = yield ctx.wait_condition(lambda: self.approved, key=key)
            after = _read(ctx)
            repeated = _read(ctx) == after
            # The wake has nothing new to send: the loser timer is still running.
            yield selected.handles["loser"].await_result()
            echoed = yield ctx.schedule_activity(activity, [after], queue=activity_queue)
            return {"winner": selected.key, "before": before, "satisfied": bool(satisfied), "after": after,
                    "echoed": echoed, "repeated_reads_equal": repeated}

    @workflow.defn(name=types["ordered-update"])
    class OrderedUpdate:
        def __init__(self) -> None:
            self.approved = False

        @workflow.update(SPEC["update_name"])
        def approve(self, accepted: bool) -> bool:
            self.approved = accepted
            return accepted

        def run(self, ctx: Any, activity_queue: str):  # type: ignore[no-untyped-def]
            yield ctx.schedule_activity(activity, ["anchor"], queue=activity_queue)
            before = _read(ctx)
            satisfied = yield ctx.wait_condition(lambda: self.approved, key=key,
                                                 timeout=SPEC["ordered_timeout_seconds"])
            after = _read(ctx)
            repeated = _read(ctx) == after
            echoed = yield ctx.schedule_activity(activity, [after], queue=activity_queue)
            return {"before": before, "satisfied": bool(satisfied), "after": after, "echoed": echoed,
                    "repeated_reads_equal": repeated}

    return {"signal": SignalWait, "timed-signal": TimedSignalWait, "fired-then-live": FiredThenLive,
            "bare": BareConfirmation, "ordered-update": OrderedUpdate}


def _resolution_offline(classes: dict[str, type]) -> dict[str, Any]:
    """Replay each applicable recorded case; the workflow's result is the observation."""
    observations: dict[str, Any] = {}
    for case in VECTORS["cases"]:
        if "python" not in case["bindings"]:
            continue
        outcome = replay_history(classes[case["workflow"]], _with_identity(case["history"]), case["input"],
                                 run_id=case["run_id"], payload_codec=SPEC["payload_codec"])
        try:
            commands = outcome.commands
            if len(commands) != 1 or type(commands[0]).__name__ != "CompleteWorkflow":
                raise SystemExit(f"{case['id']}: expected one CompleteWorkflow, got {commands!r}")
            observations[case["id"]] = dict(commands[0].result)
        finally:
            outcome.close()
    return observations


def _with_identity(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Write this SDK's occurrence IDs (``<prefix><ordinal>``) into the shared history."""
    prefix = VECTORS["binding_identity"]["python"]["occurrence_prefix"]
    rows = json.loads(json.dumps(history))
    for event in rows:
        ordinal = event["payload"].get("condition_wait_occurrence_ordinal")
        if ordinal is not None:
            del event["payload"]["condition_wait_occurrence_ordinal"]
            event["payload"]["condition_wait_occurrence_id"] = f"{prefix}{ordinal}"
    return rows


async def _resolution_live(url: str, token: str, profile: str, classes: dict[str, type]) -> dict[str, Any]:
    """Run each live scenario on Native: first execution, cold replacement, offline replay of the export."""
    import asyncio
    import uuid

    from durable_workflow import Client, Replayer, Worker, activity

    @activity.defn(name=SPEC["activity_type"])
    def echo(value: Any) -> Any:
        return value

    async def events(client: Any, workflow_id: str, run_id: str) -> list[dict[str, Any]]:
        return [event async for event in client.iter_history(workflow_id, run_id)]

    async def await_events(client: Any, workflow_id: str, run_id: str, event_type: str, count: int) -> None:
        deadline = asyncio.get_running_loop().time() + 90
        while True:
            rows = await events(client, workflow_id, run_id)
            if sum(1 for row in rows if row.get("event_type") == event_type) >= count:
                return
            if asyncio.get_running_loop().time() > deadline:
                raise RuntimeError(f"{workflow_id}: fewer than {count} {event_type} events")
            await asyncio.sleep(0.1)

    async def stop(*running: tuple[Any, Any]) -> None:
        for worker, _ in running:
            await worker.stop()
        for _, task in running:
            await asyncio.wait_for(task, 30)

    observations: dict[str, Any] = {}
    async with Client(url, token=token, namespace="default") as client:
        for scenario in VECTORS["live"]["scenarios"]:
            if "python" not in scenario["bindings"] or scenario["native_profile"] != profile:
                continue
            cls = classes[scenario["workflow"]]
            queue = f"cr-python-{scenario['id']}-{uuid.uuid4().hex[:8]}"
            activities = f"{queue}-activities"

            def start(name: str, *, activities_only: bool = False, cls: type = cls, queue: str = queue,
                      activities: str = activities) -> tuple[Any, Any]:
                worker = (Worker(client, task_queue=activities, workflows=[], activities=[echo],
                                 worker_id=f"{queue}-{name}", poll_timeout=1.0, shutdown_timeout=10.0)
                          if activities_only else
                          Worker(client, task_queue=queue, workflows=[cls], activities=[],
                                 worker_id=f"{queue}-{name}", poll_timeout=1.0, shutdown_timeout=10.0))
                return worker, asyncio.create_task(worker.run())

            handle = await client.start_workflow(workflow_type=cls.__workflow_name__, task_queue=queue,
                                                 workflow_id=f"{queue}-run", input=[activities])
            workflow_id, run_id = handle.workflow_id, handle.run_id
            # First execution runs until every scenario wait is open, then stops.
            first = (start("first"), start("activities-first", activities_only=True))
            await await_events(client, workflow_id, run_id, "ConditionWaitOpened", scenario["opened_waits"])
            await stop(*first)
            # A fresh Worker takes the resuming task and runs past the wait.
            replacement = start("replacement")
            updates = []
            for step in scenario["steps"]:
                if step["kind"] == "signal":
                    await handle.signal(step["name"])
                elif step["kind"] == "update":
                    updates.append(asyncio.create_task(handle.update(step["name"], step["arguments"])))
                else:
                    await await_events(client, workflow_id, run_id, step["event_type"], step["count"])
            await await_events(client, workflow_id, run_id, "ActivityScheduled", scenario["scheduled_activities"])
            await stop(replacement)
            # A cold Worker replays the passed wait and completes the run.
            cold = (start("cold"), start("activities-cold", activities_only=True))
            try:
                result = await handle.result(timeout=120.0, poll_interval=0.2)
                for update in updates:
                    await asyncio.wait_for(update, 30)
            finally:
                await stop(*cold)
            export = await client.export_history(workflow_id, run_id)
            offline = Replayer(workflows=[cls]).replay(export, [activities])
            commands = offline.commands
            if len(commands) != 1 or type(commands[0]).__name__ != "CompleteWorkflow":
                raise SystemExit(f"{scenario['id']}: offline replay gave {commands!r}")
            observations[scenario["id"]] = {"workflow_id": workflow_id, "run_id": run_id, "result": result, "offline_result": commands[0].result,
                                            "history": export.get("history_events", export.get("events"))}
    return observations


def _resolution_main(argv: list[str]) -> int:
    classes = _resolution_workflows()
    if len(argv) > 4 and argv[2] == "--live":
        import asyncio
        import os

        token = os.environ.get("DURABLE_WORKFLOW_AUTH_TOKEN", "test-token")
        observations = asyncio.run(_resolution_live(argv[3], token, argv[4], classes))
        mode = "live"
    else:
        observations = _resolution_offline(classes)
        mode = "offline"
    print(json.dumps({"binding": "python", "mode": mode, "sdk_version": metadata.version("durable-workflow"),
                      "observations": observations}, sort_keys=True))
    return 0


if SCHEMA == RESOLUTION_SCHEMA:
    sys.exit(_resolution_main(sys.argv))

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
