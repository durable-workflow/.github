"""Runs the operator-event check the way CI does, with a published SDK and a throwaway Server.

python3 -I conformance/operator-events/ci.py

EVENTS_SDK        go, php, python, rust or typescript.
EVENTS_SCENARIOS  names from run.py, separated by spaces, run one after the other, each with a Server of its own.
EVENTS_IMAGE      Server image, by default the one in qualified-artifact-tuple.json.
EVENTS_MINUTES    how long each scenario repeats its event, 6 by default.
EVENTS_SEED       another seed gives other runs and other moments. By default the date.
EVENTS_SOURCE     a checkout of the SDK to use instead of the published release.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
PINS = json.loads((HERE.parent / "polyglot/qualified-artifact-tuple.json").read_text(encoding="utf-8"))
# A PHP worker takes one task at a time, so its users start more of them.
WORKERS = {"php": "10"}
# Seconds between two new runs. A process that takes one task at a time gets less to do.
GAPS = {"php": "3"}


def install_sdk(sdk: str, build: Path) -> str:
    """Installs the SDK into a copy of its worker and returns the command that starts it."""
    version, source = PINS["artifacts"][f"sdk-{sdk}"], os.environ.get("EVENTS_SOURCE")
    source = str(Path(source).resolve()) if source else ""
    print(f"SDK {sdk} {source or version}", flush=True)
    worker = build / sdk
    shutil.rmtree(worker, ignore_errors=True)
    shutil.copytree(HERE / "workers" / sdk, worker, ignore=shutil.ignore_patterns("node_modules", "target", "vendor"))

    def run(*command: str, cwd: Path = worker) -> None:
        subprocess.run(command, cwd=cwd, check=True)

    if sdk == "go":
        if source:
            run("go", "mod", "edit", "-replace", f"go.durable-workflow.com/sdk={source}")
            run("go", "mod", "tidy")
        else:
            run("go", "get", f"go.durable-workflow.com/sdk@v{version}")
        run("go", "build", "-o", "worker", ".")
        return str(worker / "worker")
    if sdk == "php":
        if source:
            (worker / "composer.json").write_text("{}\n")
            run("composer", "config", "--no-interaction", "repositories.sdk", json.dumps({"type": "path", "url": source, "options": {"symlink": False}}))
            version = "@dev"
        run("composer", "require", "--no-interaction", "--no-progress", f"durable-workflow/sdk:{version}")
        return f"php {worker / 'worker.php'}"
    if sdk == "python":
        run(sys.executable, "-m", "venv", "venv")
        run("venv/bin/pip", "install", "--quiet", "--find-links", "https://raw.githubusercontent.com/durable-workflow/.github/d6e7379bb260b7ae535f90b26987e773124503f7/conformance/ci-only/durable_workflow-2.65.0-py3-none-any.whl", source or f"durable-workflow=={version}")
        return f"{worker / 'venv/bin/python'} {worker / 'worker.py'}"
    if sdk == "rust":
        manifest = worker / "Cargo.toml"
        needs = f'{{ path = "{source}" }}' if source else f'"={version}"'
        manifest.write_text(re.sub(r'(?m)^durable-workflow = ".*"$', f"durable-workflow = {needs}", manifest.read_text()))
        run("cargo", "build", "--quiet", "--release")
        return str(worker / "target/release/operator-events-worker")
    package = "https://raw.githubusercontent.com/durable-workflow/.github/e05fba3d15f4cd1e9da21923ea00a96a4a83a78e/conformance/ci-only/durable-workflow-sdk-0.8.0.tgz"
    if source:
        run("npm", "ci", cwd=Path(source))
        run("npm", "run", "build", cwd=Path(source))
        run("npm", "pack", "--pack-destination", str(worker), cwd=Path(source))
        package = str(next(worker.glob("*.tgz")))
    run("npm", "install", "--no-save", "--no-package-lock", "--ignore-scripts", package)
    return f"node {worker / 'worker.mts'}"


def main() -> int:
    sdk = os.environ["EVENTS_SDK"]
    build = Path("build/operator-events").resolve()
    build.mkdir(parents=True, exist_ok=True)
    worker = install_sdk(sdk, build / "installed")
    # Only releases have known faults. A branch or a built image has to do without them.
    image = os.environ.get("EVENTS_IMAGE") or PINS["serverImage"]
    releases = ["--sdk-version", "" if os.environ.get("EVENTS_SOURCE") else PINS["artifacts"][f"sdk-{sdk}"],
                "--server-version", ""]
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
