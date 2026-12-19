"""Control-plane calls: start, describe, history, signal, query, update, cancel, terminate."""

from __future__ import annotations

import urllib.parse

from . import avro
from .http import Transport


def _q(value: str) -> str:
    return urllib.parse.quote(value, safe="")


class ControlPlane:
    def __init__(self, transport: Transport) -> None:
        self.t = transport

    def start(self, workflow_type, workflow_id, task_queue, args=(), **extra):
        body = {
            "workflow_type": workflow_type,
            "workflow_id": workflow_id,
            "task_queue": task_queue,
            "input": avro.envelope(list(args)),
        }
        body.update(extra)
        return self.t.post("/workflows", body)[1]

    def describe(self, workflow_id, run_id=None):
        path = f"/workflows/{_q(workflow_id)}" + (f"/runs/{_q(run_id)}" if run_id else "")
        return self.t.get(path)[1]

    def runs(self, workflow_id):
        return self.t.get(f"/workflows/{_q(workflow_id)}/runs")[1]

    def history(self, workflow_id, run_id):
        """Every history event of a run, following next_page_token."""
        events, token = [], None
        while True:
            path = f"/workflows/{_q(workflow_id)}/runs/{_q(run_id)}/history"
            if token:
                path += "?page_token=" + _q(token)
            data = self.t.get(path)[1]
            events.extend(data.get("events") or data.get("history_events") or [])
            token = data.get("next_page_token")
            if not token:
                return events

    def signal(self, workflow_id, name, args=(), request_id=None, run_id=None, expect=None):
        body = {"input": avro.envelope(list(args))}
        if request_id:
            body["request_id"] = request_id
        base = f"/workflows/{_q(workflow_id)}" + (f"/runs/{_q(run_id)}" if run_id else "")
        return self.t.post(f"{base}/signal/{_q(name)}", body, expect=expect)

    def query(self, workflow_id, name, args=(), expect=None, timeout=60.0):
        body = {"input": avro.envelope(list(args))}
        return self.t.post(f"/workflows/{_q(workflow_id)}/query/{_q(name)}", body, expect=expect, timeout=timeout)

    def update(self, workflow_id, name, args=(), wait_for="completed", request_id=None, expect=None, timeout=90.0):
        body = {"input": avro.envelope(list(args)), "wait_for": wait_for}
        if request_id:
            body["request_id"] = request_id
        return self.t.post(f"/workflows/{_q(workflow_id)}/update/{_q(name)}", body, expect=expect, timeout=timeout)

    def cancel(self, workflow_id, reason="raw-protocol"):
        return self.t.post(f"/workflows/{_q(workflow_id)}/cancel", {"reason": reason})[1]

    def request_cancellation(self, workflow_id, reason="raw-protocol", cleanup_timeout_seconds=60):
        body = {"reason": reason, "cleanup_timeout_seconds": cleanup_timeout_seconds}
        return self.t.post(f"/workflows/{_q(workflow_id)}/request-cancellation", body)[1]

    def terminate(self, workflow_id, reason="raw-protocol"):
        return self.t.post(f"/workflows/{_q(workflow_id)}/terminate", {"reason": reason})[1]

    def task_queue(self, name):
        return self.t.get(f"/task-queues/{_q(name)}")[1]

    def cluster_info(self):
        return self.t.get("/cluster/info", plane="none")[1]
