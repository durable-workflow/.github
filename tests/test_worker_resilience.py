"""Contract tests for conformance/worker-resilience, without Docker."""

from __future__ import annotations

import http.client
import importlib.util
import json
import re
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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
            self.assertRegex(entry["issue"], r"^https://github\.com/durable-workflow/[^/]+/issues/\d+$")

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
        self.assertEqual(list(run.SDKS), workflow["jobs"]["check"]["strategy"]["matrix"]["sdk"])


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


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeServer)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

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


if __name__ == "__main__":
    unittest.main()
