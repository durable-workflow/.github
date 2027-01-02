"""Programs for the message suite: a workflow reads every signal, stream message and update once, and each name in order.

message-programs.md describes a program. named() has a program for each shape that once went wrong, or that a
guide shows. program(seed) makes a random one; the same seed always makes the same program.

python3 -I messages.py named            prints the named programs
python3 -I messages.py FROM COUNT       prints the random programs with the seeds FROM, FROM+1, ...
"""

from __future__ import annotations

import json
import random
import sys

SIGNALS, STREAMS = ("a", "b"), ("s", "t")
MOMENTS = ("before", "early", "between", "after")


def finish(name: str, steps: list[dict], sends: list[dict], early: int = 0, first_gap_ms: int = 0, **more) -> dict:
    """Numbers the messages of each name and counts them."""
    totals = {"a": 0, "b": 0, "s": 0, "t": 0, "updates": 0}
    for send in sends:
        key = "updates" if send["kind"] == "update" else send.get("name") if send["kind"] != "unfit" else None
        if key:
            send["value"] = totals[key]
            totals[key] += 1
    # Without a worker the Server refuses an update, and a cancelled run closes without a cleanup.
    early = min(early, next((i for i, one in enumerate(sends) if one["kind"] in ("update", "cancel")), len(sends)))
    return {"id": name, "steps": steps, "totals": totals, "sends": sends, "early": early, "first_gap_ms": first_gap_ms, **more}


def send(what: str, gap_ms: int = 0) -> dict:
    if what.endswith("?"):
        return {"gap_ms": gap_ms, "kind": "unfit", "name": what[:-1]}
    what, twice = what.removesuffix("!"), what.endswith("!")
    kind = "signal" if what in SIGNALS else "stream" if what in STREAMS else what
    return {"gap_ms": gap_ms, "kind": kind, **({"name": what} if kind in ("signal", "stream") else {}), **({"twice": True} if twice else {})}


def sends(words: str) -> list[dict]:
    """`s a:700 a!` is a message of the stream s, 700 ms later a signal a, and another one that's sent twice.
    `a?` is a signal a that the workflow can't read."""
    return [send(word.partition(":")[0], int(word.partition(":")[2] or 0)) for word in words.split()]


def named() -> list[dict]:
    def stream(name="s", most=1):
        return {"op": "stream", "name": name, "max": most}

    def wait(name="a"):
        return {"op": "wait", "name": name}

    sleep = {"op": "sleep", "seconds": 2}
    opened = {"op": "condition", "count": 1, "seconds": 30}
    # What the workflow does, and what it's sent.
    forms = {
        "stream": ([stream(), stream()], "s s"),
        "stream-slow": ([stream(), stream()], "s s:700"),
        "stream-repeated": ([stream(), stream(), stream()], "s! s s!"),
        "signals-repeated": ([wait(), wait(), wait()], "a! a a!"),
        "signals": ([wait(), wait(), wait()], "a a a"),
        "signals-slow": ([wait(), wait(), wait()], "a a:700 a:700"),
        "signals-update": ([wait(), wait(), wait()], "a update a a"),
        "two-names": ([wait("a"), wait("b"), wait("a")], "a b a"),
        "updates": ([{"op": "wait_update", "count": 1, "seconds": 30}, {"op": "wait_update", "count": 2, "seconds": 30}], "update update"),
        # A stream message is unread while the workflow waits for something else.
        "unread-signal": ([opened, sleep, stream()], "s open"),
        "unread-update": ([opened, sleep, stream()], "s update open"),
        "unread-stream": ([stream("t"), sleep, stream()], "s t"),
        # A signal after the one that decides the race, and three in a row for the wait that lost.
        # Nothing makes this condition true, whatever arrives while the race is open.
        "race-never": ([wait(), {"op": "race_timer", "seconds": 2}, stream()], "a s:900 a open"),
        "race-lost": ([{"op": "race", "names": ["a", "b"]}, wait(), wait(), wait()], "b a a a"),
    }
    # A signal that the workflow can't read comes first, and then the ones that it can.
    unfit = {
        "wait": ([wait(), wait()], "a? a a"),
        "wait-both": ([wait(), wait()], "a? a? a a"),
        "timed": ([{"op": "timed", "name": "a", "seconds": 30}, wait()], "a? a a"),
        "timed-out": ([{"op": "timed", "name": "a", "seconds": 3}, wait()], "a? a:5000"),
        "race": ([{"op": "race", "names": ["a", "b"]}, wait()], "a? b a"),
        "handler": ([opened, wait()], "open? open a"),
        "between": ([wait(), wait("b"), wait()], "a b? a b"),
        # The run records a step before the workflow reads the signal.
        "late": ([sleep, wait(), wait()], "a? a a"),
    }
    # Something is applied between two unread messages, and then a race or a group ends.
    decided = {
        "race-signals": ({"op": "race", "names": ["a", "b"]}, "open", "a"),
        "race-signal": ({"op": "race_open", "count": 1, "seconds": 600}, "a", "open"),
        "race-update": ({"op": "race_update", "count": 1, "seconds": 600}, "a", "update"),
        "race-timer": ({"op": "race_timer", "seconds": 3}, "a", ""),
        "race-activity": ({"op": "race_activity"}, "a", ""),
        "group-signal": ({"op": "group_open", "count": 1, "seconds": 30}, "a", "open"),
        "group-update": ({"op": "group_update", "count": 1, "seconds": 30}, "a", "update"),
        "group-timer": ({"op": "group_timer", "seconds": 3}, "a", ""),
        "group-activity": ({"op": "group_activity"}, "a", ""),
    }
    for name, (step, between, decides) in decided.items():
        forms[name] = ([step, stream(), stream()], f"s {between} s {decides}")
        forms[f"{name}-slow"] = ([step, stream(), stream()], f"s {between}:600 s:600 {decides and decides + ':600'}")
    programs = []
    for name, (steps, words) in forms.items():
        for where in ("plain", "scope", "nested", "shield"):
            for moment in MOMENTS:
                # A signal wait in each place and at each moment; the rest at the top level and in a scope.
                if where in ("nested", "shield") and name not in ("stream", "signals", "unread-signal", "race-signals"):
                    continue
                inner = [{"op": "sleep", "seconds": 3}, *steps] if moment in ("early", "between") else steps
                if where != "plain":
                    inner = [{"op": "shield" if where == "shield" else "scope", "steps": inner}]
                if where == "nested":
                    inner = [{"op": "scope", "steps": inner}]
                messages = sends(words)
                programs.append(finish(f"{name}.{where}.{moment}", inner, messages, len(messages) if moment in ("before", "early") else 0, 0 if moment in ("before", "early") else 1200))
    for name, (steps, words) in unfit.items():
        for where in ("plain", "scope"):
            # The worker declares its signals, and the Server then refuses what it can read. So the run takes them before.
            messages = sends(words)
            early = 1 + max(place for place, one in enumerate(messages) if one["kind"] == "unfit")
            programs.append(finish(f"unfit.{name}.{where}", steps if where == "plain" else [{"op": "scope", "steps": steps}], messages, early, 1200))
    for moment, early, gap in (("before", 2, 1500), ("after", 0, 1500)):
        programs.append(finish(f"batch.{moment}", [stream(most=10), {"op": "sleep", "seconds": 4}, stream(most=10)], sends(f"s s s:{gap} s s"), early, 800))
    for where in ("plain", "scope"):
        for gap in (1, 3, 6, 10, 20, 40):
            # The first signal for the wait that lost arrives while the workflow goes on after the race.
            steps = [{"op": "race", "names": ["a", "b"]}, wait(), wait(), wait()]
            programs.append(finish(f"race-lost-soon.{where}.{gap}", steps if where == "plain" else [{"op": "scope", "steps": steps}], sends(f"b a:{gap} a:{gap} a"), 0, 1200))
    for soon in (1, 3, 6, 10):
        for late in (0, 5, 20):
            # The same, and the run is cancelled at the wait after the race.
            steps = [{"op": "race", "names": ["a", "b"]}, wait(), {"op": "activity"}]
            programs.append(finish(f"race-lost-cancelled.{soon}.{late}", steps, sends(f"b a:{soon} a cancel:{late} a:5"), 0, 1200))
    # The signal for the wait that lost arrives before the task ends that opens a second race, which it wins.
    steps = [{"op": "race", "names": ["a", "b"]}, {"op": "block", "ms": 300}, {"op": "race", "names": ["b", "a"]}, {"op": "activity"}]
    programs.append(finish("race-lost-race", steps, sends("b a:100"), 0, 1200, seconds=30))
    # The workflow cancels its scope, and something arrives before that task ends. So the next one delivers the
    # cancellation and has the message, too. The task is held up for that, and with it the worker: these run alone.
    # Without a signal to come, given_up would do nothing.
    for name, words in (("update", "b update:100 a:900"), ("updates", "b update:100 update a:900"), ("signal", "b b:100 a:900"), ("open", "b open:100 a:900"), ("stream", "b s:100 a:900"), ("all", "b update:100 b open s update a:900"), ("after-stream", "s update:100 a:900")):
        steps = [wait("b") if words[0] == "b" else stream(), {"op": "block", "ms": 300}, {"op": "given_up", "name": "a"}, {"op": "activity"}]
        programs.append(finish(f"given-up.{name}", steps, sends(words), 0, 1200, seconds=30))
    # The same, and right at one of the two requests that deliver the scope's cancellation, the run is cancelled or its
    # worker is killed. A proxy holds the request for that. The task has applied an update that has to be answered.
    # The next worker gets a killed worker's task when its lease ends, after 30 seconds.
    for name, request, then in (("cancelled-prepare", "prepare", "cancel"), ("cancelled-deliver", "deliver", "cancel"), ("killed-deliver", "deliver", "kill")):
        # With a race as the next step, the same task gets the run's cancellation, too. An activity would end the task first.
        # Python gives up a task from before the run's cancellation, and the Server keeps its lease for up to 15 seconds.
        steps = [wait("b"), {"op": "block", "ms": 300}, {"op": "given_up", "name": "a"}, {"op": "race_activity" if then == "cancel" else "activity"}]
        programs.append(finish(f"held.{name}", steps, sends("b update:100 a:3000"), 0, 1200, seconds=25 if then == "cancel" else 60, held={"request": request, "then": then}))
    # The run is cancelled when the worker already has the first activity of a shield: before it reports that it starts it,
    # and before it reports the result. A shield promises that this step runs. An SDK that doesn't report the start is held at the result.
    # At a heartbeat, the Server leases the activity for 10 more seconds, because the run is cancelled. It works for 12, so the SDK has to renew.
    for name, request, step in (("shielded-start", "start", {"op": "activity"}), ("shielded-result", "result", {"op": "activity"}), ("shielded-heartbeat", "heartbeat", {"op": "beating", "ms": 12_000})):
        steps = [wait(), {"op": "shield", "steps": [step, {"op": "activity"}]}, {"op": "sleep", "seconds": 600}]
        held = {"request": request, "then": "cancel", "completes": 2}
        programs.append(finish(f"held.{name}", steps, sends("a b:3000"), 0, 1200, seconds=30, held=held))
    # A worker is asked to stop just as the Server gives it a task, while its last activity runs for 12 seconds. A second
    # worker starts at once. The run has to go on within 4 seconds, and not only when the first worker has signed off.
    for what, steps, words in (("signal", [wait(), {"op": "activity"}], "a"), ("start", [{"op": "activity"}], ""), ("timer", [{"op": "sleep", "seconds": 5}, {"op": "activity"}], ""), ("activity", [], ""), ("only_attempt", [], "")):
        programs.append(finish(f"stopping.{what}", steps, sends(words), 0, 0, seconds=30, stopping=what))
    # A step that wakes nothing comes right before a scope, twice, and the run has read a stream.
    programs.append(finish("two-scopes", [stream(), {"op": "activity"}, {"op": "side_effect"}, {"op": "scope", "steps": []}, {"op": "side_effect"}, {"op": "scope", "steps": []}], sends("s"), 0, 300))
    # An update's handler cancels the scope. In Go and Rust, a handler can't do that. A message arrives while the task
    # with the update is held up, so the Server may give it to the wait that is then cancelled; or right before or after.
    for name, first, words in (
        ("signal", "a", "stop a:100 a:900"), ("stream", "s", "stop s:100 s:900"), ("update", "a", "stop update:100 a:900"),
        ("signal-first", "a", "a stop a:900"), ("signals", "a", "stop b:100 a a b:900"), ("streams", "s", "stop s:100 t s t:900"),
    ):
        steps = [{"op": "stoppable", "name": first}, {"op": "activity"}]
        programs.append(finish(f"stopped.{name}", steps, sends(words), 0, 1500, seconds=30, only=["php", "python", "typescript"]))
    for gap in (0, 1, 2, 4, 7, 12, 20):
        # A client's cancellation, which comes together with an update.
        for where in ("plain", "scope"):
            steps = [wait()] if where == "plain" else [{"op": "scope", "steps": [wait()]}]
            programs.append(finish(f"cancelled-update.{where}.{gap}", steps, sends(f"update cancel:{gap}"), 0, 1200))
    # The run is cancelled while a local activity runs, in a task that also has to answer an update.
    steps = [wait("b"), {"op": "local", "ms": 600}, wait(), {"op": "side_effect"}, {"op": "local", "ms": 800}, {"op": "condition", "count": 2, "seconds": 1}]
    programs.append(finish("cancelled-local.update", steps, sends("b update:150 a cancel:850"), 0, 1200))
    # Messages are there before the run's first task, which opens a scope and gives up its wait for one of them. The
    # workflow reads them after the scope. The last
    # message comes when the worker waits again. In `kept-late`, they arrive while the first task is held up.
    for name, given_up, step, words in (
        ("signal", "given_up", wait(), "a a t:4000 a"), ("signals", "given_up", wait(), "a a a a t:4000 a"),
        ("one-signal", "given_up", wait(), "a t:4000 a a"), ("stream", "given_up_stream", stream(), "s s t:4000 s"),
    ):
        steps = [{"op": given_up, "name": step["name"]}, {"op": "activity"}, step, step, {"op": "activity"}]
        first = len(words.split(" t:")[0].split())
        programs.append(finish(f"kept.{name}", steps, sends(words), first))
        programs.append(finish(f"kept-late.{name}", [{"op": "block", "ms": 300}, *steps], sends(words)))
    # A worker comes back, and many messages have waited for it. `seconds` limits the time from its first task on.
    # Each of the 1,000 conditions of the last two is true when it begins. The last one needs no message for that.
    programs.append(finish("thousand.s", [stream()], sends(" ".join(["s"] * 1000)), 1000, 0, seconds=20))
    programs.append(finish("thousand.a", [wait()], sends(" ".join(["a"] * 1000)), 1000, 0, seconds=20, declared=True))
    programs.append(finish("thousand.counted", [{"op": "condition", "count": n + 1, "seconds": 600} for n in range(1000)], sends(" ".join(["open"] * 1000)), 1000, 0, seconds=20))
    programs.append(finish("thousand.true", [{"op": "condition", "count": 0, "seconds": 600}] * 1000, [], 0, 0, seconds=20))
    for unread in range(3):
        for first in ("s", "t"):
            # The last message arrives around the moment at which the workflow continues as new, or after it.
            for late in (1900, 2000, 2100, 4000):
                if unread:
                    words = " ".join([f"{first}!", *["s!"] * unread, f"s!:{late}"])
                    programs.append(finish(f"continued-repeated.{first}.{unread}.{late}", [stream(first), sleep, {"op": "again"}, stream(), stream(most=10)], sends(words), 0, 500))
                programs.append(finish(f"continued.{first}.{unread}.{late}", [stream(first), sleep, {"op": "again"}, stream(), stream(most=10)], sends(" ".join([first, *["s"] * unread, f"s:{late}"])), 0, 500))
    for name, step in (("s", stream()), ("a", wait())):
        for where in ("plain", "scope"):
            for gap in (0, 1, 2, 4, 6, 10, 15, 400):
                steps = [step] if where == "plain" else [{"op": "scope", "steps": [step]}]
                programs.append(finish(f"cancelled.{name}.{where}.{gap}", steps, sends(f"cancel {name}:{gap} {name}:300"), 0, 1200))
                programs.append(finish(f"cancelled-one.{name}.{where}.{gap}", steps, sends(f"cancel {name}:{gap}"), 0, 1200))
    # The signal comes first and ends the wait; the cancellation arrives at the next call.
    for name, step in (("s", stream()), ("a", wait())):
        for gap in (0, 1, 2, 4, 6, 10, 15, 400):
            programs.append(finish(f"cancelled-after.{name}.{gap}", [step, sleep, sleep], sends(f"{name} cancel:{gap} {name}:5"), 0, 1200))
    # An update comes before the local activity in a shield, and the run is cancelled while that runs (durable-workflow/.github#1115).
    for name, words in (("update", "update:500 cancel:1700"), ("alone", "cancel:2200")):
        programs.append(finish(f"cancelled-shield.{name}", [{"op": "beating", "ms": 1500}, {"op": "shield", "steps": [{"op": "local", "ms": 1500}]}], sends(words)))
    # The run is cancelled once the race is decided and its loser is still open.
    for by in ("race_activity", "race_update", "race_open"):
        for gap in (0, 50, 100, 200, 400):
            step = {"op": by, "count": 1, "seconds": 600}
            words = {"race_activity": "cancel:{gap} s", "race_update": "update cancel:{gap} s", "race_open": "open cancel:{gap} s"}[by].format(gap=gap)
            programs.append(finish(f"cancelled-race.{by[5:]}.{gap}", [step, sleep, stream()], sends(words), 0, 100 if by == "race_activity" else 1200))
    # The race is decided when it begins, and the run is cancelled at the step after it.
    for by, first in (("race_open", "open"), ("race_update", "update"), ("race", "b")):
        for after in ("wait", "stream", "sleep", "side_effect", "activity"):
            for where in ("plain", "scope"):
                race = {"op": by, "count": 1, "seconds": 600} if by != "race" else {"op": by, "names": ["a", "b"]}
                then = {"op": after, **({"name": "s", "max": 1} if after == "stream" else {"name": "a"} if after == "wait" else {"seconds": 600} if after == "sleep" else {})}
                steps = [{"op": "sleep", "seconds": 2}, race, then, wait()]
                late = "a s" if by != "race" else "s a"
                programs.append(finish(f"cancelled-decided.{by}.{after}.{where}", steps if where == "plain" else [{"op": "scope", "steps": steps}], sends(f"{first} cancel:2500 {late}"), 0, 300))
    return programs


def program(seed: int) -> dict:
    r = random.Random(seed)
    pick = r.choice
    before, cancel = r.random() < 0.15, r.random() < 0.25

    def step(depth: int, inside: bool = False) -> list[dict]:
        op = pick(
            ["wait"] * 4 + ["race"] * 3 + ["timed"] * 2 + ["stream"] * 4 + ["activity"] * 2
            + ["any", "sleep", "local", "side_effect", "condition", "race_timer", "race_activity", "race_open", "race_update"]
            + ["group_activity", "group_open", "group_update", "group_timer", "wait_update"]
            + (["scope", "scope", "shield"] if depth else []) + ([] if inside else ["again", "given_up", "given_up_stream"])
        )
        if op in ("wait", "timed", "given_up"):
            one = {"op": op, "name": pick(["a", "a", "b"]), **({"seconds": 1} if op == "timed" else {})}
        elif op in ("race", "any"):
            one = {"op": op, "names": pick([["a", "b"], ["b", "a"]])}
        elif op in ("stream", "given_up_stream"):
            one = {"op": op, "name": pick(["s", "s", "t"]), **({"max": pick([1, 1, 2, 10])} if op == "stream" else {})}
        elif op == "local":
            one = {"op": op, "ms": r.randrange(200, 1100)}
        elif op in ("condition", "race_open", "race_update", "group_open", "group_update", "wait_update"):
            one = {"op": op, "count": r.randrange(1, 3), "seconds": 1}
        elif op in ("scope", "shield"):
            one = {"op": op, "steps": [inner for _ in range(r.randrange(1, 4)) for inner in step(depth - 1, True)]}
        elif op in ("sleep", "race_timer", "group_timer"):
            one = {"op": op, "seconds": 1}
        else:
            one = {"op": op}
        # TypeScript opens a scope only in a task that has recorded nothing it can't send ahead.
        return [{"op": "activity"}, one] if op in ("scope", "shield", "given_up", "given_up_stream") else [one]

    steps = [one for _ in range(r.randrange(2, 8)) for one in step(2)]
    kinds = ["a"] * 3 + ["b"] * 2 + ["s"] * 3 + ["t", "open"] + ["update"] * (0 if before else 2)
    messages = [send(pick(kinds), pick([0, 0, 0, 0, 0, 30, 200, 700])) for _ in range(r.randrange(4, 13))]
    for one in messages:
        if one["kind"] in ("signal", "stream") and r.random() < 0.1:
            one["twice"] = True
    if cancel:
        messages.append(send("cancel", pick([0, 0, 100, 600, 1500])))
        # The cleanup reads these.
        messages.extend(send(pick(["a", "b", "s", "t"]), r.randrange(16)) for _ in range(r.randrange(3)))
    return finish(f"r{seed}", steps, messages, len(messages) if before else 0, pick([0, 300, 1200, 1200]), seed=seed)


if __name__ == "__main__":
    chosen = named() if sys.argv[1] == "named" else [program(int(sys.argv[1]) + n) for n in range(int(sys.argv[2]))]
    print("[" + ",\n".join(json.dumps(one, separators=(",", ":")) for one in chosen) + "]")
