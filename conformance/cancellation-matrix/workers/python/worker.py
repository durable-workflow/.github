"""The Python worker of the cancellation matrix, for the cases of exits.py and races-v1.json. See README.md."""

import asyncio
import os
import signal

from durable_workflow import Client, Worker, activity, workflow
from durable_workflow.errors import CancellationScopeCancelled, WorkflowCancelled

RETRY = {"retry_policy": {"max_attempts": 5}}


@activity.defn(name="matrix.step")
async def step(label):
    return label


@activity.defn(name="matrix.cleanup")
async def cleanup(label, _trace):
    return label


@activity.defn(name="matrix.held")
async def local(label):
    print("local", label, flush=True)
    while not os.path.exists(os.environ["RELEASE"]):
        await asyncio.sleep(0.05)
    if label == "fails":
        raise RuntimeError("it fails")
    return label


@workflow.defn(name="matrix.child")
class Child:
    def run(self, ctx):
        return "child"
        yield


@workflow.defn(name="matrix.exit")
class Exit:
    def __init__(self):
        self.ctx = None
        self.open = False

    @workflow.signal("go")
    def go(self, *_args):
        self.open = True

    @workflow.query("trace")
    def trace(self, *_args):
        return ["replayed"]

    @workflow.update("cancel")
    def cancel(self, _target):
        self.ctx.request_scope_cancellation(self.outermost, "stop")
        return "asked"

    def wait(self, case):
        ctx, long = self.ctx, 8 if case["settles"] else 600
        kind = case["step"]
        if kind == "activity":
            yield ctx.schedule_activity("matrix.step", ["step"])
        elif kind == "timer":
            yield ctx.start_timer(long)
        elif kind == "child":
            yield ctx.start_child_workflow("matrix.child")
        elif kind == "condition":
            yield ctx.wait_condition(lambda: self.open, key="go")
        elif kind == "group":
            yield [ctx.schedule_activity("matrix.step", ["member"]), ctx.start_timer(long)]
        elif kind == "selection":
            yield ctx.select([ctx.schedule_activity("matrix.step", ["member"]), ctx.start_timer(600)])
        else:
            raise ValueError(f"no step {kind}")

    def inside(self, scope, case):
        """The innermost scope: what the case does with the cancellation before it leaves."""
        self.outermost = self.outermost or scope.scope_id
        self.innermost = scope.scope_id
        leaves = case["leaves"]
        replaced = False
        try:
            if case["place"] == "shield_in_scope":
                with self.ctx.cancellation_shield():
                    yield from self.waiting(case)
                yield self.ctx.schedule_activity("matrix.step", ["after"])
            else:
                yield from self.waiting(case)
        except WorkflowCancelled as error:
            if case["records"]:
                yield self.ctx.side_effect(lambda: "leaving")
            if leaves == "handled":
                return
            if leaves == "wrapped":
                raise RuntimeError("wrapped") from error
            if leaves == "implicit":
                raise RuntimeError("replaced")  # Python sets __context__ here
            if leaves != "replaced":
                raise
            replaced = True
        if replaced:
            raise RuntimeError("replaced")

    def waiting(self, case):
        yield from self.wait(case)
        if "shield" in case["place"]:
            yield self.ctx.schedule_activity("matrix.step", ["held"])
            print("held", flush=True)

    def outer(self, scope, case):
        self.outermost = scope.scope_id
        try:
            yield from self.ctx.cancellation_scope(lambda scope: self.inside(scope, case))
        except WorkflowCancelled:
            if case["leaves"] != "handled_outside":
                raise

    def main(self, case):
        ctx, place = self.ctx, case["place"]
        body = self.outer if place == "inner" else self.inside
        if place == "root":
            yield from self.wait(case)
        elif place == "scope_in_shield":
            with ctx.cancellation_shield():
                yield from ctx.cancellation_scope(lambda scope: body(scope, case))
        else:
            yield from ctx.cancellation_scope(lambda scope: body(scope, case))
        # The scope returned, so the run's cancellation arrives here.
        yield ctx.schedule_activity("matrix.step", ["after"])

    def catches(self, case, error):
        if case["catches"] == "scope_id":
            return getattr(error, "scope_id", None) == self.innermost
        return case["catches"] == "any" or isinstance(error, WorkflowCancelled)

    def clean(self, number):
        return self.ctx.schedule_activity("matrix.cleanup", [number, []], **RETRY)

    def both(self):
        yield self.clean("1")
        yield self.clean("2")

    def run(self, ctx, case):
        self.ctx, self.outermost, self.innermost = ctx, None, None
        yield ctx.schedule_activity("matrix.step", ["lead"])
        if case["cleans"] == "saga":
            saga = ctx.saga()
            saga.add_compensation("matrix.cleanup", ["1", []], **RETRY)
            saga.add_compensation("matrix.cleanup", ["2", []], **RETRY)
            return (yield from saga.run(lambda _saga: self.main(case)))
        replaced = False
        try:
            yield from self.main(case)
        except (Exception, WorkflowCancelled) as error:
            if not self.catches(case, error):
                raise
            print(f"caught:{kind_of(error)}", flush=True)
            if str(error) != "replaced" and kind_of(error) == "replaced":
                print(f"error: {error!r}", flush=True)
            if case["cleans"] == "again":
                try:
                    yield self.clean("1")
                except WorkflowCancelled:
                    yield self.clean("1")
                yield self.clean("2")
            elif case["cleans"] == "shield":
                with ctx.cancellation_shield():
                    yield from self.both()
            elif case["cleans"] == "plain":
                yield from self.both()
            if case["ends"] == "wrapped":
                raise RuntimeError("wrapped") from error
            if case["ends"] == "same":
                raise
            replaced = case["ends"] == "replaced"
        if replaced:
            raise RuntimeError("replaced")
        return "returned"


@workflow.defn(name="matrix.race")
class Race:
    def __init__(self):
        self.open = False

    @workflow.signal("go")
    def go(self, *_args):
        self.open = True

    @workflow.query("trace")
    def trace(self, *_args):
        return ["replayed"]

    def run(self, ctx, case):
        def is_open(key):
            return ctx.wait_condition(lambda: self.open, key=key)

        def child():
            return ctx.start_child_workflow("matrix.child")

        races = {
            "condition": lambda: ctx.select([is_open("go"), ctx.start_timer(600)]),
            "child": lambda: ctx.select([child(), ctx.start_timer(600)]),
            "conditions": lambda: [is_open("left"), is_open("right")],
            "children": lambda: [child(), child()],
        }
        try:
            if case["race"] in ("local", "locals"):
                for label in ("1", "2")[: 1 if case["race"] == "local" else 2]:
                    yield ctx.local_activity("matrix.held", [label])
            elif case["race"] in ("local_condition", "local_failing"):
                try:
                    yield ctx.local_activity("matrix.held", ["fails" if case["race"] == "local_failing" else "1"])
                except Exception:
                    if case["race"] == "local_condition":
                        raise
                yield is_open("held")
            else:
                yield races[case["race"]]()
            yield ctx.schedule_activity("matrix.step", ["after"])
        except WorkflowCancelled:
            yield from self.tidy(ctx, case["cleanup"])
            yield ctx.schedule_activity("matrix.cleanup", ["1", []], **RETRY)
            raise
        return "returned"

    def tidy(self, ctx, kind):
        """The step that the cleanup takes before its activity."""

        def call():
            return ctx.schedule_activity("matrix.step", ["tidy"])

        def scoped(_scope):
            yield call()

        if kind == "group":
            yield [call(), ctx.start_timer(3)]
        elif kind == "selection":
            yield ctx.select([call(), ctx.start_timer(600)])
        elif kind == "child":
            yield ctx.start_child_workflow("matrix.child")
        elif kind == "scope":
            yield from ctx.cancellation_scope(scoped)
        elif kind == "condition":
            yield ctx.wait_condition(lambda: self.open, key="tidy")
        elif kind == "limit":
            if (yield ctx.wait_condition(lambda: False, key="tidy", timeout=6)):
                raise RuntimeError("a condition that is false was met")
        elif kind == "give_up":
            yield from self.give_up(ctx)
        elif kind == "give_up_in_shield":
            with ctx.cancellation_shield():
                yield from self.give_up(ctx)
        elif kind != "nothing":
            raise ValueError(f"no cleanup {kind}")

    def give_up(self, ctx):
        def slow(scope):
            yield scope.cancel("too slow")
            yield ctx.start_timer(600)

        try:
            yield from ctx.cancellation_scope(slow)
        except CancellationScopeCancelled:
            return
        raise RuntimeError("the wait in a cancelled scope wasn't interrupted")


def kind_of(error):
    if isinstance(error, CancellationScopeCancelled):
        return "scope"
    if isinstance(error, WorkflowCancelled):
        return "run"
    return "wrapped" if isinstance(error.__cause__, WorkflowCancelled) else "replaced"


async def main():
    async with Client(os.environ["DW_SERVER_URL"], token=os.environ["DW_AUTH_TOKEN"]) as client:
        worker = Worker(
            client,
            task_queue=os.environ["TASK_QUEUE"],
            workflows=[Exit, Race, Child],
            activities=[step, cleanup, local],
            capabilities=["local_activities"],
            poll_timeout=2,
            sticky_cache_capacity=int(os.environ.get("CACHE_SIZE", "0")),
            shutdown_timeout=10,
        )
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: asyncio.ensure_future(worker.stop()))
        running = asyncio.ensure_future(worker.run())
        print("ready", flush=True)
        await running


if __name__ == "__main__":
    asyncio.run(main())
