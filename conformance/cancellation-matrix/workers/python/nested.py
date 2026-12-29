"""The workflow of ../../nested-v1.json: it awaits a step in a scope inside the one that it was started in."""

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled


@workflow.defn(name="matrix.nested")
class Nested:
    @workflow.update("cancel")
    def cancel(self, _which):
        self.ctx.request_scope_cancellation(self.scope, "stop")
        return "asked"

    def run(self, ctx, case):
        self.ctx, said = ctx, []

        def start():
            if case["open"] == "child":
                step = ctx.start_child_workflow("matrix.sleeper", [{"seconds": case["seconds"]}])
            else:
                step = ctx.schedule_activity("matrix.step", ["idle"], queue="nobody" if case["then"] == "behind" else case["idle"])
            race = yield ctx.select({"open": step, "quick": ctx.start_timer(2)})
            return race.handles["open"]

        def wait(step):
            try:
                yield step.await_result()
                said.append("ended")
            except WorkflowCancelled:
                said.append("stopped")
                raise

        def note(name, step):
            try:
                yield step
                said.append(f"{name} done")
            except WorkflowCancelled:
                said.append(f"{name} cancelled")

        def more(step):
            queue = case["idle"] if case["then"] == "behind" else None
            if case["then"] == "inner":
                try:
                    yield from wait(step)
                except WorkflowCancelled:
                    pass
            yield from note("inner", ctx.schedule_activity("matrix.step", ["inner"], queue=queue))

        def outer(scope):
            self.scope = scope.scope_id
            step = yield from start()
            if case["cancels"]:
                yield scope.cancel("stop")
            if not case["then"]:
                yield from ctx.cancellation_scope(lambda _inner: wait(step))
                return
            yield from ctx.cancellation_scope(lambda _inner: more(step), shield_parent=case["shield"])
            if case["then"] == "behind":
                yield from note("behind", ctx.schedule_activity("matrix.step", ["behind"]))

        def only(scope):
            self.scope = scope.scope_id
            yield from wait(step)

        if case["start"] == "root":
            step = yield from start()
        try:
            yield from ctx.cancellation_scope(only if case["start"] == "root" else outer)
            said.append("left")
        except WorkflowCancelled:
            said.append("cancelled")
        yield ctx.schedule_activity("matrix.step", ["after"])
        return said
