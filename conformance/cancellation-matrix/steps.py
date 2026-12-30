#!/usr/bin/env python3
"""Writes steps-v1.json: what a task did before it records its steps in the middle.

A worker records the steps of a workflow task before a local activity starts, and before a cancellation scope opens. Each
case takes one or two steps first, in the same task as far as the SDK can go on without their results.

python3 steps.py [--check]
"""
import argparse
import itertools
import json
from pathlib import Path

PATH = Path(__file__).parent / "steps-v1.json"
# What each step is, and the event that history then holds once.
STEPS = {
    "activity": ("an activity", "ActivityCompleted"),
    "timer": ("a timer of a second", "TimerFired"),
    "child": ("a child workflow", "ChildRunCompleted"),
    "child_start": ("a child workflow whose start is awaited, where the SDK can do that", "ChildRunCompleted"),
    "external_signal": ("a signal to a workflow that doesn't exist", "ExternalSignalRequested"),
    "service_call": ("a call of a service that doesn't exist", "ServiceCallFailed"),
    "scope_cancel": ("the cancellation of an earlier scope, in which an activity is open", "CancellationScopeRequested"),
    "loser_cancel": ("the cancellation of an earlier race's open activity", "SelectionOperationCancelled"),
    "memo": ("a change of the memo", "MemoUpserted"),
    "search_attribute": ("a change of a search attribute", "SearchAttributesUpserted"),
    "side_effect": ("a side effect", "SideEffectRecorded"),
    "version": ("a version marker", "VersionMarkerRecorded"),
    "stream": ("an item of an output stream", "SideEffectRecorded"),
}
WAKES = {
    "timer": "a timer ends, so nothing stands before the steps",
    "signal": "a signal makes a condition true",
    "update": "an update makes a condition true, and its handler cancels the scope, if that is one of the steps",
}
AGAINST = {
    "child": "the condition is in a race with a child workflow, which ends before the task does",
    "limit": "the condition has a time limit, which is over before the task ends",
}
NEXT = {"local": "a local activity", "scope": "a cancellation scope with an activity"}
# The other form: a race in a scope is over, the workflow leaves the scope, and it waits for the member that lost.
LOSERS = {"signal": "a signal, in a race with another signal", "condition": "a condition, in a race with a timer"}
CANCELS = {
    "own": "the workflow cancels the scope, and then it waits for the loser",
    "update": "the workflow waits for the loser, and goes on if it can. Then an update cancels the scope",
    "client": "the same, but a client cancels the run",
}
# A third form: the workflow goes on after one of these without a new step, and then a signal comes. A replay has to give the
# workflow that signal at the same place.
BEFORE_A_SIGNAL = ("external_signal", "service_call")
# A fourth form: a group has failed with its first member, and the run is cancelled before the worker knows either. The other member:
OPEN = {"activity": "an activity that no worker takes", "local": "a local activity that is running"}
CACHES = {"uncached": 0, "cached": 100}
# A step can't stay open in a scope that Go has left, and Go has no race in a scope. PHP and Python wait for a signal with a condition.
# Only Go and Python take a local activity into a group with other steps.
EXCEPT = {"scope_cancel": ["go"], "signal": ["go", "php", "python"], "condition": ["go"], "local": ["php", "rust", "typescript"]}


def case(steps: tuple[str, ...], wakes: str, against: str, then: str, cache: str) -> dict:
    parts = [wakes, *([against] if wakes != "timer" else []), then, "-".join(steps) or "nothing", cache]
    without = sorted({sdk for step in steps for sdk in EXCEPT.get(step, [])})
    return {"id": ".".join(["steps", *parts]), "steps": list(steps), "wakes": wakes, "against": against if wakes != "timer" else "", "next": then,
            "cache": CACHES[cache], **({"except": without} if without else {})}


def document() -> dict:
    forms = [form for form in itertools.product(WAKES, AGAINST, NEXT, CACHES) if form[0] != "timer" or form[1] == "child"]
    late = [form for form in forms if form[0] != "timer"]
    # A step alone comes in each form, and a pair in one, so that the forms go around.
    alone = [case(steps, *form) for steps in [(), *((step,) for step in STEPS)] for form in forms]
    pairs = [case(pair, *late[index % len(late)]) for index, pair in enumerate(itertools.product(STEPS, STEPS))]
    losers = [{"id": f"steps.loser.{loser}.{cancels}.{cache}", "loser": loser, "cancels": cancels, "cache": CACHES[cache], "except": EXCEPT[loser]}
              for loser, cancels, cache in itertools.product(LOSERS, CANCELS, CACHES)]
    # Go can't wait again for a step that it started earlier.
    order = [{"id": f"steps.order.{step}.{cache}", "order": step, "cache": CACHES[cache], "except": ["go"]} for step, cache in itertools.product(BEFORE_A_SIGNAL, CACHES)]
    failed = [{"id": f"steps.failed.{member}.{cache}", "failed": member, "cache": CACHES[cache], **({"except": EXCEPT[member]} if member in EXCEPT else {})}
              for member, cache in itertools.product(OPEN, CACHES)]
    return {
        "schema": "durable-workflow.steps-before-a-recording/v1",
        "steps": {name: {"what": what, "records": event} for name, (what, event) in STEPS.items()},
        "wakes": WAKES, "against": AGAINST, "next": NEXT, "losers": LOSERS, "cancels": CANCELS, "open": OPEN,
        "cases": alone + pairs + losers + order + failed,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if steps-v1.json is not what this script writes")
    args = parser.parse_args()
    text = json.dumps(document(), indent=1) + "\n"
    if args.check:
        if not PATH.exists() or PATH.read_text() != text:
            print("steps-v1.json is out of date; run steps.py")
            return 1
        return 0
    PATH.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
