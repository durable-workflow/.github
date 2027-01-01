"""The workflow of ../../conflicts-v1.json: something changes between a worker's reading of the history and its answer."""

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled


@workflow.defn(name="matrix.conflicts")
class Conflicts:
    def __init__(self):
        self.open = self.arrived = False

    @workflow.update("note")
    def note(self, _text):
        return "noted"

    @workflow.update("cancel")
    def cancel(self, _which):
        self.ctx.request_scope_cancellation(self.scope, "stop")
        return "asked"

    @workflow.signal("go")
    def go(self):
        self.open = True

    @workflow.signal("arrive")
    def arrive(self):
        self.arrived = True

    def run(self, ctx, case):
        self.ctx, said = ctx, []

        def silent(scope):
            self.scope = scope.scope_id
            yield ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"], start_to_close_timeout=600, cancellation_policy="wait_cancellation_completed")

        def ready(scope):
            race = yield ctx.select([ctx.schedule_activity("matrix.step", ["quick"]), ctx.start_timer(600)])
            yield scope.cancel("stop")
            try:
                yield ctx.start_timer(600)
            except WorkflowCancelled:
                said.append("cancelled")
            yield race.winner.await_result()
            said.append("activity")
            yield ctx.wait_condition(lambda: self.open, key="condition")
            said.append("condition")
            yield ctx.wait_condition(lambda: self.arrived, key="signal")
            said.append("signal")
            try:
                yield ctx.wait_condition(lambda: False, key="never")
            except WorkflowCancelled:
                said.append("cancelled")

        def decided(scope):
            yield scope.cancel("stop")
            wait = ctx.wait_condition(lambda: case["true"], key="decided", timeout=None if case["true"] else 0)
            if case["race"] == "alone":
                yield wait
            else:
                timer = ctx.start_timer(600)
                yield ctx.select([wait, timer] if case["race"] == "first" else [timer, wait])
            said.append("went on")

        if case["how"] == "ready":
            yield from ctx.cancellation_scope(ready)
        elif case["how"] in ("answered", "decided"):
            try:
                yield from ctx.cancellation_scope(silent if case["how"] == "answered" else decided)
            except WorkflowCancelled:
                said.append("cancelled")
        else:
            if case["how"] == "late_race":
                yield ctx.select({"go": ctx.wait_condition(lambda: self.open, key="go"), "child": ctx.start_child_workflow("matrix.sleeper", [{"seconds": 4}])})
            else:
                yield ctx.wait_condition(lambda: self.open, key="go", timeout=4)
            said.append("met" if self.open else "late")
            said.append((yield ctx.local_activity("matrix.held", ["once"])))
        said.append((yield ctx.schedule_activity("matrix.step", ["after"])))
        return said
