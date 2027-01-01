"""An HTTP proxy in front of the Server that knows which run a worker request is for.

It passes everything through, except the requests that a case's ``Fault`` or
``TokenRefusal`` names and those that an ``Outage``, a ``Breakage`` or a ``LostAnswer`` loses. It also records how long the poll that delivered an activity was open.
"""

from __future__ import annotations

import gzip
import http.client
import json
import os
import re
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

TASK = re.compile(r"^/api/worker/(workflow|activity)-tasks/([^/]+)/(.+)$")
POLL = re.compile(r"^/api/worker/(workflow|activity)-tasks/(poll|offers)")
PAGE = re.compile(r"^/api/worker/(query|update-validation)-tasks/[^/]+/history$")
WORKFLOW_TASK = re.compile(r"^/api/worker/workflow-tasks/([^/]+)/(history|fail)$")
KIND = re.compile(r"^/api/worker/(?:(register|heartbeat)|(workflow|activity|query)-tasks/(?:poll|offers))$")
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "host"}


def operation(path: str, body: dict) -> str | None:
    """What a worker request about one task does, in the terms of the cases."""
    match = TASK.match(path)
    if match is None:
        return None
    kind, _, action = match.groups()
    if action.startswith("local-activities/"):
        return "local-activity-record"
    if kind == "workflow" and action == "complete":
        commands = body.get("commands") or []
        if any(command.get("type") == "record_local_activity" for command in commands if isinstance(command, dict)):
            return "local-activity-record"
        return "workflow-completion"
    if kind == "activity" and action in ("complete", "continuation/complete"):
        return "activity-result"
    if kind == "activity" and action == "admit":
        return "activity-admission"
    if kind == "activity" and action == "heartbeat":
        return "activity-heartbeat"
    if kind == "activity" and action == "renew-lease":
        return "lease-renewal"
    return f"{kind}-{action}"


def request_kind(path: str, body: dict) -> str:
    """The kind of a request, for a refusal that isn't about one task."""
    match = KIND.match(path)
    if match:
        return match.group(1) or f"{match.group(2)}-poll"
    return operation(path, body) or "other"


@dataclass
class TokenRefusal:
    """Refuses one kind of request while it is on, or every kind if ``kind`` is None."""

    status: int
    reason: str
    kind: str | None = None
    on: bool = False
    seen: dict[str, list[float]] = field(default_factory=dict)

    def refuses(self, kind: str) -> bool:
        if not self.on or self.kind not in (None, kind):
            return False
        self.seen.setdefault(kind, []).append(time.monotonic())
        return True

    def first(self, since: float = 0.0) -> float | None:
        """When the first request after ``since`` was refused."""
        return min((at for times in list(self.seen.values()) for at in list(times) if at >= since), default=None)


@dataclass
class Outage:
    """The Server goes away with the first report of a finished activity, which doesn't reach it.

    Connections are closed, or stay open without an answer if ``hanging``. It
    lasts for ``seconds``, or for good if that is None.
    """

    hanging: bool
    seconds: float | None
    began: float | None = None
    reports: int = 0
    over: threading.Event = field(default_factory=threading.Event)

    def takes(self, kind: str | None) -> bool:
        """Whether a request of this kind is lost now."""
        if kind == "activity-result":
            self.reports += 1
            self.began = self.began or time.monotonic()
        return self.began is not None and (self.seconds is None or time.monotonic() < self.began + self.seconds)


@dataclass
class Breakage:
    """Breaks the next two requests of each kind while it is on. ``how`` is described at the ``Connection`` cases.

    One isn't enough: some HTTP clients repeat a request on their own when a
    connection that they used before is gone.
    """

    how: str
    on: bool = False
    broken: list[str] = field(default_factory=list)

    def takes(self, kind: str) -> bool:
        if not self.on or self.broken.count(kind) == 2:
            return False
        self.broken.append(kind)
        return True


@dataclass
class LostAnswer:
    """Loses the first answer that brings a task of ``kind`` while it is on, and every poll for one in the ``seconds`` after that."""

    kind: str
    seconds: float
    on: bool = False
    lost: tuple[str, int] | None = None
    until: float = 0.0
    refused: int = 0
    handed_out: list[tuple[str, int]] = field(default_factory=list)  # the tasks that arrived later

    def refuses(self, kind: str) -> bool:
        if self.lost is None or kind != f"{self.kind}-poll" or time.monotonic() >= self.until:
            return False
        self.refused += 1
        return True

    def loses(self, kind: str, answer: Any) -> bool:
        task = first_task(answer) if self.on and kind == f"{self.kind}-poll" else None
        if task is None:
            return False
        if self.lost is not None:
            self.handed_out.append(task)
            return False
        self.lost, self.until = task, time.monotonic() + self.seconds
        return True


def first_task(answer: Any) -> tuple[str, int] | None:
    """The ID and the attempt of the first task in a poll's answer."""
    if isinstance(answer, dict):
        for name, attempt in (("query_task_id", "query_task_attempt"), ("task_id", "workflow_task_attempt"), ("task_id", "attempt_number")):
            if name in answer and attempt in answer:
                return answer[name], answer[attempt]
        answer = list(answer.values())
    if isinstance(answer, list):
        return next((task for item in answer if (task := first_task(item)) is not None), None)
    return None


@dataclass
class Pages:
    """Counts the history pages of queries and update validations, and withholds one of them.

    ``missing`` is ``last``, ``middle`` or None. Only a token changes: the page
    before the last one says that it is the last, or the first page names the third.

    ``meanwhile`` is called once, before the first page that a workflow task asks for.
    """

    missing: str | None = None
    meanwhile: Callable[[], None] | None = None
    interrupted: str = ""  # the workflow task that asked for that page
    failed: bool = False  # whether the worker then failed the task
    kept: dict[str, int] = field(default_factory=dict)  # kind to the last event that the worker still has
    read: dict[str, int] = field(default_factory=dict)  # kind to how many pages the worker asked for
    withheld: set[str] = field(default_factory=set)
    registrations: dict[str, str] = field(default_factory=dict)  # worker to the token that proves its claims


@dataclass
class Fault:
    """Answers one operation of one workflow. ``times`` is None for every request."""

    workflow_id: str
    operation: str
    status: int
    body: dict[str, Any]
    times: int | None = None
    seen: list[float] = field(default_factory=list)
    hit: threading.Event = field(default_factory=threading.Event)


class Proxy:
    def __init__(self, server_port: int, token_refusal: TokenRefusal | None = None, outage: Outage | None = None,
                 breakage: Breakage | None = None, lost_answer: LostAnswer | None = None, pages: Pages | None = None):
        self.server_port = server_port
        self.token_refusal = token_refusal
        self.outage = outage
        self.breakage = breakage
        self.lost_answer = lost_answer
        self.pages = pages
        self.lock = threading.Lock()
        self.workflows: dict[str, str] = {}  # task ID to workflow ID
        self.faults: list[Fault] = []
        self.open_polls: dict[int, tuple[str, str, float]] = {}  # request to queue, kind and start
        self.deliveries: dict[str, float] = {}  # workflow ID to how long its activity's poll was open
        self.requests: dict[str, list[tuple[str, int]]] = {}  # workflow ID to operations and statuses
        self.started = time.monotonic()
        self.times: list[tuple[float, float, str]] = []  # start, duration, and what became of each request
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def handle_request(self) -> None:
                proxy.handle(self)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = handle_request

            def log_message(self, *_: Any) -> None:
                """The cases print what matters."""

        class Listener(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 128

            def handle_error(self, *arguments: Any) -> None:
                # A worker that stops closes its connections.
                if not isinstance(sys.exception(), ConnectionError):
                    super().handle_error(*arguments)

        self.listener = Listener(("0.0.0.0", 0), Handler)
        self.port = self.listener.server_address[1]

    def __enter__(self) -> Proxy:
        threading.Thread(target=self.listener.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: Any) -> None:
        if self.outage is not None:
            self.outage.over.set()
        self.listener.shutdown()
        self.listener.server_close()

    def add(self, fault: Fault) -> Fault:
        with self.lock:
            self.faults.append(fault)
        return fault

    def longest_open_poll(self, queue: str, held: str) -> float:
        with self.lock:
            starts = [start for q, kind, start in self.open_polls.values() if q == queue and kind == held]
        return time.monotonic() - min(starts) if starts else 0.0

    def _fault_for(self, workflow_id: str | None, name: str | None) -> Fault | None:
        with self.lock:
            for fault in self.faults:
                if fault.workflow_id == workflow_id and fault.operation == name:
                    if fault.times is None or len(fault.seen) < fault.times:
                        fault.seen.append(time.monotonic())
                        return fault
        return None

    def _refuses_token(self, kind: str) -> bool:
        with self.lock:
            return self.token_refusal is not None and self.token_refusal.refuses(kind)

    def _loses(self, request: BaseHTTPRequestHandler, kind: str | None = None) -> bool:
        with self.lock:
            lost = self.outage is not None and self.outage.takes(kind)
        if lost:
            if self.outage.hanging:
                self.outage.over.wait()
            request.close_connection = True
        return lost

    def _learn(self, value: Any, waited: float | None) -> None:
        """Note every task that an answer names, also one carried by a completion's answer.

        ``waited`` is how long the request was open, for an answer that can hand
        out an activity. Workflow tasks have no ``attempt_number``.
        """
        if isinstance(value, list):
            for item in value:
                self._learn(item, waited)
        elif isinstance(value, dict):
            task, workflow = value.get("task_id"), value.get("workflow_id")
            if isinstance(task, str) and isinstance(workflow, str):
                with self.lock:
                    self.workflows[task] = workflow
                    if waited is not None and "activity_type" in value and "attempt_number" in value:
                        self.deliveries.setdefault(workflow, waited)
            for item in value.values():
                self._learn(item, waited)

    def handle(self, request: BaseHTTPRequestHandler) -> None:
        raw = request.rfile.read(int(request.headers.get("Content-Length") or 0))
        path = request.path.split("?", 1)[0]
        body = decode(raw, request.headers.get("Content-Encoding"))
        arrived = time.monotonic()
        if self._loses(request, operation(path, body)):
            self._time(arrived, f"{path} lost")
            return
        if self._refuses_token(request_kind(path, body)):
            answer = {"reason": self.token_refusal.reason, "message": "Invalid or missing authentication token."}
            reply(request, self.token_refusal.status, {"Content-Type": "application/json"}, json.dumps(answer).encode())
            return
        with self.lock:
            unreachable = self.lost_answer is not None and self.lost_answer.refuses(request_kind(path, body))
        if unreachable:
            reset(request)
            return
        with self.lock:
            breaks = self.breakage.how if self.breakage is not None and self.breakage.takes(request_kind(path, body)) else None
        if breaks == "reset":
            reset(request)
            return
        if breaks == "bad-gateway":
            reply(request, 502, {"Content-Type": "text/html"}, b"<html><body><h1>502 Bad Gateway</h1></body></html>")
            return
        match = TASK.match(path)
        name = operation(path, body)
        with self.lock:
            workflow = self.workflows.get(match.group(2)) if match else None
        fault = self._fault_for(workflow, name)
        if fault is not None:
            answer = {**fault.body, "task_id": match.group(2)}
            for key in ("workflow_task_attempt", "activity_attempt_id"):
                if key in body:
                    answer[key] = body[key]
            self._note(workflow, name, fault.status)
            fault.hit.set()
            reply(request, fault.status, {"Content-Type": "application/json"}, json.dumps(answer).encode())
            return
        poll = POLL.match(path)
        started = time.monotonic()
        if poll:
            with self.lock:
                self.open_polls[id(request)] = (str(body.get("task_queue")), poll.group(1), started)
        headers = {key: value for key, value in request.headers.items() if key.lower() not in HOP_BY_HOP}
        try:
            if self.pages is not None and (step := WORKFLOW_TASK.match(path)):
                self._workflow_task(*step.groups())
            answer, content = self._forward(request.command, request.path, raw or None, headers)
        finally:
            with self.lock:
                self.open_polls.pop(id(request), None)
        if self.pages is not None and answer.status < 300:
            changed = self._page(path, body, headers, decode(content, answer.getheader("Content-Encoding")))
            if changed is not None:
                reply(request, answer.status, {"Content-Type": "application/json"}, changed)
                return
        # A completion's answer can carry the next task. Other answers, such as
        # history, name activities without handing them out.
        delivers = poll or path.endswith("/complete")
        answered = decode(content, answer.getheader("Content-Encoding"))
        self._learn(answered, time.monotonic() - started if delivers else None)
        self._note(workflow, name, answer.status)
        self._time(arrived, f"{path} {answer.status}")
        with self.lock:
            lost = self.lost_answer is not None and self.lost_answer.loses(request_kind(path, body), answered)
        if lost:
            reset(request)
            return
        # The answer to a request from before the outage is lost too.
        if self._loses(request):
            return
        if breaks == "broken-answer":
            reply(request, answer.status, dict(answer.getheaders()), content, sent=len(content) // 2)
            time.sleep(0.1)  # A reset discards what the worker hasn't read yet.
            reset(request)
            return
        reply(request, answer.status, dict(answer.getheaders()), content)

    def _forward(self, method: str, path: str, raw: bytes | None, headers: dict) -> tuple[http.client.HTTPResponse, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server_port, timeout=120)
        try:
            connection.request(method, path, raw, headers)
            answer = connection.getresponse()
            return answer, answer.read()
        finally:
            connection.close()

    def _workflow_task(self, task: str, step: str) -> None:
        pages = self.pages
        with self.lock:
            meanwhile = pages.meanwhile if step == "history" else None
            if meanwhile is not None:
                pages.meanwhile, pages.interrupted = None, task
            pages.failed = pages.failed or step == "fail" and task == pages.interrupted
        if meanwhile is not None:
            meanwhile()

    def _page(self, path: str, body: dict, headers: dict, answer: dict) -> bytes | None:
        """Note a page of a query or an update validation. Returns the answer if a page is withheld."""
        asked = PAGE.match(path)
        if token := answer.get("registration_token"):
            self.pages.registrations[answer["worker_id"]] = token
        page = answer if asked else answer.get("task")
        if not isinstance(page, dict):
            return None
        kind = next((kind for kind in ("query", "update_validation") if f"{kind}_task_id" in page), None)
        if kind is None:
            return None
        with self.lock:
            if asked:
                self.pages.read[kind] = self.pages.read.get(kind, 0) + 1
            else:
                self.pages.kept[kind] = page.get("history_after_sequence") or 0
        token = page.get("next_history_page_token")
        if self.pages.missing is None or token is None or (asked and self.pages.missing == "middle"):
            return None
        attempt = "query_task_attempt" if kind == "query" else "update_validation_attempt"
        owner = body.get("lease_owner") or page["lease_owner"]
        claim = {"lease_owner": owner, attempt: page[attempt], "next_history_page_token": token,
                 "registration_token": self.pages.registrations[owner]}
        route = f"/api/worker/{kind.replace('_', '-')}-tasks/{page[f'{kind}_task_id']}/history"
        plain = {key: value for key, value in headers.items() if key.lower() not in ("content-encoding", "accept-encoding")}
        after, content = self._forward("POST", route, json.dumps(claim).encode(), plain)
        if after.status != 200:
            raise RuntimeError(f"the page after a page answered {after.status}: {content[:300]!r}")
        beyond = json.loads(content)["next_history_page_token"]
        if self.pages.missing == "last" and beyond is not None:
            return None
        page["next_history_page_token"] = beyond
        with self.lock:
            self.pages.withheld.add(kind)
        return json.dumps(answer).encode()

    def _time(self, arrived: float, what: str) -> None:
        """Without the times, a failure doesn't show whether the worker or the Server was slow."""
        with self.lock:
            self.times.append((arrived, time.monotonic() - arrived, what))

    def _note(self, workflow: str | None, name: str | None, status: int) -> None:
        if workflow is not None and name is not None:
            with self.lock:
                self.requests.setdefault(workflow, []).append((name, status))


def reset(request: BaseHTTPRequestHandler) -> None:
    """Close the connection with a reset. The ordinary way ends it properly first."""
    request.close_connection = True
    request.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    os.close(request.connection.detach())


def reply(request: BaseHTTPRequestHandler, status: int, headers: dict[str, str], content: bytes, sent: int | None = None) -> None:
    request.send_response_only(status)
    for key, value in headers.items():
        if key.lower() not in HOP_BY_HOP:
            request.send_header(key, value)
    request.send_header("Content-Length", str(len(content)))
    request.end_headers()
    request.wfile.write(content[:sent])


def decode(raw: bytes, encoding: str | None) -> Any:
    try:
        value = json.loads(gzip.decompress(raw) if encoding == "gzip" else raw)
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, (dict, list)) else {}
