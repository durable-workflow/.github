"""Run the raw protocol scenarios against a Durable Workflow Server.

Against a running Server:

    python -I conformance/raw-protocol/run.py --server http://127.0.0.1:8080 --token "$DW_AUTH_TOKEN"

Against an image (the release gate): start one container, run every scenario, remove the container:

    python -I conformance/raw-protocol/run.py --image ghcr.io/durable-workflow/server:3.69.0

Exit status 0 means every selected ordering passed, apart from the orderings listed in
known-failures.json. A listed ordering that passes also fails the run, so the list is kept current.
With --expect-caught, exit status 0 means that exactly the named orderings failed and every other
selected ordering passed (for proving that the gate catches a known regression in an older image).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from rawproto.http import Transport  # noqa: E402
from rawproto.scenarios import SCENARIOS, run_one  # noqa: E402

KNOWN_FAILURES = HERE / "known-failures.json"


def load_known(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    data = json.loads(path.read_text())
    if data.get("schema") != "durable-workflow.raw-protocol-known-failures/v1":
        raise SystemExit(f"{path}: unexpected schema {data.get('schema')!r}")
    return {entry["ordering"]: entry["issue"] for entry in data["known_failures"]}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Container:
    """One Server container on a loopback port, removed on exit."""

    def __init__(self, image: str, name: str, memory: str):
        self.image, self.name, self.memory = image, name, memory
        self.port = free_port()
        self.token = secrets.token_hex(16)

    def __enter__(self):
        subprocess.run(
            [
                "docker", "run", "-d", "--name", self.name, "--memory", self.memory,
                "-p", f"127.0.0.1:{self.port}:8080", "-e", f"DW_AUTH_TOKEN={self.token}", self.image,
            ],
            check=True, stdout=subprocess.DEVNULL,
        )
        return self

    def logs(self) -> str:
        done = subprocess.run(["docker", "logs", "--tail", "200", self.name], capture_output=True, text=True)
        return done.stdout + done.stderr

    def __exit__(self, *exc):
        subprocess.run(["docker", "rm", "-f", self.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_ready(transport: Transport, seconds: float) -> dict | None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            status, _ = transport.request("GET", "/ready", plane="none", expect=range(100, 600), timeout=5)
            if status == 200:
                _, info = transport.request("GET", "/cluster/info", plane="none")
                return info
        except OSError:
            pass
        if time.monotonic() > deadline:
            return None
        time.sleep(1)


def run_suite(args, server: str, token: str | None) -> tuple[int, dict]:
    transport = Transport(server, token, args.namespace)
    info = wait_ready(transport, args.wait_ready)
    if info is None:
        print(f"server at {server} is not ready", file=sys.stderr)
        return 2, {}
    version = info.get("version")
    protocol = info.get("worker_protocol", {}).get("version")
    print(f"server {version} worker protocol {protocol}", flush=True)

    known = {} if args.strict or args.expect_caught else load_known(args.known_failures)
    results = []
    for name in args.scenario or list(SCENARIOS):
        for order in SCENARIOS[name].orderings:
            if args.ordering and order not in args.ordering:
                continue
            result = run_one(server, token, args.namespace, name, order, args.verbose)
            key = f"{name}/{order}"
            result["known_issue"] = known.get(key)
            results.append(result)
            mark = {"pass": "ok  ", "fail": "FAIL", "stuck": "STUCK"}[result["outcome"]]
            note = f"  [known: {known[key]}]" if key in known and result["outcome"] != "pass" else ""
            if key in known and result["outcome"] == "pass":
                note = f"  [listed in known-failures.json for {known[key]} but passes: remove the entry]"
            print(f"{mark} {name} / {order} ({result['seconds']}s){note}", flush=True)
            if result["outcome"] != "pass" and key not in known:
                print(f"     {result['error']}")
                if result.get("diagnostics"):
                    print("     " + json.dumps(result["diagnostics"])[:1500])

    def key(r):
        return f"{r['scenario']}/{r['ordering']}"

    failed = [key(r) for r in results if r["outcome"] != "pass"]
    unexpected = [k for k in failed if k not in known]
    stale = [key(r) for r in results if r["outcome"] == "pass" and key(r) in known]
    print(f"{len(results) - len(failed)}/{len(results)} scenario orderings passed", end="")
    print(f"; {len(failed) - len(unexpected)} known failures" if known else "")

    if args.expect_caught:
        missed = [k for k in args.expect_caught if k not in failed]
        extra = [k for k in failed if k not in args.expect_caught]
        for k in missed:
            print(f"expected {k} to fail on this Server, but it passed")
        print(f"caught {len(args.expect_caught) - len(missed)}/{len(args.expect_caught)} expected failures"
              + (f"; other failures: {extra}" if extra else ""))
        code = 1 if missed or extra else 0
    else:
        code = 1 if unexpected or stale else 0
    report = {
        "schema": "durable-workflow.raw-protocol-report/v1",
        "server": server,
        "image": args.image,
        "server_version": version,
        "worker_protocol_version": protocol,
        "unexpected_failures": unexpected,
        "known_failures_passing": stale,
        "results": results,
    }
    return code, report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--server", default=os.environ.get("DW_SERVER_URL"), help="base URL of a running Server")
    target.add_argument(
        "--image",
        default=os.environ.get("RAW_PROTOCOL_IMAGE"),
        help="start this Server image in Docker and run against it (default: $RAW_PROTOCOL_IMAGE)",
    )
    parser.add_argument("--token", default=os.environ.get("DW_AUTH_TOKEN"), help="bearer token (with --server)")
    parser.add_argument("--namespace", default="default")
    parser.add_argument("--container-name", default=f"raw-protocol-{secrets.token_hex(4)}")
    parser.add_argument("--memory", default="4g", help="container memory limit (with --image)")
    parser.add_argument("--scenario", action="append", choices=sorted(SCENARIOS), help="repeatable; default all")
    parser.add_argument("--ordering", action="append", help="ordering name (repeatable); default all")
    parser.add_argument("--known-failures", type=Path, default=KNOWN_FAILURES)
    parser.add_argument("--strict", action="store_true", help="ignore known-failures.json")
    parser.add_argument(
        "--expect-caught", action="append", metavar="SCENARIO/ORDERING",
        help="succeed only if exactly the named orderings fail (repeatable)",
    )
    parser.add_argument("--report", type=Path, help="write a JSON report here")
    parser.add_argument("--wait-ready", type=float, default=120.0, help="seconds to wait for /api/ready")
    parser.add_argument("--list", action="store_true", help="list scenarios and orderings")
    parser.add_argument("-v", "--verbose", action="store_true", help="print every HTTP exchange")
    args = parser.parse_args(argv)

    if args.list:
        for s in SCENARIOS.values():
            print(f"{s.name}: {s.summary}")
            for o in s.orderings:
                print(f"    {o}")
        return 0

    if args.image:
        with Container(args.image, args.container_name, args.memory) as container:
            code, report = run_suite(args, f"http://127.0.0.1:{container.port}", container.token)
            if code == 2:
                print(container.logs(), file=sys.stderr)
    else:
        code, report = run_suite(args, args.server or "http://127.0.0.1:8080", args.token)
    if args.report and report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
