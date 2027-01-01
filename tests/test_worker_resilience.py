"""Contract tests for conformance/worker-resilience, without Docker."""

from __future__ import annotations

import http.client
import importlib.util
import json
import re
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "conformance/worker-resilience"


def load(name: str):
    # Other harnesses have a run.py too, so each module gets its own name.
    spec = importlib.util.spec_from_file_location(f"worker_resilience_{name}", HARNESS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


cases, proxy = load("cases"), load("proxy")
sys.modules.update({"cases": cases, "proxy": proxy})
run = load("run")


class CasesTest(unittest.TestCase):
    def test_known_failures_name_real_cases_and_issues(self):
        for entry in json.loads(run.KNOWN_FAILURES.read_text())["known_failures"]:
            self.assertLessEqual(set(entry["sdks"]), set(run.SDKS))
            self.assertLessEqual(set(entry["cases"]), set(cases.CASES))
            self.assertRegex(entry["issue"], r"^https://github\.com/durable-workflow/[^/]+/(issues|pull)/\d+$")

    def test_a_known_failure_that_passes_fails_the_check(self):
        results = [{"sdk": "go", "case": "a", "passed": True}, {"sdk": "go", "case": "b", "passed": False},
                   {"sdk": "php", "case": "b", "passed": False}]
        unexpected, stale = run.classify(results, {("go", "a"): "issue", ("go", "b"): "issue"})
        self.assertEqual([results[2]], unexpected)
        self.assertEqual([results[0]], stale)


class DriversTest(unittest.TestCase):
    def test_every_driver_pins_one_published_version(self):
        versions = run.pinned_versions()
        self.assertEqual(set(run.SDKS), set(versions))
        for version in versions.values():
            self.assertRegex(version, r"^\d+\.\d+\.\d+$")

    def test_base_images_are_pinned_by_digest(self):
        for dockerfile in sorted(run.DRIVERS.glob("*/Dockerfile")):
            for image in re.findall(r"^FROM (\S+)", dockerfile.read_text(), re.MULTILINE):
                if image != "scratch":
                    self.assertRegex(image, r"@sha256:[0-9a-f]{64}$", str(dockerfile))

    def test_the_workflow_runs_every_sdk_and_nightly(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/worker-resilience.yml").read_text())
        self.assertTrue(workflow[True]["schedule"])
        self.assertIn(json.dumps(run.SDKS, separators=(",", ":")), workflow["jobs"]["check"]["strategy"]["matrix"]["sdk"])


class FakeServer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        answer = {"recorded": True}
        if self.path.endswith("/poll"):
            answer = {"task": {"task_id": "t1", "workflow_id": "first", "activity_attempt_id": "a1"}}
        content = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass


class WithServer(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeServer)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)


class ProxyTest(WithServer):
    def post(self, port: int, path: str, body: dict) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("POST", path, json.dumps(body))
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def test_refuses_only_the_named_operation_of_the_named_run(self):
        with proxy.Proxy(self.server.server_address[1]) as relay:
            fault = relay.add(proxy.Fault("first", "activity-result", 409, {"reason": "run_closed"}, times=1))
            result = "/api/worker/activity-tasks/t1/complete"
            self.assertEqual(200, self.post(relay.port, result, {})[0], "the proxy doesn't know the task yet")
            self.post(relay.port, "/api/worker/activity-tasks/poll", {"task_queue": "q"})
            self.assertEqual(200, self.post(relay.port, "/api/worker/activity-tasks/t1/heartbeat", {})[0])
            self.assertEqual((409, {"reason": "run_closed", "task_id": "t1", "activity_attempt_id": "a1"}),
                             self.post(relay.port, result, {"activity_attempt_id": "a1"}))
            self.assertTrue(fault.hit.is_set())
            self.assertEqual(200, self.post(relay.port, result, {})[0], "the fault is used up")
            self.assertEqual([("activity-heartbeat", 200), ("activity-result", 409), ("activity-result", 200)],
                             relay.requests["first"])

    def test_tells_a_local_activity_record_from_a_plain_completion(self):
        path = "/api/worker/workflow-tasks/t/complete"
        self.assertEqual("workflow-completion", proxy.operation(path, {"commands": [{"type": "complete_workflow"}]}))
        self.assertEqual("local-activity-record", proxy.operation(path, {"commands": [{"type": "record_local_activity"}]}))
        self.assertEqual("local-activity-record",
                         proxy.operation("/api/worker/workflow-tasks/t/local-activities/checkpoint", {}))
        self.assertIsNone(proxy.operation("/api/worker/workflow-tasks/poll", {}))

    def test_refuses_the_token_for_one_kind_of_request(self):
        refusal = proxy.TokenRefusal(403, "forbidden", "workflow-poll", on=True)
        with proxy.Proxy(self.server.server_address[1], refusal) as relay:
            self.assertEqual(200, self.post(relay.port, "/api/worker/activity-tasks/poll", {})[0])
            self.assertEqual(200, self.post(relay.port, "/api/worker/heartbeat", {})[0])
            self.assertIsNone(refusal.first())
            self.assertEqual(403, self.post(relay.port, "/api/worker/workflow-tasks/poll", {})[0])
            self.assertEqual(["workflow-poll"], list(refusal.seen))
            refusal.on = False
            self.assertEqual(200, self.post(relay.port, "/api/worker/workflow-tasks/poll", {})[0])

    def test_an_outage_starts_with_the_report_and_never_passes_it_on(self):
        poll, report = "/api/worker/activity-tasks/poll", "/api/worker/activity-tasks/t1/complete"
        outage = proxy.Outage(hanging=False, seconds=0.5)
        with proxy.Proxy(self.server.server_address[1], outage=outage) as relay:
            self.assertEqual(200, self.post(relay.port, poll, {})[0])
            for path in (report, poll, report):
                with self.assertRaises(ConnectionError):
                    self.post(relay.port, path, {})
            time.sleep(0.6)
            self.assertEqual(200, self.post(relay.port, report, {})[0])
            self.assertEqual((3, [("activity-result", 200)]), (outage.reports, relay.requests["first"]))

    def test_a_hanging_server_accepts_requests_and_never_answers(self):
        outage = proxy.Outage(hanging=True, seconds=None)
        with proxy.Proxy(self.server.server_address[1], outage=outage) as relay:
            connection = http.client.HTTPConnection("127.0.0.1", relay.port, timeout=0.5)
            self.addCleanup(connection.close)
            connection.request("POST", "/api/worker/activity-tasks/t1/complete", "{}")
            with self.assertRaises(TimeoutError):
                connection.getresponse()


REQUESTS = {"workflow-poll": "workflow-tasks/poll", "workflow-completion": "workflow-tasks/t1/complete",
            "heartbeat": "heartbeat"}


class SimulatedWorker:
    """Sends every kind of request in turn. ``limit``, ``per_kind`` and ``line`` say how it treats a refused token."""

    sdk = "python"

    def __init__(self, port: int, limit: float, per_kind: bool = True, line: str = "{kind} was refused with {status}"):
        self.port, self.limit, self.per_kind, self.line = port, limit, per_kind, line
        self.code, self.log, self.rounds = None, [], 0
        self.end = threading.Event()
        self.thread = threading.Thread(target=self.work, daemon=True)

    def start(self, **_):
        self.thread.start()

    def post(self, path: str) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("POST", f"/api/worker/{path}", "{}")
            return connection.getresponse().status
        finally:
            connection.close()

    def work(self):
        since: dict[str, float] = {}
        if self.post("register") != 200:
            self.log.append("registration was refused with 401 or 403")
            self.code = 1
        while self.code is None and not self.end.wait(0.05):
            answers = {kind: self.post(path) for kind, path in REQUESTS.items()}
            if not self.per_kind and 200 in answers.values():
                since.clear()
            for kind, status in answers.items():
                if status == 200:
                    since.pop(kind, None)
                    continue
                self.log.append(self.line.format(kind=kind, status=status))
                if time.monotonic() - since.setdefault(kind, time.monotonic()) >= self.limit:
                    self.code = 1
            self.rounds += set(answers.values()) == {200}

    def exit_code(self):
        return self.code

    def logs(self):
        return "\n".join(self.log)


class SimulatedRuns:
    """A run completes once the worker has done a round without a refusal."""

    token = "secret-token"

    def __init__(self, worker: SimulatedWorker):
        self.worker, self.started = worker, {}

    def start(self, run_id: str, *_):
        self.started[run_id] = self.worker.rounds

    def run_status(self, run_id: str) -> str:
        return "completed" if self.worker.rounds > self.started[run_id] + 1 else "running"


class RefusedTokenTest(WithServer):
    def judge(self, name: str, **behavior) -> dict:
        case = cases.CASES[name]
        refusal = proxy.TokenRefusal(case.status, case.reason, case.kind)
        times = {"SHORT": 1, "LIMIT": 1.5, "FIRST": 1, "LATE": 1, "MOST_REFUSED": 1000}
        with mock.patch.multiple(run, **times), proxy.Proxy(self.server.server_address[1], refusal) as relay:
            worker = SimulatedWorker(relay.port, **{"limit": 1.5, **behavior})
            try:
                return run.run_refused_token(case, "q", SimulatedRuns(worker), relay, worker)
            finally:
                worker.end.set()
                worker.thread.join()

    def test_a_worker_that_follows_the_rule_passes_every_case(self):
        for name, case in cases.CASES.items():
            if isinstance(case, cases.RefusedToken):
                with self.subTest(name):
                    self.assertTrue(self.judge(name)["refused_requests"])

    def test_a_worker_that_breaks_the_rule_fails(self):
        for name, behavior, message in (
            ("refused-token/short", {"limit": 0}, "the worker (stopped 0 seconds|ended with exit code 1)"),
            ("refused-token/limit-every-request", {"limit": 0.1}, "the limit is 1.5"),
            ("refused-token/limit-heartbeat", {"per_kind": False}, "still runs"),
            ("refused-token/limit-heartbeat", {"line": "refused with {status}"}, "names the status 403 and the heartbeat"),
            ("refused-token/limit-heartbeat", {"line": "{kind} refused"}, "doesn't name the status 403"),
            ("refused-token/limit-heartbeat", {"line": "secret-token {kind} {status}"}, "contains the token"),
        ):
            with self.subTest(name, **behavior), self.assertRaisesRegex(run.Failed, message):
                self.judge(name, **behavior)



class StoppedWorker:
    """What the check sees of a worker that was asked to stop: its exit code, its log and the history."""

    token = "secret-token"

    def __init__(self, code: int | None, events: str, line: str):
        self.code, self.history, self.line = code, events.split(), line
        self.containers = [self]

    def start(self, *_, **__):
        """The worker and the run have started."""

    stop = start

    def exit_code(self):
        return self.code

    def logs(self):
        return f"activity starts\nactivity ends\n{self.line}"

    def events(self, _):
        return self.history

    def run_status(self, _):
        return "waiting"


class StopTest(unittest.TestCase):
    NAMED = "lost the result of resilience.work of q-run"

    def judge(self, name: str, code: int | None, events: str, line: str = "", took: float = 0.1) -> dict:
        case = cases.CASES[name]
        relay = mock.Mock(outage=proxy.Outage(case.hanging, case.seconds, began=1.0, reports=2),
                          times=[(1.0, took, "/api/worker/activity-tasks/a/complete 200")])
        worker = StoppedWorker(code, events, line)
        with mock.patch.multiple(run, STOP=0, STOP_LATE=0), mock.patch.object(run, "wait_for"):
            return run.run_stop(case, "q", worker, relay, worker)

    def test_a_result_that_arrives_and_a_loss_that_is_named_pass(self):
        for kind in ("refused", "hanging"):
            self.assertEqual("result delivered", self.judge(f"stop/{kind}-for-3-seconds", 0, "ActivityCompleted")["run"])
            self.assertEqual("result lost", self.judge(f"stop/{kind}-for-good", 1, "ActivityStarted", self.NAMED)["run"])

    def test_a_worker_that_breaks_the_rule_fails(self):
        short, good = "stop/refused-for-3-seconds", "stop/refused-for-good"
        for name, code, events, line, message in (
            (short, 0, "ActivityFailed", "", "the result is lost, although"),
            (short, 1, "ActivityCompleted", "", "the result arrived, but"),
            (good, 0, "ActivityStarted", self.NAMED, "ended with exit code 0"),
            (good, 1, "ActivityStarted", "shutdown timed out", "names the activity"),
            (good, None, "ActivityStarted", "", "still runs"),
        ):
            with self.subTest(message), self.assertRaisesRegex(run.Failed, message):
                self.judge(name, code, events, line)

    def test_a_slow_server_is_named(self):
        with self.assertRaisesRegex(run.Failed, "The Server took 13 seconds"):
            self.judge("stop/hanging-for-3-seconds", 255, "ActivityCompleted", took=13.4)
        with self.assertRaises(run.Failed) as failure:
            self.judge("stop/hanging-for-3-seconds", 255, "ActivityCompleted")
        self.assertNotIn("The Server took", str(failure.exception))


class SignalledWorker(StoppedWorker):
    """What the check sees of a worker whose runs all have one history."""

    def __init__(self, events: str, status: str = "completed"):
        super().__init__(None, events, "")
        self.status, self.runs, self.signals = status, 0, 0

    def start(self, *run_of_the_server, **_):
        self.runs += bool(run_of_the_server)

    def signal(self, *_):
        self.signals += 1

    def run_status(self, _):
        return self.status


class SignalTest(unittest.TestCase):
    IN_TIME = "ActivityStarted SignalReceived ActivityCompleted WorkflowCompleted"

    def judge(self, name: str, events: str, status: str = "completed") -> SignalledWorker:
        worker = SignalledWorker(events, status)
        with mock.patch.object(run, "wait_for"), mock.patch.object(run.time, "sleep"):
            run.run_signal(cases.CASES[name], "q", worker, None, worker)
        return worker

    def test_runs_that_get_the_signal_pass(self):
        worker = self.judge("signal/race-during-activity", self.IN_TIME)
        self.assertEqual((run.SIGNAL_RUNS, run.SIGNAL_RUNS), (worker.runs, worker.signals))
        self.assertEqual(0, self.judge("signal/wait-sent-with-start", self.IN_TIME).signals)

    def test_a_worker_that_breaks_the_rule_fails(self):
        for name, events, status, message in (
            ("signal/race-as-first-step", "SignalReceived TimerScheduled WorkflowCompleted", "completed", "started its timer"),
            ("signal/wait-sent-with-start", "SignalReceived WorkflowFailed", "failed", "the run is failed"),
            ("signal/wait-during-activity", "ActivityCompleted SignalReceived", "completed", "only 0 of 12 signals"),
        ):
            with self.subTest(message), self.assertRaisesRegex(run.Failed, message):
                self.judge(name, events, status)

    def test_every_run_beside_an_open_condition_has_to_complete(self):
        case = cases.CASES["signal/beside-open-condition"]
        for status in ("completed", "failed"):
            worker = SignalledWorker("ActivityScheduled", status)
            with self.subTest(status), mock.patch.object(run, "wait_for"):
                if status == "completed":
                    run.run_counted_signals(case, "q", worker, None, worker)
                    self.assertEqual((run.SIGNAL_RUNS, 15 * run.SIGNAL_RUNS), (worker.runs, worker.signals))
                else:
                    with self.assertRaisesRegex(run.Failed, "the run is failed"):
                        run.run_counted_signals(case, "q", worker, None, worker)


class HistoryTest(unittest.TestCase):
    """The client has to read a history of three events."""

    def judge(self, code: int | None, line: str) -> dict:
        worker = SignalledWorker("WorkflowStarted SignalReceived SignalApplied")
        worker.code, worker.line, worker.run_id = code, line, lambda _: "run"
        with mock.patch.object(run, "wait_for"), mock.patch.object(run, "HISTORY_SECONDS", 0):
            return run.run_history(cases.CASES["history/several-pages"], "q", worker, None, worker)

    def test_a_complete_history_passes(self):
        self.assertEqual({"run": "3 events"}, self.judge(0, "history [1, 2, 3]"))

    def test_an_incomplete_history_fails(self):
        for code, line, message in (
            (0, "history [1, 2, 1, 2]", "read 4 events, 2 of them different, and the history has 3"),
            (0, "history [1, 3, 2]", "read 3 events"),
            (0, "", "read 0 events"),
            (None, "", "didn't read 3 events"),
            (134, "", "exit code 134"),
        ):
            with self.subTest(line=line, code=code), self.assertRaisesRegex(run.Failed, message):
                self.judge(code, line)


class SdksTest(unittest.TestCase):
    def test_cases_that_not_every_sdk_can_run(self):
        self.assertEqual(
            {"update/earlier-condition": {"typescript"}, "value/changed-argument": set(run.SDKS) - {"rust"}},
            {name: set(case.sdks) for name, case in cases.CASES.items() if set(getattr(case, "sdks", run.SDKS)) != set(run.SDKS)},
        )


class ChangedValueTest(unittest.TestCase):
    """Another worker replays the run, and the run says whether its lists were right."""

    def judge(self, status: str) -> SignalledWorker:
        worker = SignalledWorker("SideEffectRecorded TimerScheduled", status)
        worker.containers = [mock.Mock()]
        self.first = worker.containers[0]
        with mock.patch.object(run, "wait_for"):
            run.run_changed_value(cases.CASES["value/changed-side-effect"], "q", worker, None, worker)
        return worker

    def test_a_run_that_completes_on_another_worker_passes(self):
        self.assertEqual([], self.judge("completed").containers)
        self.first.end.assert_called_once_with()

    def test_a_run_that_fails_fails_the_check(self):
        with self.assertRaisesRegex(run.Failed, "a list doesn't hold what it should"):
            self.judge("failed")


if __name__ == "__main__":
    unittest.main()
