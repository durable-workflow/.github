"""The workflow of ../../losers-v1.json: it cancels one member of a race that has been decided."""

import os

from durable_workflow import workflow
from durable_workflow.errors import CancellationScopeCancelled, WorkflowCancelled


@workflow.defn(name="matrix.late")
class Late:
    def run(self, ctx, case):
        yield ctx.start_timer(case["seconds"])
        if case["fails"]:
            raise RuntimeError("late")
        return "late"


@workflow.defn(name="matrix.losers")
class Losers:
    def run(self, ctx, case):
        def child(seconds):
            return ctx.start_child_workflow("matrix.late", [{"seconds": abs(seconds), "fails": seconds < 0}])

        def member(form):
            if form["kind"] == "group":
                return [child(seconds) for seconds in form["group"]]
            if form["kind"] == "child":
                return child(form["seconds"])
            if form["kind"] == "timer":
                return ctx.start_timer(form["seconds"])
            return ctx.wait_condition(lambda: False, key="never", timeout=form["seconds"] or None)

        def in_scope(scope):
            return scope, (yield race())

        def race():
            return ctx.select([member(form) for form in case["members"]])

        def group(scope):
            idle = ctx.schedule_activity("matrix.step", ["idle"], queue=case["idle"])
            refused = ctx.schedule_activity("matrix.refuse", ["member"], retry_policy={"max_attempts": 1})
            try:
                yield [refused, idle] if case["open"] == "activity" else [child(-1), child(60)]
            except Exception as error:
                print(f"failed {error}", flush=True)
            if not case["leaves"]:
                yield scope.cancel("stop")
                yield ctx.start_timer(1)
            return scope

        if case["by"] == "failed_group":
            try:
                scope = yield from ctx.cancellation_scope(group)
                yield scope.cancel("stop")
            except CancellationScopeCancelled:
                pass
            yield ctx.start_timer(4)
            yield ctx.schedule_activity("matrix.step", ["after"])
            return "stopped"
        said = "taken"
        if case["by"] == "scope":
            scope, ended = yield from ctx.cancellation_scope(in_scope)
            yield ctx.start_timer(4)
            yield scope.cancel("stop")
            try:
                yield ended.handles[case["cancels"]].await_result()
            except WorkflowCancelled:
                pass
        else:
            ended = yield race()
            if case["by"] == "run":
                return (yield ended.handles[case["cancels"]].await_result())
            yield ctx.start_timer(case["pause"])
            if os.environ.get("CORRECTED"):
                said = "corrected"
            else:
                try:
                    yield ended.handles[case["cancels"]].cancel()
                except Exception as error:
                    if case["by"] == "uncaught":
                        raise
                    print(f"refused {error}", flush=True)
                    said = "refused"
        yield ctx.start_timer(1)
        yield ctx.schedule_activity("matrix.step", ["after"])
        return f"{ended.index} {said}"
