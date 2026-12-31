"""The workflow of ../../unwritable-v1.json: a value that no payload can hold."""

import os

from durable_workflow import WorkflowStreamAppendItem, activity, workflow


def value():
    """What the case asks for, or a value that fits once the code is corrected."""
    match os.environ.get("FAULT"):
        case "foreign":
            return object()
        case "deep":
            nested = None
            for _ in range(1_100):
                nested = [nested]
            return nested
        case "wide":
            return [None] * 1_100_000
    return "fine"


@activity.defn(name="matrix.value")
def give():
    return value()


@workflow.defn(name="matrix.unwritable")
class Unwritable:
    def run(self, ctx, case):
        yield ctx.start_timer(1)
        place = case["place"]
        if place == "result":
            return value()
        try:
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
        yield ctx.schedule_activity("matrix.step", ["after"])
        return "done"
