"""Makes random workflow programs as data. The same seed always gives the same program.

A program spells out every choice, so that the interpreter of each SDK (workers/<sdk>/programs.*) only translates it.
random-programs.md has the format.
"""
from __future__ import annotations

import json
import random
import sys

# Only a cancellation ends such a step, so a run that stands still doesn't end by chance.
LONG = 3600
STEPS = ("activity",) * 3 + ("local",) * 2 + ("child", "timer", "condition", "effect") + ("group",) * 2 + ("race",) * 3 + ("start",) * 2 + ("join",) * 2
BLOCKS = ("scope",) * 4 + ("shield",) * 2
SHAPES = ("undo", "undo", "cut", "cut", "left", "left", "inner", "noted", "nested", "stopped_group", "waited_again", "guarded")
# The Server rounds nothing: an SDK has to send whole seconds, 0 or more. TODO(durable-workflow/server#2400): in races too once Server 3.85.0 is out.
DURATIONS = (-5, 0, 0.3, 1, 1, 1.5, 2, 2)
PAIRS = ("timer activity", "timer child", "timer condition", "child condition", "timer group", "group condition")
# What an SDK can't write: a group with a condition in it, a group or race with a child while a scope is open, any group or race there,
# a step that goes on while the workflow does, such as the loser of a race, a child beside other kinds in a group with a policy, or a group in a group, or a time limit of 0, which means none there.
# A local activity while a scope is open, in a group, in one in a shield, in one with a failure policy, or with a cancellation policy.
# Two branches of workflow code beside each other, of which one waits for a variable that the other one sets.
CANNOT: dict[str, set[str]] = {"go": {"activity beside a condition", "branches", "condition member", "scoped group", "open step", "limit of 0", "local member with a policy"}, "php": {"kept scope", "signal", "branches", "scoped child member", "local member with a policy"}, "python": {"kept scope", "signal", "branches", "condition member", "scoped local", "shielded local member", "local member with a policy"}, "rust": {"scoped local", "child member with a policy", "local member", "local policy"}, "typescript": {"activity beside a condition", "signal", "nested group", "scoped local", "local member", "local policy"}}


class Maker:
    def __init__(self, seed: int, sdk: str):
        self.random, self.cannot = random.Random(seed), CANNOT[sdk]
        self.more = random.Random(f"more {seed}")  # For what was added later. So the other seeds keep their programs.
        self.last = 0
        self.outside: list[dict] = []
        self.kept: list[str] = []
        self.scopes = self.shields = 0  # how many are open at this place
        # Once a run has its cancellation, the Server holds back updates, and they are how the driver cancels a scope.
        # So in such a run each step ends by itself, and the driver leaves the scopes of its cleanup alone.
        # TODO(durable-workflow/server#2390): cancel those too once the Server gives these updates to a worker.
        self.run_cancelled, self.in_cleanup = self.chance(30), False
        self.driver_ends = 20 if self.run_cancelled else LONG

    def id(self) -> int:
        self.last += 1
        return self.last

    def chance(self, percent: int) -> bool:
        return self.random.randrange(100) < percent

    def steps(self, depth: int, least: int, most: int, cleanup: bool = False) -> list[dict]:
        return [step for _ in range(self.random.randint(least, most)) for step in self.step(depth, cleanup)]

    def step(self, depth: int, cleanup: bool) -> list[dict]:
        kind = self.random.choice([kind for kind in STEPS + (BLOCKS + SHAPES if depth else ()) if self.can(kind)])
        if kind in SHAPES:
            self.scopes += 1
            made = getattr(self, kind)(depth - 1, cleanup)
            self.scopes -= 1
            return made
        if kind == "scope":
            self.scopes += 1
            steps = self.steps(depth - 1, 1, 3, cleanup)
            self.scopes -= 1
            return [self.scope(steps, depth - 1)]
        if kind == "shield":
            scope = "scoped group" in self.cannot  # Go's shield is a scope.
            self.scopes, self.shields = self.scopes + scope, self.shields + 1
            steps = self.steps(depth - 1, 1, 2, cleanup)
            self.scopes, self.shields = self.scopes - scope, self.shields - 1
            return [{"op": "shield", "steps": steps}]
        if kind == "join":
            # A name that no step was kept under gives nothing to wait for.
            return [self.shielded({"op": "join", "keep": self.kept.pop(self.random.randrange(len(self.kept)))}, 25)] if self.kept else [self.activity()]
        if kind == "start":
            return [self.shielded(self.start(self.random.choice((self.activity, self.child, self.timer))()), 25)]
        # A cleanup waits for no signal, so that it ends in its time.
        return [self.timer() if cleanup and kind == "condition" else getattr(self, kind)()]

    def can(self, kind: str) -> bool:
        """Whether the SDK can write this here."""
        return not ("open step" in self.cannot and kind in ("start", "join", "left", "inner", "noted", "waited_again", "guarded")
                    or "scoped local" in self.cannot and kind == "local" and self.scopes
                    or "scoped group" in self.cannot and (kind == "stopped_group" or self.scopes and kind in ("group", "race")))

    def shielded(self, step: dict, percent: int) -> dict:
        return {"op": "shield", "steps": [step]} if self.chance(percent) else step

    def activity(self, member: bool = False, long: int = 0) -> dict:
        step = {"op": "activity", "id": self.id(), "ms": self.random.randrange(900)}
        if long:
            return step | {"ms": long * 1000, "heartbeat": 4}
        if self.chance(25):
            step |= self.fails()
        if self.chance(5):
            # Without a heartbeat the Server may give it to another worker.
            step |= {"ms": step["ms"] + 3000, "silent": True}
        elif self.chance(30):
            step["heartbeat"] = self.random.choice((4, 5))
        if not member:
            if policy := self.random.choice((None, None, "try_cancel", "wait_cancellation_completed", "wait_cancellation_completed", "abandon")):
                step |= {"on_cancel": policy} | ({"within": LONG} if policy == "abandon" else {})  # It needs an end of its own.
            if self.chance(33):
                step["finally"] = True
        return step

    def fails(self) -> dict:
        """How many attempts fail, and how many there are. The text of some errors has what JSON or PostgreSQL can't hold."""
        return {"fails": self.random.randint(1, 3), "attempts": 3} | self.odd()

    def odd(self) -> dict:
        return {"odd": self.random.choice(("half", "nul"))} if self.chance(50) else {}

    def local(self, member: bool = False) -> dict:
        """An activity that runs in the workflow's own worker."""
        step = {"op": "activity", "local": True, "id": self.id(), "ms": self.random.randrange(900)} | (self.fails() if self.chance(40) else {})
        if self.chance(30):
            step["heartbeat"] = self.random.choice((4, 5))
        if not member:
            if "local policy" not in self.cannot and (policy := self.random.choice((None, None, "try_cancel", "wait_cancellation_completed"))):
                step["on_cancel"] = policy
            if self.chance(33):
                step["finally"] = True
        return step

    def limits(self, program: list) -> None:
        """Some activities get a time limit, and end well before it, shortly before it, or after it. At last, because their times depend on it.
        Some local ones wait longer for their next attempt than their worker has the task of the run without asking for more time."""
        for step in every_activity(program):
            if step["ms"] < 900 and "fails" not in step and self.chance(25):
                limit = self.random.randint(1, 3)
                ms = self.random.choice((min(step["ms"], 500 * limit), 1000 * limit - 300, 1000 * limit + 3000))
                # One that runs too long has few attempts. Only one of a list gets another (durable-workflow/server#2412).
                step |= {"limit": limit, "ms": ms, "fails": 0, "attempts": 1 if step.get("local") else self.random.choice((1, 2))}
                # A heartbeat's time limit can't be longer.
                step.pop("heartbeat", None)
                if step.get("local") and self.chance(50):
                    step["silent"] = True  # So the Server may end it before the worker hears of it.
            elif step.get("local") and step.get("fails") and step["attempts"] > 1 and self.chance(20):
                step |= {"backoff": 12, "fails": 1}

    def child(self, member: bool = False, long: int = 0) -> dict:
        step = {"op": "child", "id": self.id(), "clean": [self.timer(1)] if self.chance(50) else []}
        ends = long or self.random.choice((0, 0, 1, 1, 3, 20))
        step["steps"] = [self.timer(ends)] if ends else []
        if not long and self.chance(15):
            step["steps"].append({"op": "fail", "id": step["id"]} | self.odd())
        if not member:
            policies = (None, None, "wait_cancellation_completed") if long else (None, None, "wait_cancellation_completed", "abandon")
            if policy := self.random.choice(policies):
                step["on_cancel"] = policy
            if policy := self.random.choice((None, None, "request_cancellation", "terminate")):
                step["on_close"] = policy
        return step

    def timer(self, seconds: int | None = None) -> dict:
        return {"op": "timer", "id": self.id(), "seconds": self.random.choice(DURATIONS) if seconds is None else seconds}

    def effect(self) -> dict:
        return {"op": "effect", "id": self.id()}

    def condition(self, _member: bool = False) -> dict:
        step = {"op": "condition", "id": self.id(), "signals": self.random.randint(0, 3)}  # With 0, it's true already.
        return step | ({"seconds": self.random.choice((-1 if "limit of 0" in self.cannot else 0, 0.5, 3, 3, 3))} if self.chance(50) else {})

    def members(self, count: int, policy: str | None = None) -> list[dict]:
        kinds = [self.activity, self.activity, self.child, lambda _member: self.timer(), self.condition]
        if self.scopes and "scoped child member" in self.cannot or policy and "child member with a policy" in self.cannot:
            kinds.remove(self.child)
        if "condition member" in self.cannot:
            kinds.remove(self.condition)
        if not self.cannot & ({"local member"} | ({"scoped local"} if self.scopes else set()) | ({"shielded local member"} if self.shields else set()) | ({"local member with a policy"} if policy else set())):
            kinds.append(self.local)
        return [self.random.choice(kinds)(True) for _ in range(count)]

    def group(self, policy: str | None = None) -> dict:
        policy = policy or self.random.choice((None, None, "cancel_remaining", "settle"))
        members = self.members(self.random.randint(2, 4), policy)
        for again in [member for member in members if member.get("local") and "fails" in member][1:]:
            # Two local activities of a list that both get another attempt. TODO(durable-workflow/server#2412): both once Server 3.86.0 is out.
            again["attempts"] = 1
        works = [member for member in members if member["op"] == "activity" and "local" not in member]
        if len(works) > 1 and works[0]["id"] % 3 == 0:
            # Two members fail, and the later one first. A third may end after that.
            works[0] |= {"ms": 800, "fails": 1, "attempts": 1}
            works[-1] |= {"ms": 10, "fails": 1, "attempts": 1}
        if "nested group" not in self.cannot and policy is None and self.chance(20):
            members.append({"op": "group", "id": self.id(), "members": self.members(2)})
        return {"op": "group", "id": self.id(), "members": members} | ({"policy": policy} if policy else {})

    def race(self) -> dict:
        kinds = self.random.choice(PAIRS).split()
        if self.scopes and "scoped child member" in self.cannot and {"child", "group"} & set(kinds):
            kinds = ["timer", "activity"]
        self.random.shuffle(kinds)
        make = {"timer": lambda _member: self.timer(self.random.randint(1, 2)), "activity": self.activity, "child": self.child, "condition": self.condition,
                "group": lambda _member: {"op": "group", "id": self.id(), "members": [self.child(True), self.child(True)]}}
        step = {"op": "race", "id": self.id(), "members": [make[kind](True) for kind in kinds]}
        for member in step["members"]:
            if "group" in kinds and member["op"] == "condition" and member.get("seconds", 1) <= 0:
                member["seconds"] = 3  # TODO(durable-workflow/server#2400): 0 here too once Server 3.85.0 is out.
        # `cancel` stops only a timer that lost.
        loser = self.random.choice(("leave", "cancel") if "open step" in self.cannot else ("leave", "await", "await", "cancel", "keep"))
        if "open step" not in self.cannot and self.chance(33):
            step["winner"] = True
        return step | ({"keep": self.name()} if loser == "keep" else {"loser": loser})

    def name(self) -> str:
        self.kept.append(f"k{self.id()}")
        return self.kept[-1]

    def start(self, step: dict) -> dict:
        if step["op"] == "timer":  # Python starts it in a race. TODO(durable-workflow/server#2400): 0 here too once Server 3.85.0 is out.
            step["seconds"] = max(1, step["seconds"])
        return {"op": "start", "step": step, "keep": self.name()}

    def scope(self, steps: list[dict], depth: int = 0, **more) -> dict:
        """A scope that only the driver cancels, and sometimes with a cleanup around it."""
        scope = {"op": "scope", "id": self.id(), "steps": steps} | more
        if self.chance(50):
            self.scopes += 1  # It can be in the scope itself.
            scope["clean"] = self.steps(0, 1, 3, True)
            self.scopes -= 1
            if self.chance(30):
                scope["within"] = True  # The cleanup is in the scope itself, in a shield.
            if self.chance(30):
                scope["wrap"] = True  # Another error carries the cancellation out of the scope.
        if self.chance(20) and depth:
            scope["shield"] = True
        if "outside" not in more and self.chance(35):
            self.cancel([scope["id"]])
        scope.pop("outside", None)
        return scope

    def cancel(self, targets: list, **more) -> None:
        """The driver cancels these, one after the other, some time after the first of them has opened."""
        if self.in_cleanup:
            return
        self.outside.append({"after": targets[0], "ms": self.random.randrange(2500), "cancel": targets} | ({"down": True} if self.chance(30) else {}) | more)

    def listed(self) -> dict:
        """A group in which a local activity runs for a while, and meanwhile others end and some fail."""
        def fails() -> dict:
            return self.random.choice((lambda: self.child(True) | {"clean": [], "steps": [{"op": "fail", "id": self.last}]},
                                       lambda: self.activity(True) | {"ms": self.random.randrange(600), "fails": 1, "attempts": 1},
                                       lambda: self.local(True) | {"ms": self.random.randrange(600), "fails": 1, "attempts": self.random.choice((1, 2, 3))}))()

        members = [self.local(True) | {"ms": self.random.randint(1000, 4000), "fails": 0, "attempts": self.random.choice((1, 3))}]
        if self.chance(25):
            # It runs longer than its time limit. A heartbeat's time limit can't be longer than that.
            members[0].pop("heartbeat", None)
            members[0] |= {"ms": 6000, "limit": 2, "attempts": 1}
            if self.chance(60):
                # The worker hears nothing of it by a heartbeat, so the Server may end it first. Another one still runs then.
                members[0]["silent"] = True
                members.append(self.local(True) | {"ms": 7000, "fails": 0, "attempts": 1})
        members += [fails()] if self.chance(70) else []
        members += [self.random.choice((lambda: self.timer(self.random.randint(1, 5)), lambda: self.child(True), lambda: self.activity(True)))() for _ in range(self.random.randint(1, 2))]
        self.random.shuffle(members)
        return {"op": "group", "id": self.id(), "members": members}

    # Shapes that chance alone hardly ever makes.

    def undo(self, depth: int, cleanup: bool) -> list[dict]:
        """The workflow cancels the scope that it's in, and goes on in a shield."""
        first, again = [self.activity()] if self.chance(50) else [], [{"op": "cancel"}] if self.more.randrange(100) < 40 else []
        return [self.scope([*first, {"op": "cancel"}, {"op": "shield", "steps": [*self.steps(depth, 1, 2, cleanup), *again]}, *self.steps(depth, 1, 2, cleanup)], outside=False)]

    def cut(self, _depth: int, _cleanup: bool) -> list[dict]:
        """A scope that is cancelled before its next step."""
        if "open step" not in self.cannot and self.chance(20):
            start = self.start(self.child(long=LONG))
            steps = [start, {"op": "cancel"}, {"op": "join", "keep": self.kept.pop()}]
            self.random.shuffle(steps)
            steps.sort(key=lambda step: step["op"] == "join")
        else:
            steps = [{"op": "cancel"}, getattr(self, self.random.choice([kind for kind in ("activity", "child", "group", "race") if self.can(kind)]))()]
        return [self.scope(steps, outside=False), *([self.activity()] if self.chance(50) else [])]

    def left(self, _depth: int, _cleanup: bool) -> list[dict]:
        """Steps still run when the workflow cancels their scope and leaves it."""
        steps = [self.start(self.random.choice((self.activity, self.child))(long=LONG)) for _ in range(self.random.randint(1, 2))]
        names = [step["keep"] for step in steps]
        if self.chance(50):
            steps.append(self.timer(1))
        scope = self.scope([*steps, {"op": "cancel"}], outside=False)
        # Their cancellation may still be on its way.
        self.kept = [name for name in self.kept if name not in names]
        return [scope, *(self.shielded({"op": "join", "keep": name}, 33) for name in names if self.chance(60))]

    def inner(self, _depth: int, _cleanup: bool) -> list[dict]:
        """The workflow awaits an open step in a scope inside the step's own one."""
        start = self.start(self.random.choice((self.activity, self.child))(long=self.driver_ends))
        self.kept.remove(start["keep"])
        inside = self.scope([{"op": "join", "keep": start["keep"]}], outside=False)
        outer = self.scope([start, inside, self.activity()], outside=False)
        self.cancel([inside["id"], outer["id"]] if self.chance(50) else [outer["id"]], after=inside["id"])
        return [outer]

    def noted(self, _depth: int, _cleanup: bool) -> list[dict]:
        """A side effect, and then the workflow waits for a step that has been open for a while."""
        start = self.start(self.random.choice((self.activity, self.child))(long=self.random.randint(3, 5)) | {"on_close": "terminate"})
        self.kept.remove(start["keep"])
        return [start, self.timer(1), self.effect(), self.shielded({"op": "join", "keep": start["keep"]}, 25)]

    def nested(self, depth: int, cleanup: bool) -> list[dict]:
        """Two scopes, one in the other, are cancelled from outside before a worker knows of either."""
        inside = self.scope([*self.steps(depth, 0, 1, cleanup), self.timer(self.driver_ends)], outside=False)
        outer = self.scope([*self.steps(depth, 0, 1, cleanup), inside, self.activity()], outside=False)
        targets = [outer["id"], inside["id"]]
        self.random.shuffle(targets)
        self.cancel(targets, after=inside["id"], down=self.chance(75))
        return [outer]

    def stopped_group(self, _depth: int, _cleanup: bool) -> list[dict]:
        """A group has failed while another member runs, and then its scope is cancelled."""
        fails = self.activity(member=True) | {"ms": 0, "fails": 1, "attempts": 1}
        others = [self.activity(True, long=LONG), self.timer(LONG)]
        if "scoped child member" not in self.cannot:
            others.append(self.child(True, long=LONG))
        group = {"op": "group", "id": self.id(), "members": [fails, self.random.choice(others)]}
        self.random.shuffle(group["members"])
        ends = [{"op": "cancel"}] + ([self.activity()] if self.chance(50) else [])
        return [self.scope([group, *([self.timer(1)] if self.chance(50) else []), *ends], outside=False)]

    def waited_again(self, _depth: int, _cleanup: bool) -> list[dict]:
        """A condition loses its race, and the workflow waits for it again. Its first time limit passes before that, after it, or while the workflow's code runs."""
        limit = 2  # Several blocks can follow each other in one worker, and its leases last 10 seconds.
        lost = {"op": "condition", "id": self.id(), "signals": self.random.choice((3, 99)), "seconds": limit}
        race = {"op": "race", "id": self.id(), "members": [lost, self.timer(1)], "keep": self.name()}
        between = self.random.choice(([], [self.timer(limit)], [{"op": "block", "id": self.id(), "ms": limit * 1000}]))
        join = {"op": "join", "keep": self.kept.pop()}
        if self.chance(50):
            return [race, *between, join]
        # Its scope may be cancelled meanwhile, and then the cleanup waits for it once more.
        scope = self.scope([race, *between, join | {"again": True}], outside=False)
        self.cancel([scope["id"]])
        return [scope | {"clean": [join, *scope.get("clean", [])]}]

    def guarded(self, _depth: int, _cleanup: bool) -> list[dict]:
        """A cleanup in a shielded scope of its own, and not in a shield. It waits for a step from outside, or for the loser of a race."""
        slow = self.activity(True, long=self.random.randint(2, 4))
        if self.chance(50):
            begin = self.start(slow)
        else:
            begin = {"op": "race", "id": self.id(), "members": [self.timer(1), slow], "keep": self.name()}
        self.kept.remove(begin["keep"])
        place, cancelled = self.random.choice(("run", "outer", "scope")), self.random.choice(("itself", "scope", "outer"))
        return guarded(self.id, begin, place, cancelled, self.chance(40), self.driver_ends, self.cancel, [self.activity()])


def guarded(number, begin: dict, place: str, cancelled: str, within: bool, ends: int, cancel, more: list[dict]) -> list[dict]:
    """`begin` starts in the `run`, in an `outer` scope or in the `scope` with the cleanup. One of these scopes is cancelled."""
    guard = {"op": "scope", "id": number(), "shield": True, "steps": [{"op": "join", "keep": begin["keep"]}, *more]}
    stop = [{"op": "cancel"}] if cancelled == "itself" else []
    scope = {"op": "scope", "id": number(), "steps": [*([begin] if place == "scope" else []), *stop, {"op": "timer", "id": number(), "seconds": ends}], "clean": [guard], "bare": True} | ({"within": True} if within else {})
    outer = {"op": "scope", "id": number(), "steps": [*([begin] if place == "outer" else []), scope, {"op": "activity", "id": number(), "ms": 50}]}
    if not stop:
        cancel([(scope if cancelled == "scope" else outer)["id"]], after=scope["id"])
    return [*([begin] if place == "run" else []), outer]


def named(sdk: str) -> list[dict]:
    """Small programs around faults that random ones have found: a cleanup in which something still runs, and ends later."""
    def act(number: int, ms: int) -> dict:
        return {"op": "activity", "id": number, "ms": ms}

    def timer(number: int, seconds: int) -> dict:
        return {"op": "timer", "id": number, "seconds": seconds}

    def child(number: int, seconds: int) -> dict:
        return {"op": "child", "id": number, "clean": [], "steps": [timer(number + 1, seconds)]}

    # What wins or ends first, and what ends about a second later.
    late = {"timer": (act(51, 0), timer(52, 1)), "activity": (timer(51, 1), act(52, 2000)), "child": (act(51, 0), child(52, 1)),
            "condition": (act(51, 0), {"op": "condition", "id": 52, "signals": 1}), "short": (act(51, 0), {"op": "condition", "id": 52, "signals": 99, "seconds": 1})}
    # The Server takes only some pairs in a race, and an activity only against a timer.
    races = late | {"child": (timer(51, 1), child(52, 2)), "condition": (timer(51, 1), {"op": "condition", "id": 52, "signals": 1}),
                    "short": (timer(51, 1), {"op": "condition", "id": 52, "signals": 99, "seconds": 2})}
    # Here the cleanup awaits the loser, which is still open then.
    losers = {"timer": (act(51, 0), timer(52, 6)), "activity": (timer(51, 1), act(52, 6000)), "child": (timer(51, 1), child(52, 6)), "short": (timer(51, 1), {"op": "condition", "id": 52, "signals": 99, "seconds": 7})}
    made = []
    for place in ("around",) if "scoped group" in CANNOT[sdk] else ("around", "within", "inner"):
        for cancelled in ("scope", "run"):
            for kind, members in late.items():
                steps = {form: [{"op": "race", "id": 50, "loser": loser, "members": list(pairs.get(kind, ()))}] for form, loser, pairs in (("race", "leave", races), ("await", "await", losers))}
                for policy in ("", "settle", "cancel_remaining"):
                    steps[f"group{policy and '_' + policy}"] = [{"op": "group", "id": 50, "members": list(members)} | ({"policy": policy} if policy else {})]
                for form, first in steps.items():
                    if form == "await" and (kind == "condition" or "open step" in CANNOT[sdk]) or form.startswith("group") and kind in ("condition", "short") and "condition member" in CANNOT[sdk] \
                            or form.startswith("group_") and kind == "child" and "child member with a policy" in CANNOT[sdk]:
                        continue
                    # The steps after it still run when the late one has ended. After the scope the run gets a cancellation that waited.
                    clean = [*first, act(60, 2000), act(61, 0)]
                    scope = {"op": "scope", "id": 2, "steps": [act(3, 0), timer(4, LONG)], "clean": clean} | ({"within": True} if place == "within" else {})
                    if place == "inner":
                        scope = {"op": "scope", "id": 1, "steps": [scope]}
                    made.append({"id": f"{place}.{cancelled}.{form}.{kind}", "steps": [scope, act(70, 0)], "clean": [], "outside": [{"after": 2, "ms": 500, "cancel": ["run" if cancelled == "run" else scope["id"]]}]}
                                | ({"awaits": {"step": 52, "race": 50}} if form == "await" else {}))
    return made + ([] if "open step" in CANNOT[sdk] else [*elsewhere(), *noted(), *guards()]) + crossed(sdk) + told() + nothing(sdk) + unbegun(sdk) + updated(sdk) + answered(sdk) + refused(sdk) + retried(sdk) + short(sdk) + gone(sdk) + second() + sessions() + flags(sdk) + away(sdk) + slow(sdk) + clocks(sdk)


def elsewhere() -> list[dict]:
    """The workflow awaits a step of an outer scope, or of the run, in an inner scope, and only that one is cancelled."""
    kinds = {"activity": lambda ends: {"op": "activity", "id": 5, "ms": ends * 1000, "heartbeat": 4}, "timer": lambda ends: {"op": "timer", "id": 5, "seconds": ends},
             "child": lambda ends: {"op": "child", "id": 5, "clean": [], "on_close": "terminate", "steps": [{"op": "timer", "id": 6, "seconds": ends}]}}
    made = []
    for kind, step in kinds.items():
        for place in ("run", "outer"):
            for when in ("itself", "outside", "ended"):
                join = {"op": "join", "keep": "k"}
                cancel = [] if when == "outside" else [{"op": "cancel"}]
                first = [{"op": "activity", "id": 9, "ms": 2500}] if when == "ended" else []
                inside = {"op": "scope", "id": 2, "steps": [*first, *cancel, join | {"again": True}], "clean": [{"op": "activity", "id": 21, "ms": 20}]}
                steps = [{"op": "start", "step": step(1 if when == "ended" else 7), "keep": "k"}, inside, {"op": "activity", "id": 30, "ms": 20}, join]
                made.append({"id": f"elsewhere.{place}.{kind}.{when}", "steps": [{"op": "scope", "id": 1, "steps": steps}] if place == "outer" else steps, "clean": [],
                             "outside": [{"after": 2, "ms": 1000, "cancel": [2]}] if when == "outside" else []})
    return made


def unbegun(sdk: str) -> list[dict]:
    """A race is decided as it begins, by a condition that's true already, so its other member never starts. Its scope or the run is cancelled, and that reaches the workflow at another step.
    `through`: in place of such a member, a new step through the scope that the workflow has kept.

    Then the workflow awaits this member: in the same task (`same`), after one more step (`later`, `shielded`), in a shield (`guard`), or still in the scope (`inside`, `held`). No command may come of it.

    In Go, where a scope can't have a race, the workflow only prepares the step there (`prepared`).

    `left`: the workflow has left the scope, and the cancellation reaches it at a child that it started there without waiting.
    `underway`: a child or an activity there still takes some seconds to stop, so the cancellation is prepared and can't arrive yet. Meanwhile a timer wakes the workflow, and it awaits the member that never began, or another open step of the scope (`other`)."""
    def act(number: int, ms: int = 50) -> dict:
        return {"op": "activity", "id": number, "ms": ms}

    made, join = [], {"op": "join", "keep": "k"}
    kinds = {"activity": act(6, 300), "timer": {"op": "timer", "id": 6, "seconds": 1}, "child": {"op": "child", "id": 6, "clean": [], "steps": [act(7)]}}
    if "activity beside a condition" in CANNOT[sdk]:
        del kinds["activity"]
    for kind, member in kinds.items():
        race = {"op": "race", "id": 4, "loser": "leave", "keep": "k", "members": [{"op": "condition", "id": 5, "signals": 0}, member]}
        prepared = {"op": "prepare", "step": member, "keep": "k"}
        ends = {"same": [join], "later": [act(8), join], "shielded": [{"op": "shield", "steps": [act(8)]}, join], "guard": [{"op": "shield", "steps": [join]}]}
        for form, begin in (("race", race), *([("prepared", prepared)] if "scoped group" in CANNOT[sdk] else [])):
            for when, after in ends.items():
                if form == "prepared" or "scoped group" not in CANNOT[sdk]:
                    made.append({"id": f"unbegun.{form}.{kind}.{when}.scope", "steps": [{"op": "scope", "id": 1, "steps": [begin, {"op": "cancel"}, act(3)], "clean": []}, *after, act(9)], "clean": [], "outside": []})
                    made.append({"id": f"unbegun.{form}.{kind}.{when}.outside", "steps": [{"op": "scope", "id": 1, "steps": [begin, act(3, 9000) | {"heartbeat": 4}], "clean": []}, *after, act(9)], "clean": [], "outside": [{"after": 1, "ms": 1500, "cancel": [1]}]})
                    made.append({"id": f"unbegun.{form}.{kind}.{when}.around", "steps": [{"op": "scope", "id": 1, "steps": [begin, act(3, 9000) | {"heartbeat": 4}], "clean": []}], "clean": [*after, act(9)], "outside": [{"after": 1, "ms": 1500, "cancel": ["run"]}]})
                made.append({"id": f"unbegun.{form}.{kind}.{when}.run", "steps": [begin, act(3, 9000) | {"heartbeat": 4}], "clean": [*after, act(9)], "outside": [{"ms": 1500, "cancel": ["run"]}]})
            if form == "prepared" or "scoped group" not in CANNOT[sdk]:
                for when, last in (("inside", {"op": "caught", "steps": [join]}), ("held", {"op": "shield", "steps": [join]})):
                    made.append({"id": f"unbegun.{form}.{kind}.{when}", "steps": [{"op": "scope", "id": 1, "steps": [begin, {"op": "cancel"}, {"op": "caught", "steps": [act(3)]}, last], "clean": []}, act(9)], "clean": [], "outside": []})
    through = [{"op": "through", "id": 1, "step": one} for one in (act(6, 300), {"op": "timer", "id": 7, "seconds": 1})]
    if "kept scope" not in CANNOT[sdk]:
        made.append({"id": "unbegun.through.scope", "steps": [{"op": "scope", "id": 1, "steps": [{"op": "cancel"}, act(3)], "clean": []}, *through, act(9)], "clean": [], "outside": []})
        made.append({"id": "unbegun.through.outside", "steps": [{"op": "scope", "id": 1, "steps": [act(3, 9000) | {"heartbeat": 4}], "clean": []}, *through, act(9)], "clean": [], "outside": [{"after": 1, "ms": 1500, "cancel": [1]}]})
        made.append({"id": "unbegun.through.around", "steps": [{"op": "scope", "id": 1, "steps": [act(3, 9000) | {"heartbeat": 4}], "clean": []}], "clean": [*through, act(9)], "outside": [{"after": 1, "ms": 1500, "cancel": ["run"]}]})
    if "open step" in CANNOT[sdk]:
        return made
    last = [join | {"again": True}, join, act(9)]
    kinds |= {"condition": {"op": "condition", "id": 6, "signals": 99, "seconds": 1}, "group": {"op": "group", "id": 6, "members": [{"op": "child", "id": number, "clean": [], "steps": [act(number + 1)]} for number in (12, 14)]}}
    if "activity beside a condition" in CANNOT[sdk]:  # Two conditions are refused there as well.
        del kinds["condition"]
    for kind, member in kinds.items():
        race = {"op": "race", "id": 4, "loser": "leave", "keep": "k", "members": [{"op": "condition", "id": 5, "signals": 0}, member]}
        for policy in ("try_cancel", "wait_cancellation_completed"):
            begin = {"op": "start", "keep": "c", "step": {"op": "child", "id": 20, "on_cancel": policy, "steps": [{"op": "timer", "id": 21, "seconds": LONG}], "clean": [{"op": "timer", "id": 22, "seconds": 1}]}}
            wait, cancel = {"op": "join", "keep": "c"}, {"op": "cancel"}
            forms = {"await": ([race, begin, cancel], [wait, *last]), "shield": ([race, cancel, {"op": "shield", "steps": [begin]}], [wait, *last]),
                     "scope": ([race, begin, cancel], [wait, {"op": "scope", "id": 2, "steps": last, "clean": []}])}
            for form, (steps, after) in forms.items():
                made.append({"id": f"unbegun.left.{kind}.{policy}.{form}", "steps": [{"op": "scope", "id": 1, "steps": steps, "clean": []}, *after], "clean": [], "outside": []})
    stops = {"child": {"op": "child", "id": 20, "steps": [{"op": "timer", "id": 21, "seconds": LONG}], "clean": [{"op": "timer", "id": 22, "seconds": 7}]}, "activity": act(20, 10000) | {"silent": True}}
    for stopping, step in stops.items():
        begin = {"op": "start", "keep": "c", "step": step | {"on_cancel": "wait_cancellation_completed"}}
        if "kept scope" not in CANNOT[sdk]:
            made.append({"id": f"unbegun.underway.{stopping}.through", "steps": [{"op": "scope", "id": 1, "steps": [begin, {"op": "cancel"}], "clean": []}, {"op": "timer", "id": 10, "seconds": 3}, *through, act(9), {"op": "join", "keep": "c"}], "clean": [], "outside": []})
        for kind, member in {**kinds, "other": None}.items():
            first = {"op": "start", "keep": "k", "step": act(6, 20000) | {"heartbeat": 4}} if member is None else {"op": "race", "id": 4, "loser": "leave", "keep": "k", "members": [{"op": "condition", "id": 5, "signals": 0}, member]}
            made.append({"id": f"unbegun.underway.{stopping}.{kind}", "steps": [{"op": "scope", "id": 1, "steps": [begin, first, {"op": "cancel"}], "clean": []}, {"op": "timer", "id": 10, "seconds": 3}, *last, {"op": "join", "keep": "c"}], "clean": [], "outside": []})
            if kind in ("timer", "other"):  # The run ends with that await.
                made.append({"id": f"unbegun.underway.{stopping}.{kind}.last", "steps": [{"op": "scope", "id": 1, "steps": [begin, first, {"op": "cancel"}], "clean": []}, {"op": "timer", "id": 10, "seconds": 3}, join], "clean": [], "outside": []})
    return made


def noted() -> list[dict]:
    """A side effect, and then the workflow waits for a step that has been open for a while. A signal and an update come meanwhile."""
    opens = {"activity": {"op": "activity", "id": 5, "ms": 5000, "heartbeat": 4}, "timer": {"op": "timer", "id": 5, "seconds": 5},
             "child": {"op": "child", "id": 5, "clean": [], "steps": [{"op": "timer", "id": 6, "seconds": 5}]}}
    return [{"id": f"noted.{kind}", "clean": [], "outside": [{"ms": 3500, "cancel": ["nothing"]}],
             "steps": [{"op": "start", "step": step, "keep": "k"}, {"op": "timer", "id": 7, "seconds": 1}, {"op": "effect", "id": 8}, {"op": "join", "keep": "k"}, {"op": "effect", "id": 9}]} for kind, step in opens.items()]


def guards() -> list[dict]:
    """A cleanup in a shielded scope waits for a step from outside, or for the loser of a race. Meanwhile the scope holds back what is cancelled around it.

    If a cancellation had reached the workflow before, and the step was open in the scope that was cancelled or in the run, it gives that cancellation again.
    Otherwise it gives its own end. If the shielded scope itself is cancelled, it gets that at once, and what it held back comes after it."""
    made = []
    for form in ("step", "loser"):
        slow = {"op": "activity", "id": 51, "ms": 8000, "heartbeat": 4}
        begin = {"op": "start", "step": slow, "keep": "k"} if form == "step" else {"op": "race", "id": 50, "members": [{"op": "timer", "id": 52, "seconds": 1}, slow], "keep": "k"}
        more, last = {"op": "activity", "id": 53, "ms": 50}, {"op": "activity", "id": 60, "ms": 0}
        for place in ("run", "outer", "scope"):
            for cancelled in ("itself", "scope", "outer", "run"):
                for within in (False, True):
                    outside: list[dict] = []
                    steps = guarded(iter(range(1, 50)).__next__, begin, place, cancelled, within, LONG,
                                    lambda targets, after: outside.append({"after": after, "ms": 2000, "cancel": ["run"] if cancelled == "run" else targets}), [more])  # noqa: B023
                    # The cancellation of the run reaches the workflow in the outer scope first, and as the run's own only after it.
                    again = place == "scope" or place == "outer" and cancelled in ("outer", "run")
                    made.append({"id": f"guarded.{form}.{place}.{cancelled}.{'within' if within else 'around'}", "steps": [*steps, last], "clean": [], "outside": outside,
                                 "awaits": {"step": 51, "scope": 1, "gives": "cancelled" if again else "did 51"}})
        # Nothing, the outer scope (4) or the run is cancelled after the cleanup has begun, and then the shielded scope.
        # Once the run is cancelled, the Server holds updates back (server#2390), so there the scope cancels itself.
        for held, targets in (("alone", None), ("outer", [4]), ("run", ["run"])):
            steps = guarded(iter(range(1, 50)).__next__, begin, "run", "itself", False, LONG, None, [more])
            outside = [{"after": 1, "ms": 1000, "cancel": targets}] if targets else []
            if held == "run":
                steps[-1]["steps"][0]["clean"][0]["steps"][:0] = [{"op": "activity", "id": 56, "ms": 2500}, {"op": "cancel"}]
            else:
                outside.append({"after": 1, "ms": 2500, "cancel": [1]})
            made.append({"id": f"guarded.{form}.shield.{held}", "steps": [*steps, last], "clean": [], "outside": outside, "awaits": {"step": 51, "scope": 1, "gives": "cancelled", "own": True}})
        # The step's own scope, or the run, is cancelled while the workflow is in the shielded scope. That awaits the step at once or a little later.
        for name, target in (("outer", 2), ("run", "run")):
            for later in (False, True):
                guard = {"op": "scope", "id": 1, "shield": True, "steps": [*([{"op": "activity", "id": 56, "ms": 2500}] if later else []), {"op": "join", "keep": "k"}, more]}
                made.append({"id": f"guarded.{form}.held.{name}{'.later' if later else ''}", "steps": [{"op": "scope", "id": 2, "steps": [begin, guard, {"op": "timer", "id": 55, "seconds": LONG}]}, last], "clean": [],
                             "outside": [{"after": 1, "ms": 800, "cancel": [target]}], "awaits": {"step": 51, "scope": 1, "gives": "did 51"}})
        guard = {"op": "scope", "id": 1, "shield": True, "steps": [{"op": "join", "keep": "k"}, more]}
        made.append({"id": f"guarded.{form}.run.before", "steps": [begin, {"op": "scope", "id": 2, "steps": [{"op": "activity", "id": 54, "ms": 0}]}, {"op": "timer", "id": 55, "seconds": LONG}, last],
                     "clean": [guard], "outside": [{"after": 2, "ms": 2000, "cancel": ["run"]}], "awaits": {"step": 51, "scope": 1, "gives": "cancelled"}})
    return made


def told() -> list[dict]:
    """An update arrives while a shield holds the cancellation of its scope back. The event of the update names the step that comes after the shield."""
    steps = {"activity": {"op": "activity", "id": 6, "ms": 50}, "timer": {"op": "timer", "id": 6, "seconds": 1}, "child": {"op": "child", "id": 6, "clean": [], "steps": []}}
    shield = {"op": "shield", "steps": [{"op": "condition", "id": 5, "signals": 2}]}
    return [{"id": f"told.{kind}", "clean": [], "outside": [{"after": 1, "ms": 1500, "cancel": ["nothing"]}],
             "steps": [{"op": "scope", "id": 1, "steps": [{"op": "cancel"}, shield, step], "clean": [{"op": "activity", "id": 21, "ms": 20}]}]} for kind, step in steps.items()]


def nothing(sdk: str) -> list[dict]:
    """Calls that leave nothing in history. So the next step in history belongs to a later call.

    `group`, `local`: a scope or the run is cancelled before a step with a local activity begins. The cleanup goes on with a group that has a policy.
    `again`: the workflow cancels a scope a second time, and right after it another one, which is open already or new."""
    def act(number: int, **more) -> dict:
        return {"op": "activity", "id": number, "ms": 300} | more

    cannot, timer, made = CANNOT[sdk], {"op": "timer", "id": 6, "seconds": 1}, []
    for place in ("scope", "run"):
        late = [] if place == "scope" else [{"ms": 1000, "cancel": ["run"]}]
        alone = place == "scope" and "scoped local" in cannot
        beside = act(5, local=True) if not alone and "local member" not in cannot else act(5)
        first = {} if place == "scope" and "scoped group" in cannot else {"group": {"op": "group", "id": 4, "members": [beside, timer]}}
        for kind, step in (first | ({} if alone else {"local": act(5, local=True)})).items():
            for policy in ("",) if "scoped group" in cannot else ("settle", "cancel_remaining"):
                clean = [*([{"op": "group", "id": 20, "policy": policy, "members": [act(21), act(22)]}] if policy else []), act(23)]
                steps = [{"op": "scope", "id": 2, "steps": [{"op": "cancel"}, step], "clean": clean}, act(7)] if place == "scope" else [{"op": "shield", "steps": [{"op": "timer", "id": 3, "seconds": 3}]}, step]
                made.append({"id": f"nothing.{kind}.{place}{policy and '.' + policy}", "steps": steps, "clean": [] if place == "scope" else clean, "outside": late})
        for when, between in (("later", [act(5)]), ("once", [])):
            for after, other in (("alone", []), ("both", [{"op": "cancel", "id": 1}]), ("open", [{"op": "scope", "id": 3, "steps": [{"op": "cancel", "id": 2}, {"op": "cancel"}, act(11)], "clean": [act(24)]}])):
                again = [{"op": "cancel", "id": 2}, *between, {"op": "cancel", "id": 2}, *other, act(8)]
                shield = {"op": "shield", "steps": [{"op": "timer", "id": 12, "seconds": 3}, *again]}
                inner = {"op": "scope", "id": 2, "steps": [*([{"op": "cancel"}] if place == "scope" else []), shield, act(9)], "clean": [act(21)]}
                made.append({"id": f"nothing.again.{when}.{after}.{place}", "steps": [{"op": "scope", "id": 1, "steps": [inner, act(10)], "clean": [act(22)]}, act(7)], "clean": [act(23)], "outside": late})
                # The cancellation has reached the workflow in the scope, and its cleanup asks for it again.
                inner = {"op": "scope", "id": 2, "steps": [*([{"op": "cancel"}] if place == "scope" else []), {"op": "timer", "id": 12, "seconds": LONG}], "clean": again, "within": True}
                made.append({"id": f"nothing.again.{when}.{after}.{place}.cleanup", "steps": [{"op": "scope", "id": 1, "steps": [inner, act(10)], "clean": [act(22)]}, act(7)], "clean": [act(23)], "outside": late})
    return made + late_calls(sdk) + counted(sdk)


def counted(sdk: str) -> list[dict]:
    """A cancellation arrives at a race or a group, which takes as many numbers as it has members. Before the next step, the worker records what the task has so far, and has to name the next free number.

    `update`, `true`: that's the answer of the update that woke the workflow, or the end of its wait. `begun`: the members run already when the cancellation arrives.
    `local`, `opens`: the next step is a local activity, or a scope."""
    def act(number: int, ms: int = 300, **more) -> dict:
        return {"op": "activity", "id": number, "ms": ms} | more

    def group(number: int, *members: dict) -> dict:
        return {"op": "group", "id": number, "members": list(members)}

    def child(number: int, ms: int) -> dict:
        return {"op": "child", "id": number, "clean": [], "steps": [act(number + 1, ms)]}

    def calls(ms: int) -> dict[str, dict]:
        first, second, third, timer = act(11, ms), act(12, ms), act(13, ms), {"op": "timer", "id": 10, "seconds": ms // 1000 + 1}
        race = {"op": "race", "id": 9, "loser": "leave"}
        # A list in a race takes only children.
        return {"step": first, "group.two": group(9, first, second), "group.three": group(9, first, second, third), "race.two": race | {"members": [first, timer]}, "race.three": race | {"members": [group(8, child(11, ms), child(13, ms)), timer]}} | (
            {} if "nested group" in CANNOT[sdk] else {"group.nested": group(9, first, group(7, second, third))})

    # The Server admits the one with a policy, and the other one runs with the task.
    local, made = [act(20, local=True) | ({} if "local policy" in CANNOT[sdk] else {"on_cancel": "try_cancel"}), act(21), act(22, local=True), act(23)], []
    opens = [{"op": "scope", "id": 24, "steps": [act(25)], "clean": []}, *local]
    waits = {"update": ({"op": "condition", "id": 5, "signals": 0, "notes": 1}, {"cancel": ["nothing"]}), "true": ({"op": "condition", "id": 5, "signals": 1}, {"cancel": [], "sends": ["go"]})}
    for name in calls(0):
        scoped = name == "step" or "scoped group" not in CANNOT[sdk] and not ("scoped child member" in CANNOT[sdk] and name == "race.three")
        for then, after in (("local", local), ("opens", opens)):
            for wakes, (wait, sent) in waits.items():
                if scoped:
                    made.append({"id": f"counted.{name}.{wakes}.{then}.scope", "steps": [{"op": "scope", "id": 1, "steps": [act(2), {"op": "cancel"}, {"op": "shield", "steps": [wait]}, calls(300)[name]], "clean": []}, *after], "clean": [], "outside": [{"after": 1, "ms": 2500} | sent]})
                # The message comes first, while a task is busy. After the run's cancellation, the Server would hold it back (durable-workflow/server#2390).
                busy = [{"op": "timer", "id": 3, "seconds": 1}, {"op": "block", "id": 4, "ms": 2500}]
                made.append({"id": f"counted.{name}.{wakes}.{then}.run", "steps": [{"op": "shield", "steps": [*busy, wait]}, calls(300)[name]], "clean": after, "outside": [{"ms": 2000} | sent, {"ms": 2600, "cancel": ["run"]}]})
            if scoped:
                made.append({"id": f"counted.{name}.begun.{then}.scope", "steps": [{"op": "scope", "id": 1, "steps": [act(2), calls(4000)[name]], "clean": []}, *after], "clean": [], "outside": [{"after": 1, "ms": 2000, "cancel": [1]}]})
            made.append({"id": f"counted.{name}.begun.{then}.run", "steps": [act(2), calls(4000)[name]], "clean": after, "outside": [{"ms": 2500, "cancel": ["run"]}]})
    return made


def renumbered(step: dict) -> dict:
    """The same step, with other numbers for its activities."""
    return step | {key: [renumbered(one) for one in step[key]] for key in ("steps", "members") if key in step} | ({"id": step["id"] + 20} if step["op"] == "activity" else {})


def late_calls(sdk: str) -> list[dict]:
    """In a cancelled scope or run, the workflow makes a call without a shield, and nothing of it is in history. The next call, outside, is the same one or much like it."""
    def act(number: int, **more) -> dict:
        return {"op": "activity", "id": number, "ms": 300} | more

    cannot, timer, made = CANNOT[sdk], {"op": "timer", "id": 42, "seconds": 1}, []
    group = {"op": "group", "id": 40, "members": [act(41), act(43)]}
    race = {"op": "race", "id": 40, "loser": "leave", "members": [timer, {"op": "condition", "id": 41, "signals": 0}]}
    limit = {"op": "condition", "id": 41, "signals": 99, "seconds": 1}
    inner = {"op": "scope", "id": 3, "steps": [act(41), act(43)], "clean": []}
    same = {"activity": act(41), "timer": timer, "child": {"op": "child", "id": 41, "clean": [], "steps": [act(42)]}, "local": act(41, local=True), "condition": limit, "race": race, "group": group}
    calls = {kind: (step, step) for kind, step in same.items()} | {"policy": (group, group | {"policy": "cancel_remaining"}), "settle": (group, group | {"policy": "settle"}), "failed": (group, {"op": "group", "id": 40, "policy": "cancel_remaining", "members": [act(41, fails=1, attempts=1), act(43, ms=5000, heartbeat=4)]}),
                                                                   "reversed": (race | {"members": race["members"][::-1]},) * 2, "scope": (inner, inner), "shield": (inner, inner | {"shield": True}),
                                                                   "other": (act(41), group), "timer.activity": (timer, act(41)), "activity.timer": (act(41), timer)}
    if "signal" not in cannot:
        # Here the signal has a wait of its own in history.
        one = {"op": "signal", "id": 41, "name": "one"}
        both = {"op": "race", "id": 40, "loser": "leave", "members": [{"op": "signal", "id": 42, "name": "two"}, one]}
        calls |= {"signal": (one, one), "signals": (both, both), "signal.early": (one, one)}
    for name, (first, then) in calls.items():
        # The signal comes while the workflow waits for it, or before, while it waits for an activity.
        after = [*([act(52, ms=4000)] if name == "signal.early" else []), then, act(50), act(51)]
        sends = [{"ms": 5000, "cancel": [], "sends": ["one"]}] if name.startswith("signal") else []
        if not ("scoped group" in cannot and first["op"] in ("group", "race") or name == "local" and "scoped local" in cannot):
            made.append({"id": f"nothing.late.{name}.scope", "steps": [{"op": "scope", "id": 2, "steps": [{"op": "cancel"}, {"op": "caught", "steps": [act(30)]}, first if first["op"] == "scope" else {"op": "caught", "steps": [first]}], "clean": []}, *after], "clean": [], "outside": sends})
        # The run gives its cancellation only once. So it arrives at this call, which may begin, and then the next one is another activity.
        first = renumbered(first)
        made.append({"id": f"nothing.late.{name}.run", "steps": [{"op": "shield", "steps": [{"op": "timer", "id": 30, "seconds": 3}]}, first], "clean": after, "outside": [{"ms": 1000, "cancel": ["run"]}, *([{"ms": 7000, "cancel": [], "sends": ["one"]}] if sends else [])]})
    return made


def updated(sdk: str) -> list[dict]:
    """One or two updates arrive while the workflow waits. Their events name the workflow's next step, of which history has nothing yet."""
    def act(number: int, ms: int = 50, **more) -> dict:
        return {"op": "activity", "id": number, "ms": ms} | more

    timer = {"op": "timer", "id": 7, "seconds": 1}
    forms = {"activity": act(5), "local": act(5, local=True), "timer": timer, "child": {"op": "child", "id": 5, "clean": [], "steps": []}, "condition": {"op": "condition", "id": 5, "signals": 99, "seconds": 1},
             "effect": {"op": "effect", "id": 5}, "scope": {"op": "scope", "id": 4, "steps": [act(5)]}, "race": {"op": "race", "id": 4, "loser": "leave", "members": [timer, act(5, 2500)]},
             "group": {"op": "group", "id": 4, "members": [act(5), act(6)]}}
    if "local member" not in CANNOT[sdk]:
        forms |= {"locals": {"op": "group", "id": 4, "members": [act(5, local=True), act(6, local=True)]}, "mixed": {"op": "group", "id": 4, "members": [act(5, local=True), timer]}}
    # The run is cancelled while the local activity runs in the shield.
    forms["shielded"] = act(5, 3000, local=True)
    wait, made = {"op": "timer", "id": 1, "seconds": 3}, []
    for form, step in forms.items():
        for count, name in enumerate(("never", "once", "twice")):
            outside = [{"ms": 1000 + 500 * number, "cancel": ["nothing"]} for number in range(count)]
            steps = [{"op": "shield", "steps": [wait, step]}] if form == "shielded" else [wait, step]
            made.append({"id": f"updated.{form}.{name}", "steps": [*steps, act(9)], "clean": [], "outside": outside + ([{"ms": 4500, "cancel": ["run"]}] if form == "shielded" else [])})
    return made


def answered(sdk: str) -> list[dict]:
    """Two updates arrive while a task is busy, and maybe the run's cancellation, which a shield holds back. The next task then calls a local activity.

    If a step ended first, the answers stand behind the activity's call in that task. If they end the wait, they stand before it. A cancellation takes the activity's place.
    The updates come first: later, the Server would hold them back (durable-workflow/server#2390)."""
    local, timer = {"op": "activity", "local": True, "id": 5, "ms": 300}, {"op": "timer", "id": 1, "seconds": 1}
    forms = {"alone": local} | ({} if "local member" in CANNOT[sdk] else {"group": {"op": "group", "id": 4, "members": [local, {"op": "timer", "id": 6, "seconds": 1}]}})
    block = {"op": "block", "id": 3, "ms": 2500}
    waits = {"updates": [timer, block, {"op": "condition", "id": 7, "signals": 0, "notes": 2}], "local": [timer, local | {"id": 8, "ms": 2500}]} | ({} if "open step" in CANNOT[sdk] else {
        "step": [{"op": "start", "step": {"op": "activity", "id": 8, "ms": 2000}, "keep": "k"}, timer, block, {"op": "join", "keep": "k"}]})
    made, clean, notes = [], [{"op": "activity", "id": 11, "ms": 50}], ["nothing"] * 2
    for form, step in forms.items():
        for wait, before in waits.items():
            steps, name = [{"op": "shield", "steps": before}, step, {"op": "activity", "id": 9, "ms": 50}], f"answered.{form}.{wait}"
            made += [{"id": name + end, "steps": steps, "clean": clean, "outside": [{"ms": 2400, "cancel": notes + cancel}]} for end, cancel in (("", []), (".run", ["run"]))]
            if "scoped local" not in CANNOT[sdk] and not (form == "group" and "scoped group" in CANNOT[sdk]):
                made.append({"id": f"{name}.scope", "steps": [{"op": "scope", "id": 2, "steps": [{"op": "cancel"}, *steps], "clean": clean}], "clean": [], "outside": [{"ms": 2400, "cancel": notes}]})
    return made


def refused(sdk: str) -> list[dict]:
    """A local activity in a group with a failure policy, also in a group inside of it. The Server doesn't take that, so the SDK refuses the call, and the run waits for other code. Rust can't write it."""
    local, timer = {"op": "activity", "local": True, "id": 5, "ms": 50}, {"op": "timer", "id": 6, "seconds": 1}
    forms = {} if sdk == "rust" else {"policy": [local, timer]} | ({} if "nested group" in CANNOT[sdk] else {"nested": [{"op": "group", "id": 7, "members": [local, timer]}, {"op": "timer", "id": 8, "seconds": 1}]})
    policies = ("propagate", "cancel_remaining") if sdk == "typescript" else ("propagate", "cancel_remaining", "settle")
    return [{"id": f"refused.{form}.{policy}", "waits": "[Ll]ocal ?[Aa]ctivit", "steps": [{"op": "activity", "id": 1, "ms": 50}, {"op": "group", "id": 4, "policy": policy, "members": members}], "clean": [], "outside": []}
            for form, members in forms.items() for policy in policies]


def retried(sdk: str) -> list[dict]:
    """Updates arrive, or another step ends, while a local activity runs or waits for its next attempt."""
    local = {"op": "activity", "local": True, "id": 5, "ms": 700, "fails": 2, "attempts": 3}
    # The Server or the worker ends its attempt.
    overdue = {"op": "activity", "local": True, "id": 5, "ms": 6000, "limit": 2, "fails": 0, "attempts": 1}
    races = [{"op": "race", "id": 10 * number, "loser": "leave", "members": [{"op": "timer", "id": 10 * number + 1, "seconds": 1}, {"op": "child", "id": 10 * number + 2, "clean": [], "steps": [
        {"op": "timer", "id": 10 * number + 3, "seconds": 3}]}]} for number in range(1, 5)]
    forms = {"alone": local} | ({} if "local policy" in CANNOT[sdk] else {"policy": local | {"on_cancel": "try_cancel"}}) | ({} if "local member" in CANNOT[sdk] else {
        "group": {"op": "group", "id": 4, "members": [local, {"op": "timer", "id": 6, "seconds": 1}]},
        # Their retries are due one after the other.
        "pair": {"op": "group", "id": 4, "members": [local, local | {"id": 7, "ms": 200}, local | {"id": 8, "ms": 400}]}}) | ({} if "scoped local" in CANNOT[sdk] else {
        "scope": {"op": "scope", "id": 2, "steps": [local]}, "cleanup": {"op": "scope", "id": 2, "steps": [{"op": "cancel"}, {"op": "activity", "id": 3, "ms": 50}], "clean": [local]},
        "within": {"op": "scope", "id": 2, "steps": [{"op": "cancel"}, {"op": "activity", "id": 3, "ms": 50}], "clean": [local], "within": True}})
    # Or the losers of a race end, one each second. Some do while the local activity runs.
    made = [{"id": f"retried.{form}.{while_}", "steps": [*first, step, {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": outside} for form, step in forms.items() for while_, first, outside in (
        ("updates", [{"op": "timer", "id": 1, "seconds": 1}], [{"ms": 1000 + 250 * number, "cancel": ["nothing"]} for number in range(1, 13)]), ("loser", races, []))]
    if "scoped local" not in CANNOT[sdk]:
        # An update arrives before the first retry is due, so its task is the retry's. (The Server takes updates once it has the first task of a run.) It cancels the scope, the one around it, or nothing.
        # Only Go and PHP can write this. The others allow no local activity in a scope, so their other programs say nothing about it.
        made += [{"id": f"retried.update.{place}.{name}", "clean": [], "outside": [{"after": 2, "ms": 1200, "cancel": [target]}], "steps": [{"op": "activity", "id": 7, "ms": 50}, {"op": "scope", "id": 1, "steps": [
            {"op": "scope", "id": 2, "steps": [{"op": "shield", "steps": [local]} if place == "shield" else local]}, {"op": "activity", "id": 8, "ms": 50}]}, {"op": "activity", "id": 9, "ms": 50}]}
            for place in ("scope", "shield") for name, target in (("own", 2), ("around", 1), ("nothing", "nothing"))]
    if "local member" not in CANNOT[sdk]:
        # A group ends with its first failure. The run is cancelled while a local activity of it runs or waits for its next attempt.
        failed = {"op": "group", "id": 4, "members": [local, local | {"id": 7, "ms": 300, "fails": 0}, {"op": "child", "id": 8, "clean": [], "steps": [{"op": "fail", "id": 9}]}]}
        made += [{"id": f"retried.failed.{ms}", "steps": [failed, {"op": "timer", "id": 10, "seconds": 2}], "clean": [{"op": "activity", "id": 11, "ms": 50}], "outside": [{"ms": ms, "cancel": ["run"]}]} for ms in (900, 1700, 2400)]
        # One runs for a while. Meanwhile another one fails on its last attempt, or with one left, or a child does, and then the run may be cancelled.
        long = {"op": "activity", "local": True, "id": 5, "ms": 3000, "fails": 0, "attempts": 1}
        for name, other in (("final", local | {"id": 7, "ms": 100, "fails": 1, "attempts": 1}), ("retry", local | {"id": 7, "ms": 100, "fails": 1, "attempts": 2}), ("child", {"op": "child", "id": 8, "clean": [], "steps": [{"op": "fail", "id": 9}]})):
            made += [{"id": f"retried.beside.{name}.{end}", "steps": [{"op": "group", "id": 4, "members": [long, other, {"op": "timer", "id": 6, "seconds": 1}]}, {"op": "timer", "id": 10, "seconds": 2}], "clean": [{"op": "activity", "id": 11, "ms": 50}], "outside": outside}
                     for end, outside in (("ends", []), ("cancelled", [{"ms": 2000, "cancel": ["run"]}]))]
        # One runs longer than its time limit, alone or beside one that gets another attempt.
        # Both get another attempt. TODO(durable-workflow/server#2412): a known failure until Server 3.86.0.
        for name, members in (("overdue.alone", [overdue]), ("overdue.beside", [overdue, local | {"id": 7, "ms": 100, "fails": 1, "attempts": 2}]), ("two", [local | {"ms": 300, "fails": 1}, local | {"id": 7, "ms": 100, "fails": 1}])):
            made.append({"id": f"retried.{name}", "steps": [{"op": "group", "id": 4, "members": [*members, {"op": "timer", "id": 6, "seconds": 1}]}, {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": []})
        # The Server ends one at its limit by itself, in the second between two questions of the worker. The others go on for a while, and each runs once.
        late, healthy = ({"op": "activity", "local": True, "id": number, "ms": ms, "fails": 0, "silent": True} for number, ms in ((5, 8000), (7, 7000)))
        for name, members in (("final", [late | {"attempts": 1}, healthy | {"attempts": 1}]), ("retry", [late | {"attempts": 2}, healthy | {"attempts": 1}]), ("both", [late | {"attempts": 2}, healthy | {"attempts": 2}]),
                              ("two", [late | {"attempts": 1}, late | {"id": 8, "attempts": 1}, healthy | {"attempts": 1}])):
            made.append({"id": f"retried.healthy.{name}", "steps": [{"op": "group", "id": 4, "members": [*(member if member["id"] == 7 else member | {"limit": 2} for member in members), {"op": "timer", "id": 6, "seconds": 1}]}, {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": []})
        # One gets its next attempt just when the time limit of the other one is over.
        made.append({"id": "retried.limit", "steps": [{"op": "group", "id": 4, "members": [
            {"op": "activity", "local": True, "id": 2, "ms": 338, "fails": 1, "attempts": 3}, {"op": "activity", "local": True, "id": 3, "ms": 6000, "limit": 3, "fails": 0, "attempts": 1},
            {"op": "activity", "id": 5, "ms": 273}]}, {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": []})
    # One ends well within its time limit, for good, and another one goes on beyond that.
    early = {"op": "activity", "local": True, "id": 5, "ms": 300, "limit": 2, "attempts": 2}
    for name, step in (("failure", early | {"fails": 1, "final": True}), ("result", early | {"fails": 0})):
        made += [{"id": f"retried.early.{name}.{form}", "steps": [body, {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": []} for form, body in (
            ("plain", step), *([] if "local member" in CANNOT[sdk] else [
                (place, {"op": "group", "id": 4, "members": [step, {"op": "activity", "local": True, "id": 7, "ms": 4000, "fails": 0, "attempts": 1}, *more]}) for place, more in (("locals", []), ("group", [{"op": "timer", "id": 6, "seconds": 1}]))]))]
    made += [{"id": f"retried.overdue.plain.{attempts}", "steps": [overdue | {"attempts": attempts}, {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": []} for attempts in (1, 2)]
    # An update arrives long before the next attempt is due, and has its answer before that too.
    later = {"op": "activity", "local": True, "id": 5, "ms": 100, "fails": 1, "attempts": 2, "backoff": 20}
    for form, step in (("plain", later), *([] if "local member" in CANNOT[sdk] else [("group", {"op": "group", "id": 4, "members": [later, {"op": "timer", "id": 6, "seconds": 1}]})])):
        made.append({"id": f"retried.waits.{form}", "steps": [step, {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": [{"ms": 3000, "cancel": ["nothing"]}]})
        # Or it arrives while the first attempt runs.
        made.append({"id": f"retried.meets.{form}", "steps": [step | ({"ms": 2000, "backoff": 5} if form == "plain" else {"members": [later | {"ms": 2000, "backoff": 5}, *step["members"][1:]]}), {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": [{"ms": 1000, "cancel": ["nothing"]}]})
    # It ends in time, though not by much.
    for ms, limit in ((300, 1), (1200, 2), (2400, 3)):
        in_time = overdue | {"ms": ms, "limit": limit, "attempts": 2}
        made += [{"id": f"retried.intime.{form}.{ms}", "steps": [step, {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": []} for form, step in (
            ("plain", in_time), *([] if "local member" in CANNOT[sdk] else [("group", {"op": "group", "id": 4, "members": [in_time, {"op": "timer", "id": 6, "seconds": 1}]})]))]
    # Right behind an attempt whose error nobody can store as it is, a scope opens.
    return made + [{"id": f"retried.odd.{odd}", "steps": [local | {"ms": 50, "fails": 1, "odd": odd}, {"op": "scope", "id": 1, "steps": [{"op": "activity", "id": 9, "ms": 50}]}], "clean": [], "outside": []} for odd in ("half", "nul")]


def short(sdk: str) -> list[dict]:
    """A wait without any time, or with a part of a second, alone and in a race. There it wins, unless the other one had ended before."""
    made = []
    for name, seconds in (("negative", -5), ("zero", 0), ("fraction", 0.3)):
        timer, limit = {"op": "timer", "id": 5, "seconds": seconds}, {"op": "condition", "id": 5, "signals": 99, "seconds": seconds}
        for kind, step, other in (("timer", timer, {"op": "activity", "id": 6, "ms": 3000}), ("limit", limit, {"op": "timer", "id": 6, "seconds": 3})):
            if kind == "timer" or seconds or "limit of 0" not in CANNOT[sdk]:
                made += [{"id": f"short.{form}.{kind}.{name}", "steps": [body, {"op": "activity", "id": 9, "ms": 0}], "clean": [], "outside": []}
                         for form, body in (("alone", step), ("race", {"op": "race", "id": 7, "loser": "leave", "members": [step, other]}))]
    return made


def crossed(sdk: str) -> list[dict]:
    """A scope is cancelled in which the workflow waits for its own step, or for one from outside. Just before the delivery, the run is cancelled, or the scope around it.

    Only the worker that has the task can cancel the scope around it. So in "behind", an update comes right after the one that cancels the scope inside.
    In "held", the Server waits with the delivery until an activity has stopped, and the update comes meanwhile.
    """
    made = []
    slow = {"op": "activity", "id": 7, "ms": 6000, "silent": True, "on_cancel": "wait_cancellation_completed", "attempts": 1}
    for kind, step in (("timer", {"op": "timer", "id": 5, "seconds": 9}), ("activity", {"op": "activity", "id": 5, "ms": 9000}), ("child", {"op": "child", "id": 5, "clean": [], "steps": [{"op": "timer", "id": 6, "seconds": 9}]})):
        start, join = {"op": "start", "step": step, "keep": "k"}, {"op": "join", "keep": "k"}
        by_run, behind, held = ([{"after": 2, "ms": first, "cancel": [2]}, {"after": 2, "ms": then, "cancel": [target]}] for first, then, target in ((500, 4000, "run"), (500, 501, 1), (1800, 3000, 1)))
        forms = {"inside": ([{"op": "scope", "id": 2, "steps": [step], "clean": []}], by_run)}
        if "open step" not in CANNOT[sdk]:
            waits = {"op": "scope", "id": 2, "steps": [join], "clean": []}
            around = [{"op": "scope", "id": 1, "steps": [start, waits], "clean": []}]
            stops = [{"op": "scope", "id": 1, "steps": [start, waits | {"steps": [{"op": "start", "step": slow, "keep": "s"}, join]}], "clean": []}]
            forms |= {"outside": ([start, waits], by_run), "around": (around, by_run), "behind": (around, behind), "held": (stops, held)}
        made += [{"id": f"crossed.{where}.{kind}", "steps": [*steps, {"op": "activity", "id": 9, "ms": 50}], "clean": [{"op": "activity", "id": 20, "ms": 50}], "meets": 100, "outside": outside}
                 for where, (steps, outside) in forms.items()]
    return made


def flags(sdk: str) -> list[dict]:
    """The workflow waits for a flag that it sets itself when a step has ended: afterwards, or beside the step in another branch of its code.

    With "close", the step and the time limit end at about the same time, so a worker often gets both in one task. The history says which came first.
    """
    made = []
    for kind, step in (("activity", {"op": "activity", "ms": 3000}), ("local", {"op": "activity", "ms": 3000, "local": True}), ("timer", {"op": "timer", "seconds": 3}), ("child", {"op": "child", "clean": [], "steps": [{"op": "timer", "id": 8, "seconds": 3}]})):
        step = step | {"id": 5, "sets": True}
        for form, limit in (("plain", None), ("limit", 6), *(("close", 3),) * (kind != "local")):
            condition = {"op": "condition", "id": 6, "flag": True, "signals": 0} | ({} if limit is None else {"seconds": limit})
            bodies = {} if form == "close" else {"after": [step, condition]}
            if "condition member" not in CANNOT[sdk]:
                member = condition | {"in": 4}
                bodies |= {} if form == "close" else {"group": [step, {"op": "group", "id": 4, "members": [member, {"op": "timer", "id": 7, "seconds": 1}]}]}
                if "branches" not in CANNOT[sdk] and not (kind == "local" and "local member" in CANNOT[sdk]):
                    bodies["beside"] = [{"op": "group", "id": 4, "members": [step, member]}]
                    bodies["three"] = [{"op": "group", "id": 4, "members": [step, {"op": "timer", "id": 7, "seconds": 1}, member]}]
            made += [{"id": f"flag.{kind}.{name}.{form}", "steps": [*body, {"op": "activity", "id": 9, "ms": 50}], "clean": [], "outside": []} for name, body in bodies.items()]
    return made


def second() -> list[dict]:
    """Activities that return at once, each with a time limit of one second. The function begins every time."""
    return [{"id": f"second.{name}", "steps": [{"op": "activity", "id": number, "ms": 0, limit: 1, "attempts": 1} for number in range(1, 7)], "clean": [], "outside": []}
            for name, limit in (("start_to_close", "limit"), ("schedule_to_close", "within"), ("heartbeat", "heartbeat"))]


def sessions() -> list[dict]:
    """Activities in worker sessions: of one run or of two, one after the other, with the same ID. Each session has a lease of 10 seconds."""
    def act(number: int, **more) -> dict:
        return {"op": "activity", "id": number, "ms": 300, "attempts": 1, "session": 10, "sid": "s", **more}

    def child(number: int, *steps: dict) -> dict:
        return {"op": "child", "id": number, "clean": [], "steps": list(steps)}

    pause = {"op": "timer", "id": 3, "seconds": 8}
    return [{"id": f"session.{name}", "clean": [], "steps": [*steps, {"op": "activity", "id": 9, "ms": 50}], "outside": outside} for name, steps, outside in (
        ("again", [child(1, act(5), act(6)), child(2, act(7), act(8))], []),
        ("again.later", [child(1, act(5, ttl=5)), pause, child(2, act(7, ttl=5))], []),
        ("held", [act(5), pause | {"seconds": 14}, act(6, ms=14_000), act(7)], []),
        # Nobody may take over a closed session. So what comes after that in the same run fails, and another run may use its ID again.
        ("closed", [act(5, closes=True), act(6)], []),
        ("closed.again", [child(1, act(5, closes=True)), child(2, act(7))], []),
        # The run ends, and the session with it. The activity goes on for longer than the lease.
        ("abandoned", [{"op": "scope", "id": 2, "steps": [act(5, ms=14_000, on_cancel="abandon", within=60)], "clean": []}], [{"after": 2, "ms": 800, "cancel": [2]}]),
    )]


def gone(sdk: str) -> list[dict]:
    """A scope is cancelled while the workflow waits for a step in it. The worker with the next task is lost, the step ends, and then the scope around it is cancelled too, or the run.

    The workflow cancels it before it starts the step, or an update does while the step runs. Go gets its own cancellation before it starts another step.
    """
    def act(number: int) -> dict:
        return {"op": "activity", "id": number, "ms": 50}

    def step(kind: str, ends: int) -> dict:
        child = {"op": "child", "id": 5, "clean": [], "steps": [{"op": "timer", "id": 6, "seconds": ends}]}
        return {"timer": {"op": "timer", "id": 5, "seconds": ends}, "activity": {"op": "activity", "id": 5, "ms": 7000, "limit": ends, "fails": 0, "attempts": 1},
                "child": child, "abandon": child | {"on_cancel": "abandon", "on_close": "terminate"}}[kind]

    # In "early", both are cancelled before the step ends. Then only the outer cancellation arrives there. An update would need the task that is lost, so in "together" one update cancels both.
    forms = {"scope": [[1]], "early": [["run"]], "together": [], "run": [["run"]], "both": [[1], ["run"]], "three": [[2], [1]], "shield": [[1]], "shield_run": [["run"]]}
    made = []
    for kind in ("timer", "activity", "child", "abandon"):
        for by, form in [*(("itself", form) for form in forms if sdk != "go" and form != "together"), *(("update", form) for form in forms if sdk == "go" or form in ("scope", "run", "together"))]:
            scope = {"op": "scope", "id": 3, "steps": [*([{"op": "cancel"}] if by == "itself" else []), step(kind, 4 if form in ("early", "together") else 2)], "clean": [act(23)]} | ({"shield": True} if form.startswith("shield") else {})
            if form == "three":
                scope = {"op": "scope", "id": 2, "steps": [scope, act(12)], "clean": [act(22)]}
            outer = {"op": "scope", "id": 1, "steps": [scope, act(11)], "clean": [act(21)]}
            made.append({"id": f"gone.{by}.{form}.{kind}", "steps": [outer, act(10)], "clean": [act(20)], "gone": 5,
                         "outside": [*([{"after": 3, "ms": 400, "cancel": [3]} | ({"with": [1]} if form == "together" else {})] if by == "update" else []), *({"after": 3, "ms": (1200 if form == "early" else 3500) + 1000 * number, "cancel": targets} for number, targets in enumerate(forms[form]))]})
    return made


def away(sdk: str) -> list[dict]:
    """The Server is away for 3 seconds while an activity runs that has one attempt. It completes, and runs once: with heartbeats it goes on after that, and without them its function returns meanwhile.

    In "rare", the Server hears only one heartbeat within the time limit if the one in between is lost. In "stop", the activity's worker is asked to stop, has more time for that than the activity takes, and has to run it to its end.
    """
    step = {"op": "activity", "id": 5, "attempts": 1}
    local = step | {"local": True}
    kinds = {"activity": step, "local": local} | ({} if "local member" in CANNOT[sdk] else {"group": local}) | ({} if "local policy" in CANNOT[sdk] else {"policy": local | {"on_cancel": "wait_cancellation_completed"}})
    long = 22_000 if sdk == "rust" else 45_000
    outages = (("beats", {"ms": 8500, "heartbeat": 7}), ("rare", {"ms": 10_000, "heartbeat": 8, "every": 4500}), ("quiet", {"ms": 4500, "silent": True}))
    return [{"id": f"away.{how}.{kind}.{name}", "away": how, "clean": [], "outside": [], "steps": [
        {"op": "group", "id": 4, "members": [body | more, {"op": "timer", "id": 6, "seconds": 1}]} if kind == "group" else body | more, {"op": "activity", "id": 9, "ms": 50}]}
        for how, forms in {"refused": outages, "silent": outages, "cut": outages, "stop": (("beats", {"ms": long}), ("quiet", {"ms": long, "silent": True}))}.items() for kind, body in kinds.items() for name, more in forms]


def busy(sdk: str, how: str) -> list[tuple[str, list[dict]]]:
    """A worker is busy with one workflow task for 40 seconds or longer. Meanwhile the Server has to hear from it, or it gives the task to another one.

    In "long", it ends after more than a minute. What the worker knows of the Server can be too old by then, and the report must not wait for that either.
    """
    made = []
    # Between two of them, the worker asks the Server whether it still has the task, and each request takes 1.5 seconds more.
    for length, ms, numbers in (("short", 450, (25, 22, 15) if how == "answer" else (12, 6, 15)), ("middle", 2400, (16, 12, 12)), ("long", 65_000, (1, 2, 1))):
        row, group, policy = ([{"op": "activity", "local": True, "id": 20 + at, "ms": ms, "fails": 0, "attempts": 1} for at in range(number)] for number in numbers)
        made.append((f"busy.{length}.alone", row))
        if "local member" not in CANNOT[sdk]:
            made.append((f"busy.{length}.group", [{"op": "group", "id": 4, "members": [*group, {"op": "timer", "id": 6, "seconds": 1}]}]))
        if "local policy" not in CANNOT[sdk]:
            made.append((f"busy.{length}.policy", [step | {"on_cancel": "try_cancel"} for step in policy]))
        if "scoped local" not in CANNOT[sdk]:
            made.append((f"busy.{length}.scope", [{"op": "scope", "id": 2, "steps": policy, "clean": []}]))
            if not {"local member", "scoped group"} & CANNOT[sdk]:
                made.append((f"busy.{length}.scope.group", [{"op": "scope", "id": 2, "steps": [{"op": "group", "id": 4, "members": [*group, {"op": "timer", "id": 6, "seconds": 1}]}], "clean": []}]))
        # After a scope's cancellation or the run's, they run in the cleanup.
        made.append((f"busy.{length}.tidy", [{"op": "scope", "id": 2, "steps": [{"op": "timer", "id": 5, "seconds": LONG}], "clean": policy}]))
        made.append((f"busy.{length}.cleanup", policy))
        if not {"local member", "shielded local member"} & CANNOT[sdk]:
            made.append((f"busy.{length}.cleanup.group", [{"op": "group", "id": 4, "members": [*group, {"op": "timer", "id": 6, "seconds": 1}]}]))
    return made


def slow(sdk: str) -> list[dict]:
    """Each request of a worker is under way for 1.5 seconds, or each answer. So the worker's requests overlap with everything else, but nothing runs out."""
    def forms(more: int) -> dict[str, dict]:
        local = {"op": "activity", "local": True, "id": 5, "fails": 0, "attempts": 2}
        return {"intime": local | {"ms": 2400, "limit": 4 + more}, "later": local | {"ms": 6200, "limit": 8 + more}, "overdue": local | {"ms": 6000 + 1000 * more, "limit": 2 + more},
                "final": local | {"ms": 1500, "limit": 4 + more, "fails": 1, "final": True}, "retry": local | {"ms": 300, "fails": 1, "backoff": 4}, "updates": local | {"ms": 6000}}
    bodies = [(f"{name}.alone", body) for name, body in forms(0).items()]
    # In a list or with a policy, the time runs from the moment when the Server admits the attempt. So the admission's answer and the report are part of it.
    if "local member" not in CANNOT[sdk]:
        bodies += [(f"{name}.group", {"op": "group", "id": 4, "members": [body, {"op": "timer", "id": 6, "seconds": 1}]}) for name, body in forms(3).items()]
        bodies.append(("intime.three", {"op": "group", "id": 4, "members": [*(forms(3)["intime"] | {"id": number} for number in (5, 7, 8)), {"op": "timer", "id": 6, "seconds": 1}]}))
    if "local policy" not in CANNOT[sdk]:
        bodies += [(f"{name}.policy", body | {"on_cancel": "try_cancel"}) for name, body in forms(3).items()]
    bodies += [("heartbeats", {"op": "activity", "id": 5, "ms": 6000, "heartbeat": 4, "every": 1000, "attempts": 1}),
               ("race", {"op": "race", "id": 4, "loser": "leave", "members": [{"op": "activity", "id": 5, "ms": 2400}, {"op": "timer", "id": 6, "seconds": 3}]}),
               ("stop", {"op": "activity", "local": True, "id": 5, "ms": 12_000, "fails": 0, "attempts": 1})]
    # None of these has a time limit of its own, so they also get through with a longer `--delay`, one that is longer than a worker waits for some answers.
    step, local = {"op": "activity", "id": 5, "ms": 300}, {"op": "activity", "local": True, "id": 7, "ms": 3000, "fails": 0, "attempts": 1}
    bodies += [("plain", [step, step | {"id": 6, "attempts": 1}]), ("plain.local", local), ("plain.cleanup", [step | {"attempts": 1}, local]),
               ("plain.tidy", [{"op": "scope", "id": 2, "steps": [{"op": "activity", "id": 4, "ms": 60_000, "attempts": 1}], "clean": [step | {"attempts": 1}, local]}])]
    if "local member" not in CANNOT[sdk]:
        bodies.append(("plain.group", {"op": "group", "id": 4, "members": [step | {"attempts": 1}, local, local | {"id": 8}]}))
    if "local policy" not in CANNOT[sdk]:
        bodies.append(("plain.policy", local | {"on_cancel": "try_cancel"}))
    if "scoped local" not in CANNOT[sdk]:
        bodies.append(("plain.scope", [{"op": "scope", "id": 2, "steps": [local, step | {"attempts": 1}], "clean": []}]))
    return [{"id": f"slow.{how}.{name}", "slow": how, "clean": [], "steps": [*(body if isinstance(body, list) else [body]), {"op": "activity", "id": 9, "ms": 50}]} | ({"away": "stop"} if name == "stop" else {}) | {
        "outside": [{"ms": 3000 + 700 * number, "cancel": ["nothing"]} for number in range(8)] if name.startswith("updates") else [{"after": 2, "ms": 500, "cancel": [2]}] if name.endswith(".tidy") else []} | ({
            "steps": [{"op": "scope", "id": 3, "steps": [{"op": "timer", "id": 9, "seconds": LONG}], "clean": []}], "clean": body, "outside": [{"after": 3, "ms": 500, "cancel": ["run"]}]} if "cleanup" in name else {}) for how in ("request", "answer") for name, body in [*bodies, *busy(sdk, how)]]


def clocks(sdk: str) -> list[dict]:
    """What counts time: leases, time limits, waits and a worker session. They are for a Server whose clock is a minute and a half ahead of the worker's, or behind it."""
    local = {"op": "activity", "local": True, "id": 5, "ms": 6000, "fails": 0, "attempts": 1}
    again = local | {"id": 7, "ms": 300, "limit": 4, "fails": 1, "attempts": 2}
    remote = {"op": "activity", "id": 5, "ms": 6000, "attempts": 1}
    bodies = {
        "activity": [{"op": "activity", "id": 5, "ms": 6000, "heartbeat": 4, "every": 1000, "attempts": 1}, {"op": "activity", "id": 7, "ms": 300, "limit": 4, "fails": 1, "attempts": 2}],
        "local": [local, again],
        "long": [local | {"ms": 65_000}],  # With a heartbeat three times a second.
        # Each of these limits is shorter than the clocks differ, and long enough.
        "limits": [remote | {"limit": 30}, remote | {"id": 7, "heartbeat": 20, "every": 1000}, remote | {"id": 8, "within": 40}, {"op": "condition", "id": 6, "signals": 3, "seconds": 60}],
        "limits.local": [local | {"limit": 30}, local | {"id": 7, "within": 40}, local | {"id": 8, "heartbeat": 20, "every": 1000}],
        "over": [remote | {"limit": 3}, local | {"id": 7, "limit": 3}],  # And these are too short.
        "waits": [{"op": "timer", "id": 5, "seconds": 3}, {"op": "condition", "id": 6, "signals": 99, "seconds": 3}, {"op": "race", "id": 4, "loser": "leave", "members": [{"op": "activity", "id": 7, "ms": 4000}, {"op": "timer", "id": 8, "seconds": 2}]}],
        # The second one takes longer than the session's lease, so the worker has to renew that.
        "session": [{"op": "activity", "id": number, "ms": ms, "session": 10, "attempts": 1} for number, ms in ((5, 300), (6, 14_000), (7, 300))],
        "tidy": [{"op": "scope", "id": 2, "steps": [{"op": "timer", "id": 4, "seconds": LONG}], "clean": [local, again]}]}
    # These run longer than the lease of the workflow task. One sends a heartbeat three times a second, which must not count as the lease's renewal or put it off. One sends none.
    long = local | {"ms": 65_000}
    bodies["long.silent"] = [long | {"silent": True}]
    if "local policy" not in CANNOT[sdk]:
        bodies["policy"] = [step | {"on_cancel": "try_cancel"} for step in (local, again)]
        bodies["limits.policy"] = [step | {"on_cancel": "try_cancel"} for step in bodies["limits.local"]]
        bodies["over.policy"] = [step | {"on_cancel": "try_cancel"} for step in bodies["over"]]
        bodies["long.policy"], bodies["long.policy.silent"] = ([long | {"on_cancel": "try_cancel"} | silent] for silent in ({}, {"silent": True}))
    if "local member" not in CANNOT[sdk]:
        bodies["group"] = [{"op": "group", "id": 4, "members": [local, again, {"op": "timer", "id": 6, "seconds": 1}]}]
        for name, members in (("", [long, local | {"id": 7}]), (".turned", [local | {"id": 7}, long]), (".silent", [long | {"silent": True}, local | {"id": 7}]), (".both", [long, long | {"id": 7, "silent": True}])):
            bodies[f"long.group{name}"] = [{"op": "group", "id": 4, "members": [*members, {"op": "timer", "id": 6, "seconds": 1}]}]
    if "scoped local" not in CANNOT[sdk]:
        bodies["scope"] = [{"op": "scope", "id": 2, "steps": [local, again], "clean": []}]
        for name in ("long", "long.silent", *(name for name in bodies if name.startswith("long.group") and "scoped group" not in CANNOT[sdk])):
            bodies[f"{name}.scope"] = [{"op": "scope", "id": 2, "steps": bodies[name], "clean": []}]
    # What says 503 for 6 seconds when the worker reports an end: a gateway before the Server, or the Server while its database is away.
    refusing = (("unready", {}), ("unstored", {"says": "storage_unavailable"}))
    return [{"id": f"clocks.{name}", "clean": [], "steps": [*body, {"op": "activity", "id": 9, "ms": 50}], "outside": [{"after": 2, "ms": 500, "cancel": [2]}] if name == "tidy" else []} for name, body in bodies.items()] + [
        {"id": f"clocks.{name}", "clean": [], "steps": [remote, local | {"id": 7}, {"op": "activity", "id": 9, "ms": 50}], "outside": [], "unready": [5, 7]} | says for name, says in refusing] + [
        # The cleanup has a minute, less than the clocks differ. In one program, the cancellation first stops an activity and waits for its end.
        # In others, the worker reports that end, or those in the cleanup, and gets a 503.
        {"id": f"clocks.{name}", "cleanup": 60, "clean": [remote | {"limit": 30}, local | {"id": 7, "limit": 30}], "steps": [{"op": "scope", "id": 3, "steps": [step], "clean": []}], "outside": [{"after": 3, "ms": 1500, "cancel": ["run"]}], "unready": [5, 7, 8]} | says
        for name, step in (("cleanup", {"op": "timer", "id": 4, "seconds": LONG}), ("stopping", {"op": "activity", "id": 8, "ms": 60_000, "attempts": 1, "on_cancel": "wait_cancellation_completed"}))
        for name, says in ((name, {"unready": []}), *((f"{name}.{how}", says) for how, says in refusing))]


def every_activity(value) -> list[dict]:
    """The activities of a program or a part of it, in order."""
    if isinstance(value, list):
        return [step for one in value for step in every_activity(one)]
    return ([value] if value.get("op") == "activity" else []) + [step for one in value.values() if isinstance(one, (dict, list)) for step in every_activity(one)] if isinstance(value, dict) else []


def program(seed: int, sdk: str) -> dict:
    made = Maker(seed, sdk)
    # program_check.py looks at the last step: a run that was cancelled before it ended can't complete.
    listed = "local member" not in made.cannot and made.chance(30)
    steps = [*([made.listed()] if listed else []), *made.steps(2, 4, 10), {"op": "activity", "id": made.id(), "ms": 50}]
    made.in_cleanup = True
    shielded = made.chance(30)
    made.scopes = int(shielded)
    clean = made.steps(1, 1, 3, True)
    if shielded:
        clean = [{"op": "scope", "id": made.id(), "shield": True, "steps": clean}]
    if made.run_cancelled:
        made.outside.append({"ms": made.random.randrange(4000 if listed else 20_000), "cancel": ["run"]})
    made.outside += [{"ms": made.random.randrange(20_000), "cancel": ["nothing"]} for _ in range(made.random.randrange(3))]
    made.limits([steps, clean])
    return {"id": f"r{seed}", "steps": steps, "clean": clean, "outside": made.outside}


if __name__ == "__main__":
    print(json.dumps(program(int(sys.argv[2]), sys.argv[1]), indent=1))
