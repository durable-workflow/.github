"""Refuse tracked operator-local settings without reading their contents.

Also refuse Docker Hub pulls of Durable Workflow images in CI code. Our CI and
automation pull from GHCR (ghcr.io/durable-workflow/<name>), so Docker Hub pull
counts reflect outside users and CI is not rate-limited. Docker Hub stays the
documented public address. Any Docker Hub reference to an image GHCR also
publishes fails unless its file is allow-listed in DOCKERHUB_CI_ALLOW: release
push and Docker Hub verification paths, historical evidence, and reader-facing
files. Waterline is not on GHCR yet, so it is not matched.
"""

from __future__ import annotations

import os
import subprocess
import sys


FORBIDDEN = b".claude/settings.local.json"

DOCKERHUB_CI_IMAGE = (
    r"(^|[^A-Za-z0-9._/])((docker|index\.docker|registry-1\.docker)\.io/)?"
    r"durableworkflow/(server|sample-app-devcontainer)([^A-Za-z0-9_-]|$)"
)
DOCKERHUB_CI_SCOPE = (
    ".github",
    "scripts",
    "conformance",
    ":(glob)**/*compose*.yml",
    ":(glob)**/*compose*.yaml",
    ":(glob)**/Dockerfile*",
    ":(exclude,glob)**/*.md",
    # Operator-local settings are refused by path and never read.
    ":(exclude,glob)**/.claude/settings.local.json",
)
DOCKERHUB_CI_ALLOW = (
    # Recorded failure receipts: historical evidence of what a past run pulled.
    ":(exclude,glob)conformance/failures/causes/**",
    # Evidence names the public artifact; the pull uses DURABLE_SERVER_IMAGE.
    ":(exclude)conformance/polyglot/python_worker/scripts/polyglot_smoke.py",
    # Only its _note text names Docker Hub; its Native pin is already GHCR.
    ":(exclude)conformance/replay-clock/condition-resolution-artifacts.json",
)


def git_output(*arguments: str) -> bytes:
    return subprocess.run(
        ["git", *arguments],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout


def main() -> int:
    repository = os.fsdecode(git_output("rev-parse", "--show-toplevel").rstrip(b"\n"))
    tracked = git_output("-C", repository, "ls-files", "-z", "--")
    refused = False
    for path in tracked.split(b"\0"):
        if path == FORBIDDEN or path.endswith(b"/" + FORBIDDEN):
            display = os.fsdecode(path)
            print(
                f"public-boundary: forbidden project-local settings path: {display!r}",
                file=sys.stderr,
            )
            refused = True
    grep = subprocess.run(
        ["git", "-C", repository, "grep", "-n", "-I", "-E", "-e", DOCKERHUB_CI_IMAGE,
         "--", *DOCKERHUB_CI_SCOPE, *DOCKERHUB_CI_ALLOW],
        check=False,
        stdout=subprocess.PIPE,
    )
    if grep.returncode not in (0, 1):
        print("public-boundary: unable to scan CI image references", file=sys.stderr)
        return 1
    for match in grep.stdout.splitlines():
        file, line, _ = match.split(b":", 2)
        print(
            "public-boundary: CI pulls Durable Workflow images from ghcr.io/durable-workflow,"
            f" not Docker Hub, at {os.fsdecode(file)!r}:{os.fsdecode(line)}",
            file=sys.stderr,
        )
        refused = True
    return int(refused)


if __name__ == "__main__":
    raise SystemExit(main())
