"""The Python worker for the worker resilience check. See ../../README.md."""

import asyncio
import logging
import os

from durable_workflow import Client, Worker, activity, workflow
from durable_workflow.errors import WorkflowCancelled


@activity.defn(name="resilience.work")
async def work(plan):
    print("activity starts", flush=True)
    if plan["heartbeat"]:
        await activity.context().heartbeat({"message": "working"})
    await asyncio.sleep(plan["seconds"])
    print("activity ends", flush=True)
    return "done"


@workflow.defn(name="resilience.run")
class Run:
    def __init__(self):
        self.signals = set()

    @workflow.signal("go")
    def on_go(self, _):
        self.signals.add("go")

    @workflow.signal("halt")
    def on_halt(self, _):
        self.signals.add("halt")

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
        return "done"


async def main():
    logging.basicConfig(level=logging.INFO)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    async with Client(os.environ["SERVER_URL"], token=os.environ["TOKEN"]) as client:
        await Worker(
            client, task_queue=os.environ["TASK_QUEUE"], worker_id=os.environ["WORKER_ID"],
            workflows=[Run], activities=[work], capabilities=["cooperative_cancellation"],
            **({"refused_token_timeout": float(limit)} if (limit := os.environ.get("REFUSED_LIMIT_SECONDS")) else {}),
            **({"shutdown_timeout": float(limit)} if (limit := os.environ.get("SHUTDOWN_SECONDS")) else {}),
        ).run()


# Activities run in a child process, which imports this file.
if __name__ == "__main__":
    asyncio.run(main())
