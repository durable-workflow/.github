"""Runs the cancellation matrix the way CI does, with a pinned SDK and a throwaway Server.

python3 -I conformance/cancellation-matrix/ci.py

TypeScript runs all suites. The other SDKs run races-v1.json, cleanups-v1.json, locals-v1.json,
refunds-v1.json, children-v1.json and overlaps-v1.json, and those with a shield the cases of exits-v1.json for a scope that was opened inside one.

MATRIX_PART   `messages` runs values.py, its errors also on PostgreSQL and MySQL, and then the programs of messages.py
              instead: always the named ones and 120 random ones,
              the same each time. Unless MATRIX_SMALL is `true`, also 600 random ones that are new each day.
              `upgrade` begins the programs of messages.py on the previous Server, replaces it with the new one, whose
              database is the same, and ends them there. The named ones run with and without runs in the worker's
              memory. The SDK is the same before and after.
              `open-runs` begins runs with the pinned release of the SDK and ends them with the one in MATRIX_SOURCE:
              the cases of open_runs.py, and the programs of messages.py as in `upgrade`.
MATRIX_SDK    go, php, python, rust or typescript, the default.
MATRIX_IMAGE  Server image, by default the one in qualified-artifact-tuple.json.
MATRIX_PREVIOUS  the image before it, for `upgrade`, by default `previousServerImage` in qualified-artifact-tuple.json.
              The SDK has to work with both.
MATRIX_SOURCE    for `open-runs`, a checkout of the SDK.
MATRIX_NEXT_IMAGE  for `open-runs`, the Server that takes over the database before the new SDK does. Empty for none.
MATRIX_SUITES    for `open-runs`, a comma-separated part of its suites and `messages`. Empty for all.
MATRIX_CASES     for `open-runs`, only the cases whose ID contains one of these, separated by commas. Empty for all.
MATRIX_POINTS    for `open-runs`, `middle` (default) or `all`: where the old worker stops.
MATRIX_KILL      for `open-runs`, `true` ends the old worker at once.
MATRIX_BACK      for `open-runs`, `true` begins with the SDK in MATRIX_SOURCE and ends with the pinned release.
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
VOLUME = "cancellation-matrix-data"
DATABASE = "cancellation-matrix-database"
# Each has its container, the command that says it is ready, and the Server's settings.
DATABASES = {
    "PostgreSQL": (["-e", "POSTGRES_DB=dw", "-e", "POSTGRES_USER=dw", "-e", "POSTGRES_PASSWORD=dw", "postgres:18"],
                   ["pg_isready", "-h", "127.0.0.1", "-U", "dw"], ["-e", "DB_CONNECTION=pgsql", "-e", "DB_PORT=5432"]),
    "MySQL": (["-e", "MYSQL_DATABASE=dw", "-e", "MYSQL_USER=dw", "-e", "MYSQL_PASSWORD=dw", "-e", "MYSQL_ROOT_PASSWORD=dw",
               "mysql:8.4", "--log-bin-trust-function-creators=1"],
              ["mysqladmin", "-h127.0.0.1", "-udw", "-pdw", "ping"], ["-e", "DB_CONNECTION=mysql", "-e", "DB_PORT=3306"]),
}
# What every SDK runs.
SUITES = ("races", "cleanups", "locals", "refunds", "children", "overlaps")
# The Server lives only as long as this run and listens on the loopback address; the token protects nothing.
TOKEN = "matrix-token"


def install_sdk(sdk: str, build: Path, source: str = "") -> str:
    """Installs the pinned release, or a checkout, into a copy of the SDK's worker and returns the command that starts it."""
    version = PINS["artifacts"][f"sdk-{sdk}"]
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
            (worker / "composer.json").write_text(json.dumps({"repositories": [{"type": "path", "url": source, "options": {"symlink": False}}]}))
            version = "@dev"
        run("composer", "require", "--no-interaction", "--no-progress", f"durable-workflow/sdk:{version}")
        return f"php {worker / 'worker.php'}"
    if sdk == "python":
        run(sys.executable, "-m", "venv", "venv")
        run("venv/bin/pip", "install", "--quiet", "--find-links", "https://raw.githubusercontent.com/durable-workflow/.github/d6e7379bb260b7ae535f90b26987e773124503f7/conformance/ci-only/durable_workflow-2.65.0-py3-none-any.whl", f"durable-workflow=={version}")
        return f"{worker / 'venv/bin/python'} {worker / 'worker.py'}"
    if sdk == "rust":
        manifest = worker / "Cargo.toml"
        needs = f'{{ path = "{source}" }}' if source else f'"={version}"'
        manifest.write_text(re.sub(r'(?m)^durable-workflow = ".*"$', f"durable-workflow = {needs}", manifest.read_text()))
        # The message programs have time limits, which are meant for a worker as users run it.
        profile = "release" if os.environ.get("MATRIX_PART") in ("messages", "upgrade", "open-runs") else "dev"
        run("cargo", "build", "--quiet", "--profile", profile)
        return str(worker / "target" / ("release" if profile == "release" else "debug") / "cancellation-matrix-worker")
    package = "https://raw.githubusercontent.com/durable-workflow/.github/e05fba3d15f4cd1e9da21923ea00a96a4a83a78e/conformance/ci-only/durable-workflow-sdk-0.8.0.tgz"
    if source:
        run("npm", "ci", cwd=Path(source))
        run("npm", "run", "build", cwd=Path(source))
        run("npm", "pack", "--pack-destination", str(worker), cwd=Path(source))
        package = str(next(worker.glob("*.tgz")))
    run("npm", "install", "--no-save", "--no-package-lock", "--ignore-scripts", package)
    return f"node {worker / 'worker.mts'}"


def start_database(name: str) -> list[str]:
    """Starts the database in a network of its own and returns the Server's options for it."""
    run, ready, settings = DATABASES[name]
    subprocess.run(["docker", "network", "create", DATABASE], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["docker", "run", "-d", "--name", DATABASE, "--network", DATABASE, *run], check=True, stdout=subprocess.DEVNULL)
    for _ in range(90):
        if subprocess.run(["docker", "exec", DATABASE, *ready], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0:
            return ["--network", DATABASE, *settings, "-e", f"DB_HOST={DATABASE}", "-e", "DB_DATABASE=dw", "-e", "DB_USERNAME=dw", "-e", "DB_PASSWORD=dw"]
        time.sleep(1)
    raise SystemExit(f"{name} didn't get ready within 90 seconds")


def remove_database() -> None:
    subprocess.run(["docker", "rm", "-f", "-v", DATABASE], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["docker", "network", "rm", DATABASE], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_server(image: str, keep: bool = False, database: list[str] | None = None) -> str:
    """Starts the Server on a free port and returns its address once it is ready. `keep` puts its database into a volume."""
    print(f"Server {image}", flush=True)
    # A Server that isn't a release needs the last one. It changes nothing in a release.
    settings = ["-e", "DW_AUTH_DRIVER=token", "-e", f"DW_AUTH_TOKEN={TOKEN}", "-e", "DW_RUST_EXPERIMENTAL=1"]
    if database:
        subprocess.run(["docker", "run", "--rm", *settings, *database, image, "schema-bootstrap"], check=True)
    else:
        database = [*(["-v", f"{VOLUME}:/dw"] if keep else ["--tmpfs", "/dw:mode=1777"]), "-e", "DB_DATABASE=/dw/database.sqlite"]
    if keep:
        subprocess.run(["docker", "run", "--rm", "--user", "0", "-v", f"{VOLUME}:/dw", "--entrypoint", "chmod", image, "777", "/dw"], check=True)
    subprocess.run(["docker", "run", "-d", "--name", CONTAINER, "-p", "127.0.0.1::8080", *settings, *database, image], check=True)
    ports = subprocess.run(["docker", "port", CONTAINER, "8080/tcp"], check=False, capture_output=True, text=True).stdout.splitlines()
    address = f"http://127.0.0.1:{ports[0].rsplit(':', 1)[1]}" if ports else None
    for _ in range(60 if address else 0):
        try:
            with urllib.request.urlopen(f"{address}/api/ready", timeout=2):
                return address
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    subprocess.run(["docker", "logs", "--tail", "40", CONTAINER], check=False)
    raise SystemExit("the Server didn't get ready within 60 seconds" if address else "the Server ended right after its start")


def remove_server() -> None:
    subprocess.run(["docker", "rm", "-f", "-v", CONTAINER], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_runs(sdk: str, reports: Path) -> bool:
    """Begins runs with one version of the SDK and ends them with the other. Returns whether all go on."""
    commands = [install_sdk(sdk, reports / "workers/pinned")] * 2
    versions = [PINS["artifacts"][f"sdk-{sdk}"]] * 2
    if os.environ.get("MATRIX_BACK") == "true":
        commands.reverse()
        versions.reverse()
    image, then = os.environ.get("MATRIX_IMAGE") or PINS["serverImage"], os.environ.get("MATRIX_NEXT_IMAGE")
    print(f"Open runs of {versions[0]} on {image} go on with {versions[1]} on {then or 'the same Server'}", flush=True)
    chosen = (os.environ.get("MATRIX_SUITES") or ",".join(["cases", "exits", *SUITES, "messages"])).split(",")
    suites = [option for suite in chosen if suite != "messages" for option in ("--suite", suite)]
    passed = True
    if suites:
        command = [sys.executable, str(HERE / "open_runs.py"), "--sdk", sdk, "--old", commands[0], "--new", commands[1], "--image", image, *suites,
                   "--points", os.environ.get("MATRIX_POINTS") or "middle", "--report", str(reports / "open-runs")]
        command += ["--next-image", then] if then else []
        command += [option for part in filter(None, (os.environ.get("MATRIX_CASES") or "").split(",")) for option in ("--case", part)]
        command += ["--kill"] if os.environ.get("MATRIX_KILL") == "true" else []
        passed = subprocess.run(command, env={**os.environ, "OLD_VERSION": versions[0], "NEW_VERSION": versions[1]}, check=False).returncode == 0
    if "messages" in chosen:
        passed = upgrade(sdk, commands, [image, then or image], reports) and passed
    return passed


def upgrade(sdk: str, workers: list[str], images: list[str], reports: Path) -> bool:
    """Begins programs with the first worker on the first Server and ends them with the second ones. Returns whether all passed."""
    today, passed = int(time.time() // 86400) * 1000, True
    for programs, cache in (("named", "0"), ("named", "100"), ("1:120", "0"), (f"{today + 600}:180", "100")):
        print(f"\n== upgrade: {programs}, {'cached' if cache != '0' else 'uncached'}", flush=True)
        name = f"upgrade-{programs.replace(':', '-')}-{cache}"
        state = reports.parent / f"{name}.state"
        # The programs with hundreds of messages measure one worker.
        options = ["--token", TOKEN, "--sdk", sdk, "--programs", programs, "--cache", cache, "--only", "^(?!thousand|three-hundred)"]
        try:
            for worker, image, step in zip(workers, images, (["--begin", str(state)], ["--end", str(state), "--report", str(reports / f"{name}.json")])):
                address = start_server(image, keep=True)
                run = subprocess.run([sys.executable, str(HERE / "message_run.py"), "--server", address, "--worker", worker, *options, *step], check=False)
                passed = passed and run.returncode == 0
                subprocess.run(["docker", "stop", CONTAINER], check=True, stdout=subprocess.DEVNULL)
                remove_server()
        finally:
            remove_server()
            subprocess.run(["docker", "volume", "rm", "-f", VOLUME], check=False, stdout=subprocess.DEVNULL)
    return passed


def main() -> int:
    sdk = os.environ.get("MATRIX_SDK") or "typescript"
    for generator in ("cases.py", "cleanups.py", "exits.py"):
        subprocess.run([sys.executable, "-I", str(HERE / generator), "--check"], check=True)
    reports = Path("build/cancellation-matrix").resolve()
    reports.mkdir(parents=True, exist_ok=True)
    if os.environ.get("MATRIX_PART") == "open-runs":
        return 0 if open_runs(sdk, reports) else 1
    worker = install_sdk(sdk, reports / "workers")
    if os.environ.get("MATRIX_PART") == "upgrade":
        images = [os.environ.get("MATRIX_PREVIOUS") or PINS["previousServerImage"], os.environ.get("MATRIX_IMAGE") or PINS["serverImage"]]
        return 0 if upgrade(sdk, [worker, worker], images, reports) else 1
    failed = False
    try:
        image = os.environ.get("MATRIX_IMAGE") or PINS["serverImage"]
        address = start_server(image)
        if os.environ.get("MATRIX_PART") == "messages":
            print("\n== values", flush=True)
            run = subprocess.run([sys.executable, str(HERE / "value_run.py"), "--server", address, "--token", TOKEN, "--sdk", sdk,
                                  "--worker", worker, "--report", str(reports / "values.json")], check=False)
            failed = run.returncode != 0
            # A database may refuse or change a text that another one takes.
            for name in DATABASES:
                print(f"\n== errors on {name}", flush=True)
                remove_server()
                try:
                    address = start_server(image, database=start_database(name))
                    run = subprocess.run([sys.executable, str(HERE / "value_run.py"), "--server", address, "--token", TOKEN, "--sdk", sdk, "--only", "_(error|type)",
                                          "--worker", worker, "--report", str(reports / f"values-{name.lower()}.json")], check=False)
                    failed = failed or run.returncode != 0
                finally:
                    remove_server()
                    remove_database()
            address = start_server(image)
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
        suites = [(suite, ["--suite", suite]) for suite in SUITES]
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
        remove_server()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
