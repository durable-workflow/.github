"""The interpreter of the random programs: ../../random-programs.md has the format."""

import asyncio
import json
import os
import re
import time
import uuid

from durable_workflow import WorkerSessionOptions, activity, workflow
from durable_workflow.errors import ActivityFailed, ActivityFailure, CancellationScopeCancelled, ChildWorkflowFailed, DurableOperationCancelled, WorkflowCancelled

FAILED = (ActivityFailed, ChildWorkflowFailed, DurableOperationCancelled)


class Fault(Exception):
    """The workflow saw something that can't be right. The checker looks for this text in the run's end."""

    def __init__(self, text):
        super().__init__(f"FAULT {text}")


class Wrapped(Exception):
    pass


blocked = set()  # the steps that have taken their time, by run


def say(what, **fields):
    print("program", json.dumps({"what": what, **fields}), flush=True)


def odd(step):
    """What the text of an error has, and JSON or PostgreSQL can't hold: half an emoji, as after a text was cut, or a NUL."""
    return {"half": " \ud83d", "nul": " \0"}.get(step.get("odd"), "")


holder = {}  # "worker": what worker.py runs, which holds the sessions


def session(step, run):
    return WorkerSessionOptions(step.get("sid", run), queue=os.environ["TASK_QUEUE"], lease_seconds=step["session"], ttl_seconds=step.get("ttl", 1800))


@activity.defn(name="matrix.program.work")
async def work(step):
    info = activity.context().info
    about = {"run": info.run_id, "id": step["id"], "attempt": info.attempt_number, "call": info.activity_attempt_id, "local": step.get("local", False)}
    say("start", **about)
    how = "stopped"
    try:
        ends = time.monotonic() + step["ms"] / 1000
        while (left := ends - time.monotonic()) > 0:
            if not step.get("silent"):
                await activity.context().heartbeat({"left": left})
            await asyncio.sleep(min(left, step.get("every", 300) / 1000))
        how = "failed" if info.attempt_number <= step.get("fails", 0) else "returned"
        if how == "failed" and step.get("final"):
            raise ActivityFailure("matrix.final", f"unlucky {step['id']}", non_retryable=True)
        if how == "failed":
            raise RuntimeError(f"unlucky {step['id']}{odd(step)}")
        if step.get("closes"):
            await holder["worker"].worker_session(session(step, info.run_id)).close()
        return f"did {step['id']}"
    finally:
        say("end", how=how, **about)


@workflow.defn(name="matrix.program")
class Program:
    def __init__(self):
        self.ctx, self.seen, self.kept, self.scopes, self.here, self.signals, self.cleaning = None, [], {}, {}, [], 0, 0
        self.notes, self.flag = 0, False

    @workflow.signal("go")
    def go(self, *_):
        self.signals += 1

    @workflow.update("note")
    def note(self):
        """program_check.py knows which ones make a wrong call. Only the update may fail."""
        self.notes += 1
        if (self.notes - 1) % 3:
            self.ctx.schedule_activity("matrix.program.work", [], heartbeat_timeout="soon")
        return "noted"

    @workflow.update("cancel")
    def cancel_from_outside(self, *which):
        for scope in which:
            self.ctx.request_scope_cancellation(self.scopes[scope], "outside", cleanup_timeout_seconds=600)
        return "asked"

    def run(self, ctx, program):
        self.ctx, self.notes = ctx, int((re.findall(r"\d+", str(program["id"])) or [0])[0])
        self.see({"op": "run"}, "started")
        try:
            yield from self.steps(program["steps"])
        except WorkflowCancelled as cancelled:
            if not ctx.is_cancellation_requested:
                raise Fault("the cancellation of a scope left it") from cancelled
            self.see({"op": "run"}, "interrupted")
            yield from self.clean(program["clean"])
            yield from self.clean([{"op": "activity", "id": "cleaned", "ms": 0, "seen": self.seen}])
            raise
        return self.seen

    def clean(self, steps):
        """Nothing may interrupt a cleanup."""
        self.cleaning += 1
        try:
            yield from self.steps(steps)
        except WorkflowCancelled as again:
            raise Fault("a cleanup was cancelled") from again
        finally:
            self.cleaning -= 1

    def see(self, step, text):
        """Notes what the workflow saw, and when. A replay has to come to the same."""
        now = self.ctx.now().isoformat()
        if self.seen and now < self.seen[-1][0]:
            raise Fault(f"the clock went back from {self.seen[-1][0]} to {now}")
        self.seen.append([now, f"{step['op']} {step.get('id', step.get('keep', ''))} {text}"])

    def steps(self, steps):
        for step in steps:
            try:
                self.see(step, self.text((yield from getattr(self, step["op"])(step))))
                self.flag = self.flag or step.get("sets", False)
            except FAILED as failed:
                self.see(step, self.why(failed))

    @staticmethod
    def why(failed):
        """The kind of a failure, and which step it was. Of a group, it's the member that failed first."""
        return " ".join([type(failed).__name__, *re.findall(r"unlucky \d+|\d+ meant to fail", str(failed))[:1]])

    @staticmethod
    def text(value):
        return json.dumps([getattr(one, "value", one) for one in value] if isinstance(value, list) else value)

    # Steps that can also be a member of a group or a race.

    def member(self, step):
        """What the workflow yields for this step."""
        ctx, op = self.ctx, step["op"]
        if op == "activity":
            retries = {"retry_policy": {"max_attempts": step["attempts"], "backoff_seconds": ([step["backoff"]] if "backoff" in step else [1, 2])[: step["attempts"] - 1]}} if "attempts" in step else {}
            if "session" in step:
                retries["worker_session"] = session(step, ctx.run_id)
            call = ctx.local_activity if step.get("local") else ctx.schedule_activity
            return call("matrix.program.work", [{"seen": self.seen[-1:], **step}], cancellation_policy=step.get("on_cancel"), heartbeat_timeout=step.get("heartbeat"),
                        schedule_to_close_timeout=step.get("within"), start_to_close_timeout=step.get("limit"), **retries)
        if op == "child":
            return ctx.start_child_workflow("matrix.program", [step], cancellation_policy=step.get("on_cancel"), parent_close_policy=step.get("on_close"))
        if op == "timer":
            return ctx.start_timer(step["seconds"])
        if op == "condition":
            if step.get("flag"):
                return ctx.wait_condition(lambda: self.flag, key=f"flag-{step['id']}", timeout=step.get("seconds"))
            return ctx.wait_condition(lambda: self.signals >= step["signals"] and self.notes >= step.get("notes", 0), key=f"signals-{step['id']}", timeout=step.get("seconds"))
        members = [self.member(one) for one in step["members"]]
        return ctx.parallel(members, on_failure=step["policy"]) if "policy" in step else members

    def plain(self, step):
        if not step.get("finally"):
            return (yield self.member(step))
        done = {}
        try:
            value = yield self.member(step)
            done["op"] = step["op"]
            return value
        except (Exception, WorkflowCancelled):
            done["op"] = step["op"]
            raise
        finally:
            # Fails if the worker drops the run while it waits here. No other run may notice.
            done["op"]

    activity = child = timer = condition = group = plain

    def race(self, step):
        first = yield self.ctx.select(dict(zip("xy", map(self.member, step["members"]))))
        self.see(step, f"won by {first.key}")
        if step.get("winner"):
            self.see(step, f"the winner again {self.text((yield first.handles[first.key]))}")
        loser = first.handles["y" if first.key == "x" else "x"]
        if "keep" in step:
            self.kept[step["keep"]] = loser
        elif step["loser"] == "await":
            try:
                self.see(step, f"lost {self.text((yield loser))}")
            except FAILED as failed:
                self.see(step, f"lost {self.why(failed)}")
        elif step["loser"] == "cancel" and loser.kind == "timer":
            yield loser.cancel()
        return first.result()

    def start(self, step):
        """A step starts with the command that waits for it. So it's in a race, which something short wins."""
        quick = self.ctx.start_timer(1)
        if step["step"]["op"] == "timer":  # The Server takes no race of timers alone.
            quick = self.ctx.schedule_activity("matrix.program.work", [{"id": f"beside {step['keep']}", "ms": 0}])
        first = yield self.ctx.select({"step": self.member(step["step"]), "quick": quick})
        self.kept[step["keep"]] = first.handles["step"]
        return "started"

    def join(self, step):
        handle = self.kept.get(step["keep"]) if step.get("again") else self.kept.pop(step["keep"], None)
        if handle is None:
            return "nothing"
        try:
            return (yield handle)
        except WorkflowCancelled as cancelled:
            # The step was cancelled with its own scope, which the workflow has left, or with the run.
            if not self.cleaning and (getattr(cancelled, "scope_id", None) in {None, *self.scopes.values()} or self.ctx.is_cancellation_requested):
                raise
            return "cancelled"

    # Blocks.

    def block(self, step):
        """The workflow's code takes long, but only once. A replay is quick, so what ended meanwhile comes before the next step in the history."""
        if (self.ctx.run_id, step["id"]) not in blocked:
            blocked.add((self.ctx.run_id, step["id"]))
            say("block", run=self.ctx.run_id, id=step["id"], ms=step["ms"])
            time.sleep(step["ms"] / 1000)
        return "blocked"
        yield

    def effect(self, step):
        """Another value each time that it runs, so the workflow may see only the first one."""
        def note():
            say("effect", run=self.ctx.run_id, id=step["id"])
            return uuid.uuid4().hex
        return (yield self.ctx.side_effect(note))

    def fail(self, step):
        raise RuntimeError(f"{step.get('id')} meant to fail{odd(step)}")
        yield

    def cancel(self, step):
        """The workflow cancels the scope that it's in, or the one with this number. The next step without a shield gets that."""
        scope = next((scope for scope in self.here if scope.scope_id == self.scopes.get(step.get("id"))), self.here[-1])
        yield scope.cancel("inside", cleanup_timeout_seconds=600)

    def caught(self, step):
        """The workflow takes the cancellation here, and goes on without a shield."""
        try:
            yield from self.steps(step["steps"])
        except WorkflowCancelled:
            return "caught"
        raise AssertionError("FAULT a call in a cancelled scope went on")

    def shield(self, step):
        with self.ctx.cancellation_shield():
            yield from self.steps(step["steps"])

    def clean_scope(self, step):
        if step.get("bare"):
            yield from self.clean(step["clean"])
        else:
            with self.ctx.cancellation_shield():
                yield from self.clean(step["clean"])

    def scope(self, step):
        before = self.ctx.is_cancellation_requested

        def body(scope):
            self.scopes[step["id"]] = scope.scope_id
            self.here.append(scope)
            say("opened", run=self.ctx.run_id, scope=step["id"])
            try:
                yield from self.steps(step["steps"])
            except WorkflowCancelled as cancelled:
                self.see(step, "interrupted")
                if step.get("within"):
                    yield from self.clean_scope(step)
                if step.get("wrap"):
                    raise Wrapped("wrapped") from cancelled
                raise
            finally:
                self.here.pop()
                del self.scopes[step["id"]]

        try:
            yield from self.ctx.cancellation_scope(body, shield_parent=step.get("shield", False))
            return "left"
        except (WorkflowCancelled, Wrapped) as error:
            if "clean" in step and not step.get("within"):
                yield from self.clean_scope(step)
            # It can have come from further out. Then it goes on.
            if self.ctx.is_cancellation_requested and not before:
                raise (error.__cause__ if isinstance(error, Wrapped) else error)
            return "cancelled"
