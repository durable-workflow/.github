"""The workflow of ../../overlaps-v1.json: a scope in a scope, and both are cancelled."""

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled


@workflow.defn(name="matrix.overlap")
class Overlap:
    def __init__(self):
        self.ctx, self.scopes = None, {}

    @workflow.update("cancel")
    def cancel(self, which):
        self.ctx.request_scope_cancellation(self.scopes[which], "stop")
        return "asked"

    def run(self, ctx, case):
        self.ctx = ctx

        def refund(label):
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("matrix.refund", [label, 1])

        def inner(scope, around):
            self.scopes["inner"] = scope.scope_id
            silent = ctx.schedule_activity("matrix.silent", [], queue=case["silent"], start_to_close_timeout=600,
                                           cancellation_policy="wait_cancellation_completed", retry_policy={"max_attempts": 1})
            if case["by"] == "workflow":
                yield ctx.select([silent, ctx.start_timer(2)])
                yield scope.cancel("stop", cleanup_timeout_seconds=case["time"] or None)
                yield around.cancel("stop")
                yield ctx.start_timer(600)
            else:
                yield silent

        def outer(scope):
            self.scopes["outer"] = scope.scope_id
            try:
                yield from ctx.cancellation_scope(lambda within: inner(within, scope))
            except WorkflowCancelled:
                yield from refund("inner")
            yield ctx.start_timer(600)

        try:
            yield from ctx.cancellation_scope(outer)
        except WorkflowCancelled:
            yield from refund("outer")
            if case["by"] == "client":
                raise
        return (yield ctx.schedule_activity("matrix.step", ["after"]))
