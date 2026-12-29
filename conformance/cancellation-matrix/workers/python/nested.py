"""The workflow of ../../nested-v1.json: it awaits a scope's step in a scope inside it."""

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled


@workflow.defn(name="matrix.nested")
class Nested:
    def run(self, ctx, case):
        said = []

        def outer(scope):
            race = yield ctx.select({"open": ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"]), "quick": ctx.start_timer(2)})
            if case["cancels"]:
                yield scope.cancel("stop")

            def inner(_scope):
                try:
                    yield race.handles["open"].await_result()
                    said.append("ended")
                except WorkflowCancelled:
                    said.append("stopped")
                    raise
            yield from ctx.cancellation_scope(inner)

        try:
            yield from ctx.cancellation_scope(outer)
            said.append("left")
        except WorkflowCancelled:
            said.append("cancelled")
        yield ctx.schedule_activity("matrix.step", ["after"])
        return said
