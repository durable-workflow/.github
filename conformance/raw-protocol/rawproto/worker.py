"""Worker-plane calls for one registered worker."""

from __future__ import annotations

import time

from . import avro
from .http import ProtocolError, Transport

NO = {"supported": False}


class Worker:
    def __init__(
        self,
        transport: Transport,
        worker_id: str,
        task_queue: str,
        workflow_types=(),
        activity_types=(),
        contracts=None,
        capabilities=("cooperative_cancellation", "update_validation_tasks", "query_tasks", "workflow_updates"),
        manifest_extra=None,
        process=None,
    ) -> None:
        self.t = transport
        self.worker_id = worker_id
        self.task_queue = task_queue
        self.workflow_types = list(workflow_types)
        self.activity_types = list(activity_types)
        self.contracts = contracts
        self.capabilities = list(capabilities)
        self.manifest_extra = manifest_extra or {}
        self.process = process
        self.token = None
        self.registration = None

    # ---------------------------------------------------------- lifecycle

    def register(self):
        body = {
            "worker_id": self.worker_id,
            "task_queue": self.task_queue,
            "runtime": "external",
            "sdk_version": "raw-protocol",
            "supported_workflow_types": self.workflow_types,
            "supported_activity_types": self.activity_types,
            "capabilities": self.capabilities,
            "capability_manifest": {
                "local_activities": NO,
                "worker_sessions": NO,
                "sticky_execution": NO,
                **self.manifest_extra,
            },
        }
        if self.contracts is not None:
            body["workflow_command_contracts"] = self.contracts
        if self.process is not None:
            body["process_metrics"] = self.process
        _, data = self.t.post("/worker/register", body, plane="worker")
        self.registration = data
        self.token = data.get("registration_token")
        return data

    def deregister(self):
        if not self.token:
            return None
        return self.t.post(
            f"/worker/registrations/{self.worker_id}/deregister",
            {"registration_token": self.token},
            plane="worker",
            expect=range(200, 500),
        )

    def heartbeat(self, process=None, expect=None):
        """The fleet heartbeat of worker-protocol "Lease Registration Token", with the process identity if there is one.

        The docs name no field for a process identity. `process_metrics` and its members are an assumption, taken
        from the Server's worker description (README, "Docs gaps").
        """
        body = {"worker_id": self.worker_id, "registration_token": self.token}
        process = process or self.process
        if process is not None:
            body["process_metrics"] = process
        return self.t.post("/worker/heartbeat", body, plane="worker", expect=expect)[1]

    def poll(self, kind, timeout=1, token=True, expect=None, **extra):
        """One "workflow" or "activity" poll. Returns the whole answer, with its poll_status."""
        body = {"worker_id": self.worker_id, "task_queue": self.task_queue, "timeout_seconds": timeout, **extra}
        if token:
            body["registration_token"] = self.token
        return self.t.post(f"/worker/{kind}-tasks/poll", body, plane="worker", timeout=timeout + 30, expect=expect)[1]

    def _fence(self, task, attempt_key="workflow_task_attempt"):
        body = {"lease_owner": task["lease_owner"], "registration_token": self.token}
        if attempt_key:
            body[attempt_key] = task[attempt_key]
        return body

    # ---------------------------------------------------------- workflow tasks

    def poll_workflow(self, timeout=1, task_kinds=None):
        data = self.poll("workflow", timeout, token=False, **({"task_kinds": task_kinds} if task_kinds else {}))
        return data.get("task") if data.get("poll_status") == "leased" else None

    def task_history(self, task) -> list[dict]:
        """The whole run history for a claimed workflow task, following page tokens."""
        events = list(task.get("history_events") or [])
        token = task.get("next_history_page_token")
        while token:
            body = self._fence(task)
            body["next_history_page_token"] = token
            _, page = self.t.post(f"/worker/workflow-tasks/{task['task_id']}/history", body, plane="worker")
            events.extend(page.get("history_events") or [])
            token = page.get("next_history_page_token")
        return events

    def complete(self, task, commands, expect=None):
        body = self._fence(task)
        body["commands"] = commands
        return self.t.post(f"/worker/workflow-tasks/{task['task_id']}/complete", body, plane="worker", expect=expect)[1]

    def fail(self, task, message, failure_type="RawProtocolWaiting", expect=None):
        body = self._fence(task)
        body["failure"] = {"message": message, "type": failure_type}
        return self.t.post(f"/worker/workflow-tasks/{task['task_id']}/fail", body, plane="worker", expect=expect)[1]

    def heartbeat_workflow(self, task, expect=None):
        return self.t.post(
            f"/worker/workflow-tasks/{task['task_id']}/heartbeat", self._fence(task), plane="worker", expect=expect
        )[1]

    def scope_route(self, task, route, body, expect=None):
        full = self._fence(task)
        full.update(body)
        return self.t.post(
            f"/worker/workflow-tasks/{task['task_id']}/cancellation-scopes/{route}", full, plane="worker", expect=expect
        )

    def deliver_cancellation(self, task, request_id, sequence, call_kind, expect=None):
        body = self._fence(task)
        body.update({"request_id": request_id, "sequence": sequence, "call_kind": call_kind})
        return self.t.post(
            f"/worker/workflow-tasks/{task['task_id']}/deliver-cancellation", body, plane="worker", expect=expect
        )[1]

    # ---------------------------------------------------------- update validation

    def approve_update(self, task, expect=None):
        return self.t.post(
            f"/worker/update-validation-tasks/{task['update_validation_task_id']}/approve",
            self._fence(task, "update_validation_attempt"),
            plane="worker",
            expect=expect,
        )[1]

    def reject_update(self, task, message, expect=None):
        body = self._fence(task, "update_validation_attempt")
        body["failure"] = {"message": message, "type": "ValidationRejected"}
        return self.t.post(
            f"/worker/update-validation-tasks/{task['update_validation_task_id']}/reject",
            body,
            plane="worker",
            expect=expect,
        )[1]

    # ---------------------------------------------------------- activity tasks

    def poll_activity(self, timeout=1):
        data = self.poll("activity", timeout)
        return data.get("task") if data.get("poll_status") == "leased" else None

    def _activity_fence(self, task):
        return {
            "lease_owner": task["lease_owner"],
            "activity_attempt_id": task["activity_attempt_id"],
            "registration_token": self.token,
        }

    def complete_activity(self, task, value, expect=None):
        body = self._activity_fence(task)
        body["result"] = avro.envelope(value)
        return self.t.post(f"/worker/activity-tasks/{task['task_id']}/complete", body, plane="worker", expect=expect)

    def fail_activity(self, task, message, non_retryable=False, expect=None):
        body = self._activity_fence(task)
        body["failure"] = {"message": message, "type": "RawActivityError", "non_retryable": non_retryable}
        return self.t.post(f"/worker/activity-tasks/{task['task_id']}/fail", body, plane="worker", expect=expect)

    def heartbeat_activity(self, task, progress=None, expect=None):
        body = self._activity_fence(task)
        if progress is not None:
            # Progress snapshot fields go at the top level (features/heartbeats "Progress Snapshots");
            # a nested `progress` object is refused with unsupported_request_field.
            body.update(progress)
        return self.t.post(f"/worker/activity-tasks/{task['task_id']}/heartbeat", body, plane="worker", expect=expect)

    def renew_activity(self, task, expect=None):
        return self.t.post(f"/worker/activity-tasks/{task['task_id']}/renew-lease", self._activity_fence(task), plane="worker", expect=expect)

    def acknowledge_activity_cancellation(self, task, request_id, expect=None):
        body = self._activity_fence(task)
        body["request_id"] = request_id
        return self.t.post(
            f"/worker/activity-tasks/{task['task_id']}/acknowledge-cancellation", body, plane="worker", expect=expect
        )

    # ---------------------------------------------------------- query tasks

    def poll_query(self, timeout=1):
        body = {
            "worker_id": self.worker_id,
            "task_queue": self.task_queue,
            "task_queues": [self.task_queue],
            "timeout_seconds": timeout,
            "registration_token": self.token,
        }
        _, data = self.t.post("/worker/query-tasks/poll", body, plane="worker", timeout=timeout + 30)
        return data.get("task") if data.get("poll_status") == "leased" else None

    def complete_query(self, task, value, expect=None):
        body = self._fence(task, "query_task_attempt")
        body["result_envelope"] = avro.envelope(value)
        body["result"] = avro.envelope(value)
        return self.t.post(
            f"/worker/query-tasks/{task['query_task_id']}/complete", body, plane="worker", expect=expect
        )

    def fail_query(self, task, reason, message, expect=None):
        body = self._fence(task, "query_task_attempt")
        body["failure"] = {"reason": reason, "message": message, "type": "QueryFailed"}
        return self.t.post(f"/worker/query-tasks/{task['query_task_id']}/fail", body, plane="worker", expect=expect)


def retry_on_conflict(call, attempts=5, delay=0.2):
    for i in range(attempts):
        try:
            return call()
        except ProtocolError as exc:
            if exc.status not in (409, 503) or i == attempts - 1:
                raise
            time.sleep(delay)
    return None
