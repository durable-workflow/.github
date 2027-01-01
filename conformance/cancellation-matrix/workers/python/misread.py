"""The workflow of ../../misread-v1.json: it reads a recorded value, in the first worker with the wrong type."""

import os

from durable_workflow import activity, workflow

EXACT = 9007199254740993  # 2^53 + 1
Read = str if os.environ.get("READS") == "wrong" else int


@activity.defn(name="matrix.number")
def number():
    return EXACT


@activity.defn(name="matrix.text")
def text():
    return "x" * 5000


@workflow.defn(name="matrix.misread.child")
class MisreadChild:
    def run(self, _ctx):
        return EXACT


@workflow.defn(name="matrix.misread", typed=True)
class Misread:
    def __init__(self):
        self.value, self.open = None, False

    @workflow.update("number")
    def number(self, value: Read):
        self.value = value
        return str(value)

    @workflow.signal("go")
    def go(self):
        self.open = True

    def run(self, ctx, case: dict):
        try:
            if case["reads"] == "stored":
                return str(len((yield ctx.schedule_activity("matrix.text", []))))
            if case["reads"] == "activity":
                return str((yield ctx.schedule_activity("matrix.number", [], result_type=Read)))
            if case["reads"] == "child":
                return str((yield ctx.start_child_workflow("matrix.misread.child", [], result_type=Read)))
            yield ctx.wait_condition(lambda: self.open, key="go")
            return str(self.value)
        except Exception:
            return (yield ctx.schedule_activity("matrix.step", ["fallback"]))
