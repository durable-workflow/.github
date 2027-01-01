"""Runs the operator-event check the way CI does, with the pinned SDK and a throwaway Server.

python3 -I conformance/operator-events/ci.py

EVENTS_SDK        go, php, python, rust or typescript.
EVENTS_SCENARIOS  names from run.py, separated by spaces, run one after the other, each with a Server of its own.
EVENTS_IMAGE      Server image, by default the one in qualified-artifact-tuple.json.
EVENTS_MINUTES    how long each scenario repeats its event, 6 by default.
EVENTS_SEED       another seed gives other runs and other moments. By default the date.

For another version of the SDK, run use_sdk.py first.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from install_worker import install_worker  # noqa: E402

PINS = json.loads((HERE.parent / "polyglot/qualified-artifact-tuple.json").read_text(encoding="utf-8"))
# A PHP worker takes one task at a time, so its users start more of them.
WORKERS = {"php": "10"}
# Seconds between two new runs. A process that takes one task at a time gets less to do.
GAPS = {"php": "3"}


def main() -> int:
    sdk = os.environ["EVENTS_SDK"]
    build = Path("build/operator-events").resolve()
    build.mkdir(parents=True, exist_ok=True)
    version = PINS["artifacts"][f"sdk-{sdk}"]
    print(f"SDK {sdk} {version}", flush=True)
    worker = install_worker(HERE / "workers" / sdk, build / "installed")
    # Only releases have known faults. A built image has to do without them.
    image = os.environ.get("EVENTS_IMAGE") or PINS["serverImage"]
    releases = ["--sdk-version", version,
                "--server-version", PINS["artifacts"]["server"] if image == PINS["serverImage"] else ""]
    failed = []
    for scenario in os.environ["EVENTS_SCENARIOS"].split():
        print(f"\n== {sdk} {scenario}", flush=True)
        run = subprocess.run([
            sys.executable, str(HERE / "run.py"), "--sdk", sdk, "--worker", worker, "--scenario", scenario,
            "--image", image, *releases, "--minutes", os.environ.get("EVENTS_MINUTES") or "6",
            "--workers", WORKERS.get(sdk, "3"), "--gap", GAPS.get(sdk, "1"), "--seed", os.environ.get("EVENTS_SEED") or time.strftime("%Y-%m-%d", time.gmtime()),
        ], check=False)
        if run.returncode:
            failed.append(scenario)
    print(f"\n{sdk}: " + (f"findings in {', '.join(failed)}" if failed else "no findings"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
