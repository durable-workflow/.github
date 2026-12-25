"""A proxy between one case's worker and the Server.

It passes every request on, and does these things on request:

- hold a request until the driver releases it, or the answer to a poll that has a task;
- lose a request: the Server never sees it, and the worker's connection ends;
- lose an answer: the Server handles the request, and the worker's connection
  ends without the answer.

It also remembers which activity or workflow type each leased task has, so a
rule can name the activity whose result it holds.
"""

from __future__ import annotations

import gzip
import http.client
import json
import re
import select
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

# Without accept-encoding the Server answers in plain JSON, which the proxy reads.
HOP = {"accept-encoding", "connection", "keep-alive", "transfer-encoding", "content-length", "host"}

# Every connection has a thread. With the default stack of 8 MB, about 33 of them reach an address space limit of 3 GB
# (`ulimit -v`). The next one can't start then, and its connection ends without an answer.
threading.stack_size(512 * 1024)


class Gate:
    """Requests that match wait here while the gate is closed."""

    def __init__(self, matches, closed: bool = True):
        self.matches, self.closed = matches, closed
        self.waiting = 0


class Proxy:
    def __init__(self, server: str):
        parts = urlsplit(server)
        self.host, self.port = parts.hostname, parts.port or 80
        self.lock = threading.Condition()
        self.gates: list[Gate] = []
        self.answers: list[Gate] = []
        self.losses: list[dict] = []
        self.tasks: dict[str, str] = {}
        self.log: list[str] = []
        # What the Server says when it refuses a workflow task's answer. Not every SDK repeats it.
        self.refusals: list[str] = []
        self.stopped = False
        self.held_tasks = 0
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                proxy.handle(self, body)

            do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = handle_any

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.http.handle_error = lambda *_args: self.closed(repr(sys.exc_info()[1]))
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    def gate(self, path: str, task_type: str | None = None, label: str | None = None, closed: bool = True) -> Gate:
        """Holds requests whose path matches, for one task type and argument label if given."""
        pattern = re.compile(path)

        def matches(request_path: str) -> bool:
            if not pattern.search(request_path):
                return False
            leased = self.tasks.get(request_path.split("/")[-2], "")
            return (task_type is None or leased.startswith(task_type)) and (label is None or leased.endswith(f" {label}"))

        gate = Gate(matches, closed)
        with self.lock:
            self.gates.append(gate)
        return gate

    def gate_task(self, path: str) -> Gate:
        """Holds the answer to a poll whose path matches, if there is a task in it: the Server has given the task to the worker, which doesn't know yet."""
        gate = Gate(re.compile(path).search)
        with self.lock:
            self.answers.append(gate)
        return gate

    def set(self, gate: Gate, closed: bool) -> None:
        with self.lock:
            gate.closed = closed
            self.lock.notify_all()

    def holding(self) -> bool:
        """Whether a workflow task's request waits at a gate."""
        with self.lock:
            return self.held_tasks > 0

    def open(self) -> None:
        """Opens every gate."""
        with self.lock:
            for gate in (*self.gates, *self.answers):
                gate.closed = False
            self.lock.notify_all()

    def lose(self, path: str, what: str, times: int = 1) -> dict:
        loss = {"path": re.compile(path), "what": what, "left": times, "seen": 0}
        with self.lock:
            self.losses.append(loss)
        return loss

    def close(self) -> None:
        with self.lock:
            self.stopped = True
            self.lock.notify_all()
        self.http.shutdown()
        self.http.server_close()

    def handle(self, handler: BaseHTTPRequestHandler, body: bytes) -> None:
        path = handler.path
        # A completion can ask for the next task in the same request. Without that the worker
        # polls, and the driver decides when it gets a task.
        if path.endswith("/complete") and b"_poll" in body:
            request = json.loads(body)
            for key in ("workflow_poll", "activity_poll"):
                request.pop(key, None)
            body = json.dumps(request).encode()
        with self.lock:
            while not self.stopped:
                held = [gate for gate in self.gates if gate.closed and gate.matches(path)]
                if not held:
                    break
                task = "/workflow-tasks/" in path and not path.endswith("/poll")
                self.held_tasks += task
                for gate in held:
                    gate.waiting += 1
                self.lock.wait()
                for gate in held:
                    gate.waiting -= 1
                self.held_tasks -= task
            # A request that the worker gave up while it was held would take a task that nobody answers.
            if self.stopped or self.gone(handler.connection):
                self.closed(f"{path}, held until the worker gave up or the run ended")
                handler.close_connection = True
                return
            loss = next((entry for entry in self.losses if entry["left"] > 0 and entry["path"].search(path)), None)
            if loss is not None:
                loss["left"] -= 1
                loss["seen"] += 1
        if loss is not None and loss["what"] == "request":
            self.log.append(f"lost request {path}")
            handler.close_connection = True
            return
        connection = http.client.HTTPConnection(self.host, self.port, timeout=90)
        try:
            headers = {key: value for key, value in handler.headers.items() if key.lower() not in HOP}
            connection.request(handler.command, path, body=body or None, headers=headers)
            if not self.answered(connection.sock, handler.connection):
                self.closed(f"{path}, given up by the worker")
                # The worker dropped the request, so the Server has to see that too. A poll left
                # open would take a task that nobody answers.
                handler.close_connection = True
                return
            answer = connection.getresponse()
            data = answer.read()
        except (OSError, http.client.HTTPException) as error:
            self.closed(f"{path}, no answer from the Server: {error!r}")
            handler.close_connection = True
            return
        finally:
            connection.close()
        if path.endswith("-tasks/poll"):
            if self.remember(data, "activity" if "/activity-tasks/" in path else "workflow") and self.held_back(path, handler.connection):
                self.closed(f"{path}, given up by the worker while a task was on its way")
                handler.close_connection = True
                return
        elif "/worker/" in path:
            self.log.append(f"{time.monotonic():.3f} {path.split('/worker/')[1]} {answer.status}")
            if "/workflow-tasks/" in path and path.endswith("/complete") and 400 <= answer.status < 500:
                plain = gzip.decompress(data) if answer.getheader("Content-Encoding") == "gzip" else data
                self.refusals.append(plain.decode(errors="replace"))
        if loss is not None:
            self.log.append(f"lost answer {answer.status} {path}")
            handler.close_connection = True
            return
        handler.send_response(answer.status)
        for key, value in answer.getheaders():
            if key.lower() not in HOP:
                handler.send_header(key, value)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def held_back(self, path: str, worker: socket.socket) -> bool:
        """Waits while the answer is held; true if the worker has given up the poll meanwhile."""
        with self.lock:
            held = [gate for gate in self.answers if gate.closed and gate.matches(path)]
            for gate in held:
                gate.waiting += 1
            while not self.stopped and any(gate.closed for gate in held):
                self.lock.wait()
            for gate in held:
                gate.waiting -= 1
        return bool(held) and self.gone(worker)

    def closed(self, why: str) -> None:
        """Logs a connection that ends without an answer and isn't one of the losses that a case asks for."""
        self.log.append(f"closed without an answer: {why}")

    def answered(self, server: socket.socket, worker: socket.socket) -> bool:
        """Waits for the Server's answer; false if the worker gives up first."""
        watched, deadline = [server, worker], time.monotonic() + 90
        while time.monotonic() < deadline:
            ready = select.select(watched, [], [], 1)[0]
            if server in ready:
                return True
            if worker in ready:
                if self.gone(worker):
                    return False
                watched = [server]
        raise TimeoutError("the Server didn't answer")

    @staticmethod
    def gone(connection: socket.socket) -> bool:
        try:
            return bool(select.select([connection], [], [], 0)[0]) and connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def remember(self, data: bytes, kind: str) -> bool:
        """Whether there is a task in the answer."""
        try:
            task = json.loads(data).get("task")
        except (ValueError, AttributeError):
            return False
        found = isinstance(task, dict) and bool(task.get("task_id"))
        if found:
            # A workflow task also names the activity that woke the run.
            label = f" {self.label(task)}" if kind == "activity" else ""
            self.tasks[str(task["task_id"])] = f"{task.get(kind + '_type')}{label}"
        return found

    @staticmethod
    def label(task: dict) -> str:
        """The first argument of an activity, which names it in the case."""
        from rawproto import avro

        arguments = task.get("arguments")
        try:
            value = avro.decode_envelope(arguments)
        except Exception:  # noqa: BLE001 - only used to match a rule
            return ""
        first = value[0] if isinstance(value, list) and value else ""
        return str(first.get("label", "")) if isinstance(first, dict) else str(first)
