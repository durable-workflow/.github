"""The workflow of ../../unwritable-v1.json: a value that no payload can hold."""

import os

from durable_workflow import WorkflowStreamAppendItem, activity, workflow
from durable_workflow.errors import ActivityFailure


def value():
    """What the case asks for, or a value that fits once the code is corrected."""
    match os.environ.get("FAULT"):
        case "foreign":
            return object()
        case "nan":
            return float("nan")
        case "huge":
            return "x" * 3_000_000
        case "seventeen" | "thirty" | "deep" as kind:
            nested = None
            for _ in range({"seventeen": 16, "thirty": 29, "deep": 1_100}[kind]):
                nested = [nested]
            return nested
        case "wide":
            return [None] * 1_100_000
    return "fine"


@activity.defn(name="matrix.value")
def give():
    return value()


@activity.defn(name="matrix.beats")
async def beats(place, catches):
    if place == "after":
        print("the local activity ran", flush=True)
        return "beat"
    context, good = activity.context(), "good"
    for _ in range(15):
        good = [good]
    if place.endswith("failure"):
        raise ActivityFailure("matrix.broken", "it broke", non_retryable=True, details={"at": value()})
    if place == "heartbeat" and context.last_heartbeat_details() == {"at": good}:
        return "beat"
    await context.heartbeat({"at": good})
    try:
        await context.heartbeat({"at": value()})
    except Exception as error:
        print("the activity caught", type(error).__name__, str(error)[:200], flush=True)
        if not catches:
            raise
        if place == "local_heartbeat":
            return "beat"
    raise RuntimeError("the next attempt reads the good details")


@workflow.defn(name="matrix.unwritable")
class Unwritable:
    def run(self, ctx, case):
        yield ctx.start_timer(1)
        place = case["place"]
        if place == "result":
            return value()
        if place == "heartbeat":
            yield ctx.schedule_activity("matrix.beats", [place, case["catches"]])
        if place == "local_heartbeat":
            yield ctx.local_activity("matrix.beats", [place, case["catches"]])
        try:
            if place == "failure":
                yield ctx.schedule_activity("matrix.beats", [place, True])
            if place == "local_failure":
                yield ctx.local_activity("matrix.beats", [place, True])
            if place == "argument":
                yield ctx.schedule_activity("matrix.step", [value()])
            elif place == "side_effect":
                yield ctx.side_effect(value)
            elif place == "child":
                yield ctx.start_child_workflow("matrix.child", [value()])
            elif place == "stream":
                yield ctx.append_workflow_stream("output", [WorkflowStreamAppendItem(payload=value())])
            elif place == "memo":
                yield ctx.upsert_memo({"note": value()})
            elif place == "activity":
                yield ctx.schedule_activity("matrix.value", [])
            elif place == "signal":
                yield ctx.signal_external_workflow("nobody", "note", [value()])
            elif place == "service":
                yield ctx.call_nexus_service("nowhere", "nothing", "none", [value()])
        except Exception as error:
            print("caught", type(error).__name__, str(error)[:200], flush=True)
            # Once the code is corrected, the signal and the service still have no receiver.
            if not case["catches"] and (os.environ.get("FAULT") or place not in ("signal", "service")):
                raise
        if case["local"]:
            yield ctx.local_activity("matrix.beats", ["after", False])
        yield ctx.schedule_activity("matrix.step", ["after"])
        return "done"
