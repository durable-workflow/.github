"""The driver of the message programs accepts that a run has ended before `open`, and still finds a run that ended too early."""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "conformance/cancellation-matrix"))
import message_run  # noqa: E402

# No step waits for the last message, `open`. The run has to read `a` and `s`.
PROGRAM = message_run.messages.program(20812685)


class EndedRun:
    """A Server whose run has completed before the last message, and reported what it read."""

    def __init__(self, read: dict, status: str = "completed", refusal: str = "run_not_active"):
        self.read, self.status, self.refusal, self.opened = read, status, refusal, 0
        self.t = SimpleNamespace(post=lambda *_: None)

    def signal(self, workflow, name, arguments, **_):
        if name == "open":
            self.opened += 1
            raise message_run.ProtocolError("POST", "/signal/open", 409, {"reason": self.refusal})

    def update(self, *_, **__):
        pass

    def describe(self, _):
        return {"status": self.status, "run_id": "run-1"}

    def history(self, *_):
        report = {"activity_type": "matrix.report", "arguments": message_run.avro.envelope([json.dumps(self.read)])}
        return [{"event_type": kind, "recorded_at": "2026-12-25T00:00:00Z", "payload": payload}
                for kind, payload in (("WorkflowStarted", {}), ("ActivityScheduled", report), ("WorkflowCompleted", {}))]


def judged(server: EndedRun) -> str:
    batch = message_run.Batch(SimpleNamespace(sdk="python", server="http://127.0.0.1:1", token="", cache=0, wait=1), [PROGRAM], 0)
    batch.cp = server
    batch.each(lambda program: batch.send(program, [one | {"gap_ms": 0} for one in program["sends"]]), [PROGRAM])
    assert server.opened == 1
    return batch.judge(PROGRAM, 0)["wrong"]


class LateOpen(unittest.TestCase):
    ALL = {"a": [0], "b": [], "s": [0], "t": [], "updates": 1}

    def test_a_run_that_read_everything_may_end_before_open(self):
        self.assertEqual("", judged(EndedRun(self.ALL)))

    def test_a_run_that_ended_one_message_too_early_is_red(self):
        self.assertEqual("a: [] of 1", judged(EndedRun({**self.ALL, "a": []})))
        self.assertEqual("s: [] of 1", judged(EndedRun({**self.ALL, "s": []})))
        self.assertEqual("updates: 0 of 1", judged(EndedRun({**self.ALL, "updates": 0})))

    def test_a_run_that_failed_is_red(self):
        self.assertEqual("the run is failed", judged(EndedRun(self.ALL, status="failed")))

    def test_another_refusal_of_open_is_red(self):
        self.assertIn("workflow_not_found", judged(EndedRun(self.ALL, refusal="workflow_not_found")))


class StandingRun:
    """A Server with a run that stands still. A message makes it go on with the step `then`, or not at all."""

    def __init__(self, last: str, then: str | None, stream: bool = True, read: dict | None = None):
        wait = [("SignalWaitOpened", {"signal_name": message_run.STREAM_SIGNAL if stream else "a"})]
        self.ended, self.then, self.woken = EndedRun(read or LateOpen.ALL), then, 0
        self.rows = [{"event_type": kind, "recorded_at": "2026-12-25T00:00:00Z", "payload": payload}
                     for kind, payload in [("WorkflowStarted", {}), *wait, ("MessageCursorAdvanced", {"stream_key": "instance:x"}), (last, {})]]

    def signal(self, workflow, name, *_):
        assert (workflow, name) == ("messages-x-0-r20812685", "open")
        self.woken += 1
        if self.then:
            self.rows += [{**self.rows[0], "event_type": kind} for kind in ("SignalReceived", self.then)] + self.ended.history()

    def describe(self, _):
        return {"status": "completed" if self.woken and self.then else "waiting", "run_id": "run-1"}

    def history(self, *_):
        return list(self.rows)

    def terminate(self, _):
        pass


class ScopeLeftOut(unittest.TestCase):
    def judge(self, server: StandingRun, sdk: str = "rust") -> dict:
        batch = message_run.Batch(SimpleNamespace(sdk=sdk, server="http://127.0.0.1:1", token="", cache=0, wait=1), [PROGRAM], 0, "messages-x-0")
        batch.cp = server
        with mock.patch.object(message_run.time, "sleep"):
            return batch.judge(PROGRAM, 0)

    def test_the_known_fault_is_recognised_by_the_scope_that_opens_next(self):
        for last in ("UpdateCompleted", "SideEffectRecorded"):
            result = self.judge(StandingRun(last, "CancellationScopeOpened"))
            self.assertEqual("", result["wrong"])
            self.assertIn(message_run.LEFT_OUT["rust"][1], result["known"])

    def test_another_standstill_is_red(self):
        for server, sdk, woken in (
            (StandingRun("UpdateCompleted", "ActivityScheduled"), "rust", 1),
            (StandingRun("UpdateCompleted", None), "rust", 1),
            (StandingRun("ActivityCompleted", "CancellationScopeOpened"), "rust", 0),
            (StandingRun("UpdateCompleted", "CancellationScopeOpened", stream=False), "rust", 0),
            (StandingRun("UpdateCompleted", "CancellationScopeOpened"), "python", 0),
        ):
            result = self.judge(server, sdk)
            self.assertEqual(("it stands still (waiting)", None, woken), (result["wrong"], result.get("known"), server.woken))

    def test_the_rest_of_the_program_still_has_to_be_right(self):
        server = StandingRun("UpdateCompleted", "CancellationScopeOpened", read={**LateOpen.ALL, "a": []})
        self.assertEqual("a: [] of 1", self.judge(server)["wrong"])

    def test_the_entry_goes_with_the_pinned_version(self):
        pins = json.loads((ROOT / "conformance/polyglot/qualified-artifact-tuple.json").read_text())["artifacts"]
        for sdk, (version, issue) in message_run.LEFT_OUT.items():
            self.assertEqual(version, pins[f"sdk-{sdk}"], f"remove the entry from LEFT_OUT if the new version has the fix ({issue})")


class KnownPrograms(unittest.TestCase):
    """A program on the list is only excused if it fails in the way that the list says."""

    def result(self, wrong: str, line: str, sdk: str = "typescript", program: str = "held.killed-deliver", reason: str = "") -> dict:
        batch = message_run.Batch(SimpleNamespace(sdk=sdk, server="http://127.0.0.1:1", token="", cache=0, wait=1), [{"id": program}], 0)
        history = [{"event_type": "ActivityRetryScheduled", "payload": {"failure_reason": reason}}]
        batch.judge = lambda *_: {"id": program, "wrong": wrong, "run": "run-1", "events": [], "history": history}
        return batch.until_closed(SimpleNamespace(output=[f"run-1 {line}"], stop=lambda: None), lambda _: None)[0]

    def test_only_the_listed_failure_is_known(self):
        known = self.result("it stands still (waiting)", "HTTP 409 (update_not_answered)")
        self.assertEqual("", known["wrong"])
        self.assertIn("sdk-typescript/issues/216", known["known"])
        self.assertEqual("it stands still (waiting)", self.result("it stands still (waiting)", "HTTP 500")["wrong"])
        self.assertEqual("a: [] of 1", self.result("a: [] of 1", "HTTP 409 (update_not_answered)")["wrong"])
        self.assertIn("take it off", self.result("", "")["wrong"])

    def test_an_activity_of_a_shield_may_only_start_again_after_its_lease_ran_out(self):
        again, program = "matrix.beating started 5 times", "held.shielded-heartbeat"
        self.assertIn("server/issues/2227", self.result(again, "", "rust", program, "lease_expired")["known"])
        self.assertEqual(again, self.result(again, "", "rust", program, "the card is closed")["wrong"])
        self.assertEqual(again, self.result(again, "", "go", program, "lease_expired")["wrong"])


class StoppingWorker(unittest.TestCase):
    """A stopping worker that loses its next task is only excused if the proxy or the history shows that."""

    LATE, LOST = "another worker went on only after 11 s", f"closed without an answer: /poll, {message_run.GIVEN_UP}"

    def wrong(self, sdk: str, what: str, wrong: str, requests: list[str] = (), events: list[str] = ()) -> str:
        batch = message_run.Batch(SimpleNamespace(sdk=sdk, server="http://127.0.0.1:1", token="", cache=0, wait=1), [{"id": f"stopping.{what}"}], 0)
        batch.requests = list(requests)
        batch.judge = lambda *_: {"id": f"stopping.{what}", "wrong": wrong, "run": "run-1", "events": list(events), "history": []}
        return batch.until_closed(SimpleNamespace(output=[], stop=lambda: None), lambda _: None)[0]["wrong"]

    def test_the_lost_task_is_known(self):
        for sdk in ("go", "rust", "typescript"):
            self.assertEqual("", self.wrong(sdk, "activity", self.LATE, [self.LOST]))
        self.assertEqual("", self.wrong("python", "timer", self.LATE, events=["RepairRequested"]))
        self.assertEqual("", self.wrong("typescript", "only_attempt", "the activity failed after 11 s without having run", [self.LOST]))

    def test_nothing_else_is(self):
        for sdk, what, wrong, requests in (
            ("go", "signal", self.LATE, []),
            ("go", "signal", self.LATE + ", long after the first one had signed off", [self.LOST]),
            ("go", "signal", "Failed: timed out waiting for the run whose task arrived (signal)", [self.LOST]),
            ("php", "signal", self.LATE, [self.LOST]),
            ("python", "activity", self.LATE, [self.LOST]),
            ("python", "signal", self.LATE, [self.LOST]),
        ):
            with self.subTest(sdk=sdk, wrong=wrong):
                self.assertEqual(wrong, self.wrong(sdk, what, wrong, requests))
        self.assertIn("take it off", self.wrong("go", "signal", ""))


class RefusedStart(unittest.TestCase):
    """The start of an activity in a shield is refused, because the run was cancelled just then. The workers of Go and PHP say so."""

    PROGRAM = message_run.messages.program(20812618)  # its third activity is in a shield inside a shield
    BEFORE = ["WorkflowStarted", *["ActivityScheduled", "ActivityStarted", "ActivityCompleted"] * 2]
    AFTER = ["ActivityScheduled", "SignalReceived", "CooperativeCancellationRequested", "SignalApplied", "MessageCursorAdvanced"]
    LINE = "note " + message_run.REFUSED_START["php"]
    GO = f"level=WARN msg=\"Go worker task failed\" workflow_run_id={{}} {message_run.REFUSED_START['go']} http_status=409"
    STILL = "it stands still (waiting)"

    def results(self, names: list[str], output: list[str], sdk: str = "php", program: dict | None = None, times: int = 1, wrong: str = STILL) -> list[dict]:
        program = program or self.PROGRAM
        batch = message_run.Batch(SimpleNamespace(sdk=sdk, server="http://127.0.0.1:1", token="", cache=0, wait=1), [program] * times, 0)
        batch.judge = lambda *_: {"id": program["id"], "wrong": wrong, "run": "run-1", "events": names, "history": [{"event_type": name, "payload": {}} for name in names]}
        return batch.until_closed(SimpleNamespace(output=output, stop=lambda: None), lambda _: None)

    def test_it_is_known_with_all_three_signs(self):
        result = self.results(self.BEFORE + self.AFTER, [self.LINE])[0]
        self.assertEqual("", result["wrong"])
        self.assertIn(message_run.START_REFUSED[1], result["known"])

    def test_go_has_to_name_the_run(self):
        whole = self.BEFORE + self.AFTER
        self.assertIn(message_run.START_REFUSED[1], self.results(whole, [self.GO.format("run-1")], "go")[0]["known"])
        local = {**self.PROGRAM, "steps": [{"op": "local", "ms": 1}, *self.PROGRAM["steps"]]}
        for output, program in (([self.GO.format("run-10")], None), ([self.GO.format("run-2")], None), ([self.LINE], None), ([self.GO.format("run-1")], local)):
            self.assertEqual(self.STILL, self.results(whole, output, "go", program)[0]["wrong"])

    def test_go_has_no_group_in_a_scope(self):
        steps = [{"op": "activity"}] * 2 + [{"op": "shield", "steps": [{"op": "group_timer", "seconds": 1}]}, {"op": "activity"}]
        events, program = self.BEFORE + self.AFTER, {**self.PROGRAM, "steps": steps}
        self.assertEqual("", self.results(events, [self.LINE], "php", program)[0]["wrong"])
        self.assertEqual(self.STILL, self.results(events, [self.GO.format("run-1")], "go", program)[0]["wrong"])

    def test_without_one_of_the_signs_it_is_red(self):
        whole = self.BEFORE + self.AFTER
        unshielded = {**self.PROGRAM, "steps": [{"op": "activity"}] * 3}
        again = {**self.PROGRAM, "steps": [*self.PROGRAM["steps"], {"op": "again"}]}
        for name, arguments in {
            "the worker says nothing": (whole, []),
            "another refusal": (whole, ["note worker.activity_delivery_abandoned stale_activity_delivery"]),
            "another SDK": (whole, [self.LINE], "rust"),
            "no request": ([one for one in whole if not one.startswith("Cooperative")], [self.LINE]),
            "the request came first": (["CooperativeCancellationRequested", *self.BEFORE, "ActivityScheduled"], [self.LINE]),
            "the cancellation was delivered": ([*whole, "CooperativeCancellationDelivered"], [self.LINE]),
            "the activity started": ([*whole, "ActivityStarted"], [self.LINE]),
            "no shield": (whole, [self.LINE], "php", unshielded),
            "an activity before the shield": (["WorkflowStarted", *self.AFTER], [self.LINE]),
            "a run that may have continued as new": (whole, [self.LINE], "php", again),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.STILL, self.results(*arguments)[0]["wrong"])
        self.assertEqual("a: [] of 1", self.results(whole, [self.LINE], wrong="a: [] of 1")[0]["wrong"])

    def test_one_refusal_explains_one_run(self):
        results = self.results(self.BEFORE + self.AFTER, [self.LINE], times=2)
        self.assertEqual(["", self.STILL], [result["wrong"] for result in results])

    def test_the_entry_goes_with_the_pinned_server(self):
        pin = json.loads((ROOT / "conformance/polyglot/qualified-artifact-tuple.json").read_text())["artifacts"]["server"]
        self.assertEqual(message_run.START_REFUSED[0], pin, f"remove START_REFUSED if the new Server has the fix ({message_run.START_REFUSED[1]})")


if __name__ == "__main__":
    unittest.main()
