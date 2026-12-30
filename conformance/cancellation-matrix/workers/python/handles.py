"""The workflow of ../../handles-v1.json: it waits for a handle, goes on, and is cancelled at the next step."""

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled


@workflow.defn(name="matrix.handle")
class Handle:
    def __init__(self):
        self.ctx = self.scope = None

    @workflow.update("cancel")
    def cancel(self, _which):
        self.ctx.request_scope_cancellation(self.scope, "stop")
        return "asked"

    def run(self, ctx, case):
        self.ctx, at = ctx, "start"

        def loser(member, seconds):
            """The result of a race's member that didn't win."""
            ended = yield ctx.select([member, ctx.start_timer(seconds)])
            for handle in ended.remaining().values():
                return (yield handle.await_result())

        def idle():
            return ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"])

        def body(scope):
            nonlocal at
            self.scope = scope and scope.scope_id
            if case["handle"] == "activity":
                yield from loser(ctx.schedule_activity("matrix.refund", ["1", 3]), 1)
            elif case["handle"] == "child":
                yield from loser(ctx.start_child_workflow("matrix.sleeper", [{"seconds": 3}]), 1)
            elif case["handle"] == "timer":
                yield from loser(ctx.schedule_activity("matrix.step", ["quick"]), 3)
            elif case["handle"] == "winner":
                ended = yield ctx.select([ctx.schedule_activity("matrix.step", ["quick"]), ctx.start_timer(600)])
                yield ended.winner.await_result()
            elif case["handle"] == "cancelled":
                ended = yield ctx.select([idle(), ctx.start_timer(1)])
                for handle in ended.remaining().values():
                    yield handle.cancel()
            elif case["handle"] == "version":
                yield ctx.get_version("again", 1, 1)
                yield ctx.start_timer(1)
                yield ctx.get_version("again", 1, 1)
            elif case["handle"] in ("shield", "open_shield"):
                ended = yield ctx.select([ctx.schedule_activity("matrix.refund", ["1", 3 if case["handle"] == "shield" else 6]), ctx.start_timer(1)])
                with ctx.cancellation_shield():
                    for handle in ended.remaining().values():
                        yield handle.await_result()
            at = "next"
            if case["next"] == "timer":
                yield ctx.start_timer(600)
            elif case["next"] == "activity":
                yield idle()
            elif case["next"] == "race":
                yield ctx.select([idle(), ctx.start_timer(600)])
            elif case["next"] == "child":
                yield ctx.start_child_workflow("matrix.sleeper", [{"seconds": 600}])
            elif case["next"] == "group":
                yield [idle(), ctx.start_timer(600)]
            elif case["next"] == "condition":
                yield ctx.wait_condition(lambda: False, key="never")
            elif case["next"] == "handle":
                yield from loser(idle(), 1)

        try:
            if case["place"] == "run":
                yield from body(None)
            else:
                yield from ctx.cancellation_scope(body)
        except WorkflowCancelled:
            yield ctx.schedule_activity("matrix.step", [f"cleanup {at}"])
            yield ctx.start_timer(1)
            yield ctx.schedule_activity("matrix.step", [f"cleanup {at}"])
            if case["place"] != "scope":
                raise
        yield ctx.schedule_activity("matrix.step", ["after"])
        return "went on"
