"""The workflow of ../../awaits-v1.json: a step of a scope is awaited outside of it."""

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled


@workflow.defn(name="matrix.await")
class Await:
    def __init__(self):
        self.ctx, self.scope = None, ""

    @workflow.update("cancel")
    def cancel(self, _which):
        self.ctx.request_scope_cancellation(self.scope, "stop")
        return "asked"

    def run(self, ctx, case):
        self.ctx = ctx

        def refund(label):
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("matrix.refund", [label, 1])

        def begin(scope):
            """Starts the step, and leaves the scope while it's open. It's the member of a race that doesn't win."""
            self.scope = scope.scope_id
            steps = {
                "activity": lambda: ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"]),
                "child": lambda: ctx.start_child_workflow("matrix.sleeper", [{"seconds": 600}], cancellation_policy="try_cancel"),
                "timer": lambda: ctx.start_timer(600),
            }
            # The Server takes no race of timers alone.
            quick = ctx.schedule_activity("matrix.step", ["first"]) if case["step"] == "timer" else ctx.start_timer(1)
            race = yield ctx.select({"step": steps[case["step"]](), "first": quick})
            return race.handles["step"]

        step = yield from ctx.cancellation_scope(begin)
        if case["order"] == "run_first":
            with ctx.cancellation_shield():
                yield ctx.start_timer(4)
        try:
            yield step.await_result()
        except WorkflowCancelled:
            yield from refund("step")
        if case["order"] == "run_first":
            return "done"
        try:
            yield ctx.start_timer(600)
        except WorkflowCancelled:
            yield from refund("run")
            raise
        return "never cancelled"
