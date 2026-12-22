"""Runs the cancellation matrix the way CI does, with the pinned TypeScript SDK and a throwaway Server.

python3 -I conformance/cancellation-matrix/ci.py

MATRIX_IMAGE  Server image, by default the released one below.
MATRIX_SMALL  `true` runs the small set of cases.py. The suite of exits.py always runs whole.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
IMAGE = "ghcr.io/durable-workflow/server:3.75.0"
CONTAINER = "cancellation-matrix-server"
# The Server lives only as long as this run and listens on the loopback address; the token protects nothing.
TOKEN = "matrix-token"


def install_sdk() -> None:
    pins = json.loads((HERE.parent / "polyglot/qualified-artifact-tuple.json").read_text(encoding="utf-8"))
    package = f"@durable-workflow/sdk@{pins['artifacts']['sdk-typescript']}"
    print(f"SDK {package}", flush=True)
    subprocess.run(["npm", "install", "--no-save", "--no-package-lock", "--ignore-scripts", package], cwd=HERE / "workers/typescript", check=True)


def start_server(image: str) -> str:
    """Starts the Server on a free port and returns its address once it is ready."""
    print(f"Server {image}", flush=True)
    subprocess.run(["docker", "run", "-d", "--name", CONTAINER, "--tmpfs", "/dw:mode=1777", "-p", "127.0.0.1::8080", "-e", "DW_AUTH_DRIVER=token",
                    "-e", f"DW_AUTH_TOKEN={TOKEN}", "-e", "DB_DATABASE=/dw/database.sqlite", image], check=True)
    port = subprocess.run(["docker", "port", CONTAINER, "8080/tcp"], check=True, capture_output=True, text=True).stdout.splitlines()[0].rsplit(":", 1)[1]
    address = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"{address}/api/ready", timeout=2):
                return address
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    raise SystemExit("the Server didn't get ready within 60 seconds")


def main() -> int:
    for generator in ("cases.py", "exits.py"):
        subprocess.run([sys.executable, "-I", str(HERE / generator), "--check"], check=True)
    install_sdk()
    reports = Path("build/cancellation-matrix")
    reports.mkdir(parents=True, exist_ok=True)
    failed = False
    try:
        address = start_server(os.environ.get("MATRIX_IMAGE") or IMAGE)
        small = ["--small"] if os.environ.get("MATRIX_SMALL") == "true" else []
        for name, options in (("cases", small), ("exits", ["--suite", "exits"])):
            print(f"\n== {name}", flush=True)
            run = subprocess.run([sys.executable, str(HERE / "run.py"), "--server", address, "--token", TOKEN, "--sdk", "typescript",
                                  "--worker", f"node {HERE / 'workers/typescript/worker.mts'}", "--report", str(reports / f"{name}.json"), *options], check=False)
            failed = failed or run.returncode != 0
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", CONTAINER], check=False, stdout=subprocess.DEVNULL)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
