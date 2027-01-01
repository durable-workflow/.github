"""The workflow of ../../outside-v1.json: it awaits a step in a cancelled scope that the step wasn't started in."""

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled


@workflow.defn(name="matrix.outside")
class Outside:
    @workflow.update("cancel")
    def cancel(self, _which):
        self.ctx.request_scope_cancellation(self.scope, "stop")
        return "asked"

    def run(self, ctx, case):
        self.ctx, self.step, said = ctx, None, []

        def start():
            child = ctx.start_child_workflow("matrix.sleeper", [{"seconds": case["seconds"]}])
            race = yield ctx.select({"step": child, "first": ctx.start_timer(1)})
            self.step = race.handles["step"]

        def see():
            try:
                yield self.step.await_result()
                said.append("ended")
            except WorkflowCancelled:
                said.append("cancelled")

        def shielded(body):
            if case["within"] == "scope":
                yield from ctx.cancellation_scope(lambda _scope: body(), shield_parent=True)
            else:
                with ctx.cancellation_shield():
                    yield from body()

        def only(scope):
            self.scope = scope.scope_id
            if case["from"] == "scope":
                yield from start()
            if case["by"] == "workflow":
                yield scope.cancel("stop")
            yield from see()
            with ctx.cancellation_shield():
                yield from see()

        def around(_scope):
            yield from start()
            yield from ctx.cancellation_scope(only)

        def after():
            yield from see()
            yield ctx.schedule_activity("matrix.step", [",".join(said)])

        def pause():
            yield ctx.start_timer(3)

        def body():
            if case["from"] == "run":
                yield from start()
            if case["run"]:
                yield from pause()
            yield from ctx.cancellation_scope(around if case["from"] == "around" else only)
            yield from after()

        if not case["run"]:
            yield from body()
        elif case["run"] == "first":
            yield from start()
            yield from shielded(pause)
            yield from ctx.cancellation_scope(only)
            yield from shielded(after)
        elif case["run"] == "held":
            yield from shielded(body)
            yield ctx.start_timer(600)
        else:
            try:
                yield ctx.start_timer(600)
            except WorkflowCancelled:
                yield from shielded(body)
                raise
