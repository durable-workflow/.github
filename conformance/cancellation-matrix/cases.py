"""Generates the cases of the cancellation matrix, always the same ones.

Every target is combined with every step and every moment that the step has.
The other dimensions are spread over those cases, so that any two of their
values, and any of their values with a target, step or moment, occur together
at least once where that is possible.
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent

# How a step settles, and the event that shows it open and settled.
#   release: the driver lets the worker report the result
#   clock:   by itself after five seconds
#   signal:  the driver sends a signal
#   at_once: in the task that reaches it, so it's never open between tasks
STEPS = {
    "activity": ("release", "ActivityScheduled", "ActivityCompleted"),
    "local_activity": ("at_once", None, None),
    "timer": ("clock", "TimerScheduled", "TimerFired"),
    "child": ("release", "ChildWorkflowScheduled", "ChildRunCompleted"),
    "condition": ("signal", "ConditionWaitOpened", "SignalReceived"),
    "condition_timeout": ("clock", "ConditionWaitOpened", "TimerFired"),
    "condition_true": ("at_once", None, None),
    "signal": ("signal", "SignalWaitOpened", "SignalReceived"),
    "group": ("release", "ActivityScheduled", "ActivityCompleted"),
    "group_failed": ("release", "ActivityScheduled", "ActivityFailed"),
    "selection": ("release", "ActivityScheduled", "ActivityCompleted"),
    "open_scope": ("release", "ActivityScheduled", "ActivityCompleted"),
    "version": ("at_once", None, None),
    "side_effect": ("at_once", None, None),
    "memo": ("at_once", None, None),
    "search_attribute": ("at_once", None, None),
}
# An activity that has to stop before the cancellation is delivered, and that ends by itself
# without having noticed it. It has only the moment `stop_held`.
STOPPING = {"stopping_activity": ("release", "ActivityScheduled", "ActivityCancelled")}
# run_in_scope and run_in_inner cancel the run while the step is in a scope, or in a scope in a scope.
TARGETS = ["run", "scope", "inner", "outer", "run_in_scope", "run_in_inner"]
MOMENTS = {
    "before_first_task": "before the run's first task",
    "between_steps": "the step before has finished, and no worker has the next task yet",
    "task_running": "a worker has the task that reaches the step and hasn't completed it",
    "before_step": "the workflow cancels its own scope just before the step",
    "open": "the step is open",
    "outcome_first": "the step's outcome is recorded, then the request, then a worker takes the task",
    "request_first": "the request is recorded, then the step's outcome, then a worker takes the task",
    "request_handled": "the workflow has asked for the scope's cancellation in its own task, then the step's outcome is recorded, then a worker takes the task",
    "during_delivery": "the step's outcome is recorded while the worker delivers the cancellation",
    "stop_held": "the step is open, and the Server holds the delivery until the activity has stopped; then the activity ends by itself",
}
# At these moments the step's outcome comes after the request. The cancellation still belongs at the
# step, because the workflow may have no later step: those cases run a second time without one.
LAST = ("request_first", "during_delivery")
OTHERS = {
    "by": ["signal", "update"],
    "before": ["nothing", "side_effect", "version", "memo", "search_attribute"],
    "look": ["group", "member"],
    "cleanup": [["activity", "activity"], ["activity", "timer", "activity"], ["activity", "selection", "timer", "activity"]],
    "lost": [
        None, "request:open", "answer:open", "request:prepare", "answer:prepare", "request:deliver", "answer:deliver",
        "request:deliver-cancellation", "answer:deliver-cancellation", "request:complete", "answer:complete",
    ],
    "worker": ["cached", "uncached", "replaced"],
}


def moments(target: str, step: str) -> list[str]:
    at_once = STEPS[step][0] == "at_once"
    found = []
    for moment in MOMENTS:
        if moment == "before_first_task" and target != "run":
            continue  # the scope isn't open yet
        if moment == "stop_held":
            continue
        if moment == "before_step" and target.startswith("run"):
            continue  # a workflow can't request its own run's cancellation
        if moment == "request_handled" and target.startswith("run"):
            continue  # the Server records the request itself, so this is request_first
        if at_once and moment in ("open", "outcome_first", "request_first", "request_handled", "during_delivery"):
            continue
        found.append(moment)
    return found


def allowed(case: dict) -> bool:
    run, nested = case["target"].startswith("run"), case["target"].startswith("run_in")
    if run and case["by"] != "client":
        return False
    if not run and (case["by"] == "client" or (case["by"] == "workflow") != (case["moment"] == "before_step")):
        return False
    if case["look"] == "member" and case["step"] != "group":
        return False
    lost = (case["lost"] or ":").split(":")[1]
    if nested and lost == "open":
        return False  # the scopes are open before the driver can lose anything
    if run and not nested and lost in ("open", "prepare", "deliver") or not run and lost == "deliver-cancellation":
        return False
    return True


def pairs(case: dict) -> set:
    items = [(key, json.dumps(case[key])) for key in ("target", "step", "moment", *OTHERS)]
    return set(itertools.combinations(items, 2))


def generate() -> list[dict]:
    rng = random.Random(886)
    covered: set = set()
    cases: list[dict] = []

    def add(target: str, step: str, moment: str, last: bool = False) -> None:
        best, gain = None, -1
        for _ in range(60):
            case = {"target": target, "step": step, "moment": moment}
            case.update({key: rng.choice(values) for key, values in OTHERS.items()})
            if target.startswith("run"):
                case["by"] = "client"
            elif moment == "before_step":
                case["by"] = "workflow"
            if len(cases) % 2 == 0:
                case["lost"] = None  # so that half the cases run without a fault
            if step != "group":
                case["look"] = "group"
            if not allowed(case):
                continue
            new = len(pairs(case) - covered)
            if new > gain:
                best, gain = case, new
        covered.update(pairs(best))
        cases.append({"id": f"{target}.{step}.{moment}{'.last' if last else ''}", **best, **({"last": True} if last else {})})

    for target, step in itertools.product(TARGETS, STEPS):
        for moment in moments(target, step):
            add(target, step, moment)
    for step, moment in itertools.product(STEPS, LAST):
        if moment in moments("run", step):
            add("run", step, moment, last=True)
    for target, step in itertools.product(TARGETS, STOPPING):
        add(target, step, "stop_held")
    return cases


def small(cases: list[dict]) -> list[str]:
    """The cases that cover each pair of target, step and moment values, picked greedily."""
    want = lambda case: set(itertools.combinations([(key, case[key]) for key in ("target", "step", "moment")], 2))
    left = set().union(*(want(case) for case in cases if case["step"] in SMALL_STEPS))
    chosen = []
    while left:
        case = max((c for c in cases if c["step"] in SMALL_STEPS), key=lambda c: len(want(c) & left))
        chosen.append(case["id"])
        left -= want(case)
    return sorted([*chosen, "run.activity.request_first.last", "run.stopping_activity.stop_held"])


SMALL_STEPS = ("activity", "timer", "condition", "signal", "group", "selection", "version")


def document() -> dict:
    cases = generate()
    return {
        "schema": "durable-workflow.cancellation-matrix/v1",
        "tracking_issue": "https://github.com/durable-workflow/.github/issues/886",
        "moments": MOMENTS,
        "small_set": small(cases),
        "cases": cases,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if cases-v1.json is not what this script writes")
    args = parser.parse_args()
    path = HERE / "cases-v1.json"
    text = json.dumps(document(), indent=1) + "\n"
    if args.check:
        if path.read_text() != text:
            print("cases-v1.json is out of date; run cases.py")
            return 1
        return 0
    path.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
