"""The workflow of ../../layers-v1.json: a cancelled scope cleans up, and then the scope around it is cancelled."""

from durable_workflow import workflow
from durable_workflow.errors import WorkflowCancelled


@workflow.defn(name="matrix.layers")
class Layers:
    def run(self, ctx, case):
        said = []

        def held(label):
            said.append((yield ctx.local_activity("matrix.held", [label], retry_policy={"max_attempts": 1})))

        def step(label):
            # Python runs no local activity in a scope.
            said.append((yield ctx.schedule_activity("matrix.held" if case["shape"] else "matrix.step", [label])))

        def tidy(_shield):
            kind = case["cleanup"]
            if kind == "group":
                name = "matrix.held" if case["shape"] else "matrix.step"
                said.extend((yield [ctx.schedule_activity(name, [label]) for label in ("1", "2")]))
            else:
                yield from step("1")
                if kind == "two":
                    yield from step("2")

        def inner(scope):
            yield scope.cancel("stop")
            try:
                if case["waits"] == "condition":
                    yield ctx.wait_condition(lambda: False, key="never")
                else:
                    yield ctx.start_timer(600)
            except WorkflowCancelled:
                yield from ctx.cancellation_scope(tidy, shield_parent=True)
                raise

        def middle(scope):
            try:
                yield from ctx.cancellation_scope(inner)
            except WorkflowCancelled:
                said.append("inner")
            yield scope.cancel("stop")
            try:
                yield ctx.start_timer(600)
            except WorkflowCancelled:
                yield from ctx.cancellation_scope(lambda _shield: step("middle"), shield_parent=True)
                raise

        def outer(scope):
            try:
                yield from ctx.cancellation_scope(middle if case["cleanup"] == "deep" else inner)
            except WorkflowCancelled:
                said.append("cancelled")
            if case["by"] == "workflow":
                yield scope.cancel("stop")
            try:
                yield ctx.start_timer(600)
            except WorkflowCancelled:
                yield from ctx.cancellation_scope(lambda _shield: step("outer"), shield_parent=True)
                raise

        def guarded():
            if case["cleanup"] == "group":
                said.extend((yield [ctx.local_activity("matrix.held", [label]) for label in ("1", "2")]))
                return
            for label in ("1", "2") if case["cleanup"] == "two" else ("1",):
                yield from held(label)

        yield from held("before")
        if case["shape"]:
            try:
                if case["shape"] == "alone":
                    try:
                        yield from ctx.cancellation_scope(inner)
                    except WorkflowCancelled:
                        said.append("cancelled")
                elif case["guard"]:
                    with ctx.cancellation_shield():
                        yield from guarded()
                else:
                    yield from ctx.cancellation_scope(tidy, shield_parent=True)
                yield ctx.start_timer(600)
            except WorkflowCancelled:
                with ctx.cancellation_shield():
                    yield from held("after")
                raise
        try:
            yield from ctx.cancellation_scope(outer)
        except WorkflowCancelled:
            if case["by"] == "client":
                with ctx.cancellation_shield():
                    yield from held("after")
                raise
        yield from held("after")
        return said
