"""A proxy between one case's worker and the Server.

It passes every request on, and does these things on request:

- hold a request until the driver releases it, or the answer to a poll that has a task;
- lose a request: the Server never sees it, and the worker's connection ends;
- lose an answer: the Server handles the request, and the worker's connection
  ends without the answer;
- be a Server that is away for a while: it refuses connections, never answers, or handles requests and ends their connections;
- answer a worker's reports about a task with 503 for a while;
- refuse uploads, as the Server does while the external payload storage is away;
- change a byte of each stored value that the worker reads;
- send the requests to several Servers with one database in turn, whose clocks can differ.

It also remembers which activity or workflow type each leased task has, so a
rule can name the activity whose result it holds.
"""

from __future__ import annotations

import gzip
import http.client
import itertools
import json
import re
import select
import socket
import sys
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from refusals import Crossings, reason

# Without accept-encoding the Server answers in plain JSON, which the proxy reads.
HOP = {"accept-encoding", "connection", "keep-alive", "transfer-encoding", "content-length", "host"}

# What a worker says about a task, or about a local activity in it, when something has ended.
REPORT = re.compile(r"-tasks/([^/]+)/(?!heartbeat|history|renew-lease|local-activities/[^/]+/(heartbeat|control))")
ENDED = re.compile(r"/(complete|fail|outcome|acknowledge-cancellation)$")
# How long such reports then get a 503. A cleanup that has a minute begins after 20 seconds by itself if nobody says that the step before it has ended.
UNREADY = 6

# Every connection has a thread. With the default stack of 8 MB, about 33 of them reach an address space limit of 3 GB
# (`ulimit -v`). The next one can't start then, and its connection ends without an answer.
threading.stack_size(512 * 1024)


def readable(connections: list[socket.socket], seconds: float) -> list[socket.socket]:
    """The connections that have something to read. `select.select` fails once the process has more than 1,024 open files."""
    poll = select.poll()
    for connection in connections:
        poll.register(connection, select.POLLIN)
    ready = {number for number, _event in poll.poll(seconds * 1000)}
    return [connection for connection in connections if connection.fileno() in ready]


class Gate:
    """Requests that match wait here while the gate is closed."""

    def __init__(self, matches, closed: bool = True):
        self.matches, self.closed = matches, closed
        self.waiting = 0


class Proxy:
    def __init__(self, *servers: str):
        parts = [urlsplit(server) for server in servers]
        self.turns = itertools.cycle([(each.hostname, each.port or 80) for each in parts])
        self.lock = threading.Condition()
        self.gates: list[Gate] = []
        self.answers: list[Gate] = []
        self.losses: list[dict] = []
        self.tasks: dict[str, str] = {}
        # The tasks that a worker has and hasn't answered, with the time when it got them.
        self.open_tasks: dict[str, dict] = {}
        # Connections that ended because of the proxy or the Server, and not because a worker went or a case asked for it.
        self.broken: list[str] = []
        self.log: list[str] = []
        # Whether the Server learns where a workflow waits. If it does, it delivers a cancellation together with the request.
        self.says_where_it_waits = True
        # What the Server says when it refuses a workflow task's answer. Not every SDK repeats it.
        self.refusals: list[str] = []
        # Every request of the worker that the Server refused with 409.
        self.conflicts: list[str] = []
        self.crossings = Crossings(self.conflicts)
        # The claims of workflow tasks whose last request the Server refused. That can end the claim.
        self.refused: set[tuple] = set()
        # What the worker said when it failed a workflow task.
        self.failures: list[str] = []
        # Whether the external payload storage is away.
        self.storage_away = False
        # Whether one byte of each stored value changes on its way to the worker.
        self.storage_lies = False
        self.stopped = False
        self.held_tasks = 0
        # The workflow tasks that the Server has taken the answer of.
        self.done = 0
        self.on_done = lambda _done: None
        # What happens before a worker gets a later page of a history that it reads again in the middle of a task.
        self.between_pages = None
        # Connections to the Server that the next request can use, each with the time when it became free. With a new one
        # for each request, a large run uses up the ports of the machine.
        self.free: dict[tuple, list[tuple[http.client.HTTPConnection, float]]] = defaultdict(list)
        self.recorded: set[str] = set()  # the tasks that have recorded something and go on
        # program_run.py looks at every request: before the Server gets it, and with the answer, which it can replace.
        self.came = lambda _path: None  # even before that, as soon as it's here
        self.before = lambda _path: None
        self.seen = lambda _path, _body, _status, _answer, _began: None
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            # Without this each answer waits up to 40 ms for the worker to acknowledge its headers.
            disable_nagle_algorithm = True

            def log_message(self, *_args):
                pass

            def setup(self):
                super().setup()
                proxy.workers.add(self.connection)

            def finish(self):
                proxy.workers.discard(self.connection)
                super().finish()

            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if proxy.away in ("silent", "refused"):
                    proxy.wait_for_the_server(self.connection)
                    self.close_connection = True
                    return
                proxy.handle(self, body)

            do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = handle_any

        class Listener(ThreadingHTTPServer):
            # With Python's 5, the system resets connections when the polls of many runs come at once.
            request_queue_size = 1024

        # How the Server is away at the moment: "refused", "silent" or "cut".
        self.away: str | None = None
        # Every "request" of the worker is under way for `delay` seconds, or every "answer" of the Server.
        self.slow: str | None = None
        self.delay = 1.5
        # From the first report about the end of such a task on, each one gets a 503, and the Server never sees it: with this answer, or as from a gateway.
        self.unready: dict[str, dict | None] = {}
        self.unready_until: dict[str, float] = {}
        self.workers: set[socket.socket] = set()  # the connections of the worker
        self.listener = lambda port: Listener(("127.0.0.1", port), Handler)
        self.listen(0)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}"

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

    def lose(self, path: str, what: str, times: int = 1, holding: bytes = b"", after: re.Pattern | None = None) -> dict:
        """Lose a request to this path, or its answer: one whose body holds these bytes.

        With `after`, that request comes first and is answered, and the next one to this path is lost.
        """
        loss = {"path": re.compile(path), "what": what, "left": times, "seen": 0, "holding": holding, "after": after}
        with self.lock:
            self.losses.append(loss)
        return loss

    def listen(self, port: int) -> None:
        self.http = self.listener(port)
        self.http.daemon_threads = True
        self.http.handle_error = lambda *_args: self.failed(sys.exc_info()[1])
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    def leave(self, how: str) -> None:
        """The Server is away from now on. A request that it has already ends without an answer."""
        self.away = how
        if how == "refused":
            self.http.shutdown()
            self.http.server_close()
            for connection in list(self.workers):
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def wait_for_the_server(self, worker: socket.socket) -> None:
        """A worker that hears nothing learns that its connection has ended when the Server is back, or it gives up before."""
        while self.away == "silent" and not self.stopped and not self.gone(worker):
            time.sleep(0.05)

    def come_back(self) -> None:
        how, self.away = self.away, None
        if how == "refused":
            self.listen(int(self.url.rpartition(":")[2]))

    def close(self) -> None:
        with self.lock:
            self.stopped = True
            self.lock.notify_all()
            for connection, _since in itertools.chain(*self.free.values()):
                connection.close()
        self.http.shutdown()
        self.http.server_close()

    def handle(self, handler: BaseHTTPRequestHandler, body: bytes) -> None:
        path = handler.path
        self.came(path)
        if self.slow == "request":
            time.sleep(self.delay)
        # A completion can ask for the next task in the same request. Without that the worker
        # polls, and the driver decides when it gets a task.
        taken = ("workflow_poll", "activity_poll") if self.says_where_it_waits else ("workflow_poll", "activity_poll", "cancellation_point")
        if path.endswith("/complete") and any(key.encode() in body for key in taken):
            request = json.loads(body)
            for key in taken:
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
            loss = next((entry for entry in self.losses if entry["left"] > 0 and entry["after"] is None and entry["path"].search(path) and entry["holding"] in body), None)
            if loss is not None:
                loss["left"] -= 1
                loss["seen"] += 1
        if loss is not None and loss["what"] == "request":
            self.log.append(f"lost request {path}")
            handler.close_connection = True
            return
        if self.storage_away and handler.command == "POST" and path.endswith("/external-payloads/v1"):
            self.log.append(f"{time.monotonic():.3f} refused upload of {len(body)} bytes")
            self.refuse(handler, {"schema": "durable-workflow.v2.runtime-external-payload-error.v1", "reason": "external_payload_unavailable", "message": "External payload storage is temporarily unavailable.", "retryable": True})
            return
        if (report := REPORT.search(path)) and report[1] in self.unready and (ENDED.search(path) or report[1] in self.unready_until) and time.time() < self.unready_until.setdefault(report[1], time.time() + UNREADY):
            self.log.append(f"{time.monotonic():.3f} 503 for {path}")
            self.refuse(handler, self.unready[report[1]])
            return
        task_id, _, step = path.partition("/workflow-tasks/")[2].partition("/")
        if self.between_pages and step == "history" and task_id in self.recorded and json.loads(body).get("next_history_page_token") not in (None, "MA=="):
            self.between_pages()
        self.before(path)
        connection, began, answer = self.connection(), time.monotonic(), None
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
            if not self.stopped:
                self.broken.append(f"{path}: no answer from the Server: {error!r}")
            handler.close_connection = True
            return
        finally:
            self.release(connection, answer)
        data = self.seen(path, body, answer.status, gzip.decompress(data) if answer.getheader("Content-Encoding") == "gzip" else data, began) or data
        if self.slow == "answer":
            time.sleep(self.delay)
        if answer.status < 300 and step.startswith(("cancellation-scopes/", "local-activities/", "cancellation/")):
            self.recorded.add(task_id)
        if answer.status < 300:
            with self.lock:
                for entry in self.losses:
                    if entry["after"] is not None and entry["after"].search(path) and entry["holding"] in body:
                        entry["after"], entry["holding"] = None, b""
        if "/workflow-tasks/" in path and path.endswith("/complete") and answer.status < 300:
            with self.lock:
                self.done += 1
                done = self.done
            self.on_done(done)
        if answer.status < 300 and re.search(r"-tasks/[^/]+/(complete|fail)$", path):
            with self.lock:
                self.open_tasks.pop(path.split("/")[-2], None)
        if path.endswith("-tasks/poll"):
            if self.remember(data, "activity" if "/activity-tasks/" in path else "workflow") and self.held_back(path, handler.connection):
                self.closed(f"{path}, given up by the worker while a task was on its way")
                handler.close_connection = True
                return
        elif "/worker/" in path:
            self.log.append(f"{time.monotonic():.3f} {path.split('/worker/')[1]} {answer.status}")
            claim = (path.split("-tasks/")[-1].split("/")[0], json.loads(body or b"{}").get("workflow_task_attempt") if "/workflow-tasks/" in path else None)
            if answer.status == 200 and "/workflow-tasks/" in path and path.endswith("/fail"):
                failure = json.loads(body).get("failure") or {}
                # A worker says this when the workflow waits and the task has nothing new for it.
                if failure.get("type") != "WorkflowTaskWaitingForHistory":
                    self.failures.append(str(failure)[:2000])
            if answer.status < 300 and path.endswith(("/complete", "/fail")):
                with self.lock:
                    self.crossings.ended(claim, began, time.monotonic())
            if 400 <= answer.status < 500:
                plain = (gzip.decompress(data) if answer.getheader("Content-Encoding") == "gzip" else data).decode(errors="replace")
                if "/workflow-tasks/" in path and path.endswith("/complete"):
                    self.refusals.append(plain)
                refusal = self.conflict(path, plain)
                ended = path.endswith("/fail") and claim in self.refused and refusal.endswith((": lease_owner_mismatch", ": task_not_leased", ": workflow_claim_mismatch", ": workflow_task_attempt_mismatch"))
                if answer.status == 409 and path.endswith(("/heartbeat", "/renew-lease")):
                    with self.lock:
                        self.crossings.refused(claim, began, time.monotonic(), refusal)
                elif answer.status == 409 and not ended:
                    self.conflicts.append(refusal)
                self.refused.add(claim)
            elif not path.endswith("/heartbeat"):
                self.refused.discard(claim)
        if self.storage_lies and handler.command == "GET" and "/external-payloads/v1/" in path and answer.status == 200:
            self.log.append(f"{time.monotonic():.3f} changed a stored value of {len(data)} bytes")
            middle = len(data) // 2
            data = data[:middle] + bytes([data[middle] ^ 1]) + data[middle + 1:]
        if loss is not None or self.away:
            self.wait_for_the_server(handler.connection)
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

    @staticmethod
    def refuse(handler: BaseHTTPRequestHandler, answer: dict | None) -> None:
        """Answers with 503: as the Server, or without JSON, as a gateway in front of it."""
        data = json.dumps(answer).encode() if answer else b"Service Unavailable"
        handler.send_response(503)
        handler.send_header("Content-Type", "application/json" if answer else "text/plain")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def connection(self) -> http.client.HTTPConnection:
        """A free connection to the Server whose turn it is, or a new one."""
        with self.lock:
            server = next(self.turns)
            while self.free[server]:
                connection, since = self.free[server].pop()
                # Something to read on a free connection is its end.
                if time.monotonic() - since < 5 and not readable([connection.sock], 0):
                    return connection
                connection.close()
        return http.client.HTTPConnection(*server, timeout=90)

    def release(self, connection: http.client.HTTPConnection, answer: http.client.HTTPResponse | None) -> None:
        """Keeps a connection whose answer was read to its end. Any other one ends, and so does its request."""
        with self.lock:
            if answer is not None and answer.isclosed() and connection.sock is not None and not self.stopped:
                self.free[connection.host, connection.port].append((connection, time.monotonic()))
            else:
                connection.close()

    @staticmethod
    def conflict(path: str, answer: str) -> str:
        """The route and the reason of a refusal, without IDs."""
        try:
            why = reason(json.loads(answer))
        except (ValueError, AttributeError):
            why = answer[:200]
        return f"{re.sub(r'-tasks/[^/]+/', '-tasks/*/', path.split('/worker/')[1])}: {why}"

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

    def failed(self, error: BaseException | None) -> None:
        """A request that the proxy couldn't handle. A worker that has gone is no fault."""
        self.closed(repr(error))
        if not self.stopped and not isinstance(error, ConnectionError):
            self.broken.append(repr(error))

    def closed(self, why: str) -> None:
        """Logs a connection that ends without an answer and isn't one of the losses that a case asks for."""
        self.log.append(f"closed without an answer: {why}")

    def answered(self, server: socket.socket, worker: socket.socket) -> bool:
        """Waits for the Server's answer; false if the worker gives up first."""
        watched, deadline = [server, worker], time.monotonic() + 90
        while time.monotonic() < deadline:
            ready = readable(watched, 1)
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
            return bool(readable([connection], 0)) and connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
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
            with self.lock:
                self.open_tasks[str(task["task_id"])] = {"kind": kind, "type": self.tasks[str(task["task_id"])], "at": time.time()}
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
