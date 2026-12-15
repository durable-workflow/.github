#!/usr/bin/env python3
"""Record Docker Hub pull counts for the durableworkflow namespace, once a day.

Appends one row per repository to dockerhub-pulls.csv on the `metrics` branch
of this repository. Docker Hub is only read anonymously. The GitHub token
(METRICS_TOKEN) is only sent to api.github.com.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import urllib.error
import urllib.request

NAMESPACE = "durableworkflow"
REPO = os.environ.get("GITHUB_REPOSITORY", "durable-workflow/.github")
BRANCH = "metrics"
PATH = "dockerhub-pulls.csv"
HEADER = "date,repository,pull_count\n"
API = "https://api.github.com"


def hub_counts():
    url = f"https://hub.docker.com/v2/repositories/{NAMESPACE}/?page_size=100"
    req = urllib.request.Request(url, headers={"User-Agent": "durable-workflow-metrics"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        results = json.load(resp)["results"]
    return sorted((r["name"], int(r["pull_count"])) for r in results)


def github(method, path, body=None):
    headers = {
        "Authorization": f"Bearer {os.environ['METRICS_TOKEN']}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "durable-workflow-metrics",
    }
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{API}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def ensure_branch():
    try:
        github("GET", f"/repos/{REPO}/branches/{BRANCH}")
    except urllib.error.HTTPError as err:
        if err.code != 404:
            raise
        main = github("GET", f"/repos/{REPO}/git/ref/heads/main")["object"]["sha"]
        github("POST", f"/repos/{REPO}/git/refs", {"ref": f"refs/heads/{BRANCH}", "sha": main})


def main():
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    counts = hub_counts()
    ensure_branch()
    try:
        current = github("GET", f"/repos/{REPO}/contents/{PATH}?ref={BRANCH}")
        sha, text = current["sha"], base64.b64decode(current["content"]).decode()
    except urllib.error.HTTPError as err:
        if err.code != 404:
            raise
        sha, text = None, HEADER
    if any(line.startswith(f"{today},") for line in text.splitlines()):
        print(f"{today} already recorded")
        return
    rows = "".join(f"{today},{name},{count}\n" for name, count in counts)
    body = {
        "message": f"Docker Hub pull counts for {today}",
        "content": base64.b64encode((text + rows).encode()).decode(),
        "branch": BRANCH,
    }
    if sha:
        body["sha"] = sha
    github("PUT", f"/repos/{REPO}/contents/{PATH}", body)
    print(rows, end="")


if __name__ == "__main__":
    main()
