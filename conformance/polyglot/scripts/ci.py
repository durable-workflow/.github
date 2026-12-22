#!/usr/bin/env python3
"""Closed CI entry points for the conformance workflows.

Control-plane workflows in this repository may only run closed literal
commands (see qualification/README.md). Each workflow step therefore names one
of the fixed steps below. Values that vary per run (the runner's temporary
directory, matrix entries, run identities) come from the environment.

    ci.py resolve
    ci.py experiment [--temp-env VAR=SUBDIR]... [--temp-result-dir SUBDIR] [--tee SUBDIR] NAME [ARG]...
    ci.py cleanup-activity-recovery PROFILE
    ci.py effects-service-tests
    ci.py apt-no-retries
    ci.py browser-setup
    ci.py php-contracts
    ci.py full-matrix
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
EXPERIMENTS = {
    "polyglot", "sdk-activity-recovery", "sdk-activity-upgrades", "sdk-children", "sdk-namespaces",
    "sdk-sagas", "sdk-search-attributes", "sdk-timers", "sdk-typescript", "sdk-updates",
}
FULL_MATRIX_SERVICES = (
    "server", "python-workflow-worker", "python-activity-worker", "rust-workflow-worker", "rust-activity-worker",
    "php-same-workflow-worker", "php-same-activity-worker", "php-workflow-worker", "polyglot-workflow-worker",
    "php-to-rust-workflow-worker", "php-query-worker", "php-activity-worker", "waterline",
)
CODEC_PROBES = (
    ("POLYGLOT_PHP_TASK_CODEC_REJECTION_EVIDENCE",
     ["php-same-activity-worker", "php", "/app/task_codec_rejection_probe.php"]),
    ("POLYGLOT_PYTHON_TASK_CODEC_REJECTION_EVIDENCE",
     ["smoke", "python", "/app/scripts/task_codec_rejection_probe.py"]),
    ("POLYGLOT_RUST_TASK_CODEC_REJECTION_EVIDENCE",
     ["--entrypoint", "task-codec-rejection-probe", "rust-workflow-worker"]),
)


class Usage(Exception):
    pass


def runner_temp(name: str) -> str:
    if not name or "/" in name or name.startswith("."):
        raise Usage(f"temporary path must be one plain name: {name!r}")
    return str(Path(os.environ["RUNNER_TEMP"]) / name)


def resolved() -> dict[str, str]:
    output = subprocess.run([str(SCRIPTS / "resolve-current-artifacts.sh")], check=True,
                            capture_output=True, text=True).stdout
    return dict(line.split("=", 1) for line in output.splitlines() if line)


def resolve(arguments: list[str]) -> int:
    if arguments:
        raise Usage("resolve takes no arguments")
    artifacts = resolved()
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as environment:
        for name, value in artifacts.items():
            environment.write(f"{name}={value}\n")
    return 0


def experiment(arguments: list[str]) -> int:
    environment = dict(os.environ)
    extra: list[str] = []
    tee = None
    while arguments and arguments[0].startswith("--"):
        option = arguments.pop(0)
        if not arguments:
            raise Usage(f"{option} needs a value")
        value = arguments.pop(0)
        if option == "--temp-env":
            name, _, subdir = value.partition("=")
            if not name.isidentifier():
                raise Usage(f"invalid variable name {name!r}")
            environment[name] = runner_temp(subdir)
        elif option == "--temp-result-dir":
            extra = ["--result-dir", runner_temp(value)]
        elif option == "--tee":
            tee = runner_temp(value)
        else:
            raise Usage(f"unknown option {option}")
    if not arguments or arguments[0] not in EXPERIMENTS:
        raise Usage(f"experiment must be one of {sorted(EXPERIMENTS)}")
    command = [str(SCRIPTS / f"{arguments[0]}.sh"), *arguments[1:], *extra]
    if tee is None:
        return subprocess.run(command, env=environment).returncode
    with open(tee, "wb") as copy, subprocess.Popen(command, env=environment, stdout=subprocess.PIPE) as process:
        for chunk in iter(lambda: process.stdout.read1(65536), b""):
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
            copy.write(chunk)
    return process.returncode


def cleanup_activity_recovery(arguments: list[str]) -> int:
    if len(arguments) != 1 or arguments[0] not in {"go", "typescript", "external-effects"}:
        raise Usage("cleanup-activity-recovery takes go, typescript or external-effects")
    profile = arguments[0]
    project = os.environ["COMPOSE_PROJECT_NAME"]
    environment = dict(os.environ, ACTIVITY_RECOVERY_UID=str(os.getuid()), ACTIVITY_RECOVERY_GID=str(os.getgid()))
    subprocess.run(["docker", "compose", "-f", str(ROOT / "docker-compose.yml"),
                    "-f", str(ROOT / "docker-compose.activity-recovery.yml"), "--profile", profile,
                    "down", "--volumes", "--remove-orphans"], check=True, env=environment)
    images = ["php-sdk-worker", "rust-workflow-worker", "smoke"]
    if profile in {"go", "typescript"}:
        images.append("go-recovery-worker")
    if profile == "typescript":
        images.append("typescript-recovery-worker")
    subprocess.run(["docker", "image", "rm", "--no-prune", *(f"{project}-{image}:latest" for image in images)],
                   env=environment)
    return 0


def effects_service_tests(arguments: list[str]) -> int:
    if arguments:
        raise Usage("effects-service-tests takes no arguments")
    return subprocess.run([
        "docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "--cpus", "1", "--memory", "128m",
        "--network", "none", "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-v", f"{ROOT / 'python_worker' / 'scripts'}:/tests:ro", "-w", "/tests",
        "python:3.12-slim", "python", "-m", "unittest", "-v", "test_activity_effects_service",
    ]).returncode


def apt_no_retries(arguments: list[str]) -> int:
    if arguments:
        raise Usage("apt-no-retries takes no arguments")
    return subprocess.run(["sudo", "tee", "/etc/apt/apt.conf.d/99-no-retries"], input=b'Acquire::Retries "0";\n',
                          stdout=subprocess.DEVNULL).returncode


def browser_setup(arguments: list[str]) -> int:
    if arguments:
        raise Usage("browser-setup takes no arguments")
    subprocess.run(["npm", "ci", "--ignore-scripts", "--prefix", str(ROOT)], check=True)
    return subprocess.run([str(ROOT / "node_modules" / ".bin" / "playwright"), "install", "--with-deps", "chromium"]
                          ).returncode


def php_contracts(arguments: list[str]) -> int:
    if arguments:
        raise Usage("php-contracts takes no arguments")
    environment = dict(os.environ, **resolved())
    return subprocess.run([
        "docker", "build", "--target", "contracts", "--build-context", f"polyglot={ROOT}",
        "--build-arg", "DURABLE_WORKFLOW_PHP_SDK_PIN", "--build-arg", "DURABLE_WORKFLOW_PHP_SDK_VERSION",
        str(ROOT / "php_worker"),
    ], env=environment).returncode


def full_matrix(arguments: list[str]) -> int:
    if arguments:
        raise Usage("full-matrix takes no arguments")
    environment = dict(os.environ, **resolved())
    compose = ["docker", "compose", "-f", str(ROOT / "docker-compose.yml")]
    subprocess.run([*compose, "build", "smoke"], check=True, env=environment)
    subprocess.run([*compose, "up", "--detach", "--build", "--wait", "--wait-timeout", "180", *FULL_MATRIX_SERVICES],
                   check=True, env=environment)
    for name, probe in CODEC_PROBES:
        result = subprocess.run([*compose, "run", "--rm", "--no-deps", "-T", *probe], env=environment,
                                stdout=subprocess.PIPE, text=True)
        if result.returncode != 0:
            print(result.stdout)
            return 1
        environment[name] = result.stdout.rstrip("\n")
    evidence = [option for name, _ in CODEC_PROBES for option in ("-e", name)]
    return subprocess.run([*compose, "run", "--rm", "--no-deps", *evidence, "smoke"], env=environment).returncode


STEPS = {
    "resolve": resolve,
    "experiment": experiment,
    "cleanup-activity-recovery": cleanup_activity_recovery,
    "effects-service-tests": effects_service_tests,
    "apt-no-retries": apt_no_retries,
    "browser-setup": browser_setup,
    "php-contracts": php_contracts,
    "full-matrix": full_matrix,
}


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in STEPS:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        return STEPS[argv[0]](list(argv[1:]))
    except Usage as error:
        print(f"ci.py {argv[0]}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
