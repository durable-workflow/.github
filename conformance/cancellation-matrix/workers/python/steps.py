"""The workflow of ../../steps.py: steps stand before a local activity or the opening of a scope in the same task."""

from durable_workflow import workflow
from durable_workflow.client import WorkflowStreamAppendItem
from durable_workflow.errors import ActivityFailed, NexusOperationFailed, WorkflowCancelled


@workflow.defn(name="matrix.steps")
class Steps:
    def __init__(self):
        self.open = False
        self.signals = 0

    @workflow.update("cancel")
    def cancel(self, which):
        if which == "scope":
            self.ctx.request_scope_cancellation(self.scope.scope_id, "stop")
        self.open = True
        return "asked"

    @workflow.signal("go")
    def go(self):
        self.open = True
        self.signals += 1

    def take(self, ctx, step, nth):
        """Takes a step. Python can't go on in the same task after one whose result comes from outside."""
        if step == "activity":
            yield ctx.schedule_activity("matrix.step", ["step"])
        elif step == "timer":
            yield ctx.start_timer(1)
        elif step in ("child", "child_start"):
            yield ctx.start_child_workflow("matrix.child", [])
        elif step == "external_signal":
            yield ctx.signal_external_workflow("nobody", "arrive")
        elif step == "service_call":
            try:
                yield ctx.call_nexus_service("nowhere", "matrix", "step", [])
            except NexusOperationFailed:
                pass
        elif step == "scope_cancel" and self.case["wakes"] != "update":
            yield self.scope.cancel("stop")
        elif step == "loser_cancel":
            yield self.race.handles["idle"].cancel()
        elif step == "memo":
            yield ctx.upsert_memo({"matrix": nth})
        elif step == "search_attribute":
            yield ctx.upsert_search_attributes({"MatrixStep": str(nth)})
        elif step == "side_effect":
            yield ctx.side_effect(lambda: "effect")
        elif step == "version":
            yield ctx.get_version(f"matrix-{nth}", 1, 1)
        elif step == "stream":
            yield ctx.append_workflow_stream("matrix", [WorkflowStreamAppendItem(payload=nth)])

    def await_the_loser(self, ctx, case):
        def decided(scope):
            self.scope = scope
            return (yield ctx.select({"go": ctx.start_timer(1), "other": ctx.wait_condition(lambda: False, key="other")}))

        race = yield from ctx.cancellation_scope(decided)
        said = [race.key]
        if case["cancels"] == "own":
            yield self.scope.cancel("stop")
        try:
            yield race.handles["other"].await_result()
            said.append("ended")
        except WorkflowCancelled:
            said.append("stopped")
        yield ctx.start_timer(3)
        said.append((yield ctx.schedule_activity("matrix.step", ["after"])))
        return said

    def go_on_after_the_failure(self, ctx, case):
        other = ctx.local_activity("matrix.held", ["open"]) if case["failed"] == "local" else ctx.schedule_activity("matrix.step", ["open"], queue=case["idle"], start_to_close_timeout=600)
        try:
            try:
                yield [ctx.schedule_activity("matrix.refuse", ["member"], retry_policy={"max_attempts": 1}), other]
            except ActivityFailed:
                pass
            return [(yield ctx.schedule_activity("matrix.step", ["after"]))]
        except WorkflowCancelled:
            yield ctx.schedule_activity("matrix.cleanup", ["tidy", []])
            raise

    def run(self, ctx, case):
        self.ctx, self.case, said = ctx, case, []
        if "order" in case:
            race = yield ctx.select({"quick": ctx.schedule_activity("matrix.step", ["quick"]), "timer": ctx.start_timer(5)})
            self.case = {"wakes": ""}
            yield from self.take(ctx, case["order"], 0)
            seen = str(self.signals)
            yield race.handles["timer"].await_result()
            return [seen]
        if "failed" in case:
            return (yield from self.go_on_after_the_failure(ctx, case))
        if "loser" in case:
            return (yield from self.await_the_loser(ctx, case))

        def left_open():
            return ctx.select({"idle": ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"], start_to_close_timeout=600), "timer": ctx.start_timer(1)})

        def earlier(scope):
            self.scope = scope
            yield left_open()

        def inner(_scope):
            return (yield ctx.schedule_activity("matrix.step", ["inner"]))

        yield from ctx.cancellation_scope(earlier)
        self.race = yield left_open()
        if case["wakes"] == "timer":
            yield ctx.start_timer(1)
        else:
            if case["against"] == "child":
                yield ctx.select({"go": ctx.wait_condition(lambda: self.open, key="go"), "child": ctx.start_child_workflow("matrix.sleeper", [{"seconds": 3}])})
            else:
                yield ctx.wait_condition(lambda: self.open, key="go", timeout=3)
            said.append("met" if self.open else "late")
        for nth, step in enumerate(case["steps"]):
            yield from self.take(ctx, step, nth)
            said.append(step)
        said.append((yield ctx.local_activity("matrix.held", ["once"])) if case["next"] == "local" else (yield from ctx.cancellation_scope(inner)))
        said.append((yield ctx.schedule_activity("matrix.step", ["after"])))
        return said
