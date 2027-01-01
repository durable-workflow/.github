"""Installs the worker of a suite from its manifest, which names the version of the SDK (see use_sdk.py)."""
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path


def install_worker(source: Path, folder: Path, cargo_profile: str = "release") -> str:
    """Installs a copy of workers/SDK into the folder and returns the command that starts it."""
    sdk = source.name
    worker = folder / sdk
    shutil.rmtree(worker, ignore_errors=True)
    shutil.copytree(source, worker, ignore=shutil.ignore_patterns("node_modules", "target", "vendor", "venv"))

    def run(*command: str) -> None:
        subprocess.run(command, cwd=worker, check=True)

    if sdk == "go":
        run("go", "build", "-o", "worker", ".")
        return str(worker / "worker")
    if sdk == "php":
        run("composer", "install", "--no-interaction", "--no-progress")
        # The runner's PHP has Xdebug, which ends a script whose calls are 512 deep, and so the deepest values.
        return f"php -d xdebug.mode=off {worker / 'worker.php'}"
    if sdk == "python":
        run(sys.executable, "-m", "venv", "venv")
        run("venv/bin/pip", "install", "--quiet", "--requirement", "requirements.txt")
        return f"{worker / 'venv/bin/python'} {worker / 'worker.py'}"
    if sdk == "rust":
        run("cargo", "build", "--quiet", "--locked", "--profile", cargo_profile)
        name = tomllib.loads((worker / "Cargo.toml").read_text())["package"]["name"]
        return str(worker / "target" / ("debug" if cargo_profile == "dev" else cargo_profile) / name)
    run("npm", "install", "--no-package-lock", "--ignore-scripts", "--no-audit", "--no-fund")
    return f"node {worker / 'worker.mts'}"
