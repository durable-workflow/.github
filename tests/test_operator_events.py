"""A finding of the operator check is a known fault only if it's exactly that one, in the release that has it."""

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "conformance/operator-events"), str(ROOT / "conformance/cancellation-matrix")]
import judge  # noqa: E402
import known  # noqa: E402
import report_failures  # noqa: E402

PINS = json.loads((ROOT / "conformance/polyglot/qualified-artifact-tuple.json").read_text())["artifacts"]


def event(seconds: float, name: str, **payload) -> dict:
    return {"event_type": name, "recorded_at": datetime.fromtimestamp(seconds, timezone.utc).isoformat(), "payload": payload}


def step(seconds: float, phase: str, worker: str = "w1", name: str = "check", run: str = "r") -> dict:
    return {"t": seconds, "phase": phase, "worker": worker, "step": name, "id": run}


def operator(seconds: float, name: str, worker: str | None = None) -> dict:
    return {"t": seconds, "event": name, **({"worker": worker} if worker else {})}


class Known(unittest.TestCase):
    def check(self, fault: str, expected: bool, case: known.Case, kind: str = "late", detail: str = "") -> None:
        entry = known.explain([{"fault": fault}], case, kind, detail)
        self.assertEqual(entry is not None, expected)

    def test_a_result_is_lost(self):
        def case(outcome="not_delivered", ended=100.0):
            history = [event(90, "ActivityScheduled", activity_execution_id="a"), event(ended, "ActivityCompleted", activity_execution_id="a"),
                       event(100.2, "CooperativeCancellationRequested"), event(101, "WorkflowCancelled", cancellation_cleanup={"outcome": outcome})]
            return known.Case([], 150, {"id": "r", "status": "cancelled"}, sorted(history, key=known.at))

        fault, kind = "result_lost", "refund missing"
        self.check(fault, True, case(), kind, "refund")
        self.check(fault, False, case("completed"), kind, "refund")  # the workflow got the cancellation
        self.check(fault, False, case(ended=100.5), kind, "refund")
        self.check(fault, False, case(), kind, "refund-hotel")

    def test_an_entry_goes_with_its_version(self):
        for entry in known.LISTED:
            with self.subTest(entry["issue"]):
                self.assertIn(entry["fault"], known.FAULTS)
                self.assertEqual(entry["version"], PINS[entry["part"]], "remove this entry from known-faults.json: the pinned release is a newer one")

    def test_only_a_release_has_known_faults(self):
        self.assertEqual(known.listed({"sdk-rust": "", "server": ""}), [])
        self.assertEqual(known.listed({"sdk-rust": "0.0.1", "server": "0.0.1"}), [])


class Change(unittest.TestCase):
    """The customer changes the order while its first activity runs. The workflow cancels the scope of that activity."""

    RUN = {"id": "r", "kind": "change", "status": "completed", "output": "kept", "started": 0, "asked": 5, "seconds": [10, 1, 1], "timer": 0}

    def came_too_late(self, *order: str) -> bool:
        return judge.came_too_late(self.RUN, [event(number, name) for number, name in enumerate(order)]) is not None

    def test_the_first_order_counts_if_it_was_done_before_the_workflow_could_cancel_it(self):
        self.assertTrue(self.came_too_late("UpdateApplied", "ActivityCompleted", "CancellationScopeRequested"))
        self.assertTrue(self.came_too_late("ActivityCompleted", "UpdateApplied"))
        self.assertFalse(self.came_too_late("UpdateApplied", "CancellationScopeRequested", "ActivityCompleted"))


class Quoted(unittest.TestCase):
    """The run is cancelled during a long local activity. Its cleanup has to run, also with a short time for it."""
    RUN = {"id": "r", "kind": "quoted", "sdk": "go", "status": "cancelled", "output": None, "started": 0, "asked": 5, "seconds": [10, 1, 1], "timer": 0}

    def problems(self, end: float, *steps: dict, **changes) -> list[str]:
        history = [event(0, "WorkflowStarted"), event(5, "CooperativeCancellationRequested"), event(end, "WorkflowCancelled")]
        return [kind for kind, _ in judge.judge({**self.RUN, **changes}, history, [step(1, "start", name="quote"), *steps], 5, 0, {}, [])]

    def test_the_refund_runs(self):
        refund = [step(16, "start", name="refund"), step(17, "end", name="refund")]
        self.assertEqual(self.problems(18, *refund), [])
        self.assertEqual(self.problems(65, *refund), ["late"])
        self.assertEqual(self.problems(18, step(16, "start", name="refund")), ["refund missing"])

    def test_the_activity_ended_first(self):
        done = [step(6, "end", name="quote"), step(7, "start", name="ship"), step(8, "end", name="ship")]
        self.assertEqual(self.problems(8, *done, status="completed", output="ship"), [])


class CutOff(unittest.TestCase):
    """The Server closes the run at the end of its cleanup time, before the refund has ended."""

    def outcome(self, events: list[dict], cleanup: int = 60, refund: float = 2, history: tuple = (), steps: tuple = ()) -> tuple[list[str], str]:
        run = {"id": "r", "kind": "tidied", "sdk": "php", "status": "cancelled", "output": None, "started": 90, "asked": 100, "seconds": [15, refund, 1], "timer": 0, "cleanup": cleanup}
        chain = [event(90, "WorkflowStarted"), event(100, "CooperativeCancellationRequested"), *history,
                 event(100 + cleanup, "WorkflowCancelled", cancellation_cleanup={"outcome": "deadline_expired"})]
        return [kind for kind, _ in judge.judge(run, chain, [step(91, "start", name="ship"), *steps], 5, 0,
                                             {one["worker"]: one["t"] for one in events if one["event"] in ("SIGKILL", "SIGSTOP")}, [], events)], run.get("note", "")

    def test_nothing_happened(self):
        self.assertEqual(self.outcome([]), (["refund missing", "late", "cleanup cut off"], ""))
        self.assertEqual(self.outcome([operator(50, "SIGKILL", "w1"), operator(300, "Server restarts"), operator(301, "Server ready")])[1], "")

    def test_one_lost_worker_leaves_enough_time(self):
        self.assertIn("cleanup cut off", self.outcome([operator(101, "SIGKILL", "w1")])[0])
        self.assertIn("cleanup cut off", self.outcome([operator(101, "SIGKILL", "w1")], cleanup=30)[0])

    def test_one_lost_worker_leaves_too_little_time(self):
        self.assertEqual(self.outcome([operator(101, "SIGKILL", "w1")], cleanup=30, refund=15), ([], "the cleanup was cut off: SIGKILL, and too little time was left"))

    def test_many_stopped_workers_and_one_wait(self):
        self.assertIn("cleanup cut off", self.outcome([operator(100 + number, "SIGTERM", f"w{number}") for number in range(4)])[0])

    def test_two_waits(self):
        events = [operator(101, "SIGKILL", "w1"), operator(125, "SIGKILL", "w2")]
        steps = (step(118, "start", "w2", "refund"),)
        self.assertEqual(self.outcome(events, refund=15, history=(event(118, "CooperativeCancellationDelivered"),), steps=steps), ([], "the cleanup was cut off: SIGKILL and SIGKILL"))

    def test_the_worker_with_the_refund_is_frozen(self):
        history = (event(100.1, "CooperativeCancellationDelivered"), event(100.2, "ActivityScheduled"))
        for name, worked in (("SIGSTOP", True), ("SIGTERM", False)):
            problems, note = self.outcome([operator(100.3, name, "w1")], history=history)
            self.assertEqual((problems == [], "with the refund" in note), (worked, worked))

    def test_an_outage(self):
        def outage(end: float) -> list[dict]:
            return [operator(95, "database pause"), operator(end, "database back")]
        self.assertEqual(self.outcome(outage(155)), ([], "the cleanup was cut off: database pause, and too little time was left"))
        self.assertIn("cleanup cut off", self.outcome(outage(120))[0])

    def test_the_time_before_the_kill_is_lost_too(self):
        """The worker had worked for the refund for 8 seconds when it was killed. Another event of the run came in between."""
        history = (event(100.1, "CooperativeCancellationDelivered"), event(104.6, "ActivityCancellationAcknowledged"))
        begun = step(100.1, "start", "w9", "refund")
        killed, again = [operator(107.7, "SIGKILL", "w9")], step(120.1, "start", "w8", "refund")
        self.assertEqual(self.outcome(killed, 30, 14, history, (begun, again)), ([], "the cleanup was cut off: SIGKILL, and too little time was left"))
        self.assertIn("cleanup cut off", self.outcome([operator(107.7, "SIGKILL", "w7")], 30, 14, history, (begun, again))[0])  # it had nothing of this run
        self.assertIn("cleanup cut off", self.outcome(killed, 60, 14, history, (begun, again))[0])  # there was time for another try

    def test_the_refund_is_lost_while_a_cancelled_activity_still_works(self):
        """The activity from before the cancellation goes on for a while, so the run is never quiet for long."""
        steps = (step(100.1, "start", "w9", "refund"), step(114, "end", name="ship"), step(118.1, "start", "w8", "refund"))
        killed = [operator(103.5, "SIGKILL", "w9")]
        self.assertEqual(self.outcome(killed, 30, 19, (), steps), ([], "the cleanup was cut off: SIGKILL, and too little time was left"))
        self.assertIn("cleanup cut off", self.outcome([operator(103.5, "SIGKILL", "w7")], 30, 19, (), steps)[0])  # it had nothing of this run
        self.assertIn("cleanup cut off", self.outcome(killed, 60, 19, (), steps)[0])  # there was time for another try

    def test_a_frozen_worker_ends_its_step_much_later(self):
        steps = (step(100.1, "start", "w1", "refund"), step(123.4, "start", "w3", "refund"), step(189, "end", "w1", "refund"))
        self.assertEqual(self.outcome([operator(111.2, "SIGSTOP", "w1"), operator(188, "SIGCONT", "w1")], 30, 14, steps=steps)[0], [])

    def test_the_deadline_stops_the_refund(self):
        """The database was away from before the refund's end until after the deadline, so the Server records the refund as cancelled."""
        def stopped(when: float, count: int = 1) -> list[str]:
            chain = [event(90, "WorkflowStarted"), event(100, "CooperativeCancellationRequested"), event(100, "ActivityCancelled"), *[event(when, "ActivityCancelled")] * count,
                     event(134.6, "WorkflowCancelled", cancellation_cleanup={"outcome": "deadline_expired", "cleanup_deadline_at": datetime.fromtimestamp(130, timezone.utc).isoformat()})]
            run = {"id": "r", "kind": "cancelled", "sdk": "php", "status": "cancelled", "output": None, "started": 90, "asked": 100, "seconds": [15, 14, 1], "timer": 0, "cleanup": 30}
            steps = [step(91, "start", name="ship"), step(100.1, "start", "w1", "refund"), step(114.8, "end", "w1", "refund")]
            return [kind for kind, _ in judge.judge(run, chain, steps, 5, 0, {}, [], [operator(102.4, "database stop"), operator(135, "database back")])]
        self.assertEqual(stopped(134.6), [])
        self.assertEqual(stopped(134.6, 2), [])
        self.assertEqual(stopped(120), ["recorded without a reason"])  # there was still time


class Interrupted(unittest.TestCase):
    """Go tries a local activity once. If its worker is lost, the activity failed, and with it the cleanup."""

    def problems(self, events: list[dict], attempts: int = 1, reason: str = "interrupted", mode: str = "local", failed: float = 160.3, repairs: tuple = ()) -> list[str]:
        activity = {"retry_policy": {"max_attempts": attempts}, "attempt_count": 1}
        chain = [event(90, "WorkflowStarted"), event(97, "CooperativeCancellationRequested"), event(97, "ActivityCancelled"), event(97, "ActivityStarted", activity_execution_id="a"),
                 *(event(repair, "RepairRequested") for repair in repairs), event(failed, "ActivityFailed", activity_execution_id="a", execution_mode=mode, exception_type=reason, activity=activity),
                 event(failed, "WorkflowCancelled", cancellation_cleanup={"outcome": "failed"})]
        run = {"id": "r", "kind": "tidied", "sdk": "go", "status": "cancelled", "output": None, "started": 90, "asked": 97, "seconds": [15, 14, 1], "timer": 0, "cleanup": 600}
        return [kind for kind, _ in judge.judge(run, chain, [step(91, "start", name="ship"), step(97, "start", "w2", "refund")], 90, 0, {}, [], events)]

    def test_its_worker_was_lost(self):
        self.assertEqual(self.problems([operator(100, "SIGKILL", "w2")]), [])
        self.assertEqual(self.problems([operator(100, "SIGSTOP", "w2")]), [])
        self.assertEqual(self.problems([operator(101, "database pause"), operator(155, "database back")]), [])

    def test_everything_else_is_red(self):
        killed, red = [operator(100, "SIGKILL", "w2")], ["refund missing", "recorded without a reason"]
        self.assertEqual(self.problems([]), red)
        self.assertEqual(self.problems([operator(100, "SIGKILL", "w1")]), red)  # another worker
        self.assertEqual(self.problems([operator(90, "SIGKILL", "w2")]), red)  # before it began
        self.assertEqual(self.problems([operator(98, "SIGKILL", "w2")], failed=165), red)  # later than the lease
        self.assertEqual(self.problems(killed, attempts=2), red)
        self.assertEqual(self.problems(killed, reason="shop.closed"), red)
        self.assertEqual(self.problems(killed, mode="remote"), red)


    def test_the_next_worker_is_killed_too(self):
        """As in a run of 2026-12-26: killed after 16 s, and the next one 58 s later, while it waited for the lease."""
        def problems(*events: dict, repairs: tuple = (129.8, 184.5), failed: float = 184.5) -> list[str]:
            return self.problems([operator(100, "SIGKILL", "w2"), *events], failed=failed, repairs=repairs)

        red = ["refund missing", "recorded without a reason"]
        self.assertEqual(problems(operator(157.8, "SIGKILL", "w4")), [])
        self.assertEqual(problems(), red)
        self.assertEqual(problems(operator(157.8, "SIGKILL", "w4"), repairs=(129.8,)), red)  # it wasn't lost for this run
        self.assertEqual(problems(operator(120, "SIGKILL", "w4")), red)  # before anybody waited
        self.assertEqual(problems(operator(170, "SIGKILL", "w4")), red)  # after the lease
        self.assertEqual(problems(operator(157.8, "SIGKILL", "w4"), repairs=(129.8, 225), failed=225), [*red, "late"])  # too late for it


class KilledTwice(unittest.TestCase):
    """An ordinary activity whose worker is killed comes back after 300 seconds, each time."""

    def problems(self, *events: dict, second: float = 704.5, child: bool = False) -> list[str]:
        started = [event(101, "ActivityScheduled", activity_execution_id="a"), event(103, "ActivityStarted", activity_execution_id="a"),
                   event(403, "ActivityRetryScheduled", activity_execution_id="a"), event(404, "ActivityStarted", activity_execution_id="a"),
                   event(second, "ActivityRetryScheduled", activity_execution_id="a"), event(second + 1, "ActivityStarted", activity_execution_id="a"),
                   event(second + 3, "ActivityCompleted", activity_execution_id="a"), event(second + 3, "WorkflowCompleted")]
        run = {"id": "r", "status": "completed", "started": 100}
        steps = [{**one, "id": "r-1" if child else "r"} for one in (step(103, "start", "w1"), step(404, "start", "w3"), step(second + 1, "start", "w4"), step(second + 3, "end", "w4"))]
        right = judge.Expected("completed", None, [], 5, {})
        chain, children = (started[-1:], {"r-1": started, "r-2": started[:1]}) if child else (started, {})
        return [kind for kind, _ in judge.lateness(run, chain, right, 420 + judge.allowed_too(run, chain, steps, list(events), children), 100)]

    def test_each_kill_costs_a_lease(self):
        both = [operator(105, "SIGKILL", "w1"), operator(406, "SIGKILL", "w3")]
        self.assertEqual(self.problems(*both), [])
        self.assertEqual(self.problems(*both, second=804), ["late"])  # not the lease
        self.assertEqual(self.problems(both[0]), ["late"])
        self.assertEqual(self.problems(both[0], operator(406, "SIGKILL", "w2")), ["late"])  # another worker
        self.assertEqual(self.problems(both[0], operator(406, "SIGTERM", "w3")), ["late"])

    def test_a_run_waits_for_the_leases_of_its_child(self):
        """As in a run of 2026-12-29: the parent has no activity of its own."""
        both = [operator(105, "SIGKILL", "w1"), operator(406, "SIGKILL", "w3")]
        self.assertEqual(self.problems(*both, child=True), [])
        self.assertEqual(self.problems(*both, second=804, child=True), ["late"])
        self.assertEqual(self.problems(both[0], child=True), ["late"])
        self.assertEqual(self.problems(both[0], operator(406, "SIGKILL", "w2"), child=True), ["late"])


class Night(unittest.TestCase):
    def test_the_night_names_the_findings_and_not_the_known_faults(self):
        run = {"url": "https://example.invalid/run"}
        finding = {"kind": "late", "what": "rolling-1-order", "detail": "20 seconds"}
        reports = {"python": [{"summary": {"scenario": "rolling", "seed": "2026-12-25"}, "findings": [finding], "known": [{"what": "rolling-2-order"}]}], "go": []}
        jobs = [{"name": "Python, replaced workers", "conclusion": "failure"}, {"name": "Go, frozen worker", "conclusion": "failure"}, {"name": "PHP, frozen worker", "conclusion": "success"}]
        issues = dict(report_failures.events_report(reports, run, jobs))
        text = issues["Nightly operator events have a finding with the Python SDK"]
        self.assertIn("rolling-1-order", text)
        self.assertIn("2026-12-25", text)
        self.assertNotIn("rolling-2-order", text)
        self.assertIn("- Go, frozen worker", issues["The nightly operator events fail"])
        self.assertNotIn("Python", issues["The nightly operator events fail"])


if __name__ == "__main__":
    unittest.main()
