"""The workflow of ../../children-v1.json: it waits for a child and is cancelled."""

from durable_workflow import workflow
from durable_workflow.errors import ChildWorkflowFailed, WorkflowCancelled


@workflow.defn(name="matrix.sleeper")
class Sleeper:
    def run(self, ctx, case):
        try:
            yield ctx.start_timer(case["seconds"])
        except WorkflowCancelled:
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("matrix.step", ["tidy"])
            raise
        return "slept"


@workflow.defn(name="matrix.children")
class Children:
    def __init__(self):
        self.ctx = self.scope = None

    @workflow.update("cancel")
    def cancel(self, _target):
        self.ctx.request_scope_cancellation(self.scope, "stop")
        return "asked"

    def run(self, ctx, case):
        self.ctx = ctx
        policy = {"cancellation_policy": case["policy"]} if case["policy"] else {}

        def child():
            return ctx.start_child_workflow("matrix.sleeper", [{"seconds": case["seconds"]}], **policy, **({"task_queue": case["idle"]} if case["alone"] else {}))

        def held():
            return ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"], heartbeat_timeout=5, **policy)

        def refused():
            return ctx.schedule_activity("matrix.refuse", ["member"], retry_policy={"max_attempts": 1})

        def body(scope):
            self.scope = scope and scope.scope_id
            if case["step"] == "child":
                yield child()
            elif case["step"] == "held":
                yield held()
            elif case["step"] == "group":
                yield [child(), child()]
            elif case["step"] == "mixed":
                kinds = {"child": child, "held": held, "timer": lambda: ctx.start_timer(600), "activity": lambda: ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"])}
                yield [kinds[member]() for member in case["members"]]
            elif case["step"] == "settled":
                yield ctx.parallel([refused(), ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"])], on_failure="settle")
            elif case["step"] == "any":
                won = yield ctx.select([refused(), ctx.start_timer(600)])
                for other in won.remaining().values():
                    yield other.await_result()
            elif case["step"] == "race":
                yield ctx.select([child(), ctx.start_timer(600)])
            elif case["step"] == "fails":
                try:
                    yield ctx.parallel([child(), ctx.start_child_workflow("matrix.refusing")], on_failure="cancel_remaining")
                except ChildWorkflowFailed:
                    pass
            else:
                raise ValueError(f"no step {case['step']}")

        try:
            if case["place"] == "run":
                yield from body(None)
            else:
                yield from ctx.cancellation_scope(body, shield_parent=case["place"] == "shielded")
        except WorkflowCancelled:
            if case["step"] in ("mixed", "settled", "any") or case["alone"]:
                yield ctx.schedule_activity("matrix.step", ["cleanup"])
                yield ctx.start_timer(1)
                yield ctx.schedule_activity("matrix.step", ["cleanup"])
            else:
                with ctx.cancellation_shield():
                    yield ctx.schedule_activity("matrix.step", ["cleanup"])
            if case["place"] != "scope":
                raise
        yield ctx.schedule_activity("matrix.step", ["after"])
        return "went on"
