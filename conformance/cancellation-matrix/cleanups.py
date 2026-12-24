"""Writes cleanups-v1.json: a run that is cancelled in each kind of wait, times each kind of step in its cleanup.

    python3 conformance/cancellation-matrix/cleanups.py          write the file
    python3 conformance/cancellation-matrix/cleanups.py --check  fail if it is out of date

A wait or a step that an SDK lacks is named in EXCEPT. See README.md.
"""
import argparse
import itertools
import json
from pathlib import Path

PATH = Path(__file__).resolve().parent / "cleanups-v1.json"
# What the workflow waits for when the cancellation comes, and the event that shows it.
WAITS = {
    "timer": ("a timer", "TimerScheduled", 1),
    "activity": ("an activity", "ActivityStarted", 1),
    "child": ("a child workflow", "ChildRunStarted", 1),
    "condition": ("a condition", "ConditionWaitOpened", 1),
    "signal": ("a signal", "SignalWaitOpened", 1),
    "race": ("a race of a condition and a timer", "ConditionWaitOpened", 1),
    "group": ("a group of an activity and a timer", "ActivityStarted", 1),
    "scope": ("a timer in a cancellation scope", "TimerScheduled", 1),
    "in_scope": ("a timer in a cancellation scope, whose cancellation goes straight to a shielded cleanup outside it", "TimerScheduled", 1),
    # The first step of the cleanup gets the run's own cancellation. It fails: https://github.com/durable-workflow/.github/issues/904
    "in_scope_plain": ("the same, with a cleanup without a shield", "TimerScheduled", 1),
    # The Server cancels the second scope together with the run as soon as it opens, and the worker learns of that with
    # its next task. Both requests are in history: the Server's and the workflow's own.
    "scopes": ("the same, and then another scope that the workflow cancels itself after a condition that is true from the start", "TimerScheduled", 1),
}
STEP, LOCAL = "ActivityCompleted:matrix.step", "ActivityCompleted:matrix.local"
REFUSED = "ActivityFailed:matrix.refuse"
# The step that the cleanup takes before its activity, and what history then holds after the delivery.
CLEANUPS = {
    "activity": ("an activity", [STEP]),
    "local_activity": ("a local activity", [LOCAL]),
    "local_group": ("a group of two local activities", [LOCAL, LOCAL]),
    "timer": ("a timer", ["TimerFired"]),
    "side_effect": ("a side effect", ["SideEffectRecorded"]),
    "version": ("a version marker", ["VersionMarkerRecorded"]),
    "memo": ("a change of the memo", ["MemoUpserted"]),
    "group": ("a group of an activity and a timer", [STEP, "TimerFired"]),
    "selection": ("a race that an activity wins against a timer", [STEP, "SelectionResolved"]),
    "selection_timer": ("a race that a timer wins against an activity", ["TimerFired", "SelectionResolved"]),
    "child": ("a child workflow", ["ChildRunCompleted"]),
    "children": ("a group of two child workflows", ["ChildRunCompleted", "ChildRunCompleted"]),
    "condition": ("a condition that a signal meets", ["ConditionWaitSatisfied"]),
    "limit": ("a condition that ends by its time limit", ["ConditionWaitOpened", "TimerFired"]),
    "signal_wait": ("a signal", ["SignalApplied"]),
    "external_signal": ("a signal to another workflow", ["ExternalSignalRequested"]),
    "service_call": ("a call of a service that doesn't exist", ["ServiceCallFailed"]),
    "scope": ("a cancellation scope with an activity", ["CancellationScopeOpened", STEP]),
    "scope_child": ("a cancellation scope with a child workflow", ["CancellationScopeOpened", "ChildRunCompleted"]),
    "give_up": ("a scope that the cleanup cancels itself before a long wait in it", ["CancellationScopeOpened", "CancellationScopeDelivered"]),
    "give_up_in_shield": ("the same inside a cancellation shield", ["CancellationScopeOpened", "CancellationScopeDelivered"]),
    "continue": ("continue-as-new, which closes the run and starts no other", []),
    # These say how the workflow ends. The Server records the first four as a clean end, and the last four as a failed cleanup.
    "uncaught": ("nothing: the workflow doesn't handle the cancellation", []),
    "returns": ("nothing, and the workflow returns a result after its activity", []),
    "saga": ("a saga whose compensation is the activity", []),
    "without_reason": ("an activity, after a cancellation without a reason", [STEP]),
    "refused": ("an activity that fails for good, whose error the workflow lets through", [REFUSED]),
    "child_refused": ("a child workflow that fails, whose error the workflow lets through", ["ChildRunFailed"]),
    "saga_refused": ("a saga whose compensation fails for good", [REFUSED]),
    "own_error": ("an error of the workflow's own, raised because of the cancellation", []),
}
EXCEPT = {
    # In PHP and Python, a workflow waits for a signal with a condition.
    ("wait", "signal"): ["php", "python"],
    ("cleanup", "signal_wait"): ["php", "python"],
    # Go has no shield. PHP, Rust and TypeScript have no local activity in a group.
    ("cleanup", "give_up_in_shield"): ["go"],
    ("cleanup", "local_group"): ["php", "rust", "typescript"],
    # Go's shield is a scope of its own, and a scope in Go holds no group, no race and no service call.
    **{("in_scope", cleanup): ["go"] for cleanup in ("local_group", "group", "selection", "selection_timer", "children", "service_call")},
}


def document() -> dict:
    cases = []
    for wait, cleanup in itertools.product(WAITS, CLEANUPS):
        if wait == "in_scope_plain" and cleanup not in ("activity", "refused"):
            continue
        without = sorted({sdk for key in (("wait", wait), ("cleanup", cleanup), (wait, cleanup)) for sdk in EXCEPT.get(key, [])})
        cases.append({"id": f"cleanup.{wait}.{cleanup}", "wait": wait, "cleanup": cleanup, **({"except": without} if without else {})})
    # The parent of a cancelled child learns how the cleanup ended.
    cases += [{"id": f"cleanup.parent.{cleanup}", "wait": "timer", "cleanup": cleanup, "parent": True} for cleanup in ("activity", "refused")]
    # The parent closes and asks its child to stop, for each wait of the child.
    cases += [{**case, "id": case["id"].replace("cleanup.", "cleanup.through_parent."), "through_parent": True}
              for case in cases if case["wait"] != "in_scope_plain" and case["cleanup"] in ("activity", "refused") and "parent" not in case]
    return {
        "schema": "durable-workflow.cancellation-cleanups/v1",
        "waits": {name: {"what": what, "opened": [event, count]} for name, (what, event, count) in WAITS.items()},
        "cleanups": {name: {"what": what, "records": records} for name, (what, records) in CLEANUPS.items()},
        "cases": cases,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if cleanups-v1.json is not what this script writes")
    args = parser.parse_args()
    text = json.dumps(document(), indent=1) + "\n"
    if args.check:
        if not PATH.exists() or PATH.read_text() != text:
            print("cleanups-v1.json is out of date; run cleanups.py")
            return 1
        return 0
    PATH.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
