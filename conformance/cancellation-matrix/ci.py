"""Runs the cancellation matrix the way CI does, with a pinned SDK and a throwaway Server.

python3 -I conformance/cancellation-matrix/ci.py

TypeScript runs all suites. The other SDKs run races-v1.json, cleanups-v1.json, locals-v1.json,
refunds-v1.json, children-v1.json, overlaps-v1.json, kept-v1.json, losers-v1.json, checkpoints-v1.json, layers-v1.json, conflicts-v1.json,
steps-v1.json, unwritable-v1.json, reports-v1.json, stored-v1.json, handles-v1.json and (not Go) starts-v1.json, awaits-v1.json and nested-v1.json, and those with a shield the cases of exits-v1.json for a scope that was opened inside one.
All run the cases of exits-v1.json for a run that is cancelled while a scope opens.

MATRIX_PART   `messages` runs values.py, its errors also on PostgreSQL and MySQL, and then the programs of messages.py
              instead: always the named ones and 120 random ones,
              the same each time. Unless MATRIX_SMALL is `true`, also 600 random ones that are new each day.
              `lost-worker` kills the worker in the middle of each case and starts another one (lost_worker.py).
MATRIX_SDK    go, php, python, rust or typescript, the default.
MATRIX_IMAGE  Server image, by default the one in qualified-artifact-tuple.json.
MATRIX_SOURCE  for `lost-worker`, a checkout of the SDK in place of the pinned release.
MATRIX_SUITES  for `lost-worker`, a comma-separated part of its suites. Empty for all.
MATRIX_CASES   for `lost-worker`, only the cases whose ID contains one of these, separated by commas. Empty for all.
MATRIX_POINTS  for `lost-worker`, `middle` (default) or `all`: where the worker is lost.
MATRIX_STOP    for `lost-worker`, `true` asks the worker to stop in place of killing it.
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
        return f"php {worker / 'worker.php'}"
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


def start_server(image: str, database: list[str] | None = None) -> str:
    """Starts the Server on a free port and returns its address once it is ready."""
    print(f"Server {image}", flush=True)
    # A Server that isn't a release needs the last one. It changes nothing in a release.
    settings = ["-e", "DW_AUTH_DRIVER=token", "-e", f"DW_AUTH_TOKEN={TOKEN}", "-e", "DW_RUST_EXPERIMENTAL=1"]
    if database:
        subprocess.run(["docker", "run", "--rm", *settings, *database, image, "schema-bootstrap"], check=True)
    else:
        database = ["--tmpfs", "/dw:mode=1777", "-e", "DB_DATABASE=/dw/database.sqlite"]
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


def watch_network(folder: Path) -> None:
    import threading
    folder.mkdir(parents=True, exist_ok=True)
    def out(*command: str) -> str:
        return subprocess.run(command, check=False, capture_output=True, text=True).stdout
    def watch() -> None:
        with (folder / "server-net.txt").open("w") as file:
            print(out("sysctl", "net.ipv4.ip_local_port_range", "net.ipv4.tcp_max_tw_buckets", "net.netfilter.nf_conntrack_max", "net.core.somaxconn", "net.ipv4.tcp_tw_reuse"), file=file)
            print(out("bash", "-c", "ps aux | grep [d]ocker-proxy"), file=file, flush=True)
            while True:
                rows = [line.split() for line in out("ss", "-Htan").splitlines()]
                held: dict[str, int] = {}
                for row in rows:
                    if row[0] != "LISTEN":
                        key = f"{row[0]}>{row[4]}" if row[4].endswith(":8080") or row[4].endswith(ADDRESS[0]) else f"{row[0]} other"
                        held[key] = held.get(key, 0) + 1
                counters = [line.strip() for line in out("nstat", "-asz").splitlines() if any(k in line for k in ("ListenOverflows", "ListenDrops", "TWRecycled", "TimeWaitOverflow", "OutRsts", "EstabResets", "AttemptFails"))]
                track = out("sysctl", "-n", "net.netfilter.nf_conntrack_count").strip()
                print(time.strftime("%T"), dict(sorted(held.items(), key=lambda one: -one[1])[:6]), "track", track, " ".join(" ".join(line.split()[:2]) for line in counters), file=file, flush=True)
                time.sleep(2)
    threading.Thread(target=watch, daemon=True).start()


ADDRESS = ["?"]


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
        ADDRESS[0] = address.rsplit(":", 1)[1]
        watch_network(reports / "lost-worker")
        return subprocess.run([*command, "--server", address], check=False).returncode == 0
    finally:
        keep_server(reports / "lost-worker")
        remove_server()


def main() -> int:
    sdk = os.environ.get("MATRIX_SDK") or "typescript"
    for generator in ("cases.py", "cleanups.py", "exits.py", "steps.py"):
        subprocess.run([sys.executable, "-I", str(HERE / generator), "--check"], check=True)
    reports = Path("build/cancellation-matrix").resolve()
    reports.mkdir(parents=True, exist_ok=True)
    if os.environ.get("MATRIX_PART") == "lost-worker":
        return 0 if lost_worker(sdk, reports) else 1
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
