"""The workflow of ../../awaits-v1.json: a step of a scope is awaited outside of it."""

from contextlib import nullcontext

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
        self.ctx, within = ctx, case["within"]

        def refund(label):
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("matrix.refund", [label, 1])

        def begin(scope):
            """Starts the step, and leaves the scope while it's open. It's the member of a race that doesn't win."""
            self.scope = scope.scope_id
            steps = {
                "activity": lambda: ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"]),
                "child": lambda: ctx.start_child_workflow("matrix.sleeper", [{"seconds": case["seconds"]}], cancellation_policy="try_cancel"),
                "timer": lambda: ctx.start_timer(case["seconds"]),
            }
            if within == "cleanup":
                yield scope.cancel("stop")
                try:
                    yield ctx.start_timer(600)
                except WorkflowCancelled:
                    pass
            with ctx.cancellation_shield() if within in ("cleanup", "own_shield") else nullcontext():
                # The Server takes no race of timers alone.
                quick = ctx.schedule_activity("matrix.step", ["first"]) if case["step"] == "timer" else ctx.start_timer(1)
                race = yield ctx.select({"step": steps[case["step"]](), "first": quick})
            if within.endswith("shield") and within != "run_shield":
                with ctx.cancellation_shield():
                    yield ctx.start_timer(4)
                yield scope.cancel("stop")
            if within == "in_shield":
                with ctx.cancellation_shield():
                    yield race.handles["step"].await_result()
                return None
            return race.handles["step"]

        def finish(step):
            try:
                if within.endswith("shield"):
                    with ctx.cancellation_shield():
                        if within == "run_shield":
                            yield ctx.start_timer(4)
                        if step is not None:
                            yield step.await_result()
                else:
                    yield step.await_result()
            except WorkflowCancelled:
                yield from refund("step")
            if case["order"] == "alone" or case["order"] == "run_first" and not within:
                return "done"
            try:
                yield ctx.start_timer(600)
            except WorkflowCancelled:
                yield from refund("run")
                raise
            return "never cancelled"

        def body(_scope=None):
            step = yield from ctx.cancellation_scope(begin)
            if case["order"] == "run_first" and not within.endswith("shield"):
                with ctx.cancellation_shield():
                    yield ctx.start_timer(4)
            if within == "beside":
                return (yield from ctx.cancellation_scope(lambda _scope: finish(step)))
            return (yield from finish(step))

        return (yield from (ctx.cancellation_scope(body) if within.startswith("outer") else body()))
