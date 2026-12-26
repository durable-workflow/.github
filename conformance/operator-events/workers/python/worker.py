"""The Python worker of the operator-event check: ordinary workflows, written as in the guides, with default settings."""
import asyncio
import json
import os
import time

from durable_workflow import ActivityFailure, Client, Worker, activity, workflow
from durable_workflow.errors import WorkflowCancelled


def note(step, phase):
    line = json.dumps({"t": time.time(), "worker": os.environ["WORKER_NAME"], "id": step["id"], "step": step["step"], "phase": phase})
    with open(os.environ["STEPS_FILE"], "a", encoding="utf-8") as steps:
        steps.write(line + "\n")


async def do(step):
    note(step, "start")
    await asyncio.sleep(step["seconds"])
    note(step, "end")
    return step["step"]


@activity.defn(name="shop.step")
async def step(step):
    return await do(step)


@activity.defn(name="shop.check")
async def check(step):
    return await do(step)


@activity.defn(name="shop.quote")
async def quote(step):
    """Stops when the run is cancelled."""
    note(step, "start")
    end = time.monotonic() + step["seconds"]
    while time.monotonic() < end:
        await asyncio.sleep(0.5)
        await activity.context().heartbeat()
    note(step, "end")
    return step["step"]


@activity.defn(name="shop.charge")
async def charge(step):
    await do(step)
    raise ActivityFailure("shop.card_refused", "The card is refused.", non_retryable=True)


def work(plan, name, number):
    return [{"id": plan["id"], "step": name, "seconds": plan["seconds"][number]}]


@workflow.defn(name="shop.order")
class Order:
    def run(self, ctx, plan):
        yield ctx.schedule_activity("shop.step", work(plan, "reserve", 0))
        yield ctx.sleep(plan["timer"])
        yield ctx.local_activity("shop.check", work(plan, "check", 1))
        yield ctx.schedule_activity("shop.step", work(plan, "ship", 2))
        return "shipped"


@workflow.defn(name="shop.approval")
class Approval:
    def __init__(self):
        self.notes = []
        self.approved_by = None

    @workflow.signal("approve")
    def approve(self, approval):
        self.approved_by = approval["by"]

    @workflow.update("add-note")
    def add_note(self, note):
        self.notes.append(note["text"])
        return len(self.notes)

    def run(self, ctx, plan):
        yield ctx.schedule_activity("shop.step", work(plan, "reserve", 0))
        yield ctx.wait_condition(lambda: self.approved_by is not None, key="approved")
        yield ctx.schedule_activity("shop.step", work(plan, "ship", 1))
        return f"{self.approved_by} {len(self.notes)}"


@workflow.defn(name="shop.parcel")
class Parcel:
    def run(self, ctx, plan):
        yield ctx.schedule_activity("shop.step", work(plan, "pack", 0))
        yield ctx.sleep(plan["timer"])
        yield ctx.schedule_activity("shop.step", work(plan, "ship", 1))
        return "parcel"


@workflow.defn(name="shop.fulfil")
class Fulfil:
    def run(self, ctx, plan):
        first, second = yield [
            ctx.start_child_workflow("shop.parcel", [child], workflow_id=child["id"], task_queue=plan["queue"], parent_close_policy="terminate")
            for child in ({**plan, "id": f"{plan['id']}-{number}"} for number in (1, 2))
        ]
        return f"{first} {second}"


@workflow.defn(name="shop.trip")
class Trip:
    def run(self, ctx, plan):
        def forward(saga):
            yield ctx.schedule_activity("shop.step", work(plan, "flight", 0))
            saga.add_compensation("shop.step", work(plan, "refund-flight", 1))
            yield ctx.schedule_activity("shop.step", work(plan, "hotel", 2))
            saga.add_compensation("shop.step", work(plan, "refund-hotel", 3))
            yield ctx.schedule_activity("shop.charge", work(plan, "charge", 4))
            return "booked"

        return (yield from ctx.saga().run(forward))


@workflow.defn(name="shop.cancelled")
class Cancelled:
    def run(self, ctx, plan):
        def ship():
            return (yield ctx.schedule_activity("shop.step", work(plan, "ship", 0)))

        try:
            return (yield from ctx.cancellation_scope(ship))
        except WorkflowCancelled:
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("shop.step", work(plan, "refund", 1))
            raise


@workflow.defn(name="shop.quoted")
class Quoted:
    def run(self, ctx, plan):
        try:
            yield ctx.local_activity("shop.quote", work(plan, "quote", 0))
            return (yield ctx.schedule_activity("shop.step", work(plan, "ship", 2)))
        except WorkflowCancelled:
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("shop.step", work(plan, "refund", 1))
            raise


@workflow.defn(name="shop.tidied")
class Tidied:
    """Refunds with a long local activity."""

    def run(self, ctx, plan):
        try:
            return (yield ctx.schedule_activity("shop.step", work(plan, "ship", 0)))
        except WorkflowCancelled:
            with ctx.cancellation_shield():
                yield ctx.local_activity("shop.check", work(plan, "refund", 1))
            raise


@workflow.defn(name="shop.change")
class Change:
    def __init__(self):
        self.ctx = None

    @workflow.update("change")
    def change(self, _change):
        scope = self.ctx.cancellation_scope_id()  # the scope that the workflow is waiting in
        if scope is None:
            return "too late"
        self.ctx.request_scope_cancellation(scope, "the order has changed")
        return "asked"

    def run(self, ctx, plan):
        self.ctx = ctx

        def old():
            yield ctx.schedule_activity("shop.step", work(plan, "old", 0))

        result = "kept"
        try:
            yield from ctx.cancellation_scope(old)
        except WorkflowCancelled:
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("shop.step", work(plan, "refund", 1))
            result = "changed"
        yield ctx.schedule_activity("shop.step", work(plan, "ship", 2))
        return result


@workflow.defn(name="shop.cart")
class Cart:
    """Takes items until the customer closes the cart. After every third item it continues as new."""

    def __init__(self):
        self.items = []
        self.closed = False

    @workflow.signal("item")
    def item(self, item):
        self.items.append(item["number"])

    @workflow.update("add")
    def add(self, item):
        self.items.append(item["number"])
        return len(self.items)

    @workflow.signal("close")
    def close(self, _close):
        self.closed = True

    def run(self, ctx, plan):
        try:
            packed = list(plan["packed"])
            if not plan["open"]:
                yield ctx.schedule_activity("shop.step", work(plan, "open", 0))
            done = 0
            while True:
                yield ctx.wait_condition(lambda: self.closed or len(self.items) > done, key=f"item-{done}")
                if len(self.items) == done:
                    return ",".join(str(number) for number in packed)
                number = self.items[done]
                yield ctx.schedule_activity("shop.step", work(plan, f"pack-{number}", 1))
                packed.append(number)
                done += 1
                if done >= 3 and len(self.items) == done and not self.closed:
                    return ctx.continue_as_new({**plan, "open": True, "packed": packed})
        except WorkflowCancelled:
            with ctx.cancellation_shield():
                yield ctx.schedule_activity("shop.step", work(plan, "refund", 2))
            raise


async def main():
    async with Client(os.environ["DURABLE_WORKFLOW_SERVER_URL"], token=os.environ["DURABLE_WORKFLOW_AUTH_TOKEN"]) as client:
        worker = Worker(
            client,
            task_queue=os.environ["TASK_QUEUE"],
            workflows=[Order, Approval, Parcel, Fulfil, Trip, Cancelled, Change, Quoted, Tidied, Cart],
            activities=[step, check, charge, quote],
        )
        await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
