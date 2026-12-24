"""Runs the cancellation matrix the way CI does, with a pinned SDK and a throwaway Server.

python3 -I conformance/cancellation-matrix/ci.py

TypeScript runs all suites. The other SDKs run races-v1.json, cleanups-v1.json, locals-v1.json and
refunds-v1.json, and those with a shield the cases of exits-v1.json for a scope that was opened inside one.

MATRIX_PART   `messages` runs the programs of messages.py instead: always the named ones and 120 random ones,
              the same each time. Unless MATRIX_SMALL is `true`, also 600 random ones that are new each day.
MATRIX_SDK    go, php, python, rust or typescript, the default.
MATRIX_IMAGE  Server image, by default the one in qualified-artifact-tuple.json.
MATRIX_SMALL  `true` runs the small set of cases.py. The other suites always run whole.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
PINS = json.loads((HERE.parent / "polyglot/qualified-artifact-tuple.json").read_text(encoding="utf-8"))
CONTAINER = "cancellation-matrix-server"
# The Server lives only as long as this run and listens on the loopback address; the token protects nothing.
TOKEN = "matrix-token"


def install_unchecked(sdk: str, build: Path) -> str:
    """Installs the pinned release into a copy of the SDK's worker and returns the command that starts it."""
    version = PINS["artifacts"][f"sdk-{sdk}"]
    print(f"SDK {sdk} {version}", flush=True)
    worker = build / sdk
    shutil.rmtree(worker, ignore_errors=True)
    shutil.copytree(HERE / "workers" / sdk, worker, ignore=shutil.ignore_patterns("node_modules", "target", "vendor"))

    def run(*command: str) -> None:
        subprocess.run(command, cwd=worker, check=True)

    if sdk == "go":
        run("go", "build", "-o", "worker", ".")
        return str(worker / "worker")
    if sdk == "php":
        run("composer", "require", "--no-interaction", "--no-progress", f"durable-workflow/sdk:{version}")
        return f"php {worker / 'worker.php'}"
    if sdk == "python":
        run(sys.executable, "-m", "venv", "venv")
        run("venv/bin/pip", "install", "--quiet", "durable-workflow @ https://github.com/durable-workflow/sdk-python/archive/9544fa700e3e199a8893e88664fb638f6ae56215.tar.gz")
        return f"{worker / 'venv/bin/python'} {worker / 'worker.py'}"
    if sdk == "rust":
        manifest = worker / "Cargo.toml"
        manifest.write_text(re.sub(r'(?m)^durable-workflow = ".*"$', f'durable-workflow = "={version}"', manifest.read_text()))
        # The message programs have time limits, which are meant for a worker as users run it.
        profile = "release" if os.environ.get("MATRIX_PART") == "messages" else "dev"
        run("cargo", "build", "--quiet", "--profile", profile)
        return str(worker / "target" / ("release" if profile == "release" else "debug") / "cancellation-matrix-worker")
    run("npm", "install", "--no-save", "--no-package-lock", "--ignore-scripts", str(HERE.parents[1] / "trial/sdk.tgz"))
    return f"node {worker / 'worker.mts'}"


def install_sdk(sdk: str, build: Path) -> str:
    """Installs the SDK and compares every source file of what is installed with the commit under test."""
    import glob, hashlib
    command, worker = install_unchecked(sdk, build), build / sdk
    if sdk == "rust":
        packages = json.loads(subprocess.run(["cargo", "metadata", "--format-version", "1"], cwd=worker, check=True, capture_output=True).stdout)["packages"]
        root = Path(next(p["manifest_path"] for p in packages if p["name"] == "durable-workflow")).parent / "src"
    else:
        found = {"go": "sdk-go", "php": "vendor/durable-workflow/sdk/src", "python": "venv/lib/python*/site-packages/durable_workflow", "typescript": "node_modules/@durable-workflow/sdk/dist"}[sdk]
        # Without a package.json beside the worker, npm installs into the next directory above that has one, as Node looks it up.
        root = next(Path(hit) for above in (worker, *worker.parents) for hit in glob.glob(str(above / found)))
    want = json.loads((HERE.parents[1] / "trial/expected.json").read_text())[sdk]
    files = sorted(p for p in root.rglob("*" + want["suffix"]) if p.is_file())
    have = hashlib.sha256("".join(f"{p.relative_to(root)} {hashlib.sha256(p.read_bytes()).hexdigest()}\n" for p in files).encode()).hexdigest()
    print(f"INSTALLED {sdk} {want['commit']} files={len(files)} sha256={have} {'matches' if have == want['sha256'] else 'IS NOT WHAT THE COMMIT HAS'}", flush=True)
    if have != want["sha256"]:
        raise SystemExit(1)
    return command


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
    sdk = os.environ.get("MATRIX_SDK") or "typescript"
    for generator in ("cases.py", "cleanups.py", "exits.py"):
        subprocess.run([sys.executable, "-I", str(HERE / generator), "--check"], check=True)
    reports = Path("build/cancellation-matrix").resolve()
    reports.mkdir(parents=True, exist_ok=True)
    worker = install_sdk(sdk, reports / "workers")
    failed = False
    try:
        address = start_server(os.environ.get("MATRIX_IMAGE") or PINS["serverImage"])
        if os.environ.get("MATRIX_PART") == "messages":
            today = int(time.time() // 86400) * 1000
            parts = [("named", "0"), ("1:60", "0"), ("61:60", "100")]
            if os.environ.get("MATRIX_SMALL") != "true":
                parts += [("named", "100"), (f"{today}:300", "0"), (f"{today + 300}:300", "100")]
            for programs, cache in parts:
                print(f"\n== messages: {programs}, {'cached' if cache != '0' else 'uncached'}", flush=True)
                report = reports / f"messages-{programs.replace(':', '-')}-{cache}.json"
                run = subprocess.run([sys.executable, str(HERE / "message_run.py"), "--server", address, "--token", TOKEN, "--sdk", sdk,
                                      "--worker", worker, "--programs", programs, "--cache", cache, "--report", str(report)], check=False)
                failed = failed or run.returncode != 0
            return 1 if failed else 0
        small = ["--small"] if os.environ.get("MATRIX_SMALL") == "true" else []
        suites = [("races", ["--suite", "races"]), ("cleanups", ["--suite", "cleanups"]), ("locals", ["--suite", "locals"]), ("refunds", ["--suite", "refunds"])]
        if sdk == "typescript":
            suites = [("cases", small), ("exits", ["--suite", "exits"]), *suites]
        elif sdk != "go":
            suites = [("shields", ["--suite", "exits", "--case", "scope_in_shield"]), *suites]
        for name, options in suites:
            print(f"\n== {name}", flush=True)
            run = subprocess.run([sys.executable, str(HERE / "run.py"), "--server", address, "--token", TOKEN, "--sdk", sdk,
                                  "--worker", worker, "--report", str(reports / f"{name}.json"), *options], check=False)
            failed = failed or run.returncode != 0
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", CONTAINER], check=False, stdout=subprocess.DEVNULL)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
