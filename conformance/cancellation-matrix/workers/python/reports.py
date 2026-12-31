"""The workflow of ../../reports-v1.json: activities whose reports are large."""

from durable_workflow import WorkflowStreamAppendItem, activity, workflow
from durable_workflow.errors import ActivityFailed, ActivityFailure


@activity.defn(name="matrix.heavy")
async def heavy(number, step):
    print("report activity", number, flush=True)
    for _ in range(step["beats"]):
        try:
            await activity.context().heartbeat({"at": "x" * 100_000})
        except ActivityFailure:
            pass
    for at in range(step["ticks"]):
        await activity.context().heartbeat({"at": at})
    if step["fails"]:
        raise ActivityFailure("matrix.broken", "it broke", non_retryable=True)
    return "x" * step["bytes"]


@workflow.defn(name="matrix.reports")
class Reports:
    @workflow.update("answer")
    def answer(self, wanted):
        return "x" * wanted["bytes"]

    @workflow.query("told")
    def told(self, wanted):
        return "x" * wanted["bytes"]

    def run(self, ctx, case):
        empty = {"plan": [], "waits": 0, "returns": 0, "beside": 0}
        if case["waits"]:
            yield ctx.start_timer(case["waits"])
        if case["beside"]:
            yield ctx.select([ctx.schedule_activity("matrix.step", ["first"]), ctx.start_timer(case["beside"])])
        for number, step in enumerate(case["plan"]):
            step["text"], large = "x" * step["takes"], "x" * step["bytes"]
            begin = ctx.local_activity if step["local"] else ctx.schedule_activity
            options = {"cancellation_policy": "wait_cancellation_completed"} if step["within"] == "policy" else {}
            if step["retry"]:
                options["retry_policy"] = {"max_attempts": step["retry"]["attempts"], "backoff_seconds": step["retry"]["waits"], "non_retryable_error_types": step["retry"]["final"]}

            def in_scope(_scope, begin=begin, call=(number, step)):
                yield begin("matrix.heavy", list(call))

            try:
                if step["step"] == "side_effect":
                    yield ctx.side_effect(lambda: large)  # noqa: B023 - it runs at once
                elif step["step"] == "stream":
                    yield ctx.append_workflow_stream("output", [WorkflowStreamAppendItem(payload=large)])
                elif step["step"] == "timer":
                    yield ctx.start_timer(5)
                elif step["step"] == "child":
                    yield ctx.start_child_workflow("matrix.reports", [empty | {"text": large}])
                elif step["step"] == "continue":
                    yield ctx.continue_as_new(empty | {"text": large})
                elif step["within"] == "scope":
                    yield from ctx.cancellation_scope(in_scope)
                elif step["within"] == "group":
                    yield [ctx.local_activity("matrix.heavy", [number, step]) for _ in range(step["calls"] or 1)] + ([] if step["calls"] else [ctx.start_timer(1)])
                else:
                    yield begin("matrix.heavy", [number, step], **options)
            except ActivityFailed as error:
                print("report caught", number, error.exception_type, flush=True)
        return "done" + "x" * case["returns"]
