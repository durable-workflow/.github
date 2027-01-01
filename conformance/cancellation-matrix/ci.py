"""Runs the cancellation matrix the way CI does, with a pinned SDK and a throwaway Server.

python3 -I conformance/cancellation-matrix/ci.py

TypeScript runs all suites. The other SDKs run races-v1.json, cleanups-v1.json, locals-v1.json,
refunds-v1.json, children-v1.json, overlaps-v1.json, kept-v1.json, losers-v1.json, checkpoints-v1.json, layers-v1.json, conflicts-v1.json,
steps-v1.json, unwritable-v1.json, reports-v1.json, stored-v1.json, handles-v1.json and (not Go) starts-v1.json, awaits-v1.json and nested-v1.json, and those with a shield the cases of exits-v1.json for a scope that was opened inside one.
All run the cases of exits-v1.json for a run that is cancelled while a scope opens. PHP also runs together-v1.json.

MATRIX_PART   `messages` runs values.py, its errors also on PostgreSQL and MySQL, and then the programs of messages.py
              instead: always the named ones and 120 random ones,
              the same each time. Unless MATRIX_SMALL is `true`, also 600 random ones that are new each day.
              `lost-worker` kills the worker in the middle of each case and starts another one (lost_worker.py).
              `programs` runs random programs while their workers are stopped, killed and frozen (program_run.py).
MATRIX_SDK    go, php, python, rust or typescript, the default.
MATRIX_IMAGE  Server image, by default the one in qualified-artifact-tuple.json.
MATRIX_SOURCE  for `lost-worker` and `programs`, a checkout of the SDK in place of the pinned release.
MATRIX_SUITES  for `lost-worker`, a comma-separated part of its suites. Empty for all.
MATRIX_CASES   for `lost-worker`, only the cases whose ID contains one of these, separated by commas. Empty for all.
MATRIX_POINTS  for `lost-worker`, `middle` (default) or `all`: where the worker is lost.
MATRIX_STOP    for `lost-worker`, `true` asks the worker to stop in place of killing it.
MATRIX_PROGRAMS  for `programs`, `named` or FROM:COUNT. 40 of them run at a time.
MATRIX_CACHE   for `programs`, how many runs a worker keeps in memory.
MATRIX_SMALL  `true` runs the small set of cases.py. The other suites always run whole.
"""
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = Path(__file__).resolve().parent
PINS = json.loads((HERE.parent / "polyglot/qualified-artifact-tuple.json").read_text(encoding="utf-8"))
CONTAINER = "cancellation-matrix-server"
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
SUITES = ("races", "cleanups", "locals", "refunds", "children", "overlaps", "handles", "starts", "kept", "awaits", "losers", "nested", "checkpoints", "layers", "conflicts")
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
        # The runner's PHP has Xdebug, which ends a script whose calls are 512 deep, and so the deepest values.
        return f"php -d xdebug.mode=off {worker / 'worker.php'}"
    if sdk == "python":
        run(sys.executable, "-m", "venv", "venv")
        run("venv/bin/pip", "install", "--quiet", source or f"durable-workflow=={version}")
        return f"{worker / 'venv/bin/python'} {worker / 'worker.py'}"
    if sdk == "rust":
        manifest = worker / "Cargo.toml"
        needs = f'{{ path = "{source}" }}' if source else f'"={version}"'
        manifest.write_text(re.sub(r'(?m)^durable-workflow = ".*"$', f"durable-workflow = {needs}", manifest.read_text()))
        # The message programs have time limits, which are meant for a worker as users run it.
        profile = "release" if os.environ.get("MATRIX_PART") == "messages" else "dev"
        run("cargo", "build", "--quiet", "--profile", profile)
        return str(worker / "target" / ("release" if profile == "release" else "debug") / "cancellation-matrix-worker")
    package = f"@durable-workflow/sdk@{version}"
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


def start_server(image: str, database: list[str] | None = None, *more: str) -> str:
    """Starts the Server on a free port and returns its address once it is ready."""
    print(f"Server {image}", flush=True)
    # With small pages most histories come in several, also when a worker reads one again after a checkpoint.
    # A Server that isn't a release needs the last one. It changes nothing in a release.
    settings = ["-e", "DW_AUTH_DRIVER=token", "-e", f"DW_AUTH_TOKEN={TOKEN}", "-e", "DW_HISTORY_PAGE_SIZE_MAX=10", "-e", "DW_RUST_EXPERIMENTAL=1", *more]
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    if database:
        subprocess.run(["docker", "run", "--rm", *settings, *database, image, "schema-bootstrap"], check=True)
        place = ["-p", f"127.0.0.1:{port}:8080", *database]
    else:
        # A published port costs a second connection for each request, to the container. A closed one keeps its local port
        # for a minute, and a fast suite uses up all of them. Then Docker resets connections.
        place = ["--network", "host", "-e", f"DW_BIND_ADDRESS=127.0.0.1:{port}", "--tmpfs", "/dw:mode=1777", "-e", "DB_DATABASE=/dw/database.sqlite"]
    subprocess.run(["docker", "run", "-d", "--name", CONTAINER, *settings, *place, image], check=True)
    address = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            with urllib.request.urlopen(f"{address}/api/ready", timeout=2):
                return address
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    subprocess.run(["docker", "logs", "--tail", "40", CONTAINER], check=False)
    raise SystemExit("the Server didn't get ready within 60 seconds")


def remove_server() -> None:
    subprocess.run(["docker", "rm", "-f", "-v", CONTAINER], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def keep_server(folder: Path) -> None:
    """Keeps the Server's log and state, and says so if it has ended on its own."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "server.log").open("wb") as file:
        subprocess.run(["docker", "logs", "--timestamps", CONTAINER], check=False, stdout=file, stderr=subprocess.STDOUT)
    state = subprocess.run(["docker", "inspect", "--format", "{{json .State}}", CONTAINER], check=False, capture_output=True, text=True).stdout
    memory = subprocess.run(["free", "-m"], check=False, capture_output=True, text=True).stdout
    (folder / "server-state.txt").write_text(f"{state}\n{memory}")
    if state.strip() and not json.loads(state)["Running"]:
        print(f"The Server ended before the tests did: {state}{memory}The end of its log:", flush=True)
        subprocess.run(["docker", "logs", "--tail", "40", CONTAINER], check=False, stderr=subprocess.STDOUT)


def lost_worker(sdk: str, reports: Path) -> bool:
    """Loses the worker in the middle of each case. Returns whether another one always goes on."""
    source = os.environ.get("MATRIX_SOURCE")
    worker = install_sdk(sdk, reports / "workers", str(Path(source).resolve()) if source else None)
    command = [sys.executable, str(HERE / "lost_worker.py"), "--sdk", sdk, "--worker", worker, "--token", TOKEN,
               "--points", os.environ.get("MATRIX_POINTS") or "middle", "--report", str(reports / "lost-worker")]
    for option, value in (("--suite", os.environ.get("MATRIX_SUITES")), ("--case", os.environ.get("MATRIX_CASES"))):
        command += [part for one in filter(None, (value or "").split(",")) for part in (option, one)]
    if sdk == "php":  # one process for each poll: 12 cases at once are too much for a runner
        command += ["--parallel", "8"]
    command += ["--stop"] if os.environ.get("MATRIX_STOP") == "true" else []
    try:
        address = start_server(os.environ.get("MATRIX_IMAGE") or PINS["serverImage"])
        return subprocess.run([*command, "--server", address], check=False).returncode == 0
    finally:
        keep_server(reports / "lost-worker")
        remove_server()


def random_programs(sdk: str, reports: Path) -> bool:
    """Runs random programs while their workers are disturbed. Returns whether nothing was wrong."""
    source = os.environ.get("MATRIX_SOURCE")
    worker = install_sdk(sdk, reports / "workers", str(Path(source).resolve()) if source else "")
    chosen, cache = os.environ.get("MATRIX_PROGRAMS") or "named", os.environ.get("MATRIX_CACHE") or "0"
    parts = [chosen]
    if chosen != "named":
        first, count = map(int, chosen.split(":"))
        parts = [f"{start}:{min(40, first + count - start)}" for start in range(first, first + count, 40)]
    failed = False
    try:
        # With short leases, another worker soon gets the tasks of one that is gone.
        address = start_server(os.environ.get("MATRIX_IMAGE") or PINS["serverImage"], None, "-e", "DW_WORKFLOW_TASK_TIMEOUT=10", "-e", "DW_ACTIVITY_TASK_TIMEOUT=8")
        for part in parts:
            print(f"\n== programs: {part}, cache {cache}", flush=True)
            run = subprocess.run([sys.executable, str(HERE / "program_run.py"), "--server", address, "--token", TOKEN, "--sdk", sdk, "--worker", worker,
                                  "--programs", part, "--cache", cache, "--report", str(reports / f"programs-{part.replace(':', '-')}-{cache}.json")], check=False)
            failed = failed or run.returncode != 0
    finally:
        keep_server(reports)
        remove_server()
    return not failed


def main() -> int:
    sdk = os.environ.get("MATRIX_SDK") or "typescript"
    for generator in ("cases.py", "cleanups.py", "exits.py", "steps.py"):
        subprocess.run([sys.executable, "-I", str(HERE / generator), "--check"], check=True)
    reports = Path("build/cancellation-matrix").resolve()
    reports.mkdir(parents=True, exist_ok=True)
    if os.environ.get("MATRIX_PART") == "lost-worker":
        return 0 if lost_worker(sdk, reports) else 1
    if os.environ.get("MATRIX_PART") == "programs":
        return 0 if random_programs(sdk, reports) else 1
    worker = install_sdk(sdk, reports / "workers")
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
        suites = [(suite, ["--suite", suite]) for suite in (*SUITES, "steps", "unwritable", "reports", "stored") if sdk != "go" or suite not in ("starts", "awaits", "nested")]  # In Go, no step stays open in a scope
        if sdk == "php":  # the one that says in advance where its workflow waits
            suites.append(("together", ["--suite", "together"]))
        if sdk == "typescript":
            suites = [("cases", small), ("exits", ["--suite", "exits"]), *suites]
        else:
            shields = ["--case", "scope_in_shield"] if sdk != "go" else []
            suites = [("exits", ["--suite", "exits", "--case", ".opening.", *shields]), *suites]
        for name, options in suites:
            print(f"\n== {name}", flush=True)
            run = subprocess.run([sys.executable, str(HERE / "run.py"), "--server", address, "--token", TOKEN, "--sdk", sdk,
                                  "--worker", worker, "--report", str(reports / f"{name}.json"), *options], check=False)
            failed = failed or run.returncode != 0
    finally:
        keep_server(reports)
        remove_server()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
