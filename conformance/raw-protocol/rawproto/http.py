"""Plain HTTP+JSON transport for the control plane and the worker plane."""

from __future__ import annotations

import http.client
import json
import time
import urllib.parse

WORKER_PROTOCOL_VERSION = "1.20"
CONTROL_PLANE_VERSION = "2"


class ProtocolError(RuntimeError):
    def __init__(self, method: str, path: str, status: int, body) -> None:
        reason = body.get("reason") if isinstance(body, dict) else None
        super().__init__(f"{method} {path} -> {status} {reason or ''} {json.dumps(body)[:600]}")
        self.status = status
        self.body = body
        self.reason = reason


class Transport:
    def __init__(self, base_url: str, token: str | None, namespace: str = "default", log=None) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.prefix = parsed.path.rstrip("/")
        self.token = token
        self.namespace = namespace
        self.log = log
        self.exchanges: list[dict] = []
        self.server_capabilities = None

    def _connection(self, timeout: float):
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        return cls(self.host, self.port, timeout=timeout)

    def request(self, method, path, body=None, *, plane="control", timeout=90.0, expect=None, headers=None):
        """Send one request. Returns (status, json_body). Raises ProtocolError unless status is expected."""
        all_headers = {"Accept": "application/json", "X-Namespace": self.namespace}
        if self.token:
            all_headers["Authorization"] = f"Bearer {self.token}"
        if plane == "control":
            all_headers["X-Durable-Workflow-Control-Plane-Version"] = CONTROL_PLANE_VERSION
        elif plane == "worker":
            all_headers["X-Durable-Workflow-Protocol-Version"] = WORKER_PROTOCOL_VERSION
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            all_headers["Content-Type"] = "application/json"
        all_headers.update(headers or {})
        conn = self._connection(timeout)
        started = time.monotonic()
        try:
            conn.request(method, self.prefix + "/api" + path, body=payload, headers=all_headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
        finally:
            conn.close()
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = {"_raw": raw.decode("utf-8", "replace")[:2000]}
        if isinstance(data, dict) and "server_capabilities" in data:
            # Worker-plane responses echo the whole capability manifest; keep the latest one aside.
            self.server_capabilities = data.pop("server_capabilities")
        record = {"method": method, "path": path, "status": status, "ms": int((time.monotonic() - started) * 1000)}
        self.exchanges.append(record)
        if self.log:
            self.log(f"{method} {path} {status} {_brief(body)} -> {_brief(data)}")
        ok = expect if expect is not None else range(200, 300)
        if status not in ok:
            raise ProtocolError(method, path, status, data)
        return status, data

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, body if body is not None else {}, **kw)


def _brief(value, limit=300):
    if value is None:
        return ""
    text = json.dumps(value, separators=(",", ":"))
    return text if len(text) <= limit else text[:limit] + "..."
