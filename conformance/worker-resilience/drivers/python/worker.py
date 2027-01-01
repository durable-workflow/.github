"""The Python worker for the worker resilience check. See ../../README.md."""

import asyncio
import logging
import os

from durable_workflow import ActivityFailure, Client, Worker, activity, workflow
from durable_workflow.errors import WorkflowCancelled


@activity.defn(name="resilience.work")
async def work(plan):
    print("activity starts", flush=True)
    if plan["heartbeat"]:
        await activity.context().heartbeat({"message": "working"})
    await asyncio.sleep(plan["seconds"])
    print("activity ends", flush=True)
    return "done"


@activity.defn(name="resilience.echo")
async def echo(items):
    return items


@activity.defn(name="resilience.reserve")
async def reserve(plan):
    raise ActivityFailure("SoldOut", "sold out", non_retryable=True)


@workflow.defn(name="resilience.run")
class Run:
    def __init__(self):
        self.signals = set()
        self.received = 0

    @workflow.signal("go")
    def on_go(self, _):
        self.signals.add("go")
        self.received += 1

    @workflow.signal("halt")
    def on_halt(self, _):
        self.signals.add("halt")

    @workflow.query("state")
    def state(self):
        return "done"

    @workflow.update("add")
    def on_add(self, _):
        self.signals.add("add")
        return 1

    def run(self, ctx, plan):
        if plan["mode"] == "activity":
            return (yield ctx.schedule_activity(
                "resilience.work", [plan],
                start_to_close_timeout=plan["start_to_close"] or None,
                heartbeat_timeout=plan["heartbeat_timeout"] or None,
            ))
        if plan["mode"] == "local":
            return (yield ctx.local_activity("resilience.work", [plan]))
        if plan["mode"] == "cleanup":
            try:
                yield ctx.start_timer(3600)
            except WorkflowCancelled:
                with ctx.cancellation_shield():
                    yield ctx.schedule_activity("resilience.work", [plan])
                raise
        if plan["mode"] == "signal-wait":
            yield ctx.schedule_activity("resilience.work", [plan])
            yield ctx.wait_condition(lambda: "go" in self.signals, key="go")
            return (yield ctx.schedule_activity("resilience.work", [plan]))
        if plan["mode"].startswith("signal-race"):
            if plan["mode"] != "signal-race-first":
                yield ctx.schedule_activity("resilience.work", [plan])
            for _ in range(2 if plan["mode"] == "signal-race-twice" else 1):
                yield ctx.select({
                    "late": ctx.start_timer(60),
                    "halted": ctx.wait_condition(lambda: "halt" in self.signals, key="halted"),
                })
            return (yield ctx.schedule_activity("resilience.work", [plan]))
        if plan["mode"] == "signal-false-in-race":
            yield ctx.select({
                "late": ctx.start_timer(plan["seconds"]),
                "halted": ctx.wait_condition(
                    lambda: "halt" in self.signals, key="halted", timeout=plan["start_to_close"] or None),
            })
        if plan["mode"] == "update-condition-in-race":
            yield ctx.select({
                "late": ctx.start_timer(60),
                "added": ctx.wait_condition(lambda: "add" in self.signals, key="added"),
            })
        if plan["mode"] == "signal-count":
            yield ctx.select({"start": ctx.start_timer(1), "never": ctx.wait_condition(lambda: False, key="never")})
            for _ in range(10):
                yield ctx.schedule_activity("resilience.work", [plan])
            yield ctx.wait_condition(lambda: self.received >= plan["signals"], key="all")
        if plan["mode"] == "changed-side-effect":
            items = yield ctx.side_effect(lambda: ["book"])
            items.append("pen")
            yield ctx.start_timer(5)
            if items != ["book", "pen"]:
                raise ValueError(f"the list holds {items}")
        if plan["mode"] == "failure-before-step":
            charge = ctx.schedule_activity("resilience.work", [plan])
            yield ctx.schedule_activity("resilience.reserve", [plan])
            yield charge
        if plan["mode"] == "changed-argument":
            items = ["book"]
            echoed = ctx.schedule_activity("resilience.echo", [items])
            items.append("pen")
            answer = yield echoed
            yield ctx.start_timer(5)
            if answer != ["book"]:
                raise ValueError(f"the activity got {answer}")
        return "done"


@workflow.defn(name="resilience.count")
class Count:
    """Counts its signals. Once all are there, it starts a timer that shows in history how many it has seen."""

    def __init__(self):
        self.count = 0

    @workflow.signal("go")
    def on_go(self, _):
        self.count += 1

    @workflow.query("received")
    def received(self):
        return self.count

    @workflow.update("check")
    def check(self, sent):
        return self.count

    @check.validator
    def validate_check(self, sent):
        if self.count != sent["received"]:
            raise ValueError(f"the validator sees {self.count} signals")

    def run(self, ctx, plan):
        yield ctx.wait_condition(lambda: self.count >= plan["signals"], key="all")
        yield ctx.sleep(1000 + self.count)


async def read_history(client):
    """Print the sequence of each event that the client reads."""
    events = client.iter_history(os.environ["WORKFLOW_ID"], os.environ["RUN_ID"])
    print("history", [event["sequence"] async for event in events], flush=True)


async def main():
    logging.basicConfig(level=logging.INFO)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    async with Client(os.environ["SERVER_URL"], token=os.environ["TOKEN"]) as client:
        if os.environ.get("ROLE") == "history":
            return await read_history(client)
        await Worker(
            client, task_queue=os.environ["TASK_QUEUE"], worker_id=os.environ["WORKER_ID"],
            workflows=[Run, Count], activities=[work, echo, reserve],
            **({"sticky_cache_capacity": int(runs)} if (runs := os.environ.get("KEEP_RUNS")) else {}),
            **({"refused_token_timeout": float(limit)} if (limit := os.environ.get("REFUSED_LIMIT_SECONDS")) else {}),
            **({"shutdown_timeout": float(limit)} if (limit := os.environ.get("SHUTDOWN_SECONDS")) else {}),
        ).run()


# Activities run in a child process, which imports this file.
if __name__ == "__main__":
    asyncio.run(main())
