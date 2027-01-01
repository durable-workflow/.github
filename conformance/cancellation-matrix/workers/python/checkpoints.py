"""The workflow of ../../checkpoints-v1.json: one task records twice from the same step."""

import os

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled

WRONG = {"type": {"MatrixCount": "many"}, "length": {"MatrixNote": "x" * 2049}, "name": {"Matrix.Count": 3}}


@workflow.defn(name="matrix.checkpoints")
class Checkpoints:
    def __init__(self):
        self.open, self.scopes = False, []

    @workflow.update("note")
    def note(self, _text):
        return "noted"

    @workflow.update("cancel")
    def cancel(self, _which):
        for scope in reversed(self.scopes):
            self.ctx.request_scope_cancellation(scope, "stop")
        return "asked"

    @workflow.signal("go")
    def go(self):
        self.open = True

    def run(self, ctx, case):
        self.ctx, said = ctx, []

        def first(scope):
            self.scopes.append(scope.scope_id)
            if case["by"] == "both" and len(self.scopes) < 2:
                yield from ctx.cancellation_scope(first)
            if case["by"] == "each" and len(self.scopes) == 1:
                yield from ctx.cancellation_scope(inner)
            if case["by"] in ("asked", "corrected"):
                yield ctx.start_timer(3)
                yield scope.cancel("stop")
                return
            if case["by"] == "own":
                yield scope.cancel("stop")
            if case["by"] in ("signal", "ended"):
                race = yield ctx.select({"open": ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"]), "quick": ctx.start_timer(1)})
                yield from ctx.cancellation_scope(shielded, shield_parent=True)
                said.append("met")
                yield race.handles["open"].await_result()
                if case["by"] == "ended":
                    return
            if case["by"] == "group":
                yield [ctx.wait_condition(lambda: self.open, key="go"), ctx.start_timer(600)]
            yield ctx.start_timer(600)

        def inner(scope):
            yield ctx.start_timer(3)
            yield scope.cancel("stop")

        def shielded(_scope):
            yield ctx.wait_condition(lambda: self.open, key="go")

        def second(_scope):
            said.append((yield ctx.schedule_activity("matrix.step", ["inner"])))

        if case["by"] == "own":
            yield ctx.start_timer(1)
        try:
            if case["by"] == "killed":
                yield from shielded(None)
            elif case["by"] != "refused":
                yield from ctx.cancellation_scope(first)
        except WorkflowCancelled:
            if case["by"] != "each":
                said.append("cancelled")
        attributes = WRONG[case["wrong"]] if os.environ.get("AFTER") else {"MatrixCount": 3}
        if case["by"] == "refused" and case["early"]:
            yield ctx.upsert_search_attributes(attributes)
        if case["step"] == "effect":
            yield ctx.side_effect(lambda: "effect")
        elif case["step"] == "condition":
            yield ctx.wait_condition(lambda: True, key="already")
        elif case["step"] == "local":
            yield ctx.local_activity("matrix.held", ["once"])
        elif case["step"] == "locals":
            yield [ctx.local_activity("matrix.held", [label]) for label in ("once", "again")]
        elif case["step"] == "mixed":
            yield [ctx.start_timer(1), ctx.local_activity("matrix.held", ["once"])]
        if case["by"] == "refused" and not case["early"]:
            yield ctx.upsert_search_attributes(attributes)
        said.append(case["step"])
        if case["by"] == "corrected" and not os.environ.get("AFTER"):
            yield from second(None)
            return said
        yield from ctx.cancellation_scope(second, shield_parent=case["then"] == "shield")
        return said
