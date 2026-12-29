"""The workflow of ../../starts-v1.json: a step is still open when the workflow cancels the scope that it was started in."""

import os

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled


@workflow.defn(name="matrix.starts")
class Starts:
    def run(self, ctx, case):
        def begin(scope):
            """Starts the step, and leaves the scope while it's open. It's the member of a race that doesn't win."""
            steps = {
                "activity": lambda: ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"]),
                "child": lambda: ctx.start_child_workflow("matrix.sleeper", [{"seconds": 600}], cancellation_policy=case["policy"] or None),
                "timer": lambda: ctx.start_timer(600),
            }
            # The Server takes no race of timers alone.
            quick = ctx.schedule_activity("matrix.step", ["quick"]) if case["open"] == "timer" else ctx.start_timer(1)
            race = yield ctx.select({"open": steps[case["open"]](), "quick": quick})
            return scope, race.handles["open"]

        def in_new_scope(_scope):
            yield ctx.schedule_activity("matrix.refund", ["next", 0])

        scope, step = yield from ctx.cancellation_scope(begin)
        yield scope.cancel("stop")
        if case["shield"]:
            with ctx.cancellation_shield():
                yield ctx.start_timer(4 if case["next"] == "none" else 1)
        if case["next"] == "activity":
            yield ctx.schedule_activity("matrix.refund", ["next", 0])
        elif case["next"] == "remote":
            yield ctx.schedule_activity("matrix.step", ["remote"], queue=case["idle"])
        elif case["next"] == "local":
            yield ctx.local_activity("matrix.refund", ["next", 0])
        elif case["next"] == "effect":
            yield ctx.side_effect(lambda: "effect")
        elif case["next"] == "condition":
            yield ctx.wait_condition(lambda: True, key="already")
        elif case["next"] == "timer":
            yield ctx.start_timer(1)
        elif case["next"] == "child":
            yield ctx.start_child_workflow("matrix.child", [])
        elif case["next"] == "scope":
            yield from ctx.cancellation_scope(in_new_scope)
        ended = "left"
        if case["awaits"]:
            try:
                yield step.await_result()
                ended = "ended"
            except WorkflowCancelled:
                ended = "stopped"
        if case["next"] != "none":
            yield ctx.schedule_activity("matrix.step", ["after"])
        if os.environ.get("REPLAY"):
            print("result", ended, case["next"])
        return [ended, case["next"]]
