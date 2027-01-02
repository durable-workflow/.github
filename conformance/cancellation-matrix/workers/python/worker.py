"""The Python worker of the cancellation matrix, for the cases of exits.py and races-v1.json. See README.md."""

import asyncio
import contextlib
import json
import os
import signal

from durable_workflow import Client, Worker, activity, serializer, workflow
from durable_workflow.workflow import Replayer
from durable_workflow.errors import ActivityFailed, CancellationScopeCancelled, ChildWorkflowFailed, NexusOperationFailed, WorkflowCancelled

from children import Children, Sleeper
from checkpoints import Checkpoints
from conflicts import Conflicts
from layers import Layers
from handles import Handle
from overlaps import Overlap
from awaits import Await
from kept import Kept
from starts import Starts
from steps import Steps
from losers import Late, Losers
from nested import Nested
from outside import Outside
from messages import Messages, beating, busy, report
from programs import Program, holder, work as program_work
from values import ValueChild, Values, echo, fail, fail_typed
from reports import Reports, heavy
from misread import Misread, MisreadChild, number, text
from unwritable import Unwritable, beats, give

RETRY = {"retry_policy": {"max_attempts": 5}}
REFUSAL = "the card is closed"


@activity.defn(name="matrix.step")
async def step(label):
    return label


@activity.defn(name="matrix.cleanup")
async def cleanup(label, _trace):
    return label


@activity.defn(name="matrix.local")
async def quick(label):
    return label


@activity.defn(name="matrix.odd")
def odd(label):
    print("local", label, flush=True)
    return 2**70  # no payload can hold it


@activity.defn(name="matrix.held")
async def local(label):
    print("local", label, flush=True)
    release = os.environ["RELEASE"]
    beat = 0
    while not os.path.exists(release) and not os.path.exists(f"{release}-{label}"):
        if os.environ.get("BEATS") and beat % 10 == 0:
            await activity.context().heartbeat()
        beat += 1
        await asyncio.sleep(0.05)
    if label == "fails":
        raise RuntimeError("it fails")
    return label


@activity.defn(name="matrix.work")
async def work(label):
    print("work", label, flush=True)
    await asyncio.sleep(5)
    return label


@activity.defn(name="matrix.refund")
async def refund(label, seconds):
    print("refund", label, flush=True)
    await asyncio.sleep(seconds)
    return label


@activity.defn(name="matrix.refuse")
async def refuse(_label):
    raise RuntimeError(REFUSAL)


@workflow.defn(name="matrix.refusing")
class Refusing:
    def run(self, ctx):
        raise RuntimeError(REFUSAL)
        yield


@workflow.defn(name="matrix.child")
class Child:
    def run(self, ctx, *_):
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
            "work": lambda: ctx.schedule_activity("matrix.work", [case["label"]]),
        }
        def in_scope(_scope):
            yield ctx.start_timer(600)

        def handled_in_scope(_scope):
            try:
                yield ctx.start_timer(600)
            except CancellationScopeCancelled:
                pass  # the run's own cancellation arrives at the next step outside

        waits = {
            "timer": lambda: ctx.start_timer(600),
            "activity": lambda: ctx.schedule_activity("matrix.step", ["held"]),
            "child": child,
            "condition": lambda: is_open("go"),
            "race": races["condition"],
            "group": lambda: [ctx.schedule_activity("matrix.step", ["held"]), ctx.start_timer(600)],
        }
        if case.get("parent"):
            try:
                yield ctx.start_child_workflow("matrix.race", [{**case, "parent": None}], workflow_id=case["parent"])
            except ChildWorkflowFailed:
                return "the child ended"
            return "the child finished"

        def interrupted(_saga=None):
            if case.get("reads"):
                label = yield from read()
                if case["reads"] == "last":
                    return label
            if case.get("wait") in ("scope", "scopes"):
                yield from ctx.cancellation_scope(handled_in_scope)
                if case["wait"] == "scopes":
                    yield from self.give_up(ctx, late=True)
            elif case.get("wait") in ("in_scope", "in_scope_plain"):
                yield from ctx.cancellation_scope(in_scope)
            elif case.get("wait"):
                yield waits[case["wait"]]()
            elif case["race"] in ("local", "locals"):
                for number in range(1, 1 + (1 if case["race"] == "local" else case.get("count", 2))):
                    yield ctx.local_activity("matrix.held", [str(number)])
                    if number == case.get("pause"):
                        yield ctx.start_timer(1)
            elif case["race"] == "local_odd":
                try:
                    yield ctx.local_activity("matrix.odd", ["odd"], retry_policy={"max_attempts": case["attempts"]})
                except ActivityFailed as failed:
                    print("failure", failed, flush=True)
                else:
                    raise ValueError("the workflow got a result that no payload can hold")
            elif case["race"] in ("local_condition", "local_failing"):
                try:
                    yield ctx.local_activity("matrix.held", ["fails" if case["race"] == "local_failing" else "1"])
                except Exception:
                    if case["race"] == "local_condition":
                        raise
                yield is_open("held")
            else:
                yield races[case["race"]]()
            # Mistakes in the code of a workflow for locals-v1.json. The worker fails the task because of them.
            if fault := os.environ.get("FAULT"):
                if fault == "unread":
                    yield from read()
                yield ctx.schedule_activity("matrix.step", [object()])
            if case.get("reads"):
                return ctx.continue_as_new({**case, "reads": "last"})
            yield ctx.schedule_activity(os.environ.get("AFTER") or "matrix.step", ["after"])
            return "returned"

        def read():
            return (yield from ctx.message_stream("inbox").receive())[0].arguments[0]["label"]

        kind = os.environ.get("REPLAY_CLEANUP") or case["cleanup"]
        if kind == "uncaught":
            yield from interrupted()
            return "returned"
        if kind.startswith("saga"):
            saga = ctx.saga()
            if kind == "saga":
                saga.add_compensation("matrix.cleanup", ["1", []], **RETRY)
            else:
                saga.add_compensation("matrix.refuse", ["tidy"], retry_policy={"max_attempts": 1})
            return (yield from saga.run(interrupted))
        try:
            return (yield from interrupted())
        except WorkflowCancelled as cancelled:
            if kind == "continue":
                yield ctx.continue_as_new(case)
            if kind == "own_error":
                raise RuntimeError(REFUSAL) from cancelled
            with ctx.cancellation_shield() if case.get("wait") == "in_scope" else contextlib.nullcontext():
                yield from self.tidy(ctx, kind)
                yield ctx.schedule_activity("matrix.cleanup", ["1", []], **RETRY)
            if case.get("ends") == "own_error":
                raise RuntimeError(REFUSAL) from cancelled
            if kind != "returns" and case.get("ends") != "returns":
                raise
        return "returned"

    def tidy(self, ctx, kind):
        """The step that the cleanup takes before its activity."""

        def call():
            return ctx.schedule_activity("matrix.step", ["tidy"])

        def scoped(_scope):
            yield call()

        def scoped_child(_scope):
            yield ctx.start_child_workflow("matrix.child")

        steps = {
            "activity": call,
            "refused": lambda: ctx.schedule_activity("matrix.refuse", ["tidy"], retry_policy={"max_attempts": 1}),
            "child_refused": lambda: ctx.start_child_workflow("matrix.refusing"),
            "local_activity": lambda: ctx.local_activity("matrix.local", ["tidy"]),
            "local_group": lambda: [ctx.local_activity("matrix.local", ["tidy"]), ctx.local_activity("matrix.local", ["tidy"])],
            "timer": lambda: ctx.start_timer(1),
            "side_effect": lambda: ctx.side_effect(lambda: "tidy"),
            "version": lambda: ctx.get_version("tidy", 1, 1),
            "memo": lambda: ctx.upsert_memo({"matrix": "tidy"}),
            "selection_timer": lambda: ctx.select([ctx.schedule_activity("matrix.step", ["tidy"], queue="nobody"), ctx.start_timer(1)]),
            "children": lambda: [ctx.start_child_workflow("matrix.child"), ctx.start_child_workflow("matrix.child")],
            # Nobody has this ID. History shows that the Server got the signal.
            "external_signal": lambda: ctx.signal_external_workflow("nobody", "arrive"),
        }
        if kind in steps:
            yield steps[kind]()
        elif kind == "service_call":
            try:
                yield ctx.call_nexus_service("nowhere", "matrix", "tidy", [])
            except NexusOperationFailed:
                pass
        elif kind == "scope_child":
            yield from ctx.cancellation_scope(scoped_child)
        elif kind == "group":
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
        elif kind not in ("nothing", "returns"):
            raise ValueError(f"no cleanup {kind}")

    def give_up(self, ctx, late=False):
        def slow(scope):
            try:
                if late:
                    yield ctx.wait_condition(lambda: True, key="late")
                yield scope.cancel("too slow")
                yield ctx.start_timer(600)
            except CancellationScopeCancelled:
                return
            raise RuntimeError("the wait in a cancelled scope wasn't interrupted")

        yield from ctx.cancellation_scope(slow)


@workflow.defn(name="matrix.refund")
class Refund:
    """Follows a case of refunds-v1.json: a cleanup that takes a while."""

    def __init__(self):
        self.ctx = self.scope = None

    @workflow.update("cancel")
    def cancel(self, _target):
        self.ctx.request_scope_cancellation(self.scope, "stop")
        return "asked"

    def run(self, ctx, case):
        self.ctx = ctx

        def refunds():
            with ctx.cancellation_shield():
                if case["timer"]:
                    yield ctx.start_timer(case["timer"])
                once = {"retry_policy": {"max_attempts": 1}} if case["once"] else {}
                for number, seconds in enumerate(case["seconds"]):
                    refund = (ctx.local_activity if case["local"] else ctx.schedule_activity)("matrix.refund", [str(number), seconds], **once)
                    yield [refund, ctx.start_timer(case["beside"])] if case["beside"] else refund

        def refused(_saga):
            yield ctx.schedule_activity("matrix.refuse", ["step"], retry_policy={"max_attempts": 1})

        def waiting(saga, scope):
            for number, seconds in enumerate(case["seconds"]):
                saga.add_compensation("matrix.refund", [str(number), seconds])
            if case["by"] == "workflow":
                yield ctx.start_timer(2)
                yield scope.cancel("stop", cleanup_timeout_seconds=case["time"] or None)
            yield ctx.start_timer(600)

        def body(scope):
            self.scope = scope.scope_id
            if case["where"] == "saga_waits":
                yield from ctx.saga().run(lambda saga: waiting(saga, scope))
            if case["by"] == "workflow":
                if case["silent"]:
                    silent = ctx.schedule_activity("matrix.silent", [], queue=case["silent"], start_to_close_timeout=600,
                                                   cancellation_policy="wait_cancellation_completed", retry_policy={"max_attempts": 1})
                    yield ctx.select([silent, ctx.start_timer(3)])
                else:
                    yield ctx.start_timer(2)
                yield scope.cancel("stop", cleanup_timeout_seconds=case["time"] or None)
            if case["where"] == "open":
                yield from refunds()
            if case["where"] == "saga":
                saga = ctx.saga()
                for number, seconds in enumerate(case["seconds"]):
                    saga.add_compensation("matrix.refund", [str(number), seconds])
                try:
                    yield from saga.run(refused)
                except ActivityFailed:
                    pass  # the refunds are done, and the next step gets the cancellation
            try:
                yield ctx.start_timer(600)
            except WorkflowCancelled:
                if case["where"] == "inside":
                    yield from refunds()
                raise

        try:
            yield from ctx.cancellation_scope((lambda _outer: ctx.cancellation_scope(body)) if case["outer"] else body)
        except WorkflowCancelled:
            if case["where"] == "after":
                yield from refunds()
            if case["by"] == "client":
                raise
        return (yield ctx.schedule_activity("matrix.step", ["after"]))


def kind_of(error):
    if isinstance(error, CancellationScopeCancelled):
        return "scope"
    if isinstance(error, WorkflowCancelled):
        return "run"
    return "wrapped" if isinstance(error.__cause__, WorkflowCancelled) else "replaced"


WORKFLOWS = [Exit, Race, Refund, Messages, Child, Children, Sleeper, Handle, Overlap, Await, Kept, Program, Checkpoints, Conflicts, Layers, Late, Losers, Nested, Outside, Starts, Steps, Unwritable, Reports, Refusing, Values, ValueChild, Misread, MisreadChild]


def ends_as_recorded(commands, closing, cancelled):
    """The replayer compares the steps, but not the end of the run."""
    kind, payload = closing["type"], closing["payload"]
    if any((payload.get(key) or {}).get("outcome") == outcome for key, outcome in (("cancellation_cleanup", "deadline_expired"), ("timeout_cleanup", "expired"))):
        return True  # the Server closed the run, not the workflow
    if kind == "WorkflowTerminated":
        return True  # the same, in the middle of a task
    last = commands[-1].to_server_command("matrix") if commands else {"type": "nothing"}
    if kind == "WorkflowCompleted":
        return last["type"] == "complete_workflow" and serializer.decode_envelope(last["result"]) == serializer.decode_envelope(payload["output"])
    if kind == "WorkflowFailed":
        return last["type"] == "fail_workflow" and last["message"].startswith(payload["message"][:1000])  # the Server shortens a long one
    # A run that was cancelled before, or whose time is over, ends as that, also if its workflow returns or continues as new.
    ended = ("fail_workflow", "complete_workflow", "continue_as_new") if cancelled else ()
    return last["type"] in {"WorkflowCancelled": ended, "WorkflowTimedOut": ended, "WorkflowContinuedAsNew": ("continue_as_new",)}[kind]


def replay(file):
    """Replays an exported history offline."""
    with open(file, encoding="utf-8") as opened:
        export = json.load(opened)
    commands = Replayer(workflows=WORKFLOWS).replay(export).commands
    events = export["replay_body"]["history_events"]
    for closing in reversed(events):
        if closing["type"] in ("WorkflowCancelled", "WorkflowCompleted", "WorkflowContinuedAsNew", "WorkflowFailed", "WorkflowTerminated", "WorkflowTimedOut"):
            break
    print("replayed to", commands)
    cancelled = "CooperativeCancellationRequested" in [event["type"] for event in events[:events.index(closing)]]
    if not ends_as_recorded(commands, closing, cancelled):
        raise SystemExit(f"history ends with {closing['type']}: {closing['payload']}")
    print("replay ok")


async def main():
    async with Client(os.environ["DW_SERVER_URL"], token=os.environ["DW_AUTH_TOKEN"]) as client:
        worker = Worker(
            client,
            task_queue=os.environ["TASK_QUEUE"],
            workflows=WORKFLOWS,
            activities=[step, program_work, give, beats, heavy, cleanup, local, odd, quick, refuse, refund, work, busy, beating, report, echo, fail, fail_typed, number, text],
            worker_id=os.environ.get("WORKER_ID"),
            poll_timeout=float(os.environ.get("POLL_SECONDS", "2")),
            sticky_cache_capacity=int(os.environ.get("CACHE_SIZE", "0")),
            **({} if os.environ.get("SHUTDOWN") == "default" else {"shutdown_timeout": int(os.environ.get("SHUTDOWN", "10"))}),
            **({"activity_processes": True} if os.environ.get("ACTIVITY_PROCESSES") else {}),
        )
        holder["worker"] = worker
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, lambda: asyncio.ensure_future(worker.stop()))
        running = asyncio.ensure_future(worker.run())
        print("ready", flush=True)
        await running


if __name__ == "__main__":
    if os.environ.get("REPLAY"):
        replay(os.environ["REPLAY"])
    else:
        asyncio.run(main())
