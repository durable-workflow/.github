"""End-to-end scenarios, each with the legal orderings of its asynchronous steps.

Every scenario drives a real Server over raw HTTP: a worker written here leases
workflow tasks, decides commands from history, and leases activity, query and
update-validation tasks. The expected outcome of each scenario comes from the
published docs named in its `docs` list, not from any SDK or Server source.

An ordering names one legal interleaving of the scenario's asynchronous steps
(an acknowledgement before or after a task completes, a signal before or after
a worker registers, an update while an activity is pending, ...). The driver
performs the steps in that order, so a run is deterministic.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import avro
from .harness import TERMINAL_STATUSES, Env, ScenarioFailure, Turn, delivered_signals
from .history import History
from .http import ProtocolError


@dataclass
class Scenario:
    name: str
    summary: str
    docs: list[str]
    orderings: dict = field(default_factory=dict)


SCENARIOS: dict[str, Scenario] = {}


def scenario(name: str, summary: str, docs: list[str]) -> None:
    SCENARIOS[name] = Scenario(name, summary, docs, {})


def ordering(scenario_name: str, ordering_name: str):
    def register(fn):
        SCENARIOS[scenario_name].orderings[ordering_name] = fn
        return fn

    return register


def _next_seq(turn: Turn) -> int:
    return turn.history.max_authored_sequence() + 1


def _group_frame(gid, kind, base, size, index, policy=None):
    frame = {
        "parallel_group_id": gid,
        "parallel_group_kind": kind,
        "parallel_group_base_sequence": base,
        "parallel_group_size": size,
        "parallel_group_index": index,
    }
    if policy:
        frame["parallel_group_policy"] = policy
    return frame


def _with_frame(command: dict, frame: dict) -> dict:
    command.update(frame)
    command["parallel_group_path"] = [dict(frame)]
    return command


def _selection_frame(base, index, key, kind):
    return {
        "parallel_group_id": f"select-calls:{base}:2",
        "parallel_group_kind": "mixed",
        "parallel_group_mode": "select",
        "parallel_group_base_sequence": base,
        "parallel_group_size": 2,
        "parallel_group_index": index,
        "selection_member_key": key,
        "selection_member_index": index,
        "selection_member_base_sequence": base + index,
        "selection_member_size": 1,
        "selection_member_kind": kind,
    }


def _result(payload: dict):
    for key in ("result", "output"):
        env = payload.get(key)
        if isinstance(env, dict) and "blob" in env:
            return avro.decode_envelope(env)
    return None


# =====================================================================
# 1. Start, workflow task, activity, completion; activity retry
# =====================================================================

scenario(
    "activity",
    "Start a workflow, schedule an activity, complete it, complete the workflow; retry after a failed attempt; "
    "the resumed task carries the documented activity resume context.",
    ["polyglot/worker-protocol#command-types", "polyglot/worker-protocol#activity-task-bridge"],
)


def _activity_decide(turn: Turn) -> None:
    h = turn.history
    if not h.has("ActivityScheduled"):
        a, b = turn.args
        turn.schedule(
            "raw.add",
            [a, b],
            start_to_close_timeout=30,
            retry_policy={"max_attempts": 2, "backoff_seconds": [1], "non_retryable_error_types": []},
        )
        return
    done = h.first("ActivityCompleted")
    if done:
        turn.complete_workflow({"sum": _result(done["payload"])})
    elif h.has("ActivityFailed"):
        turn.fail_workflow("activity failed")


def _activity_run(env: Env, order: str) -> None:
    q = env.name("activity")
    w = env.worker(q, ["raw.activity"], ["raw.add"])
    wid = env.name("activity-wf")
    env.cp.start("raw.activity", wid, q, [2, 3])
    t = env.turn(w, wid)
    _activity_decide(t)
    t.finish()
    a = env.activity(w, wid=wid)
    env.check(avro.decode_envelope(a["arguments"]) == [2, 3], "activity arguments did not round-trip", wid)
    if order == "fail-then-retry":
        w.fail_activity(a, "first attempt fails")
        a = env.activity(w, wid=wid, timeout=20)
        env.check(a.get("attempt_number") == 2, f"expected attempt 2, got {a.get('attempt_number')}", wid)
    w.complete_activity(a, 5)
    t = env.turn(w, wid)
    if order == "resume-context":
        # worker-protocol: "Workflow-task poll responses include stable resume context ...
        # activity_execution_id / activity_attempt_id / activity_type: Activity identifiers when the task
        # resumes after a completed or failed activity ... Fields that do not apply are null."
        missing = [
            k
            for k in ("activity_execution_id", "activity_attempt_id", "activity_type", "workflow_sequence")
            if t.task.get(k) in (None, "")
        ]
        env.check(not missing, f"activity-resumed workflow task lacks documented resume context: {missing}", wid)
        env.check(t.task.get("activity_execution_id") == a["activity_execution_id"], "wrong activity_execution_id")
    _activity_decide(t)
    t.finish()
    h = env.check_run(wid, "completed", {"sum": 5})
    if order == "fail-then-retry":
        env.check(len(h.of("ActivityStarted")) == 2, f"attempts recorded: {len(h.of('ActivityStarted'))}", wid)


for _order in ("complete", "fail-then-retry", "resume-context"):
    ordering("activity", _order)(lambda env, _o=_order: _activity_run(env, _o))


# =====================================================================
# 2. Timers
# =====================================================================

scenario("timer", "Durable timers fire and wake the run; two timers fire in delay order.", ["polyglot/worker-protocol"])


def _timer_decide(turn: Turn, delays) -> None:
    h = turn.history
    if not h.has("TimerScheduled"):
        for delay in delays:
            turn.timer(delay)
        return
    fired = h.of("TimerFired")
    if len(fired) == len(delays):
        order = [e["payload"].get("delay_seconds") for e in fired]
        turn.complete_workflow({"fired": order})


def _timer_run(env: Env, delays) -> None:
    q = env.name("timer")
    w = env.worker(q, ["raw.timer"])
    wid = env.name("timer-wf")
    env.cp.start("raw.timer", wid, q, [])
    t = env.turn(w, wid)
    _timer_decide(t, delays)
    t.finish()
    for _ in delays:
        t = env.turn(w, wid, timeout=15)
        env.check(t.resume() == "timer", f"resume_source_kind {t.resume()!r}, expected timer", wid)
        _timer_decide(t, delays)
        t.finish()
        if t.commands and t.commands[-1]["type"] == "complete_workflow":
            break
    env.check_run(wid, "completed", {"fired": sorted(delays)})


@ordering("timer", "one-timer")
def _(env: Env) -> None:
    _timer_run(env, [1])


@ordering("timer", "two-timers-reverse-authored")
def _(env: Env) -> None:
    _timer_run(env, [3, 1])


# =====================================================================
# 3. Signal handler and worker registration order (server issue 1947)
# =====================================================================

scenario(
    "signal-handler",
    "A declared signal handler receives a signal while the run waits on a timer, whatever the order of start, "
    "worker registration and signal; a terminal command sent while a signal is still undelivered waits for "
    "the signal's delivery turn.",
    ["polyglot/namespace-auth-workers#worker-registration-contract", "features/signals#acceptance-and-closure"],
)

SIGNAL_CONTRACT = {"raw.signal": {"signals": ["stop"]}}


def _signal_handler_decide(turn: Turn) -> None:
    values = delivered_signals(turn, "stop")
    if values:
        turn.complete_workflow({"stopped": values[0]})
    elif not turn.history.has("TimerScheduled"):
        turn.timer(600)


def _signal_handler_run(env: Env, order: str) -> None:
    q = env.name("sig")
    wid = env.name("sig-wf")
    w = env.worker(q, ["raw.signal"], contracts=SIGNAL_CONTRACT, register=False)
    if order == "worker-first":
        w.register()
        env.cp.start("raw.signal", wid, q, [])
    else:
        env.cp.start("raw.signal", wid, q, [])
        if order == "signal-before-registration":
            env.cp.signal(wid, "stop", ["now"])
        w.register()
    t = env.turn(w, wid)
    if order in ("signal-while-first-task-leased", "terminal-command-with-undelivered-signal"):
        env.cp.signal(wid, "stop", ["now"])
    if order == "terminal-command-with-undelivered-signal":
        # The signal arrived after the task was handed out, so the worker completes the run without
        # knowing of it. features/signals: "eligible signals ... get a delivery turn before successful
        # closure". The Server defers the closure, reports the open run status, and leases a delivery turn;
        # the worker decides again with the signal delivered.
        t.complete_workflow({"stopped": "before-delivery"})
        body = t.finish()
        status = env.describe(wid).get("status")
        env.check(
            (body.get("run_status") in TERMINAL_STATUSES) == (status in TERMINAL_STATUSES),
            f"complete receipt says run_status={body.get('run_status')} but the run is {status}",
            wid,
        )
        env.drive(w, wid, _signal_handler_decide, timeout=10)
        env.check_run(wid, "completed", {"stopped": "now"})
        return
    _signal_handler_decide(t)
    t.finish()
    if order in ("worker-first", "start-before-registration"):
        env.cp.signal(wid, "stop", ["now"])
    env.drive(w, wid, _signal_handler_decide, timeout=10)
    env.check_run(wid, "completed", {"stopped": "now"})


for _order in (
    "worker-first",
    "start-before-registration",
    "signal-before-registration",
    "signal-while-first-task-leased",
    "terminal-command-with-undelivered-signal",
):
    ordering("signal-handler", _order)(lambda env, _o=_order: _signal_handler_run(env, _o))


# =====================================================================
# 3b. Command contracts: every declared signal wakes the run
# =====================================================================

scenario(
    "command-contract",
    "A declared signal handler wakes the run whatever else the registration's command contract declares.",
    ["worker-protocol OpenAPI WorkerWorkflowCommandDeclaration", "features/signals#acceptance-and-closure"],
)

CONTRACT_SHAPES = {
    "signals-only": {"signals": ["stop"]},
    "with-query-contract": {
        "signals": ["stop"],
        "queries": ["state"],
        "query_contracts": [{"name": "state", "parameters": []}],
    },
    "with-query-name-only": {"signals": ["stop"], "queries": ["state"]},
    "with-update-name-only": {"signals": ["stop"], "updates": ["bump"], "update_validators": []},
}


def _contract_run(env: Env, shape: str) -> None:
    q = env.name("contract")
    wid = env.name("contract-wf")
    w = env.worker(q, ["raw.contract"], contracts={"raw.contract": CONTRACT_SHAPES[shape]})
    env.cp.start("raw.contract", wid, q, [])
    t = env.turn(w, wid)
    _signal_handler_decide(t)
    t.finish()
    started = env.history(wid).first("WorkflowStarted")["payload"]
    env.check("stop" in (started.get("declared_signals") or []), f"declared_signals {started.get('declared_signals')}")
    env.cp.signal(wid, "stop", ["now"])
    env.drive(w, wid, _signal_handler_decide, timeout=8)
    env.check_run(wid, "completed", {"stopped": "now"})


for _shape in CONTRACT_SHAPES:
    ordering("command-contract", _shape)(lambda env, _s=_shape: _contract_run(env, _s))


# =====================================================================
# 4. Signal waits: no signal is lost, whatever the arrival order
# =====================================================================

scenario(
    "signal-wait",
    "A workflow opens a signal wait until two signals are delivered and completes with both values in receipt order.",
    ["polyglot/worker-protocol#command-types", "features/signals#named-signal-waits"],
)


def _signal_wait_decide(turn: Turn) -> None:
    values = delivered_signals(turn, "go")
    if len(values) >= 2:
        turn.complete_workflow(values[:2])
        return
    waits = turn.history.of("SignalWaitOpened")
    open_waits = len(waits) - len([e for e in turn.history.of("SignalReceived") if e["payload"].get("signal_wait_id")])
    if open_waits <= 0:
        turn.signal_wait("go")


def _signal_wait_run(env: Env, order: str) -> None:
    q = env.name("sigwait")
    wid = env.name("sigwait-wf")
    w = env.worker(q, ["raw.signal-wait"], contracts={"raw.signal-wait": {"signals": ["go"]}})
    env.cp.start("raw.signal-wait", wid, q, [])
    if order == "before-first-turn":
        env.cp.signal(wid, "go", ["one"])
        env.cp.signal(wid, "go", ["two"])
    t = env.turn(w, wid)
    if order == "during-first-turn":
        env.cp.signal(wid, "go", ["one"])
        env.cp.signal(wid, "go", ["two"])
    _signal_wait_decide(t)
    t.finish()
    if order == "after-wait-opens":
        env.cp.signal(wid, "go", ["one"])
        t = env.turn(w, wid)
        _signal_wait_decide(t)
        env.cp.signal(wid, "go", ["two"])
        t.finish()
    env.drive(w, wid, _signal_wait_decide, timeout=10)
    env.check_run(wid, "completed", ["one", "two"])


for _order in ("after-wait-opens", "before-first-turn", "during-first-turn"):
    ordering("signal-wait", _order)(lambda env, _o=_order: _signal_wait_run(env, _o))


# =====================================================================
# 5. Queries
# =====================================================================

scenario(
    "query",
    "A control-plane query is answered by a query task; an unknown query is refused; "
    "the run then finishes on a signal.",
    ["polyglot/worker-protocol#query-tasks"],
)

QUERY_CONTRACT = {
    "raw.query": {
        "queries": ["state"],
        "query_contracts": [{"name": "state", "parameters": [{"name": "x", "type": "string"}]}],
        "signals": ["finish"],
    }
}


def _query_decide(turn: Turn) -> None:
    if delivered_signals(turn, "finish"):
        turn.complete_workflow("finished")
    elif not turn.history.has("TimerScheduled"):
        turn.timer(600)


def _query_run(env: Env, order: str) -> None:
    q = env.name("query")
    wid = env.name("query-wf")
    w = env.worker(q, ["raw.query"], contracts=QUERY_CONTRACT)
    env.cp.start("raw.query", wid, q, ["input-value"])
    t = env.turn(w, wid)
    name = "nope" if order == "unknown-query" else "state"
    if order != "while-task-leased":
        _query_decide(t)
        t.finish()
    pending = env.background("query", lambda: env.cp.query(wid, name, ["x"], expect=range(200, 500)))
    if order == "while-task-leased":
        # The query may be dispatched while the workflow task is still leased, or only after it ends.
        try:
            qt = env.query_task(w, timeout=3)
        except ScenarioFailure:
            env.note("no query task while the workflow task was leased; finishing the task first")
            _query_decide(t)
            t.finish()
            qt = env.query_task(w)
            order = "while-task-leased-finished"
    if name == "state":
        if order not in ("while-task-leased", "while-task-leased-finished"):
            qt = env.query_task(w)
        env.check(qt.get("query_name") == name, f"query task names {qt.get('query_name')!r}", wid)
        args = avro.decode_envelope(qt["workflow_arguments"])
        qargs = avro.decode_envelope(qt["query_arguments"])
        w.complete_query(qt, {"input": args, "query_args": qargs})
        status, body = pending.result(60)
        env.check(status == 200, f"query returned {status}: {body}", wid)
        value = avro.decode_envelope(body.get("result_envelope") or body.get("result"))
        env.check(value == {"input": ["input-value"], "query_args": ["x"]}, f"query result {value!r}", wid)
    else:
        # The run's contract declares its queries, so the Server refuses an undeclared name itself with
        # 404 rejected_unknown_query and creates no query task (worker-protocol "Query Tasks").
        status, body = pending.result(60)
        env.check(
            status == 404 and body.get("reason") == "rejected_unknown_query",
            f"undeclared query returned {status}: {body}",
            wid,
        )
        try:
            qt = env.query_task(w, timeout=2)
        except ScenarioFailure:
            qt = None
        env.check(qt is None, f"an undeclared query created a query task: {qt}", wid)
    if order == "while-task-leased":
        _query_decide(t)
        t.finish()
    env.cp.signal(wid, "finish", [])
    env.drive(w, wid, _query_decide, timeout=10)
    env.check_run(wid, "completed", "finished")


for _order in ("idle", "while-task-leased", "unknown-query"):
    ordering("query", _order)(lambda env, _o=_order: _query_run(env, _o))


# =====================================================================
# 6. Updates with validation
# =====================================================================

scenario(
    "update",
    "Validated updates: an approved update is applied while an activity is pending, a rejected one never "
    "reaches history as accepted, and the workflow completes with the applied total.",
    ["polyglot/server-api-reference#command-keys", "polyglot/worker-protocol#command-types"],
)

UPDATE_CONTRACT = {
    "raw.update": {
        "updates": ["bump"],
        "update_validators": ["bump"],
        "update_contracts": [{"name": "bump", "parameters": [{"name": "n", "type": "int"}]}],
    }
}
UPDATE_KINDS = ["workflow", "update_validation"]


def _applied_total(h: History) -> int:
    total = 0
    for event in h.of("UpdateCompleted"):
        value = _result(event["payload"])
        if isinstance(value, int):
            total = value
    return total


def _update_decide(turn: Turn) -> None:
    h = turn.history
    total = _applied_total(h)
    answered = {event["payload"]["update_id"] for event in h.of("UpdateCompleted")}
    # The Server applies everything that has arrived when it hands out a task. The task ends only with an
    # answer for each update, and the answers come before every other command.
    for event in h.of("UpdateApplied"):
        update_id = event["payload"]["update_id"]
        if update_id not in answered:
            accepted = h.first("UpdateAccepted", update_id=update_id)
            total += avro.decode_envelope(accepted["payload"]["arguments"])[0]
            turn.add({"type": "complete_update", "update_id": update_id, "result": avro.envelope(total)})
    done = h.first("ActivityCompleted")
    if not h.has("ActivityScheduled"):
        turn.schedule("raw.slow", [], start_to_close_timeout=60)
    elif done and h.has("UpdateApplied"):
        turn.complete_workflow({"total": total, "activity": _result(done["payload"])})


def _update_step(env: Env, w, wid) -> Turn | None:
    """Handle the next multiplexed task, if one arrives within a second: approve or reject a validation,
    or decide a workflow task."""
    task = w.poll_workflow(1, UPDATE_KINDS)
    if task is None:
        return None
    t = Turn(env, w, task)
    if t.kind == "update_validation":
        env.check(t.task.get("update_name") == "bump", f"validation task for {t.task.get('update_name')!r}")
        args = None
        for key in ("arguments", "update_arguments", "input"):
            if isinstance(t.task.get(key), dict):
                args = avro.decode_envelope(t.task[key])
                break
        if isinstance(args, list) and args and isinstance(args[0], int) and args[0] > 0:
            w.approve_update(t.task)
        else:
            w.reject_update(t.task, "n must be positive")
        return t
    env.check(t.wid == wid, f"task for {t.wid}, expected {wid}")
    _update_decide(t)
    t.finish()
    return t


def _settle_until(env: Env, w, wid, pending, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not pending.done():
        if time.monotonic() > deadline:
            raise ScenarioFailure("the update call did not return", env.diagnose(wid))
        _update_step(env, w, wid)


def _update_run(env: Env, order: str) -> None:
    q = env.name("update")
    wid = env.name("update-wf")
    w = env.worker(q, ["raw.update"], ["raw.slow"], contracts=UPDATE_CONTRACT)
    env.cp.start("raw.update", wid, q, [])

    def send(n):
        return env.background(
            f"update {n}",
            lambda: env.cp.update(wid, "bump", [n], request_id=env.name(f"bump-{n}"), expect=range(200, 500)),
        )

    if order == "before-first-turn":
        pending = send(2)
    t = env.turn(w, None, kinds=UPDATE_KINDS)
    if order == "while-task-leased":
        pending = send(2)
    if t.kind == "update_validation":
        w.approve_update(t.task)
    else:
        _update_decide(t)
        t.finish()
    if order == "during-pending-activity":
        pending = send(2)
    _settle_until(env, w, wid, pending)
    status, body = pending.result(60)
    env.check(status == 200 and body.get("update_status") == "completed", f"update returned {status}: {body}", wid)
    env.check(avro.decode_envelope(body["result_envelope"]) == 2, f"update result {body.get('result')}", wid)
    rejected = send(-1)
    _settle_until(env, w, wid, rejected)
    status, body = rejected.result(60)
    env.check(status == 422 and body.get("reason") == "update_validator_rejected", f"rejection {status} {body}", wid)
    a = env.activity(w, wid=wid)
    w.complete_activity(a, "slow-done")
    env.drive(w, wid, _update_decide, kinds=UPDATE_KINDS)
    h = env.check_run(wid, "completed", {"total": 2, "activity": "slow-done"})
    env.check(len(h.of("UpdateAccepted")) == 1, f"accepted updates {len(h.of('UpdateAccepted'))}, expected 1", wid)
    env.check(len(h.of("UpdateRejected")) == 1, "the rejected update is not recorded as UpdateRejected", wid)


for _order in ("during-pending-activity", "while-task-leased", "before-first-turn"):
    ordering("update", _order)(lambda env, _o=_order: _update_run(env, _o))


# =====================================================================
# 7. Child workflows
# =====================================================================

scenario(
    "child",
    "A parent starts a child on the same queue; the child's completion or failure resumes the parent.",
    ["polyglot/worker-protocol#command-types", "features/child-workflows"],
)


def _child_run(env: Env, outcome: str) -> None:
    q = env.name("child")
    wid = env.name("parent-wf")
    w = env.worker(q, ["raw.parent", "raw.child"])
    env.cp.start("raw.parent", wid, q, [21])
    t = env.turn(w, wid)
    t.child("raw.child", [t.args[0]])
    t.finish()
    c = env.turn(w)
    env.check(c.task.get("workflow_type") == "raw.child", f"expected the child task, got {c.task.get('workflow_type')}")
    started = c.history.first("WorkflowStarted")["payload"]
    env.check(started.get("parent_workflow_instance_id") == wid, "child does not name its parent", wid)
    if outcome == "child-completes":
        c.complete_workflow(c.args[0] * 2)
    else:
        c.fail_workflow("child gave up")
    c.finish()
    t = env.turn(w, wid)
    env.check(t.task.get("workflow_wait_kind") == "child", f"parent resumed by {t.task.get('workflow_wait_kind')}", wid)
    done = t.history.first("ChildRunCompleted")
    failed = t.history.first("ChildRunFailed")
    if done:
        t.complete_workflow({"child": _result(done["payload"])})
    elif failed:
        t.complete_workflow({"child_failed": True})
    t.finish()
    expected = {"child": 42} if outcome == "child-completes" else {"child_failed": True}
    env.check_run(wid, "completed", expected)
    env.check_run(started["workflow_instance_id"], "completed" if outcome == "child-completes" else "failed", 42)


for _order in ("child-completes", "child-fails"):
    ordering("child", _order)(lambda env, _o=_order: _child_run(env, _o))


# =====================================================================
# 8. Parallel all-groups
# =====================================================================

scenario(
    "parallel-group",
    "Three activities in one all-group resolve in authored order whatever their completion order; a failure "
    "propagates on first failure; cancel_remaining cancels the open siblings without a worker command.",
    ["async-ordering corpus (conformance/async-ordering)", "conformance/parallel-groups/README.md"],
)


def _group_schedule(turn: Turn, policy: str) -> None:
    base = _next_seq(turn)
    gid = f"parallel-activities:{base}:3"
    for index, name in enumerate(("a", "b", "c")):
        command = {"type": "schedule_activity", "activity_type": f"raw.{name}", "arguments": avro.envelope([name])}
        command["start_to_close_timeout"] = 60
        _with_frame(command, _group_frame(gid, "activity", base, 3, index, policy))
        turn.add(command)


def _group_run(env: Env, policy: str, order: list[str], fail: str | None) -> None:
    q = env.name("group")
    wid = env.name("group-wf")
    w = env.worker(q, ["raw.group"], ["raw.a", "raw.b", "raw.c"], groups=True)
    env.cp.start("raw.group", wid, q, [])
    t = env.turn(w, wid)
    _group_schedule(t, policy)
    t.finish()
    tasks = {}
    for _ in range(3):
        a = env.activity(w, wid=wid)
        tasks[a["activity_type"].split(".")[1]] = a
    finished = []
    for name in order:
        task = tasks[name]
        if name == fail:
            w.fail_activity(task, f"{name} failed", non_retryable=True)
            finished.append(name)
            break
        w.complete_activity(task, name.upper())
        finished.append(name)
        if len(finished) < 3:
            # The end of one member can wake the workflow, which still waits for the others.
            env.idle_turns(w, wid, 1.0)
    t = env.turn(w, wid)
    h = t.history
    if fail is None:
        values = [_result(h.first("ActivityCompleted", activity_type=f"raw.{n}")["payload"]) for n in "abc"]
        t.complete_workflow(values)
        t.finish()
        env.check_run(wid, "completed", ["A", "B", "C"])
        return
    first_failure = h.first("ActivityFailed")
    cancelled = sorted(e["payload"].get("activity_type") for e in h.of("ActivityCancelled"))
    t.complete_workflow({"failed": first_failure["payload"].get("activity_type"), "cancelled": cancelled})
    t.finish()
    open_siblings = sorted(f"raw.{n}" for n in "abc" if n not in finished)
    expected_cancelled = open_siblings if policy == "cancel_remaining" else []
    env.check_run(wid, "completed", {"failed": f"raw.{fail}", "cancelled": expected_cancelled})
    # Late sibling results are inert: they wake nothing and do not change the outcome.
    for name in open_siblings:
        _, body = w.complete_activity(tasks[name.split(".")[1]], "late", expect=range(200, 500))
        env.check(body.get("recorded") is not True or policy == "propagate", f"late sibling recorded: {body}", wid)
    env.check_run(wid, "completed", {"failed": f"raw.{fail}", "cancelled": expected_cancelled})


@ordering("parallel-group", "authored-order")
def _(env: Env) -> None:
    _group_run(env, "propagate", ["a", "b", "c"], None)


@ordering("parallel-group", "reverse-order")
def _(env: Env) -> None:
    _group_run(env, "propagate", ["c", "b", "a"], None)


@ordering("parallel-group", "middle-first")
def _(env: Env) -> None:
    _group_run(env, "propagate", ["b", "c", "a"], None)


@ordering("parallel-group", "propagate-first-failure")
def _(env: Env) -> None:
    _group_run(env, "propagate", ["b", "a", "c"], "b")


@ordering("parallel-group", "cancel-remaining")
def _(env: Env) -> None:
    _group_run(env, "cancel_remaining", ["b", "a", "c"], "b")


# =====================================================================
# 9. Races (two-member selections)
# =====================================================================

scenario(
    "race",
    "An activity races a timer; the history decides the winner, the loser is cancelled with "
    "cancel_selection_operation, and a loser's late result is inert.",
    ["async-ordering corpus (conformance/async-ordering)"],
)


def _race_run(env: Env, winner: str) -> None:
    q = env.name("race")
    wid = env.name("race-wf")
    w = env.worker(q, ["raw.race"], ["raw.work"], groups=True)
    env.cp.start("raw.race", wid, q, [])
    t = env.turn(w, wid)
    base = _next_seq(t)
    work = {"type": "schedule_activity", "activity_type": "raw.work", "arguments": avro.envelope([])}
    work["start_to_close_timeout"] = 60
    t.add(_with_frame(work, _selection_frame(base, 0, "work", "activity")))
    timer = {"type": "start_timer", "delay_seconds": 1 if winner == "timer" else 60}
    t.add(_with_frame(timer, _selection_frame(base, 1, "timeout", "timer")))
    t.finish()
    a = env.activity(w, wid=wid)
    if winner == "activity":
        w.complete_activity(a, "W")
    t = env.turn(w, wid, timeout=15)
    resolved = t.history.first("SelectionResolved")
    env.check(resolved is not None, "no SelectionResolved before the workflow was woken", wid)
    key = resolved["payload"]["member_key"]
    loser_index = 1 - resolved["payload"]["member_index"]
    loser_kind = "timer" if loser_index == 1 else "activity"
    if loser_kind == "timer":
        identity = t.history.first("TimerScheduled")["payload"]["timer_id"]
    else:
        identity = t.history.first("ActivityScheduled")["payload"]["activity_execution_id"]
    t.add(
        {
            "type": "cancel_selection_operation",
            "selection_group_id": f"select-calls:{base}:2",
            "member_key": "timeout" if loser_index == 1 else "work",
            "member_index": loser_index,
            "member_base_sequence": base + loser_index,
            "member_size": 1,
            "operation_kind": loser_kind,
            "operation_identity": identity,
        }
    )
    t.complete_workflow({"winner": key})
    t.finish()
    h = env.check_run(wid, "completed", {"winner": "timeout" if winner == "timer" else "work"})
    env.check(h.has("SelectionOperationCancelled"), "loser cancellation not recorded", wid)
    if winner == "timer":
        status, body = w.heartbeat_activity(a, expect=range(200, 500))
        env.check(body.get("cancel_requested") is True, f"loser activity heartbeat {status} {body}", wid)
        status, body = w.complete_activity(a, "late", expect=range(200, 500))
        env.check(body.get("recorded") is False, f"late loser completion was recorded: {status} {body}", wid)
        env.check_run(wid, "completed", {"winner": "timeout"})


@ordering("race", "activity-wins")
def _(env: Env) -> None:
    _race_run(env, "activity")


@ordering("race", "timer-wins")
def _(env: Env) -> None:
    _race_run(env, "timer")


# =====================================================================
# 10. Cancellation scopes with a late activity stop (server issues 1946, 1990 and 1991)
# =====================================================================

scenario(
    "cancellation-scope",
    "A signal cancels a scope whose activity uses wait_cancellation_completed; the stop acknowledgement, or the "
    "activity's own result, arrives inside the delivering claim or after it ends, and the run must resume either way.",
    ["polyglot/cancellation", "worker-protocol OpenAPI x-durable-workflow-cancellation-scope-execution"],
)

SCOPE_CONTRACT = {"raw.scope": {"signals": ["stop"]}}


def _scope_run(env: Env, order: str) -> None:
    q = env.name("scope")
    wid = env.name("scope-wf")
    w = env.worker(q, ["raw.scope"], ["raw.long", "raw.cleanup"], contracts=SCOPE_CONTRACT)
    env.cp.start("raw.scope", wid, q, [])
    t = env.turn(w, wid)
    scope_seq = _next_seq(t)
    scope_id = t.open_scope(scope_seq)
    t.schedule(
        "raw.long",
        [],
        cancellation_scope_id=scope_id,
        cancellation_policy="wait_cancellation_completed",
        heartbeat_timeout=30,
        start_to_close_timeout=300,
    )
    activity_seq = scope_seq + 1
    t.signal_wait("stop")
    t.finish()
    a = env.activity(w, wid=wid)
    _, hb = w.heartbeat_activity(a)
    env.check(hb.get("cancel_requested") is False, f"heartbeat before cancellation: {hb}", wid)
    env.cp.signal(wid, "stop", [])
    t = env.turn(w, wid)
    t.add({"type": "request_scope_cancellation", "scope_id": scope_id, "reason": "stop signal"})
    t.finish()
    t = env.turn(w, wid)
    request = t.history.first("ScopeCancellationRequested")
    env.check(request is not None, "no ScopeCancellationRequested in history", wid)
    request_id = request["payload"]["request_id"]
    body = t.deliver_scope(scope_id, request_id, activity_seq, "activity")
    env.check(
        body.get("delivered") is False and body.get("reason") == "cancellation_scope_activity_stop_not_acknowledged",
        f"first delivery should wait for the stop acknowledgement: {body.get('delivered')} {body.get('reason')}",
        wid,
    )
    if order.startswith("ack-"):
        status, hb = w.heartbeat_activity(a, expect=range(200, 500))
        env.check(hb.get("cancel_requested") is True, f"activity does not observe cancellation: {hb}", wid)

    def stop():
        if order.startswith("ack-"):
            w.acknowledge_activity_cancellation(a, request_id)
            return
        # The activity finished before it observed the cancellation, so its worker reports the result instead of
        # acknowledging. The result is refused as stale, but it is the stop (server issue 1991).
        status, body = w.complete_activity(a, "finished", expect=range(200, 500))
        env.check(
            status == 409 and body.get("reason") == "stale_attempt" and body.get("recorded") is False,
            f"result of the fenced attempt: {status} {body}",
            wid,
        )

    if order in ("ack-within-claim", "result-within-claim"):
        stop()
        body = t.deliver_scope(scope_id, request_id, activity_seq, "activity", retry_for=5)
        env.check(body.get("delivered") is True, f"delivery after the stop: {body.get('reason')}", wid)
    else:
        if order == "ack-before-claim-ends":
            # The stop arrives while the delivering claim is leased, and the claim then ends without delivering
            # (server issue 1990).
            stop()
            t.finish()
        else:
            # The delivering claim ends first; the stop arrives later.
            t.finish()
            time.sleep(3 if order == "ack-much-later" else 0.5)
            stop()
        t = env.turn(w, wid, timeout=10)
        env.check(
            t.resume() == "activity_cancellation_acknowledged",
            f"resume_source_kind {t.resume()!r}, expected activity_cancellation_acknowledged",
            wid,
        )
        body = t.deliver_scope(scope_id, request_id, activity_seq, "activity")
        env.check(body.get("delivered") is True, f"delivery after late acknowledgement: {body.get('reason')}", wid)
    t.schedule("raw.cleanup", [], start_to_close_timeout=30)
    t.finish()
    c = env.activity(w, wid=wid)
    w.complete_activity(c, "cleaned")
    t = env.turn(w, wid)
    t.complete_workflow({"scope": "cancelled", "cleanup": _result(t.history.first("ActivityCompleted")["payload"])})
    t.finish()
    h = env.check_run(wid, "completed", {"scope": "cancelled", "cleanup": "cleaned"})
    delivery_events = (
        "CancellationScopeDeliveryPrepared",
        "ActivityCancellationAcknowledged",
        "CancellationScopeDelivered",
    )
    for event_type in delivery_events:
        env.check(h.has(event_type), f"{event_type} missing from history", wid)


for _order in (
    "ack-within-claim",
    "ack-after-claim-ends",
    "ack-much-later",
    "ack-before-claim-ends",
    "result-within-claim",
    "result-after-claim-ends",
):
    ordering("cancellation-scope", _order)(lambda env, _o=_order: _scope_run(env, _o))


# =====================================================================
# 11. Continue-as-new
# =====================================================================

scenario(
    "continue-as-new",
    "A run continues as new; an instance signal received but not applied by the old run transfers to the new run.",
    ["features/continue-as-new"],
)

CAN_CONTRACT = {"raw.can": {"signals": ["note"]}}


def _can_decide(turn: Turn) -> None:
    # Business state crosses continue-as-new only in its arguments (features/continue-as-new).
    generation = turn.args[0]
    notes = list(turn.args[1]) + delivered_signals(turn, "note")
    if generation < 1:
        turn.continue_as_new([generation + 1, notes])
    elif notes:
        turn.complete_workflow({"generation": generation, "notes": notes})
    elif not turn.history.has("TimerScheduled"):
        turn.timer(600)


def _can_run(env: Env, order: str) -> None:
    q = env.name("can")
    wid = env.name("can-wf")
    w = env.worker(q, ["raw.can"], contracts=CAN_CONTRACT)
    env.cp.start("raw.can", wid, q, [0, []])
    first_run = env.describe(wid)["run_id"]
    t = env.turn(w, wid)
    if order == "signal-during-transition":
        # The signal arrives while the task that continues the run is leased: it gets a delivery turn on
        # the old run before closure, or transfers to the new run unapplied. Either way it is not lost.
        env.cp.signal(wid, "note", ["n1"])
    _can_decide(t)
    t.finish()
    if order == "signal-after-transition":
        t = env.turn(w, wid)
        env.check(t.task["run_id"] != first_run, "continue-as-new did not start a new run", wid)
        _can_decide(t)
        t.finish()
        env.cp.signal(wid, "note", ["n1"])
    env.drive(w, wid, _can_decide, timeout=10)
    h = env.check_run(wid, "completed", {"generation": 1, "notes": ["n1"]})
    env.check(env.describe(wid)["run_id"] != first_run, "the instance's current run is still the first run", wid)
    old = env.describe(wid, first_run)
    env.check(old.get("status") in ("completed", "continued"), f"first run status {old.get('status')}", wid)
    del h


for _order in ("signal-after-transition", "signal-during-transition"):
    ordering("continue-as-new", _order)(lambda env, _o=_order: _can_run(env, _o))


# =====================================================================
# 12. Activity heartbeats, heartbeat timeout, lease expiry and retry
# =====================================================================

scenario(
    "heartbeat-and-retry",
    "Activity heartbeats keep an attempt alive; a missed heartbeat or an expired attempt is retried, and the "
    "stale attempt's late result is refused.",
    ["polyglot/worker-protocol#execution-semantics", "features/heartbeats", "features/timeouts"],
)


def _hb_run(env: Env, order: str) -> None:
    q = env.name("hb")
    wid = env.name("hb-wf")
    w = env.worker(q, ["raw.hb"], ["raw.beat"])
    env.cp.start("raw.hb", wid, q, [])
    t = env.turn(w, wid)
    options = {"retry_policy": {"max_attempts": 2, "backoff_seconds": [1], "non_retryable_error_types": []}}
    if order == "start-to-close-expires":
        options["start_to_close_timeout"] = 2
    else:
        options["start_to_close_timeout"] = 60
        options["heartbeat_timeout"] = 2
    t.schedule("raw.beat", [], **options)
    t.finish()
    a = env.activity(w, wid=wid)
    if order == "steady-heartbeats":
        for i in range(4):
            time.sleep(0.6)
            status, body = w.heartbeat_activity(a, progress={"message": f"step {i}", "current": i, "total": 4})
            env.check(body.get("can_continue") is True, f"heartbeat {i}: {body}", wid)
        w.complete_activity(a, "beat")
        expected_attempts = 1
    else:
        if order == "heartbeat-stops":
            w.heartbeat_activity(a, progress={"message": "started", "current": 0, "total": 4})
        retry = env.activity(w, wid=wid, timeout=30)
        env.check(retry.get("attempt_number") == 2, f"retry attempt {retry.get('attempt_number')}", wid)
        status, body = w.complete_activity(a, "stale", expect=range(200, 500))
        env.check(body.get("recorded") is not True and status >= 400, f"stale attempt accepted: {status} {body}", wid)
        status, body = w.heartbeat_activity(a, expect=range(200, 500))
        env.check(body.get("can_continue") is not True, f"stale attempt may continue: {body}", wid)
        w.complete_activity(retry, "beat")
        expected_attempts = 2
    t = env.turn(w, wid)
    done = t.history.first("ActivityCompleted")
    t.complete_workflow({"result": _result(done["payload"])})
    t.finish()
    h = env.check_run(wid, "completed", {"result": "beat"})
    env.check(len(h.of("ActivityStarted")) == expected_attempts, f"attempts {len(h.of('ActivityStarted'))}", wid)


for _order in ("steady-heartbeats", "heartbeat-stops", "start-to-close-expires"):
    ordering("heartbeat-and-retry", _order)(lambda env, _o=_order: _hb_run(env, _o))


# =====================================================================
# 13. Terminate and cancel
# =====================================================================

scenario(
    "terminate-and-cancel",
    "Cancel asks a workflow to stop and gives it time to clean up; a run that no worker has taken closes at once. "
    "Terminate closes the run immediately, and leased work observes the closure with run_closed.",
    ["polyglot/worker-protocol#command-types", "polyglot/server-api-reference#workflow-commands"],
)


def _cancelled_at_once(env: Env) -> None:
    q = env.name("close")
    wid = env.name("close-wf")
    w = env.worker(q, ["raw.close"])
    env.cp.start("raw.close", wid, q, [])
    answer = env.cp.cancel(wid)
    env.check(answer.get("outcome") == "cancelled", f"cancel before the first turn: {answer}", wid)
    env.check(answer.get("cancellation_request") is None, f"a request without a cleanup: {answer}", wid)
    env.check_run(wid, "cancelled")
    env.no_turn(w, 1.5)


def _cancelled_with_cleanup(env: Env, order: str) -> None:
    q = env.name("close")
    wid = env.name("close-wf")
    w = env.worker(q, ["raw.close"], ["raw.block", "raw.clean"])
    env.cp.start("raw.close", wid, q, [])
    t = env.turn(w, wid)
    pending = order == "cancel-pending-activity"
    if pending:
        t.schedule("raw.block", [], start_to_close_timeout=120)
    else:
        t.timer(600)
    t.finish()
    a = env.activity(w, wid=wid) if pending else None

    answer = env.cp.cancel(wid, "raw protocol cancel", 1 if order == "cancel-cleanup-too-slow" else 60)
    request = answer.get("cancellation_request") or {}
    env.check(answer.get("outcome") == "cancellation_requested", f"cancel: {answer}", wid)
    env.check(answer.get("duplicate") is False, f"the first cancel is a duplicate: {answer}", wid)
    if order == "cancel-cleanup-too-slow":
        # The worker never answers, so the run closes when its time is over, and says why.
        env.check_run(wid, "cancelled")
        reason = env.describe(wid).get("closed_reason")
        env.check(reason == "cleanup_timed_out", f"closed_reason {reason}", wid)
        env.no_turn(w, 1.5)
        return
    if order == "cancel-twice":
        again = env.cp.cancel(wid, "another reason", 600)
        env.check(again.get("duplicate") is True, f"the second cancel: {again}", wid)
        env.check(again.get("cancellation_request") == request, f"the second cancel changed the request: {again}", wid)
        env.cp.terminate(wid, "raw protocol terminate")
        env.check_run(wid, "terminated")
        env.no_turn(w, 1.5)
        return

    t = env.turn(w, wid)
    body = w.deliver_cancellation(t.task, request["request_id"], 1, "activity" if pending else "timer")
    env.check(body.get("delivered") is True, f"delivery: {body}", wid)
    if pending:
        _, body = w.heartbeat_activity(a, expect=range(200, 500))
        env.check(body.get("cancel_requested") is True, f"activity heartbeat after the delivery: {body}", wid)
        _, body = w.complete_activity(a, "late", expect=range(200, 500))
        env.check(body.get("recorded") is not True, f"activity completion after the delivery recorded: {body}", wid)
    t.schedule("raw.clean", [])
    t.finish()
    env.check(env.describe(wid)["is_terminal"] is False, "the run closed before its cleanup", wid)
    w.complete_activity(env.activity(w, wid=wid), "cleaned")
    t = env.turn(w, wid)
    env.check(_result(t.history.first("ActivityCompleted")["payload"]) == "cleaned", "the cleanup's result", wid)
    t.complete_workflow(None)
    t.finish()
    env.check_run(wid, "cancelled")
    reason = env.describe(wid).get("closed_reason")
    env.check(reason == "cancelled", f"closed_reason {reason}", wid)
    env.no_turn(w, 1.5)


def _terminated(env: Env, order: str) -> None:
    q = env.name("close")
    wid = env.name("close-wf")
    w = env.worker(q, ["raw.close"], ["raw.block"])
    env.cp.start("raw.close", wid, q, [])
    t = env.turn(w, wid)
    if order == "terminate-leased-task":
        env.cp.terminate(wid, "raw protocol terminate")
        t.schedule("raw.block", [])
        body = t.finish(expect=range(200, 500))
        env.check(body.get("reason") == "run_closed", f"completion after terminate: {body}", wid)
        env.check(body.get("stop_reason") == "run_terminated", f"stop_reason {body.get('stop_reason')}", wid)
        env.check(body.get("can_continue") is False, "can_continue should be false", wid)
        env.check_run(wid, "terminated")
        return
    t.schedule("raw.block", [], start_to_close_timeout=120)
    t.finish()
    a = env.activity(w, wid=wid)
    env.cp.terminate(wid, "raw protocol terminate")
    env.check_run(wid, "terminated")
    _, body = w.heartbeat_activity(a, expect=range(200, 500))
    env.check(body.get("cancel_requested") is True, f"activity heartbeat after terminate: {body}", wid)
    env.check(body.get("run_closed_reason") == "terminated", f"run_closed_reason {body.get('run_closed_reason')}", wid)
    _, body = w.complete_activity(a, "late", expect=range(200, 500))
    env.check(body.get("recorded") is not True, f"activity completion after terminate recorded: {body}", wid)
    env.no_turn(w, 1.5)


ordering("terminate-and-cancel", "cancel-before-first-turn")(_cancelled_at_once)
for _order in ("cancel-pending-activity", "cancel-waiting-timer", "cancel-twice", "cancel-cleanup-too-slow"):
    ordering("terminate-and-cancel", _order)(lambda env, _o=_order: _cancelled_with_cleanup(env, _o))
for _order in ("terminate-pending-activity", "terminate-leased-task"):
    ordering("terminate-and-cancel", _order)(lambda env, _o=_order: _terminated(env, _o))


# =====================================================================
# 14. Worker heartbeats, the stale window and registering again (server issues 2033 and 2034, pull request 2036)
# =====================================================================

scenario(
    "worker-registration",
    "A worker's own heartbeats leave its open polls alone and another process's heartbeat ends them; the current "
    "registration token still polls after the stale window; registering again keeps a running activity's lease.",
    [
        "worker-protocol OpenAPI heartbeatWorker, EmptyPoll and LeaseRegistrationToken",
        "polyglot/worker-protocol#lease-registration-token",
        "polyglot/namespace-auth-workers#worker-registration-contract",
        "polyglot/server-config-reference (DW_WORKER_STALE_AFTER_SECONDS)",
        "durable-workflow/.github issue 892, for what the docs leave out",
    ],
)

PROCESS = {"process_id": 4101, "host": "raw-host", "process_started_at": "2026-01-01T00:00:00Z"}
OTHER_PROCESS = {"process_id": 4202, "host": "raw-host", "process_started_at": "2026-01-01T00:01:00Z"}


def _open_poll(env: Env, w, kind: str, token: bool = True):
    return env.background(f"{kind} poll", lambda: w.poll(kind, 20, token))


def _beat_while_open(env: Env, w, polls: dict) -> None:
    """Send the worker's own heartbeats while its polls are open. No poll may end."""
    time.sleep(0.5)
    for i in range(3):
        w.heartbeat()
        time.sleep(0.5)
        for kind, poll in polls.items():
            if poll.done():
                status = poll.result().get("poll_status")
                raise ScenarioFailure(f"the open {kind} poll ended with {status!r} after the worker's heartbeat {i + 1}")


def _leased(env: Env, answer: dict, what: str, wid: str) -> dict:
    task = answer.get("task") or {}
    env.check(
        answer.get("poll_status") == "leased" and task.get("workflow_id", wid) == wid,
        f"{what} answered {answer.get('poll_status')!r} {answer.get('reason')!r} instead of leasing the task",
        wid,
    )
    return task


def _finish_with_activity(env: Env, w, wid: str) -> None:
    t = env.turn(w, wid)
    t.complete_workflow({"result": _result(t.history.first("ActivityCompleted")["payload"])})
    t.finish()
    h = env.check_run(wid, "completed", {"result": "worked"})
    env.check(len(h.of("ActivityStarted")) == 1, f"attempts {len(h.of('ActivityStarted'))}, expected 1", wid)


def _open_polls_run(env: Env, process) -> None:
    q = env.name("reg")
    wid = env.name("reg-wf")
    w = env.worker(q, ["raw.reg"], ["raw.work"], process=process)
    polls = {kind: _open_poll(env, w, kind) for kind in ("workflow", "activity")}
    _beat_while_open(env, w, polls)
    env.cp.start("raw.reg", wid, q, [])
    t = Turn(env, w, _leased(env, polls["workflow"].result(), "the open workflow poll", wid))
    t.schedule("raw.work", [], start_to_close_timeout=60)
    t.finish()
    a = _leased(env, polls["activity"].result(), "the open activity poll", wid)
    w.complete_activity(a, "worked")
    _finish_with_activity(env, w, wid)


@ordering("worker-registration", "heartbeat-without-identity")
def _(env: Env) -> None:
    _open_polls_run(env, None)


@ordering("worker-registration", "heartbeat-same-process")
def _(env: Env) -> None:
    _open_polls_run(env, PROCESS)


@ordering("worker-registration", "heartbeat-another-process")
def _(env: Env) -> None:
    q = env.name("reg")
    wid = env.name("reg-wf")
    w = env.worker(q, ["raw.reg"], process=PROCESS)
    # The poll leaves out the registration token, which is optional on a workflow poll. The docs don't say what
    # another process's heartbeat does to a poll that carries it (README, "Docs gaps").
    poll = _open_poll(env, w, "workflow", token=False)
    _beat_while_open(env, w, {"workflow": poll})
    w.heartbeat(OTHER_PROCESS)
    status = poll.result().get("poll_status")
    env.check(status == "stale_worker_registration", f"the poll of the replaced process ended with {status!r}")
    # OpenAPI EmptyPoll: "register again before polling".
    w.register()
    env.cp.start("raw.reg", wid, q, [])
    t = env.turn(w, wid)
    t.complete_workflow("done")
    t.finish()
    env.check_run(wid, "completed", "done")


@ordering("worker-registration", "poll-after-stale-window")
def _(env: Env) -> None:
    q = env.name("reg")
    wid = env.name("reg-wf")
    w = env.worker(q, ["raw.reg"])
    # The activity poll needs its own silent worker, because the workflow poll is contact from the first one.
    aw = env.worker(q, [], ["raw.work"], label="a")
    w.heartbeat()
    window = aw.heartbeat()["stale_after_seconds"]
    time.sleep(window + 1)
    pollers = {p["worker_id"]: p["is_stale"] for p in env.cp.task_queue(q)["pollers"]}
    env.check(pollers == {w.worker_id: True, aw.worker_id: True}, f"not stale after {window + 1}s: {pollers}")
    env.cp.start("raw.reg", wid, q, [])
    answer = w.poll("workflow", 5, expect=range(200, 500))
    t = Turn(env, w, _leased(env, answer, "a workflow poll after the stale window", wid))
    t.schedule("raw.work", [], start_to_close_timeout=60)
    t.finish()
    answer = aw.poll("activity", 5, expect=range(200, 500))
    a = _leased(env, answer, "an activity poll after the stale window", wid)
    aw.complete_activity(a, "worked")
    _finish_with_activity(env, w, wid)


@ordering("worker-registration", "register-again-during-activity")
def _(env: Env) -> None:
    q = env.name("reg")
    wid = env.name("reg-wf")
    w = env.worker(q, ["raw.reg"], ["raw.work"], process=PROCESS)
    env.cp.start("raw.reg", wid, q, [])
    t = env.turn(w, wid)
    t.schedule("raw.work", [], start_to_close_timeout=60)
    t.finish()
    a = env.activity(w, wid=wid)
    w.register()
    # The token rotates; the running activity keeps its attempt and reports with the new token.
    status, body = w.heartbeat_activity(a, expect=range(200, 500))
    env.check(body.get("can_continue") is True, f"activity heartbeat after registering again: {status} {body}", wid)
    again = w.poll_activity(1)
    env.check(again is None, f"the running activity was offered again: {again}", wid)
    status, body = w.complete_activity(a, "worked", expect=range(200, 500))
    env.check(body.get("recorded") is True, f"activity result after registering again: {status} {body}", wid)
    _finish_with_activity(env, w, wid)


# =====================================================================
# 15. Starting a workflow ID whose run is open
# =====================================================================

scenario(
    "duplicate-start",
    "A start with the ID of an open run is refused, or returns that run with use-existing; either way the run keeps "
    "its input, its worker can follow the history, and the run completes.",
    [
        "defining-workflows/starting-workflows#duplicate-policy",
        "defining-workflows/starting-workflows#what-the-server-records-and-refuses",
        "polyglot/history-events#start-and-close",
        "polyglot/workflow-task-commands#step-sequences",
    ],
)


def _duplicate_start(env: Env, wid: str, q: str, run_id: str, policy: str | None) -> None:
    """Start the open run's ID again with other input. No policy means the default, which refuses."""
    if policy == "use-existing":
        body = env.cp.start("raw.dup", wid, q, ["duplicate"], duplicate_policy=policy)
        env.check(body.get("outcome") == "returned_existing_active", f"use-existing gave {body.get('outcome')}", wid)
        env.check(body.get("run_id") == run_id, f"use-existing returned run {body.get('run_id')}", wid)
    else:
        try:
            body = env.cp.start("raw.dup", wid, q, ["duplicate"])
        except ProtocolError as exc:
            if exc.status != 409 or exc.reason != "instance_already_started":
                raise
        else:
            raise ScenarioFailure(f"the duplicate start was not refused: {body.get('outcome')}", env.diagnose(wid))
    env.check(env.describe(wid).get("run_id") == run_id, "the workflow ID now names another run", wid)


def _follow(env: Env, t: Turn, steps: int, recorded: tuple | None) -> None:
    """Check that the claimed history is one a replayer can follow, with `steps` finished steps.

    `recorded` is the (event type, outcome) the duplicate start left on the run, if it came before this task.
    """
    h, wid = t.history, t.wid
    sequences = [e["sequence"] for e in h.events]
    env.check(sequences == list(range(1, len(h) + 1)), f"the worker's history is not contiguous: {sequences}", wid)
    env.check(t.args == ["original"], f"the task carries input {t.args!r}", wid)
    # workflow-task-commands "Step sequences": replay matches each step by the sequence on its event.
    scheduled = [e["payload"].get("sequence") for e in h.of("ActivityScheduled", "TimerScheduled")]
    finished = [e["payload"].get("sequence") for e in h.of("ActivityCompleted", "TimerFired")]
    expected = list(range(1, steps + 1))
    env.check(scheduled == finished == expected, f"steps scheduled {scheduled}, finished {finished}", wid)
    if recorded:
        event_type, outcome = recorded
        found = h.of(event_type, outcome=outcome)
        env.check(len(found) == 1, f"{len(found)} {event_type} events with outcome {outcome}, expected 1", wid)
        # The docs give the event no step sequence, so it can't be taken for a step.
        env.check("sequence" not in found[0]["payload"], f"{event_type} carries a step sequence", wid)


def _duplicate_run(env: Env, moment: str, policy: str | None = None, first_step: str = "activity") -> None:
    q = env.name("dup")
    wid = env.name("dup-wf")
    w = env.worker(q, ["raw.dup"], ["raw.step"])
    run_id = env.cp.start("raw.dup", wid, q, ["original"])["run_id"]
    if policy == "use-existing":
        event = ("StartAccepted", "returned_existing_active")
    else:
        event = ("StartRejected", "rejected_duplicate")
    recorded = None

    def at(now: str) -> None:
        nonlocal recorded
        if now == moment:
            _duplicate_start(env, wid, q, run_id, policy)
            recorded = event

    at("before-first-turn")
    t = env.turn(w, wid)
    _follow(env, t, 0, recorded)
    at("first-task-leased")
    if first_step == "timer":
        t.timer(4)
    else:
        t.schedule("raw.step", ["one"], start_to_close_timeout=60)
    t.finish()
    a = env.activity(w, wid=wid) if first_step == "activity" else None
    at("run-waiting")
    # The docs name no workflow task for either event, so only the step wakes the run (README, "Docs gaps").
    env.no_turn(w, 1.0)
    if a:
        w.complete_activity(a, "one")
    if moment == "paging-history":
        # The claim brings the first page, the start is refused, and the worker fetches the other pages.
        task = _leased(env, w.poll("workflow", 15, history_page_size=2), "the workflow poll", wid)
        env.check(bool(task.get("next_history_page_token")), "the history came in one page", wid)
        at("paging-history")
        t = Turn(env, w, task)
        # Whether pages of this claim include the new event is not documented, so only later tasks are checked for it.
        _follow(env, t, 1, None)
    else:
        t = env.turn(w, wid)
        _follow(env, t, 1, recorded)
    t.schedule("raw.step", ["two"], start_to_close_timeout=60)
    t.finish()
    a = env.activity(w, wid=wid)
    w.complete_activity(a, "two")
    t = env.turn(w, wid)
    _follow(env, t, 2, recorded)
    at("last-task-leased")
    results = [_result(e["payload"]) for e in t.history.of("ActivityCompleted")]
    t.complete_workflow({"input": t.args, "steps": results})
    t.finish()
    steps = ["one", "two"] if first_step == "activity" else ["two"]
    h = env.check_run(wid, "completed", {"input": ["original"], "steps": steps})
    env.check(len(h.of(event[0], outcome=event[1])) == 1, f"the run's history lacks {event[0]} {event[1]}", wid)


DUPLICATE_ORDERS = {
    "refused-while-activity-pending": ("run-waiting",),
    "refused-while-timer-pending": ("run-waiting", None, "timer"),
    "refused-before-first-turn": ("before-first-turn",),
    "refused-while-first-task-leased": ("first-task-leased",),
    "refused-while-paging-history": ("paging-history",),
    "refused-while-last-task-leased": ("last-task-leased",),
    "existing-returned-while-activity-pending": ("run-waiting", "use-existing"),
    "existing-returned-while-first-task-leased": ("first-task-leased", "use-existing"),
}
for _order, _case in DUPLICATE_ORDERS.items():
    ordering("duplicate-start", _order)(lambda env, _c=_case: _duplicate_run(env, *_c))


def run_one(base_url, token, namespace, scenario_name, ordering_name, verbose=False) -> dict:
    env = Env(base_url, token, namespace, verbose)
    started = time.monotonic()
    result = {"scenario": scenario_name, "ordering": ordering_name}
    try:
        SCENARIOS[scenario_name].orderings[ordering_name](env)
        result["outcome"] = "pass"
    except ScenarioFailure as exc:
        result["outcome"] = "stuck" if type(exc).__name__ == "Stuck" else "fail"
        result["error"] = str(exc)
        result["diagnostics"] = exc.diagnostics
    except ProtocolError as exc:
        result["outcome"] = "fail"
        result["error"] = str(exc)
    finally:
        env.close()
    result["seconds"] = round(time.monotonic() - started, 1)
    result["requests"] = len(env.t.exchanges)
    if result["outcome"] != "pass":
        result["log_tail"] = env.lines[-25:]
    return result
