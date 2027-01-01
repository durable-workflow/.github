"""The interpreter of the programs of ../../messages.py. ../../message-programs.md describes them."""
import asyncio
import json
import time

from durable_workflow import activity, workflow
from durable_workflow.errors import CancellationScopeCancelled, WorkflowCancelled


@activity.defn(name="matrix.report")
async def report(read):
    return read


@activity.defn(name="matrix.beating")
async def beating(ms):
    await activity.context().heartbeat()
    await asyncio.sleep(ms / 1000)
    return "beating"


@activity.defn(name="matrix.busy")
def busy(ms):
    time.sleep(ms / 1000)


def scoped(steps):
    return any(step["op"].startswith(("scope", "given_up", "stoppable")) or scoped(step.get("steps", [])) for step in steps)


@workflow.defn(name="matrix.messages")
class Messages:
    """Python has no wait for a signal by its name: handlers collect the signals, and a condition waits for them."""

    def __init__(self):
        self.arrived = {"a": [], "b": []}
        self.opens = self.updates = 0

    @workflow.signal("a")
    def a(self, value: int):
        self.arrived["a"].append(value)

    @workflow.signal("b")
    def b(self, value: int):
        self.arrived["b"].append(value)

    @workflow.signal("open")
    def open(self, _value: int):
        self.opens += 1

    @workflow.update("add")
    def add(self, value):
        self.updates += 1
        return value

    @workflow.update("stop")
    def stop(self, ms):
        time.sleep(ms / 1000)
        scope = self.ctx.cancellation_scope_id()
        if scope is not None:
            self.ctx.request_scope_cancellation(scope, "given up", cleanup_timeout_seconds=600)
        return scope is not None

    def run(self, ctx, text):
        self.ctx = ctx
        program = json.loads(text)
        totals = program["totals"]
        read = program.get("read") or {name: [] for name in "abst"}
        # What a run before this one read of the signals isn't in this run's lists.
        before = {name: len(read[name]) for name in "ab"}
        self.opens += program.get("opens", 0)
        self.updates += program.get("updates", 0)
        # A local activity can't run in a scope, nor after one was opened.
        has_scopes = scoped(program["steps"])

        def left(name):
            return totals[name] - len(read[name])

        def there(name):
            return len(self.arrived[name]) > len(read[name]) - before[name]

        def take(name):
            read[name].append(self.arrived[name][len(read[name]) - before[name]])

        def arrived(*names):
            return ctx.wait_condition(lambda: any(there(name) for name in names), key="signal-" + "-".join(names))

        def wait(name):
            yield arrived(name)
            take(name)

        def receive(name, most):
            messages = yield from ctx.message_stream(name).receive(most)
            read[name].extend(message.arguments[0] for message in messages)

        def opened(count, seconds=None):
            return ctx.wait_condition(lambda: self.opens >= count, key=f"opens-{count}", timeout=seconds)

        def updated(count, seconds=None):
            return ctx.wait_condition(lambda: self.updates >= count, key=f"updates-{count}", timeout=seconds)

        def step():
            return ctx.schedule_activity("matrix.step", ["step"])

        def given_up(body, by_update=False):
            def cancelled(scope):
                if not by_update:
                    yield scope.cancel("given up", cleanup_timeout_seconds=600)
                yield from body

            try:
                yield from ctx.cancellation_scope(cancelled)
            except CancellationScopeCancelled:
                pass

        def follow(steps):
            for one in steps:
                done = None
                try:
                    yield from take_step(one)
                    done = one
                except (Exception, WorkflowCancelled):
                    done = one
                    raise
                finally:
                    # Fails if the worker drops the run while it waits here. No other run may notice.
                    done["op"]

        def take_step(one):
            op, name, seconds, count = one["op"], one.get("name"), one.get("seconds"), one.get("count")
            if op == "wait":
                if left(name):
                    yield from wait(name)
            elif op == "timed":
                if (yield ctx.wait_condition(lambda: there(name), key=f"timed-{name}", timeout=seconds)):
                    take(name)
            elif op in ("race", "any"):
                if left("a") + left("b"):
                    yield arrived(*one["names"])  # The Server takes no race of two conditions.
                    take(next(name for name in one["names"] if there(name)))
            elif op == "stream":
                if left(name):
                    yield from receive(name, one["max"])
            elif op == "given_up":
                if left(name):
                    yield from given_up(wait(name))
            elif op == "stoppable":
                if left(name):
                    yield from given_up(wait(name) if name in "ab" else receive(name, 1), by_update=True)
            elif op == "given_up_stream":
                if left(name):
                    yield from given_up(receive(name, 1))
            elif op == "block":
                time.sleep(one["ms"] / 1000)
            elif op == "sleep":
                yield ctx.start_timer(seconds)
            elif op == "local" and not has_scopes:
                yield ctx.local_activity("matrix.busy", [one["ms"]])
            elif op == "beating":
                yield ctx.schedule_activity("matrix.beating", [one["ms"]])
            elif op in ("activity", "local"):
                yield step()
            elif op == "side_effect":
                yield ctx.side_effect(lambda: 1)
            elif op in ("condition", "group_open"):  # A Python group holds no condition, so it stands alone.
                yield opened(count, seconds)
            elif op in ("wait_update", "group_update"):
                yield updated(count, seconds)
            elif op == "race_open":
                yield ctx.select([opened(count), ctx.start_timer(seconds)])
            elif op == "race_update":
                yield ctx.select([updated(count), ctx.start_timer(seconds)])
            elif op == "race_timer":
                won = yield ctx.select([ctx.wait_condition(lambda: False, key="never"), ctx.start_timer(seconds)])
                if won.index == 0:
                    raise ValueError("a condition that's never true won the race")
            elif op == "race_activity":
                yield ctx.select([step(), ctx.start_timer(600)])
            elif op in ("group_activity", "group_timer"):
                yield [step(), ctx.start_timer(seconds or 1)]
            elif op == "scope":
                yield from ctx.cancellation_scope(lambda _scope, steps=one["steps"]: follow(steps))
            elif op == "shield":
                with ctx.cancellation_shield():
                    yield from follow(one["steps"])
            elif op != "again":
                raise ValueError(f"unknown step {op}")

        def rest(cancelled):
            for name in "st":
                while left(name):
                    yield from receive(name, 2)
            for name in "ba":
                while left(name):
                    yield from wait(name)
            if not cancelled:
                yield updated(totals["updates"])
            result = json.dumps({**read, "updates": self.updates})
            yield ctx.schedule_activity("matrix.report", [result])
            return result

        try:
            for index, one in enumerate(program["steps"]):
                # Signals that a run took and nobody read end with it.
                if one["op"] == "again" and not left("a") + left("b"):
                    following = {**program, "steps": program["steps"][index + 1:], "read": read, "opens": self.opens, "updates": self.updates}
                    return ctx.continue_as_new(json.dumps(following))
                yield from follow([one])
            return (yield from rest(False))
        except (CancellationScopeCancelled, WorkflowCancelled):
            with ctx.cancellation_shield():
                yield from rest(True)
            raise
