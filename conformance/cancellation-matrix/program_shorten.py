"""Looks for the shortest program that still has a fault: program_shorten.py REPORT PROGRAM --sdk SDK --worker COMMAND

REPORT is from program_run.py, and PROGRAM is the ID of a program that had a fault there. Each round runs the program once
for each part that can go, a few times each, and goes on with the shortest one that has all the same faults. A fault that
depends on timing can hide for a round, so the result may be longer than needed. With a small --rest, a run that only
needs longer counts as one that stands still.
"""
from __future__ import annotations

import copy
import json
import random
from argparse import ArgumentParser
from collections.abc import Iterator
from pathlib import Path

import program_check
import program_run


def lists(value: object) -> Iterator[list[dict]]:
    """All lists of steps in this, the outer ones first."""
    if isinstance(value, list):
        yield value
        for one in value:
            yield from lists(one)
    elif isinstance(value, dict):
        for name in ("steps", "clean", "members", "step"):
            yield from lists(value.get(name))


def ids(program: dict) -> set:
    return {step.get("id") for steps in lists(program) for step in steps} | {"run", "nothing"}


def fitting(program: dict) -> bool:
    """Leaves out what the driver can't do any more. Not if a scope would then wait forever for its cancellation."""
    known, outside = ids(program), []
    for act in program["outside"]:
        targets = [target for target in act["cancel"] if target in known]
        if targets and act.get("after", "run") not in known:
            return False
        if targets:
            outside.append(act | {"cancel": targets})
    program["outside"] = outside
    return True


def shorter(program: dict) -> Iterator[dict]:
    """The program without one part: half of a list, or one step. A `cancel` stays, because something may wait for it."""
    for place, steps in enumerate(lists(program)):
        half = len(steps) // 2
        cuts = [(at, at + 1) for at in range(len(steps))] + ([(0, half), (half, len(steps))] if half > 1 else [])
        for first, last in cuts:
            made = copy.deepcopy(program)
            left = list(lists(made))[place]
            if any(step["op"] == "cancel" for step in left[first:last]):
                continue
            del left[first:last]
            if all(len(step["members"]) > 1 for some in lists(made) for step in some if "members" in step) and fitting(made):
                yield made


def much_shorter(program: dict) -> dict:
    """The program without several parts at once. That saves rounds while most parts have nothing to do with the fault."""
    for _ in range(5):
        program = random.choice(list(shorter(program)) or [program])
    return program


def size(program: dict) -> int:
    return len(json.dumps(program))


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("program")
    parser.add_argument("--times", type=int, default=4, help="how often each candidate runs in a round")
    parser.add_argument("--most", type=int, default=80, help="how many runs a round has")
    program_run.add_options(parser)
    options = parser.parse_args()
    program_run.end_workers_when_stopped()
    before = json.loads(options.report.read_text())
    kinds = {fault["kind"] for fault in program_check.check(before).faults if fault["program"] == options.program}
    best = next(run["program"] for run in before["runs"] if run["program"]["id"] == options.program)
    print(f"{options.program} has {size(best)} characters and these faults: {sorted(kinds)}", flush=True)
    tried: set[str] = set()
    while True:
        most = options.most // options.times
        candidates = [made for made in sorted(shorter(best), key=size) if json.dumps(made) not in tried][:most]
        if not kinds or not candidates:
            break
        candidates = sorted([*candidates[:most // 2], *(much_shorter(best) for _ in range(most // 2))], key=size)
        tried |= {json.dumps(made) for made in candidates}
        chosen = [made | {"id": f"{number}.{time}"} for number, made in enumerate(candidates) for time in range(options.times)]
        found = program_check.check(program_run.Driver(options, chosen).everything())
        faults = {made["id"]: {fault["kind"] for fault in found.faults if fault["program"] == made["id"]} for made in chosen}
        same = {int(name.split(".")[0]) for name, those in faults.items() if kinds <= those}
        if same:
            best = candidates[min(same)]
        print(f"{len(same)} of {len(candidates)} have it, now {size(best)} characters", flush=True)
    print(json.dumps(best, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
