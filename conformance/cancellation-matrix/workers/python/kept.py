"""The workflow of ../../kept-v1.json: the run is cancelled while an activity runs, and the activity then ends normally."""

import os

from durable_workflow import workflow
from durable_workflow.errors import ActivityFailed, WorkflowCancelled


@workflow.defn(name="matrix.kept")
class Kept:
    def run(self, ctx, case):
        def in_scope(_scope):
            yield ctx.schedule_activity("matrix.step", ["in the scope"])

        def nested(_scope):
            yield from ctx.cancellation_scope(in_scope)

        try:
            if case["first"] == "abandon":
                yield ctx.start_timer(600)
            else:
                if case["first"] in ("loser", "decided"):
                    child = ctx.start_child_workflow("matrix.sleeper", [{"seconds": 600}])
                    yield ctx.select([child, ctx.start_timer(1) if case["first"] == "loser" else ctx.wait_condition(lambda: True, key="already")])
                yield ctx.local_activity("matrix.held", ["kept"])
                if case["between"] == "again":
                    yield ctx.local_activity("matrix.held", ["again"])
                elif case["between"] == "fails":
                    try:
                        yield ctx.local_activity("matrix.held", ["fails"])
                    except ActivityFailed:
                        pass
                elif case["between"] == "value":
                    yield ctx.side_effect(lambda: "between")
                elif case["between"] == "marker":
                    yield ctx.get_version("between", 1, 1)
                if case["then"] in ("scope", "nested"):
                    yield from ctx.cancellation_scope(in_scope if case["then"] == "scope" else nested)
                elif case["then"] == "child":
                    yield ctx.start_child_workflow("matrix.sleeper", [{"seconds": 600}])
                yield ctx.start_timer(600)
        except WorkflowCancelled:
            if case["first"] == "abandon":
                yield ctx.schedule_activity("matrix.held", ["kept"], cancellation_policy="abandon", schedule_to_close_timeout=300)
            else:
                yield ctx.schedule_activity("matrix.step", ["tidy"])
            if os.environ.get("REPLAY"):
                print("result cancelled")
            raise
