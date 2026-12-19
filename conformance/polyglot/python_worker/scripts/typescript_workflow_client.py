"""Start the TypeScript PolyglotWorkflow from the Python client.

The TypeScript scenario (scripts/sdk-typescript.sh) runs this once: the
published Python SDK client starts ``polyglot.typescript.PolyglotWorkflow`` on
the TypeScript workflow queue, where the TypeScript worker calls the Python
tally and the Rust receipt. The result gets the same checks as the PHP
PolyglotWorkflow. It prints one JSON line, also on failure, for the TypeScript
driver to include, and exits non-zero on failure.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import os
import sys
import time
import uuid
from typing import Any

from durable_workflow import Client

from polyglot_workflow_smoke import NAMESPACE, SERVER_URL, TOKEN, validate_result

WORKFLOW_TYPE = "polyglot.typescript.PolyglotWorkflow"
TYPESCRIPT_QUEUE = os.environ.get("POLYGLOT_TYPESCRIPT_TASK_QUEUE", "polyglot-typescript")
REQUEST = {
    "name": "Ada",
    "items": [
        {"quantity": 2, "unit_price_cents": 1500},
        {"quantity": 1, "unit_price_cents": 4200},
    ],
}


async def wait_for_typescript_worker(client: Client, timeout_seconds: float = 120.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        roster = await client.list_workers(task_queue=TYPESCRIPT_QUEUE)
        for worker in getattr(roster, "workers", []) or []:
            if getattr(worker, "runtime", None) == "typescript" and WORKFLOW_TYPE in (
                getattr(worker, "supported_workflow_types", []) or []
            ):
                return {"worker_id": worker.worker_id, "runtime": "typescript", "task_queue": TYPESCRIPT_QUEUE}
        await asyncio.sleep(1.0)
    raise RuntimeError(f"no TypeScript worker registered {WORKFLOW_TYPE} on {TYPESCRIPT_QUEUE!r}")


async def run() -> dict[str, Any]:
    workflow_id = f"polyglot-py-client-ts-{uuid.uuid4().hex[:8]}"
    report: dict[str, Any] = {
        "client_runtime": "python",
        "python_sdk_version": importlib.metadata.version("durable-workflow"),
        "workflow_type": WORKFLOW_TYPE,
        "workflow_id": workflow_id,
        "status": "failed",
    }
    try:
        async with Client(SERVER_URL, token=TOKEN, namespace=NAMESPACE) as client:
            report["worker"] = await wait_for_typescript_worker(client)
            handle = await client.start_workflow(
                workflow_type=WORKFLOW_TYPE,
                task_queue=TYPESCRIPT_QUEUE,
                workflow_id=workflow_id,
                input=[REQUEST],
            )
            report["run_id"] = getattr(handle, "run_id", None)
            report["result"] = validate_result(
                await handle.result(timeout=240.0, poll_interval=0.5),
                REQUEST,
                workflow_runtime="typescript",
                workflow_queue=TYPESCRIPT_QUEUE,
            )
        report["status"] = "passed"
    except Exception as exc:  # noqa: BLE001
        report["error"] = str(exc)
    return report


if __name__ == "__main__":
    outcome = asyncio.run(run())
    print(json.dumps(outcome, sort_keys=True))
    sys.exit(0 if outcome["status"] == "passed" else 1)
