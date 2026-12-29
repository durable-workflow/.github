"""Generates the cases for a run that is cancelled while it waits in a cancellation scope.

They are about what happens when the cancellation leaves the scope. The run's own cancellation
arrives where the scope's error leaves the outermost scope
(https://github.com/durable-workflow/.github/issues/904).
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIELDS = {
    "place": {
        "root": "the workflow waits outside any scope",
        "scope": "it waits in a scope",
        "inner": "it waits in a scope in a scope",
        "scope_in_shield": "it waits in a scope that was opened inside a cancellation shield",
        "shield_in_scope": "it waits in a cancellation shield inside a scope",
    },
    "origin": {
        "run": "the run is cancelled",
        "scope": "only the outermost scope is cancelled",
        "scope_then_run": "the outermost scope is cancelled, and then the run before the delivery",
    },
    "by": {
        "client": "a client cancels the run",
        "timeout": "the run reaches its work deadline and has a timeout cleanup",
    },
    "leaves": {
        "same": "the error leaves the scope as it is",
        "wrapped": "code in the scope wraps it and names it as the cause",
        "replaced": "code in the scope throws another error that doesn't name it",
        "implicit": "the same, while the language records the first error by itself (Python's __context__)",
        "handled": "code in the innermost scope catches it and returns",
        "handled_outside": "code in the outer scope catches what the inner scope threw, and returns",
    },
    "catches": {
        "type": "code outside the scope catches the SDK's cancellation error",
        "scope_id": "it catches everything and compares the ID of the scope that its SDK names: the innermost in PHP, Python and Rust, the one whose cancellation was delivered in Go and TypeScript",
        "any": "it catches everything",
    },
    "cleans": {
        "nothing": "it doesn't clean up",
        "plain": "it runs two activities",
        "again": "it runs two activities, and the first one again if that is interrupted",
        "shield": "it runs two activities in a cancellation shield",
        "saga": "two compensations of a saga that everything runs in",
    },
    "ends": {
        "same": "then it throws the error it caught",
        "wrapped": "then it throws an error that names the caught one as its cause",
        "replaced": "then it throws another error",
        "returns": "then it returns",
    },
    "records": {"true": "a side effect is recorded right before the error leaves the innermost scope"},
}
WAITS = ["activity", "timer", "child", "condition", "group", "selection"]
MOMENTS = ["open", "request_first", "during_delivery"]
WORKERS = ["cached", "uncached", "replaced"]
LOST = [None, "request:deliver-cancellation", "answer:deliver-cancellation", "answer:deliver", "answer:complete"]
# Its worker marks a failure as the end of a finished timeout cleanup if the cancellation is
# anywhere in the error's causes. The other SDKs do that only for the error itself.
LOOKS_THROUGH_CAUSES = ["go"]
# These have no cancellation shield, so their sagas compensate without one, and the cases with a
# shield don't run. https://github.com/durable-workflow/.github/issues/904
NO_SHIELD = ["go"]
STEPS = 2
SHIELDED = ["scope_in_shield", "shield_in_scope"]


def expected(case: dict, shield: bool = True) -> dict:
    """What the finished run shows.

    `delivered`: where the run's cancellation arrived: at a `step`, at the scope's `exit` or `never`.
    `caught`: what the code outside the scope caught first.
    `cleaned`: how many cleanup activities ran.
    `held`: whether the code inside the shield went on after the request.
    `outcome`: what the Server recorded about the cleanup, with exceptions for single SDKs.
    """
    place, leaves, cleans, ends = case["place"], case["leaves"], case["cleans"], case["ends"]
    if place in SHIELDED:
        # Held back, the run's cancellation doesn't reach a scope inside the shield, so it arrives
        # after both. The scope around a shield gets its own at its first step after the shield.
        held = place == "shield_in_scope" or case["origin"] == "run"
        like = {**case, "place": "root" if place == "scope_in_shield" and held else "scope"}
        return {**expected(like, shield), "held": held}
    if cleans == "saga" and not shield:
        cleans = "plain"
    cancels_run = case["origin"] != "scope"
    in_scope = place != "root"
    named = leaves in ("same", "wrapped")
    exits = in_scope and named and case["origin"] == "run"
    handled = leaves.startswith("handled")
    caught = "run" if not in_scope or handled else {"same": "scope", "wrapped": "wrapped"}.get(leaves, "replaced")
    if not cancels_run:
        return {"status": "completed", "delivered": "never", "caught": caught, "cleaned": STEPS, "outcome": None}
    # The run's cancellation interrupts the first call of the cleanup.
    pending = in_scope and not handled and not exits
    interrupted = pending and cleans == "plain"
    cleaned = 0 if interrupted or cleans == "nothing" else STEPS
    if exits:
        delivered = "exit"
    elif not in_scope or handled or cleans in ("plain", "again"):
        delivered = "step"
    else:
        delivered = "never"  # no unshielded step comes after the scope
    result = {"status": "cancelled" if case["by"] == "client" else "timed_out", "delivered": delivered, "caught": caught, "cleaned": cleaned}
    if case["by"] == "client":
        # The scope's cancellation ends a run that a client cancelled as cleanly as the run's own.
        # But if the workflow cancelled the scope itself, that error isn't the run's.
        clean = interrupted or ends == "returns" or ends == "same" and leaves not in ("replaced", "implicit") and case["origin"] == "run"
        wrapped = "wrapped" in (leaves, ends) and not interrupted and ends in ("same", "wrapped") and leaves != "replaced"
        result["outcome"] = {"default": "failed", **{sdk: "completed" for sdk in LOOKS_THROUGH_CAUSES}} if wrapped else "completed" if clean else "failed"
        return result
    own = caught == "run" or leaves in ("same", "wrapped")  # the caught error is, or carries, the run's
    if interrupted or ends == "returns":
        result["outcome"] = "completed"
    elif own and ends == "same" and leaves != "wrapped":
        result["outcome"] = "completed"
    elif own and ends in ("same", "wrapped"):
        result["outcome"] = {"default": "failed", **{sdk: "completed" for sdk in LOOKS_THROUGH_CAUSES}}
    else:
        result["outcome"] = "failed"
    return result


def combinations() -> list[dict]:
    base = {"origin": "run", "by": "client", "leaves": "same", "catches": "any", "cleans": "plain", "ends": "same", "records": False}
    found: list[dict] = []

    def add(**fields) -> None:
        names = list(fields)
        for values in itertools.product(*(value if isinstance(value, list) else [value] for value in fields.values())):
            case = {**base, **dict(zip(names, values))}
            if case["cleans"] in ("saga", "nothing"):
                case.update(ends="same", catches="any")
            if case not in found:
                found.append(case)

    both, places, ends = ["client", "timeout"], ["scope", "inner"], ["same", "wrapped", "replaced", "returns"]
    add(place="root", by=both, catches="type", ends=ends)
    add(place="root", by=both, cleans=["nothing", "shield", "saga"])
    add(place=places, by=both, catches=["type", "scope_id", "any"], cleans=["plain", "again", "shield"])
    add(place=places, by="timeout", cleans=["again", "shield"], ends=ends)
    add(place=places, by=both, cleans=["saga", "nothing"])
    add(place=places, by=both, leaves="wrapped", cleans=["plain", "again", "shield", "saga"])
    add(place="scope", by="timeout", leaves="wrapped", cleans="again", ends=ends)
    add(place=places, by=both, leaves="replaced", cleans=["plain", "again", "shield"])
    add(place="scope", by=both, leaves="implicit", cleans=["plain", "again"])
    add(place=places, by=both, leaves="handled", catches="type", cleans=["plain", "shield"])
    add(place="inner", by=both, leaves="handled_outside", catches="type", cleans=["plain", "shield"])
    add(place=places, origin="scope", catches=["type", "scope_id"], ends="returns")
    add(place=places, origin="scope_then_run", cleans=["plain", "again"])
    add(place=places, leaves=["same", "wrapped"], cleans=["plain", "again"], records=True)
    return found


def generate() -> list[dict]:
    """Spreads the waits, moments, workers and losses over the combinations, so that their pairs with the other fields differ."""
    rng = random.Random(904)
    covered: set = set()
    cases = []
    for number, base in enumerate(combinations()):
        best, gain, seen = None, -1, set()
        for _ in range(60):
            case = {**base, "step": rng.choice(WAITS), "moment": rng.choice(MOMENTS), "worker": rng.choice(WORKERS), "lost": rng.choice(LOST) if number % 2 else None}
            if case["by"] == "timeout":
                case["moment"] = "open"  # the work deadline decides when the request comes
            if case["origin"] != "run":
                case["moment"] = "open"
            if (case["origin"] == "scope" or case["place"] == "root") and case["lost"] == "answer:deliver":
                continue
            if case["origin"] == "scope" and "deliver-cancellation" in (case["lost"] or ""):
                continue
            pairs = set(itertools.combinations([(key, str(value)) for key, value in case.items()], 2))
            if len(pairs - covered) > gain:
                best, gain, seen = case, len(pairs - covered), pairs
        covered |= seen
        name = [best["place"], best["origin"], best["by"], best["leaves"], best["catches"], best["cleans"], best["ends"], *(["records"] if best["records"] else [])]
        only = {"only": ["python"]} if best["leaves"] == "implicit" else {}
        if best["cleans"] == "shield":
            only = {"except": NO_SHIELD}
        elif best["cleans"] == "saga" and best["place"] != "root":
            only = {"expected_without_shield": expected(best, shield=False)}
        cases.append({"id": "exit." + ".".join(name), **best, **only, "expected": expected(best)})
    return cases


def shields() -> list[dict]:
    """What a shield holds back, at every wait: https://github.com/durable-workflow/.github/issues/904#issuecomment-7952826165"""
    base = {"leaves": "same", "catches": "any", "records": False}
    cases = []
    for place, origin, by in itertools.product(SHIELDED, ["run", "scope"], ["client", "timeout"]):
        for number, step in enumerate(WAITS):
            if by == "timeout" and (origin == "scope" or step not in ("activity", "child", "condition")):
                continue  # the other waits end by themselves before the work deadline
            held = place == "shield_in_scope" or origin == "run"
            case = {
                "place": place, "origin": origin, "by": by, **base, "step": step,
                "cleans": "plain" if origin == "scope" else ["again", "shield", "plain"][number % 3],
                "ends": "returns" if origin == "scope" else "same",
                # A held cancellation leaves the wait alone, so the driver ends it after the request.
                "moment": "open" if not held else "request_first" if origin == "run" else "request_handled", "worker": WORKERS[(number + number // 3) % 3], "lost": None,
            }
            cases.append({"id": ".".join(["exit", place, origin, by, case["cleans"], step]), **case, "except": NO_SHIELD,
                          "expected": expected(case)})
    return cases


def openings() -> list[dict]:
    """The run is cancelled while a worker opens the scope. The worker took the task before, so it knows only from the scope."""
    cases = []
    for place, cleans, worker in itertools.product(["scope", "inner"], ["plain", "shield"], ["uncached", "cached"]):
        case = {"place": place, "origin": "run", "by": "client", "leaves": "same", "catches": "any", "records": False, "step": "timer",
                "cleans": cleans, "ends": "same", "moment": "opening", "worker": worker, "lost": None}
        no_shield = {"except": NO_SHIELD} if cleans == "shield" else {}
        cases.append({"id": ".".join(["exit", place, "opening", cleans, worker]), **case, **no_shield, "expected": expected(case)})
    return cases


def document() -> dict:
    return {
        "schema": "durable-workflow.cancellation-matrix-exits/v1",
        "tracking_issue": "https://github.com/durable-workflow/.github/issues/904",
        "fields": FIELDS,
        "no_shield": NO_SHIELD,
        "cases": [*generate(), *shields(), *openings()],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if exits-v1.json is not what this script writes")
    args = parser.parse_args()
    path = HERE / "exits-v1.json"
    text = json.dumps(document(), indent=1) + "\n"
    if args.check:
        if path.read_text() != text:
            print("exits-v1.json is out of date; run exits.py")
            return 1
        return 0
    path.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
