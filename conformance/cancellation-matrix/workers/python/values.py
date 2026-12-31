"""The workflow of ../../values.py: it sets one value, and then waits while the worker is replaced."""
import contextlib
import json

from durable_workflow import activity, workflow
from durable_workflow.errors import ActivityFailed, ActivityFailure, CancellationScopeCancelled, ChildWorkflowFailed, WorkflowCancelled

ATTRIBUTES = {"string": "MatrixText", "keyword": "MatrixKeyword", "keywords": "MatrixTags", "float": "MatrixRatio"}
ONCE = {"retry_policy": {"max_attempts": 1}}


def nested(kind, levels):
    value = None
    for _ in range(levels):
        value = {"k": value} if kind == "maps" else [value]
    return value


def depth(value):
    levels = 0
    while value is not None:
        value, levels = value["k"] if isinstance(value, dict) else value[0], levels + 1
    return levels


@activity.defn(name="matrix.echo")
async def echo(value):
    return value


@activity.defn(name="matrix.fail")
async def fail(message):
    raise ValueError(*[message] if message else [])


@activity.defn(name="matrix.fail.typed")
async def fail_typed(kind):
    raise ActivityFailure(kind, "it fails", non_retryable=True)


@workflow.defn(name="matrix.values.child")
class ValueChild:
    def run(self, ctx, value, fails):
        if fails:
            raise ValueError(*[value] if value else [])
        yield ctx.side_effect(lambda: 1)
        return value


@workflow.defn(name="matrix.values")
class Values:
    def __init__(self):
        self.done, self.values = False, []

    @workflow.query("trace")
    def trace(self, *_args):
        return ["replayed"]

    @workflow.signal("done")
    def finish(self, _value):
        self.done = True

    @workflow.signal("value")
    def arrive(self, value):
        self.values.append(value)

    @workflow.signal("fits_map")
    def fits_map(self, value: dict):
        self.values.append(value)

    @workflow.signal("fits_list")
    def fits_list(self, value: list):
        self.values.append(value)

    @workflow.signal("fits_optional")
    def fits_optional(self, value: str | None):
        self.values.append(value)

    @workflow.signal("fits_float")
    def fits_float(self, value: float):
        self.values.append(value)

    @workflow.update("value")
    def take(self, value):
        self.values.append(value)
        return value

    @workflow.update("fail")
    def fail(self, value):
        self.values.append(value)
        raise ValueError(*[value] if value else [])

    def run(self, ctx, text):
        case = json.loads(text)
        place, value = case["place"], case["value"]
        if "nested" in case:
            value = nested(case["nested"], case["levels"])
        if place == "ending":
            yield from self.end(ctx, **value)
        try:
            seen = {"value": (yield from self.set(ctx, place, value))}
            if place.startswith("local_"):
                seen["live"] = yield ctx.side_effect(lambda: seen["value"])
        except WorkflowCancelled:
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("matrix.echo", ["cleanup"])
            raise
        except ValueError as error:
            seen = {"refused": str(error)}
        if "nested" in case:
            seen["value"] = depth(seen["value"])
        yield ctx.start_timer(1)
        yield ctx.wait_condition(lambda: self.done, key="done")
        if place == "workflow_error":
            raise ValueError(*[value] if value else [])
        return json.dumps(seen)

    def end(self, ctx, where, how, by):
        """Waits until the run is cancelled or its time is over, cleans up and ends as the case says."""
        if where == "child":
            inner = json.dumps({"place": "ending", "value": {"where": "scope", "how": how, "by": by}})
            yield ctx.start_child_workflow("matrix.values", [inner], cancellation_policy="wait_cancellation_completed")

        def waits(_scope):
            yield ctx.start_timer(600)

        def gives_up(scope):
            yield scope.cancel("the refund takes too long")
            yield ctx.start_timer(600)

        pause = 600 if how == "too_late" else 6 if where == "own_scope" else 1  # in own_scope, the run is cancelled meanwhile

        try:
            if where == "root":
                yield ctx.start_timer(600)
            else:
                yield from ctx.cancellation_scope(gives_up if where == "own_scope" else waits)
        except WorkflowCancelled as error:
            with ctx.cancellation_shield():
                yield ctx.start_timer(pause)
                if how == "gives_up":
                    yield from ctx.cancellation_scope(gives_up)
            if where == "own_scope":
                with contextlib.suppress(WorkflowCancelled):
                    yield ctx.start_timer(600)  # here the run's cancellation arrives
            if how == "throws":
                raise RuntimeError("the refund failed") from None
            if how == "wraps":
                raise RuntimeError("the order was withdrawn") from error
            raise

    def set(self, ctx, place, value):
        if place in ATTRIBUTES:
            yield ctx.upsert_search_attributes({ATTRIBUTES[place]: value})
        elif place == "memo":
            yield ctx.upsert_memo({"value": value})
        elif place == "activity":
            return (yield ctx.schedule_activity("matrix.echo", [value]))
        elif place == "local":
            return (yield ctx.local_activity("matrix.echo", [value]))
        elif place == "side_effect":
            return (yield ctx.side_effect(lambda: value))
        elif place == "child":
            return (yield ctx.start_child_workflow("matrix.values.child", [value, False]))
        elif place == "message":
            return (yield from ctx.message_stream("values").receive(1))[0].arguments[0]
        elif place in ("signal", "update", "update_error") or place.startswith("fits_"):
            yield ctx.wait_condition(lambda: bool(self.values), key="value")
            return self.values[0]
        elif place in ("activity_error", "local_error", "child_error"):
            step = {
                "activity_error": lambda: ctx.schedule_activity("matrix.fail", [value], **ONCE),
                "local_error": lambda: ctx.local_activity("matrix.fail", [value]),
                "child_error": lambda: ctx.start_child_workflow("matrix.values.child", [value, True]),
            }[place]
            try:
                yield step()
            except (ActivityFailed, ChildWorkflowFailed) as error:
                return str(error)
        elif place == "clock":
            yield ctx.schedule_activity("matrix.echo", ["first"])
            before = ctx.now()
            true = yield ctx.wait_condition(lambda: "go" in self.values, key="go", timeout=value or None)
            read = [before.isoformat(), ctx.now().isoformat(), true]
            return [(yield ctx.side_effect(lambda: read)), read]
        elif place == "local_type":
            try:
                yield ctx.local_activity("matrix.fail.typed", [value])
            except ActivityFailed as error:
                return error.exception_type
        elif place == "race":
            def children(results, **options):
                return [ctx.start_child_workflow("matrix.values.child", [result, False], **options) for result in results]
            def condition():
                return ctx.wait_condition(lambda: "go" in self.values, key="go")
            still_open = {"timer": lambda: ctx.start_timer(600), "condition": condition, "group": lambda: children(["late", "late"], task_queue="matrix-nowhere")}
            wins = condition() if value["wins"] is True else children(value["wins"])
            return (yield ctx.select([still_open[value["open"]](), wins])).result()
        elif place == "scope_reason":
            def body(scope):
                yield scope.cancel(value)
                yield ctx.start_timer(600)
            try:
                yield from ctx.cancellation_scope(body)
            except CancellationScopeCancelled as error:
                return error.context.reason
        elif place == "cancel_reason":
            yield ctx.wait_condition(lambda: False, key="never")
        return None
