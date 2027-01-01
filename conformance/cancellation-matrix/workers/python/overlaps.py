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

    @workflow.signal("note")
    def note(self, _text):
        pass

    def run(self, ctx, case):
        self.ctx = ctx

        def refund(label):
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("matrix.refund", [label, 1])

        def inner(scope, around):
            self.scopes["inner"] = scope.scope_id
            if case["timer"]:
                yield ctx.start_timer(8)
                yield ctx.start_timer(600)
            if case["child"]:
                child = ctx.start_child_workflow("matrix.refund", [case["child"]], cancellation_policy="wait_cancellation_completed")
                yield ctx.select([child, ctx.start_timer(1)])
                with ctx.cancellation_shield():
                    yield ctx.start_timer(4)
                yield ctx.start_timer(600)
            silent = ctx.schedule_activity("matrix.silent", [], queue=case["silent"], start_to_close_timeout=600,
                                           cancellation_policy="try_cancel" if case["by"] == "later" else "wait_cancellation_completed", retry_policy={"max_attempts": 1})
            if case["by"] == "later":
                yield scope.cancel("stop")
                yield silent
            elif case["by"] == "workflow":
                yield ctx.select([silent, ctx.start_timer(2)])
                yield scope.cancel("stop", cleanup_timeout_seconds=case["time"] or None)
                yield around.cancel("stop")
                yield ctx.start_timer(600)
            else:
                yield silent

        def outer(scope):
            self.scopes["outer"] = scope.scope_id
            if case["by"] == "later":
                yield scope.cancel("stop")
                yield from refund("inner")
                yield from ctx.cancellation_scope(lambda within: inner(within, scope))
                return
            try:
                yield from ctx.cancellation_scope(lambda within: inner(within, scope))
            except WorkflowCancelled:
                yield from refund("inner")
                if case["by"] == "signal":
                    raise
            yield ctx.start_timer(600)

        try:
            yield from ctx.cancellation_scope(outer)
        except WorkflowCancelled:
            yield from refund("outer")
            if case["by"] in ("client", "signal"):
                raise
        return (yield ctx.schedule_activity("matrix.step", ["after"]))
