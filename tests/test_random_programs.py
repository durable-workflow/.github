"""The random programs fit their SDK, the checker finds what it has to, and a shortened program still makes sense."""

import itertools
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "conformance/cancellation-matrix"), str(ROOT / "conformance/raw-protocol")]
import program_check  # noqa: E402
import program_shorten  # noqa: E402
import programs  # noqa: E402

RUN = "run-1"


def steps(value) -> list[dict]:
    return [step for some in program_shorten.lists(value) for step in some]


class Programs(unittest.TestCase):
    def test_a_seed_always_gives_the_same_program(self):
        for sdk in programs.CANNOT:
            self.assertEqual(programs.program(7, sdk), programs.program(7, sdk))

    def test_a_program_has_only_what_its_sdk_can_write(self):
        for seed in range(400):
            self.assertNotIn("condition", [member["op"] for step in steps(programs.program(seed, "python")) if step["op"] == "group" for member in step["members"]])
            self.assertFalse([step for step in steps(programs.program(seed, "rust")) if step["op"] == "group" and step.get("policy") and "child" in [member["op"] for member in step["members"]]])

    def test_go_and_php_get_no_group_that_they_refuse_in_a_scope(self):
        for seed in range(400):
            scopes = [step for step in steps(programs.program(seed, "go")) if step["op"] in ("scope", "shield")]
            self.assertFalse([step for step in steps(scopes) if step["op"] in ("group", "race", "start", "join")])
            scopes = [step for step in steps(programs.program(seed, "php")) if step["op"] == "scope"]
            self.assertFalse([member for step in steps(scopes) if step["op"] in ("group", "race") for member in step["members"] if member["op"] == "child"])

    def test_a_local_activity_is_only_where_its_sdk_takes_one(self):
        for seed in range(400):
            for sdk in ("python", "rust", "typescript"):
                scopes = [step for step in steps(programs.program(seed, sdk)) if step["op"] == "scope"]
                self.assertFalse([step for step in steps(scopes) if step.get("local")])

    def test_each_cancellation_from_outside_has_its_scope(self):
        for seed in range(400):
            program = programs.program(seed, "typescript")
            during = {step.get("id") for step in steps(program["steps"])} | {"run", "nothing"}
            for act in program["outside"]:
                self.assertLessEqual({*act["cancel"], act.get("after", "run")}, during)

    def test_the_numbers_of_named_programs_are_the_ones_in_the_guide(self):
        guide = (ROOT / "conformance/cancellation-matrix/random-programs.md").read_text()
        for name, sdk in (("Go", "go"), ("PHP", "php"), ("Python", "python"), ("Rust", "rust"), ("TypeScript", "typescript")):
            self.assertIn(f"| {name} | {len(programs.named(sdk))} |", guide)


class Shorter(unittest.TestCase):
    def test_nothing_waits_for_a_cancellation_that_is_gone(self):
        for seed in range(60):
            program = programs.program(seed, "typescript")
            cancels = sum(step["op"] == "cancel" for step in steps(program))
            for made in program_shorten.shorter(program):
                self.assertLess(program_shorten.size(made), program_shorten.size(program))
                left = program_shorten.ids(made)
                for act in made["outside"]:
                    self.assertLessEqual({*act["cancel"], act.get("after", "run")}, left)
                for act in program["outside"]:
                    if act not in made["outside"]:
                        self.assertFalse(set(act["cancel"]) <= left)
                self.assertLessEqual(sum(step["op"] == "cancel" for step in steps(made)), cancels)


def event(second: int, kind: str, **payload) -> dict:
    return {"event_type": kind, "timestamp": f"2027-01-01T00:00:{second:02}+00:00", "payload": payload}


BEGAN = program_check.History([event(0, "x")]).events[0][0]


def found(*, history: list[dict] = (), calls: list[dict] = (), lines: list[dict] = (), lost: list = (), before: dict | None = None, did: list = (), stop: tuple[float, float] = (50, 51), beats: list[float] = (), sent: list[tuple] = (), **run) -> list[str]:
    """What is wrong with one run that one worker had. Another one may have had it `before`."""
    said = lambda lines: [(BEGAN + line.pop("at"), json.dumps(line)) for line in map(dict, lines)]
    worker = {"name": "w1", "calls": [call | {"at": BEGAN + call["at"]} for call in calls], "lines": said(lines),
              "output": [], "broken": [], "lost": [(BEGAN + since, until and BEGAN + until) for since, until in lost], "beats": {"w1": [BEGAN + at for at in beats]}, "sent": [(BEGAN + at, "t1", what) for at, what in sent], "told": BEGAN + stop[0], "shutdown": 10, "ended": BEGAN + stop[1], "code": 0}
    others = [] if before is None else [worker | {"name": "w0", "lines": said(before.get("lines", [])), "calls": [call | {"at": BEGAN + call["at"]} for call in before["calls"]], "lost": [(BEGAN + since, until and BEGAN + until) for since, until in before["lost"]]}]
    run = {"id": "p-1", "run": RUN, "program": {"id": "1", "steps": []}, "history": list(history) or [event(7, "WorkflowCompleted")], "children": [], "replay": [], "open": False, "status": "completed"} | run
    return [fault["kind"] for fault in program_check.check({"workers": [worker, *others], "runs": [run], "did": list(did)}).faults]


def call(at: int, route: str, kind: str = "workflow", status: int = 200, **more) -> dict:
    return {"at": at, "kind": kind, "task": "t1", "route": route, "status": status, "run_id": RUN} | more


class Check(unittest.TestCase):
    def test_a_healthy_run_has_no_fault(self):
        self.assertEqual(found(calls=[call(1, "poll"), call(2, "complete")]), [])

    def test_a_refusal_needs_a_reason_in_the_history(self):
        refused = [call(1, "poll"), call(2, "complete", status=409, answer={"reason": "task_not_leased"})]
        self.assertEqual(found(calls=refused), ["refused: workflow complete task_not_leased"])
        cancelled = [event(2, "CooperativeCancellationRequested"), event(3, "CooperativeCancellationDelivered"), event(9, "WorkflowCancelled")]
        self.assertNotIn("refused: workflow complete task_not_leased", found(calls=refused, history=cancelled, status="cancelled"))

    def test_a_heartbeat_may_arrive_just_after_the_activity_ended(self):
        calls = [call(1, "poll", "activity"), call(2, "complete", "activity"),
                 call(2, "renew-lease", "activity", 409, answer={"reason": "attempt_closed", "activity_attempt_id": "a1"})]
        self.assertEqual(found(calls=calls, history=[event(2, "ActivityCompleted", activity_attempt_id="a1")]), [])
        self.assertEqual(found(calls=calls, history=[event(2, "ActivityCompleted", activity_attempt_id="other")]), ["refused: activity renew-lease attempt_closed"])

    def test_a_task_without_an_answer_needs_a_lost_worker(self):
        self.assertEqual(found(calls=[call(1, "poll")]), ["no answer to a workflow task"])
        self.assertEqual(found(calls=[call(1, "poll")], lost=[(2, None)]), [])

    def test_an_activity_runs_again_only_for_a_reason(self):
        twice = [{"at": at, "what": what, "run": RUN, "id": 3, "call": name, "attempt": 1, "how": "returned"}
                 for at, what, name in ((1, "start", "a"), (2, "end", "a"), (3, "start", "b"), (4, "end", "b"))]
        self.assertEqual(found(lines=twice), ["an activity ran twice"])
        self.assertEqual(found(lines=twice, lost=[(1, 2)]), [])
        # It was killed after the function's end, and nothing of it had reached the Server.
        self.assertEqual(found(lines=twice, lost=[(2.5, None)]), [])
        self.assertEqual(found(lines=twice, lost=[(3.5, None)]), ["an activity ran twice"])
        told = [call(2.2, "complete", "activity", activity_attempt_id="a")]
        self.assertIn("an activity ran twice", found(lines=twice, calls=told, lost=[(2.5, None)]))
        # A worker that stood still sends its report later. The Server has given the activity to another one.
        late = [call(3.3, "complete", "activity", activity_attempt_id="a")]
        self.assertNotIn("an activity ran twice", found(lines=twice, calls=late, lost=[(2.5, 3.2)]))
        self.assertIn("an activity ran twice", found(lines=twice, calls=late, lost=[(2.5, 2.8)]))
        # It stood still until the lease was over that it knew of. Its last renewal counts only a second longer.
        for lease, explained in ((3, True), (5, False)):
            again = [event(3, "ActivityRetryScheduled", activity_execution_id="e", activity_attempt_id="a", lease_expires_at=f"2027-01-01T00:00:0{lease}+00:00"), event(7, "WorkflowCompleted")]
            self.assertEqual("an activity ran twice" not in found(lines=twice, history=again, lost=[(2.1, 2.8)]), explained)

    def test_the_same_attempt_can_be_delivered_again(self):
        began, ended = event(2, "ActivityStarted", activity_execution_id="e", activity_attempt_id="a1"), event(40, "WorkflowCompleted")
        polls = [call(1, "poll", "activity", activity_attempt_id="a1"), call(2, "poll", "activity", activity_attempt_id="a1")]
        never = "the function of an activity never began"
        self.assertNotIn(never, found(calls=polls, history=[began, ended], lost=[(2.1, None)]))
        self.assertIn(never, found(calls=polls, history=[began, ended]))

    def test_a_worker_may_be_stopped_while_a_local_activity_runs_alone(self):
        program = {"id": "1", "steps": [{"op": "activity", "id": 5, "local": True, "attempts": 2}]}
        attempt = [{"at": 2, "what": "start", "run": RUN, "id": 5, "call": "a", "attempt": 1}, {"at": 3, "what": "end", "run": RUN, "id": 5, "call": "a", "attempt": 1, "how": "failed"}]
        def faults(next_one, polled=1, **more):
            return found(**{"program": program, "lines": attempt, "stop": (4, 14), "calls": [call(polled, "poll")], "before": {"calls": [call(next_one, "poll"), call(next_one + 1, "complete")], "lost": []}, "history": [event(40, "WorkflowCompleted")]} | more)
        never = "no answer to a workflow task"
        # The worker renewed its lease until it ended at 14, and the lease lasts 10 seconds.
        for next_one, explained in ((14.5, True), (25, True), (26.5, False)):
            self.assertEqual(never not in faults(next_one), explained, next_one)
        self.assertIn(never, faults(25, stop=(4, 5)), "it ended long before the activity's time was up")
        self.assertIn(never, faults(25, polled=4.5), "it got the task after it was asked to stop")
        self.assertIn(never, faults(25, lines=[]), "no local activity was running")

    def test_an_activity_goes_by_its_session(self):
        wrong = "an activity didn't go by its session"
        program = next(one for one in programs.sessions() if one["id"] == "session.closed")
        ran = [{"at": at, "what": what, "run": RUN, "id": number, "call": str(number), "attempt": 1, "how": "returned"} for number in (5, 6, 9) for at, what in ((number, "start"), (number + 1, "end"))]
        self.assertIn(wrong, found(program=program, lines=ran), "the session was closed")
        self.assertNotIn(wrong, found(program=program, lines=[line for line in ran if line["id"] != 6]))
        self.assertIn(wrong, found(program=program, lines=[line for line in ran if line["id"] == 9]), "the first one never ran")

    def test_a_stopping_worker_may_leave_a_cancelled_run_to_another_one(self):
        def faults(cancelled, next_one):
            history = [event(cancelled, "CooperativeCancellationRequested"), event(next_one + 1, "CooperativeCancellationDelivered"), event(next_one + 2, "WorkflowCancelled")]
            return found(history=history, status="cancelled", stop=(3, 6), calls=[call(1, "poll")], before={"calls": [call(next_one, "poll"), call(next_one + 1, "complete")], "lost": []})
        never = "no answer to a workflow task"
        self.assertNotIn(never, faults(4, 5))
        self.assertIn(never, faults(4, 7), "nobody had it for three seconds")
        self.assertIn(never, faults(1, 5), "it was cancelled long before")

    def test_a_stopping_worker_keeps_what_it_runs(self):
        """It was asked to stop at 3, and its time is 10 seconds. Until then it isn't lost (durable-workflow/.github#1045)."""
        def twice(ended, again, how="stopped", stop=(3, 20), local=True):
            program = {"id": "1", "steps": [{"op": "activity", "id": 5, "local": local, "attempts": 3}]}
            own = [{"at": 2, "what": "start", "run": RUN, "id": 5, "call": "a", "attempt": 1, "local": local}] + ([{"at": ended, "what": "end", "run": RUN, "id": 5, "call": "a", "attempt": 1, "how": how}] if ended else [])
            other = {"lines": [{"at": again, "what": "start", "run": RUN, "id": 5, "call": "b", "attempt": 2, "local": local}, {"at": again + 1, "what": "end", "run": RUN, "id": 5, "call": "b", "attempt": 2, "how": "returned"}]}
            return "an activity ran twice" in found(program=program, lines=own, stop=stop, before={"calls": [], "lost": []} | other, history=[event(40, "WorkflowCompleted")])
        for local in (True, False):
            self.assertTrue(twice(8, 7, local=local), "another worker got it while the first one still ran it")
            self.assertTrue(twice(6, 7, local=local), "the worker ended it too early")
            self.assertFalse(twice(13, 13.5, local=local), "its time was over")
            self.assertFalse(twice(None, 5, stop=(3, 4), local=local), "the worker was gone")

    def test_a_stopping_worker_says_that_it_is_alive(self):
        silent = "a stopping worker fell silent"
        self.assertEqual(found(stop=(3, 48), beats=[1, 14, 30, 43]), [])
        self.assertEqual(found(stop=(3, 48), beats=[1]), [silent])
        self.assertEqual(found(stop=(3, 48), beats=[1, 14, 27]), [silent])
        self.assertEqual(found(stop=(3, 13), beats=[1]), [])

    def test_a_busy_worker_says_that_it_is_alive(self):
        silent = "a worker fell silent"
        self.assertEqual(found(beats=[1, 14, 30, 43]), [])
        self.assertEqual(found(beats=[1, 14, 37, 43]), [silent])
        self.assertEqual(found(beats=[1, 14, 37, 43], lost=[(20, 22)]), [])

    def test_a_worker_reports_the_end_of_a_local_activity_at_once(self):
        """Also while the Server takes its time for another answer."""
        def faults(sent, how="returned", attempts=1, **step):
            activity = {"op": "activity", "id": 5, "local": True, "attempts": attempts} | step
            lines = [{"at": 1, "what": "start", "run": RUN, "id": 5, "call": "a", "attempt": 1, "local": True}, {"at": 3, "what": "end", "run": RUN, "id": 5, "call": "a", "attempt": 1, "how": how, "local": True}]
            return [fault for fault in found(calls=[call(0.5, "poll"), call(6, "complete")], lines=lines, sent=sent, program={"id": "1", "slow": "answer", "steps": [activity]}) if "reported late" in fault]
        late = ["the end of a local activity was reported late"]
        self.assertEqual(faults([(3.2, "complete")]), [])
        self.assertEqual(faults([(4, "complete")]), late)
        self.assertEqual(faults([(2, "complete"), (3.2, "heartbeat")]), late)
        self.assertEqual(faults([(4, "complete")], how="failed", attempts=2), [], "the worker waits for the next attempt")
        policy = {"on_cancel": "try_cancel"}
        self.assertEqual(faults([(3.2, "local-activities/a/outcome"), (4, "complete")], **policy), [])
        self.assertEqual(faults([(3.2, "local-activities/b/outcome"), (4, "local-activities/a/outcome")], **policy), late)
        self.assertEqual(faults([(4, "local-activities/a/outcome")], how="failed", attempts=2, **policy), late)

    def test_a_heartbeat_may_cross_the_end_of_a_local_activity(self):
        """A process beside the function had sent it, and the end of the function answered the workflow task."""
        def faults(at=3.3, outcome=3, ended=2.9, task="t1", status="completed"):
            lines = [{"at": 1, "what": "start", "run": RUN, "id": 5, "call": "a", "attempt": 1, "local": True}, {"at": ended, "what": "end", "run": RUN, "id": 5, "call": "a", "attempt": 1, "how": "returned", "local": True}]
            calls = [call(0.5, "poll"), call(outcome, "local-activities/a/outcome") | {"task": task}, call(at, "heartbeat", status=409, answer={"reason": "task_not_leased", "task_status": status})]
            return [fault for fault in found(calls=calls, lines=lines, program={"id": "1", "steps": [{"op": "activity", "id": 5, "local": True}]}) if fault.startswith("refused")]
        refused = ["refused: workflow heartbeat task_not_leased"]
        self.assertEqual(faults(), [])
        self.assertEqual(faults(at=3.6), refused, "it came too late")
        self.assertEqual(faults(outcome=3.4), refused, "nothing had answered the task by then")
        self.assertEqual(faults(ended=3.4), refused, "the function still ran")
        self.assertEqual(faults(task="t2"), refused, "another task was answered")
        self.assertEqual(faults(status="ready"), refused, "the worker had lost the task")

    def test_an_activity_survives_that_the_server_is_away(self):
        program = {"id": "1", "away": "cut", "steps": [{"op": "activity", "id": 5, "attempts": 1}]}
        def lines(end, how="returned"):
            return [{"at": 1, "what": "start", "run": RUN, "id": 5, "call": "a", "attempt": 1}, {"at": end, "what": "end", "run": RUN, "id": 5, "call": "a", "how": how}]
        did = [{"at": BEGAN + 2, "what": "away", "how": "cut"}, {"at": BEGAN + 4, "what": "back", "how": "cut"}]
        self.assertEqual(found(program=program, lines=lines(5), did=did), [])
        self.assertEqual(found(program=program, lines=lines(3), did=did), ["not tried"])
        self.assertEqual(found(program=program, lines=lines(5, "stopped"), did=did), ["an activity didn't survive that the Server was away"])
        # It counts only if a heartbeat was due meanwhile, and could still be repeated in time.
        for limit, every, tried in ((8, 2500, True), (8, 4500, False), (3, 2500, False)):
            program["steps"][0].update(heartbeat=limit, every=every)
            self.assertEqual(found(program=program, lines=lines(5), did=did), [] if tried else ["not tried"])

    def test_an_activity_can_time_out_before_its_first_attempt(self):
        late = [call(1, "poll", "activity", activity_attempt_id="a1"), call(3, "admit", "activity", 409, activity_attempt_id="a1", answer={"reason": "task_not_leased"})]
        refused = "refused: activity admit task_not_leased"
        self.assertNotIn(refused, found(calls=late, history=[event(2, "ActivityTimedOut", activity_execution_id="e", activity_attempt_id=None, task={"id": late[0]["task"]})]))
        self.assertIn(refused, found(calls=late, history=[event(2, "ActivityTimedOut", activity_execution_id="e", activity_attempt_id=None, task={"id": "other"})]))

    def test_only_the_driver_can_have_lost_a_worker(self):
        """An SDK that gives up an activity by itself says the same as the Server does about a dead worker."""
        from rawproto import avro
        program = {"id": "1", "steps": [{"op": "activity", "id": 3, "attempts": 2}]}
        history = [event(1, "ActivityScheduled", activity_execution_id="e", arguments=avro.envelope([{"id": 3}])), event(2, "ActivityStarted", activity_execution_id="e", activity_attempt_id="a1"),
                   event(4, "ActivityFailed", activity_execution_id="e", activity_attempt_id="a1", attempt_number=1, exception_type="worker_lost", message="gone"), event(5, "WorkflowCompleted")]
        tried = {"program": program, "history": history, "calls": [call(2, "poll", "activity", activity_attempt_id="a1"), call(4, "fail", "activity")]}
        began = [{"at": 2, "what": "start", "run": RUN, "id": 3, "call": "a1", "attempt": 1}, {"at": 3, "what": "end", "run": RUN, "id": 3, "call": "a1", "how": "stopped"}]
        healthy = "an activity lost its worker, but that worker was healthy"
        self.assertEqual(found(**tried, lines=began), [healthy])
        self.assertEqual(found(**tried), ["the function of an activity never began", healthy])
        self.assertEqual(found(**tried, lost=[(3, None)]), [])
        self.assertEqual(found(**tried, lines=began, lost=[(0, 1)]), [healthy])

    def test_a_worker_that_is_lost_later_does_not_explain_a_task_without_an_answer(self):
        tasks = {"calls": [call(1, "poll")], "before": {"calls": [call(12, "poll"), call(13, "complete")], "lost": []}}
        self.assertEqual(found(**tasks, lost=[(20, None)]), ["no answer to a workflow task"])
        self.assertEqual(found(**tasks, lost=[(5, None)]), [])

    def test_an_activity_has_all_its_attempts_and_keeps_its_text(self):
        from rawproto import avro
        program = {"id": "1", "steps": [{"op": "activity", "id": 3, "fails": 3, "attempts": 3}]}
        scheduled = event(1, "ActivityScheduled", activity_execution_id="e", arguments=avro.envelope([{"id": 3}]))
        for attempt, text, wrong in ((3, "unlucky 3 \ufffd", []), (1, "unlucky 3", ["an activity failed before its last attempt"]), (3, "no handler", ["an activity failed for another reason"])):
            failed = event(2, "ActivityFailed", activity_execution_id="e", attempt_number=attempt, message=text)
            self.assertEqual(found(program=program, history=[scheduled, failed, event(5, "WorkflowCompleted")]), wrong)

    def test_a_run_cannot_complete_if_it_was_cancelled_before_its_last_step_ended(self):
        from rawproto import avro
        program = {"id": "1", "steps": [{"op": "activity", "id": 3}]}
        began, asked = event(1, "ActivityScheduled", activity_execution_id="e", arguments=avro.envelope([{"id": 3}])), event(2, "CooperativeCancellationRequested")
        ended, left = event(3, "ActivityCompleted", activity_execution_id="e"), event(9, "WorkflowCompleted")
        self.assertEqual(found(program=program, history=[began, asked, ended, left]), ["a run completed although it was cancelled"])
        self.assertEqual(found(program=program, history=[began, ended, asked, left]), [])
        # A local activity ends before its task does, and history gets both at once.
        local = event(3, "ActivityScheduled", activity_execution_id="e", arguments=avro.envelope([{"id": 3}]))
        self.assertEqual(found(program=program, history=[asked, local, ended, left]), [])

    def test_a_local_activity_runs_again_only_if_the_server_never_got_it(self):
        twice = [{"at": at, "what": what, "run": RUN, "id": 3, "call": name, "attempt": 1, "how": "returned", "local": True}
                 for at, what, name in ((2, "start", "a"), (2, "end", "a"), (5, "start", "b"), (5, "end", "b"))]
        calls = [call(1, "poll"), call(3, "complete"), call(4, "poll", task="t2"), call(6, "complete", task="t2")]
        refused = [calls[0], call(3, "complete", status=409, answer={"reason": "condition_wait_ended"}), *calls[2:]]
        self.assertEqual(found(lines=twice, calls=calls), ["an activity ran twice"])
        self.assertEqual(found(lines=twice, calls=refused), [])

    def test_a_side_effect_runs_again_only_if_the_server_never_got_it(self):
        twice = [{"at": at, "what": "effect", "run": RUN, "id": 3} for at in (2, 5)]
        calls = [call(1, "poll"), call(3, "complete"), call(4, "poll", task="t2"), call(6, "complete", task="t2")]
        waits = [calls[0], call(3, "fail", failure={"type": "WorkflowTaskWaitingForHistory"}), *calls[2:]]
        refused = [calls[0], call(3, "complete", status=409, answer={"reason": "condition_wait_ended"}), *calls[2:]]
        told = [event(3, "SignalReceived"), event(7, "WorkflowCompleted")]
        self.assertEqual(found(lines=twice[:1], calls=calls), [])
        self.assertEqual(found(lines=twice, calls=calls), ["a side effect ran twice"])
        self.assertEqual(found(lines=twice, calls=waits), ["a side effect ran twice"])
        self.assertEqual(found(lines=twice, calls=refused, history=told), [])
        self.assertEqual(found(lines=twice, calls=calls, lost=[(2, 3)]), [])

    def test_a_cancelled_scope_does_not_wait_for_a_step_from_outside(self):
        from rawproto import avro
        program = {"id": "1"} | next(one for one in programs.elsewhere() if one["id"] == "elsewhere.run.activity.outside")
        began = [event(1, "UpdateApplied", sequence=1, arguments=avro.envelope([5])), event(1, "ActivityScheduled", sequence=1, activity_execution_id="a", arguments=avro.envelope([{"id": 5}])), event(2, "CancellationScopeOpened", sequence=2, scope_id="s", parent_scope_id="root"),
                 event(3, "CancellationScopeRequested", scope_id="s")]
        ended, told = event(7, "ActivityCompleted", sequence=1, activity_execution_id="a"), event(4, "CancellationScopeDelivered", scope_id="s", sequence=3)
        left = event(9, "WorkflowCompleted", output=avro.envelope([["", "scope 2 left"]]))
        kind = "a scope waited for a step although it was cancelled"
        opened = lambda at: [{"at": at, "what": "opened", "run": RUN, "scope": 2}]  # noqa: E731
        self.assertIn(kind, found(history=[*began, ended, left], program=program, lines=opened(2)))
        self.assertNotIn(kind, found(history=[*began, told, ended, left], program=program, lines=opened(2)))
        # It ended while the workflow still waited in another cancelled scope for a step that had to stop first.
        other = event(5, "CancellationScopeDeliveryPrepared", scope_id="t", sequence=4), event(8, "CancellationScopeDelivered", scope_id="t", sequence=4)
        self.assertNotIn(kind, found(history=[*began, other[0], ended, other[1], left], program=program, lines=opened(2)))
        # The scope around the one in which the workflow waits is cancelled.
        around = [*began[:2], event(2, "CancellationScopeOpened", sequence=2, scope_id="t", parent_scope_id="root"),
                  event(2, "CancellationScopeOpened", sequence=3, scope_id="s", parent_scope_id="t"), event(3, "CancellationScopeRequested", scope_id="t")]
        self.assertIn(kind, found(history=[*around, ended, left], program=program, lines=opened(2)))
        # Another scope, which was over when its cancellation was requested. The workflow waits beside it, not in it.
        beside = [*began[:2], event(2, "CancellationScopeOpened", sequence=2, scope_id="t", parent_scope_id="root"), event(3, "CancellationScopeRequested", scope_id="t"),
                  event(3, "CancellationScopeOpened", sequence=3, scope_id="s", parent_scope_id="root")]
        self.assertNotIn(kind, found(history=[*beside, ended, left], program=program, lines=opened(2)))
        # The step ended first, and the workflow had left the cancelled scope.
        self.assertNotIn(kind, found(history=[*began, ended, left], program=program, lines=opened(8)))

    def test_a_condition_goes_by_the_history(self):
        from rawproto import avro
        program = {"id": "1"} | next(one for one in programs.named("typescript") if one["id"] == "flag.timer.beside.close")
        began = [event(1, "TimerScheduled", sequence=1, timer_id="t", delay_seconds=3, fire_at="2027-01-01T00:00:04+00:00"), event(1, "ConditionWaitOpened", sequence=2, condition_wait_id="c", timeout_seconds=3),
                 event(1, "TimerScheduled", sequence=2, timer_id="u", delay_seconds=3, timer_kind="condition_timeout", fire_at="2027-01-01T00:00:04+00:00")]
        step, limit = event(4, "TimerFired", sequence=1, timer_id="t"), event(4, "TimerFired", sequence=2, timer_id="u", timer_kind="condition_timeout")
        for (first, second), says in itertools.product(((step, limit), (limit, step)), ("true", "false")):
            left = event(5, "WorkflowCompleted", output=avro.envelope([["", f"group 4 [null,{says}]"]]))
            faults = found(history=[*began, first, second, left], program=program)
            self.assertEqual("a condition didn't go by the history" in faults, (says == "true") != (first is step))

    def test_an_update_of_an_open_run_is_taken(self):
        ended = event(5, "WorkflowCompleted")
        self.assertEqual(found(history=[event(2, "UpdateRejected", update_name="note"), ended]), ["an update was rejected"])
        self.assertEqual(found(history=[ended, event(6, "UpdateRejected", update_name="note")]), [])

    def test_a_run_does_not_wait_longer_than_its_steps_need(self):
        timer = event(1, "TimerScheduled", timer_id="t", fire_at="2027-01-01T00:00:20+00:00")
        retry = event(1, "ActivityRetryScheduled", activity_execution_id="a", retry_backoff_seconds=1)
        waits = ["a run waits for nothing"]
        self.assertEqual(found(history=[timer, event(21, "TimerFired", timer_id="t"), event(22, "WorkflowCompleted")]), [])
        self.assertEqual(found(history=[timer, event(28, "TimerFired", timer_id="t"), event(29, "WorkflowCompleted")]), waits)
        self.assertEqual(found(history=[retry, event(3, "WorkflowCompleted")]), [])
        # A signal doesn't bring the run on.
        self.assertEqual(found(history=[retry, event(6, "SignalReceived"), event(11, "WorkflowCompleted")]), waits)
        self.assertEqual(found(history=[retry, event(11, "WorkflowCompleted")], lost=[(0, 2)]), [])
        condition = event(1, "ConditionWaitOpened", condition_wait_id="c", timeout_seconds=None)
        self.assertEqual(found(history=[condition, event(30, "ConditionWaitSatisfied", condition_wait_id="c"), event(31, "WorkflowCompleted")]), [])

    def test_a_step_that_ended_before_its_await_was_not_tried(self):
        from rawproto import avro
        began = [event(1, "TimerScheduled", sequence=1, timer_id="t", delay_seconds=1, fire_at="2027-01-01T00:00:02+00:00"),
                 event(1, "ActivityScheduled", sequence=2, activity_execution_id="e", arguments=avro.envelope([{"id": 5}]))]
        ended, left = event(4, "ActivityCompleted", sequence=2, activity_execution_id="e"), event(6, "WorkflowCompleted")
        program = {"id": "1", "steps": [{"op": "activity", "id": 5, "ms": 3000}]}
        for reached, wrong in ((3, []), (5, ["not tried"])):
            opened = [{"at": reached, "what": "opened", "run": RUN, "scope": 1}]
            self.assertEqual(found(history=[*began, ended, left], lines=opened, program=program | {"awaits": {"step": 5, "scope": 1}}), wrong)
            race = [*began, event(2, "SelectionResolved"), ended, left]
            self.assertEqual(found(history=race, calls=[call(reached, "poll"), call(reached, "complete")], program=program | {"awaits": {"step": 5, "race": 1}}), wrong)

    def test_an_await_in_a_shielded_scope_gives_what_the_program_expects(self):
        from rawproto import avro
        began = event(1, "ActivityScheduled", sequence=1, activity_execution_id="e", arguments=avro.envelope([{"id": 5}]))
        opened = [{"at": 2, "what": "opened", "run": RUN, "scope": 1}]
        for gave, wrong in (("did 5", []), ("cancelled", ["an await in a shielded scope gave the wrong end"]), ("nothing", ["not tried"])):
            history = [began, event(4, "ActivityCompleted", sequence=1, activity_execution_id="e"), event(5, "WorkflowCompleted", output=avro.envelope([["", f"join k {gave}"]]))]
            program = {"id": "1", "steps": [{"op": "activity", "id": 5, "ms": 3000}], "awaits": {"step": 5, "scope": 1, "gives": "did 5"}}
            self.assertEqual(found(history=history, lines=opened, program=program), wrong)

    def test_a_shielded_scope_gets_its_own_cancellation_first(self):
        from rawproto import avro
        began = [event(1, "ActivityScheduled", sequence=1, activity_execution_id="e", arguments=avro.envelope([{"id": 5}])), event(2, "CancellationScopeOpened", scope_id="outer"), event(2, "CancellationScopeOpened", scope_id="own")]
        own, other = event(3, "CancellationScopeDelivered", scope_id="own"), event(3, "CancellationScopeDelivered", scope_id="outer")
        ended, left = event(4, "ActivityCompleted", sequence=1, activity_execution_id="e"), event(5, "WorkflowCompleted", output=avro.envelope([["", "join k cancelled"]]))
        program = {"id": "1", "steps": [{"op": "activity", "id": 5, "ms": 3000}], "awaits": {"step": 5, "scope": 1, "gives": "cancelled", "own": True}}
        late = ["a shielded scope didn't get its own cancellation at once"]
        for history, wrong in (([own, other, ended], []), ([other, own, ended], late), ([other, ended], late), ([ended, event(5, "CancellationScopeDelivered", scope_id="own")], late)):
            self.assertEqual(found(history=[*began, *history, left], lines=[{"at": 2, "what": "opened", "run": RUN, "scope": 1}], program=program), wrong)

    def test_a_request_without_an_answer_may_fail_the_task_after_a_freeze(self):
        for name in ("WorkflowClaimAborted", "DurableWorkflow\\Worker\\WorkflowClaimAborted"):
            calls = [call(1, "poll"), call(9, "fail", failure={"type": name, "message": "no answer"})]
            self.assertEqual(found(calls=calls, lost=[(2, 8.9)]), [])
            self.assertEqual(found(calls=calls), [f"a workflow task failed: {name}"])

    def test_a_refused_retry_has_no_excuse(self):
        def refused(reason: str) -> list[str]:
            return found(calls=[call(1, "poll"), call(9, "local-activities/prepare", status=409, answer={"reason": reason})], lost=[(2, 8.9)])
        self.assertEqual(refused("lease_owner_mismatch"), [])
        self.assertEqual(refused("local_activity_retry_preparation_mismatch"), ["refused: workflow local-activities/prepare local_activity_retry_preparation_mismatch"])

    def test_an_attempt_of_a_frozen_worker_still_counts_for_a_while(self):
        calls = [call(10, "poll"), call(11, "local-activities/recover", status=409, answer={"reason": "local_activity_previous_attempt_live"})]
        before = [call(1, "poll"), call(9, "fail", failure={"type": "WorkflowClaimAborted", "message": "no answer"})]
        late = "refused: workflow local-activities/recover local_activity_previous_attempt_live"
        self.assertEqual(found(calls=calls, before={"calls": before, "lost": [(2, 8.9)]}), [])
        self.assertIn(late, found(calls=calls, before={"calls": before, "lost": []}))
        self.assertEqual(found(calls=calls), [late])
        # A third worker had the task in between and gave it back.
        between = [call(5, "poll"), call(6, "fail", failure={"type": "WorkflowClaimAborted", "message": "no answer"})]
        self.assertNotIn(late, found(calls=[*between, *calls], before={"calls": before[:1], "lost": [(2, 8.9)]}))

    def test_a_local_activity_is_interrupted_only_if_its_worker_was_lost(self):
        from rawproto import avro
        program = {"id": "1", "steps": [{"op": "activity", "local": True, "id": 5, "ms": 900, "attempts": 2, "fails": 1}]}

        def interrupted(attempt: int, lost: list) -> list[str]:
            history = [event(1, "ActivityScheduled", sequence=1, activity_execution_id="e", arguments=avro.envelope([{"id": 5}])), event(2, "ActivityStarted", activity_execution_id="e"),
                       event(12, "ActivityFailed", activity_execution_id="e", attempt_number=attempt, exception_type="interrupted", message="interrupted"), event(13, "WorkflowCompleted")]
            return found(history=history, calls=[call(1, "poll"), call(13, "complete")], lost=lost, program=program)
        self.assertEqual(interrupted(2, [(3, 11)]), [])
        self.assertIn("an activity failed for another reason", interrupted(2, []))
        self.assertEqual(interrupted(1, [(3, 11)]), ["an activity failed before its last attempt"])

    def test_a_step_may_begin_in_a_cancelled_scope_only_in_its_cleanup(self):
        from rawproto import avro
        cancelled = {"scope_id": "s"}
        history = [event(1, "CancellationScopeOpened", **cancelled), event(2, "CancellationScopeRequested", **cancelled), event(3, "CancellationScopeDelivered", **cancelled),
                   event(4, "ActivityScheduled", sequence=3, activity_execution_id="e", activity={"cancellation_scope_id": "s"}, arguments=avro.envelope([{"id": 5}])),
                   event(5, "ActivityCompleted", activity_execution_id="e"), event(6, "WorkflowCompleted")]
        step = {"op": "activity", "id": 5, "ms": 0}
        group = {"op": "group", "id": 4, "members": [step, {"op": "timer", "id": 6, "seconds": 1}]}
        for steps, clean, wrong in (([], [group], False), ([], [step], False), ([{"op": "shield", "steps": [group]}], [], False), ([group], [], True), ([], [{"op": "scope", "id": 7, "steps": [group]}], True)):
            kinds = found(history=history, program={"id": "1", "steps": [{"op": "scope", "id": 2, "steps": steps, "clean": clean}]})
            self.assertEqual("a step began in a cancelled scope: ActivityScheduled" in kinds, wrong, (steps, clean))

    def test_a_task_before_a_retry_is_due_needs_an_answer(self):
        retry = [event(1, "ActivityRetryScheduled", activity_execution_id="a"), event(4, "WorkflowCompleted")]
        refused = [call(1, "poll"), call(2, "local-activities/prepare", status=409, answer={"reason": "local_activity_retry_not_due"})]
        self.assertEqual(found(calls=refused, history=retry), ["no answer to a workflow task"])
        self.assertEqual(found(calls=[*refused, call(2, "fail", failure={"type": "WorkflowTaskWaitingForHistory"})], history=retry), [])
        self.assertEqual(found(calls=[*refused, call(2, "fail", failure={"type": "Other"})], history=retry), ["a workflow task failed: Other"])

    def test_a_run_that_stands_still_is_a_fault(self):
        self.assertEqual(found(stuck=[event(1, "TimerFired")]), ["a run stands still"])

    def test_a_step_of_a_cancelled_scope_has_to_be_stopped(self):
        history = [event(1, "ActivityScheduled", activity_execution_id="e1", cancellation_scope_id="s1", sequence=2), event(2, "CancellationScopeRequested", scope_id="s1")]
        self.assertEqual(found(history=history), ["a step of a cancelled scope wasn't stopped: ActivityScheduled"])
        self.assertEqual(found(history=[*history, event(3, "ActivityCancelled", activity_execution_id="e1")]), [])

    def test_a_cancelled_scope_has_to_tell_the_step_it_waits_for(self):
        from rawproto import avro
        for kind, began, ended in (("activity", "ActivityScheduled", "ActivityCompleted"), ("child", "ChildWorkflowScheduled", "ChildRunCompleted")):
            waits = {"steps": [{"op": "scope", "id": 1, "steps": [{"op": kind, "id": 5}]}]}
            shielded = {"steps": [{"op": "scope", "id": 1, "steps": [{"op": "shield", "steps": [{"op": kind, "id": 5}]}]}]}
            history = [event(1, began, activity_execution_id="e1", child_workflow_run_id="c1", cancellation_scope_id="s1", sequence=2, arguments=avro.envelope([{"id": 5}])),
                       event(2, "CancellationScopeRequested", scope_id="s1"), event(3, ended, activity_execution_id="e1", child_workflow_run_id="c1", sequence=2), event(9, "WorkflowCompleted")]
            children = [{"id": "c", "run": "c1", "status": "completed", "history": []}]
            lost = lambda program, more=(): "the cancellation of a scope was lost" in found(history=[*history[:3], *more, history[3]], program={"id": "1"} | program, children=children)  # noqa: E731
            self.assertTrue(lost(waits))
            self.assertFalse(lost(shielded))
            self.assertFalse(lost(waits, [event(4, "CancellationScopeDelivered", scope_id="s1", sequence=2)]))
            self.assertFalse(lost(waits, [event(4, "CancellationScopeDelivered", scope_id="around it", sequence=2)]))


if __name__ == "__main__":
    unittest.main()
