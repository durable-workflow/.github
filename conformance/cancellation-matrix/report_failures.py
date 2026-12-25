"""Opens an issue for the programs and values that failed in the last nightly run, with the seeds that repeat them.

python3 -I report_failures.py

It reads the artifacts `messages-SDK` and `messages-upgrade-SDK` of the newest scheduled run of cancellation-matrix.yml. Each SDK has one open issue
at most, and so have all other jobs together. If it's open already, a comment names the new failures. It needs `gh` with a token that may write issues.
It does the same for the newest scheduled run of operator-events.yml, with the findings that known-faults.json there doesn't explain.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPOSITORY = "durable-workflow/.github"
NAMES = {"go": "Go", "php": "PHP", "python": "Python", "rust": "Rust", "typescript": "TypeScript"}
MOST = 20


def failures(directory: Path) -> list[dict]:
    """Every failed result of one SDK, with the report that it comes from."""
    found = []
    for file in sorted(directory.glob("*.json")):
        found += [{"report": file.stem, "id": one["id"], "wrong": one["wrong"]} for one in json.loads(file.read_text(encoding="utf-8")) if one["wrong"]]
    return found


def command(sdk: str, failure: dict) -> str:
    """What repeats a failure. The ID of a random program is `r` and its seed."""
    if failure["report"] == "values":
        return f"`value_run.py --sdk {sdk} --only '^{failure['id']}$'`"
    seed = re.fullmatch(r"r(\d+)", failure["id"])
    programs = f"{seed[1]}:1" if seed else f"named --only '^{failure['id']}$'"
    twice = ", first with `--begin FILE` on the previous Server, then with `--end FILE` on this one" if failure["report"].startswith("upgrade-") else ""
    return f"`message_run.py --sdk {sdk} --programs {programs} --cache {failure['report'].rsplit('-', 1)[1]}`{twice}"


def text(sdk: str, failed: list[dict], url: str) -> str:
    lines = [f"[The nightly run]({url}) of `conformance/cancellation-matrix` failed for {len(failed)} with the {NAMES[sdk]} SDK:", ""]
    for one in failed[:MOST]:
        wrong = " ".join(one["wrong"].split())[:300].replace("`", "'")
        lines.append(f"- `{one['id']}`: `{wrong}`\n  {command(sdk, one)}")
    if len(failed) > MOST:
        lines.append(f"- and {len(failed) - MOST} more, in the run's artifact `messages-{sdk}`")
    lines += ["", "The commands also need `--server`, `--token` and `--worker`; the README there shows them. Add a program that found a fault "
              "to the named ones, so that it runs every time."]
    return "\n".join(lines)


def gh(*arguments: str) -> str:
    where = [] if arguments[0] == "api" else ["--repo", REPOSITORY]
    return subprocess.run(["gh", *arguments, *where], check=True, capture_output=True, text=True).stdout


def last_night(runs: list[dict], now: datetime) -> dict:
    """The scheduled run of the last day. It has to be over, or its failures would go unnoticed."""
    run = max(runs, key=lambda one: one["createdAt"], default=None)
    if run is None or now - datetime.fromisoformat(run["createdAt"]) > timedelta(hours=26):
        raise SystemExit("the workflow has no scheduled run in the last 26 hours")
    if run["status"] != "completed":
        raise SystemExit(f"{run['url']} isn't over yet; start this workflow by hand later")
    return run


def tell(title: str, body: str) -> None:
    """Opens the issue, or comments on it if it's open already."""
    issues = json.loads(gh("issue", "list", "--state", "open", "--search", f'"{title}" in:title author:app/github-actions', "--json", "number,title"))
    number = next((issue["number"] for issue in issues if issue["title"] == title), None)
    if number:
        print(gh("issue", "comment", str(number), "--body", body).strip())
    else:
        print(gh("issue", "create", "--title", title, "--body", body).strip())


def report(reports: Path, run: dict, jobs: list[dict]) -> list[tuple[str, str]]:
    """The title and the text of each issue: one for each SDK whose programs or values failed, one for all other jobs."""
    issues, others = [], [job["name"] for job in jobs if job["conclusion"] not in ("success", "skipped")]
    for sdk, name in NAMES.items():
        if failed := failures(reports / f"messages-{sdk}") + failures(reports / f"messages-upgrade-{sdk}"):
            issues.append((f"A nightly program fails with the {name} SDK", text(sdk, failed, run["url"])))
            others = [job for job in others if job not in (f"Messages ({name})", f"Open runs across a new Server ({name})")]
    if others:
        lines = [f"[The nightly run]({run['url']}) of `conformance/cancellation-matrix` failed in these jobs. Their logs and reports name the cases:", ""]
        issues.append(("The nightly cancellation matrix fails", "\n".join(lines + [f"- {job}" for job in others])))
    return issues


def events_report(reports: dict[str, list[dict]], run: dict, jobs: list[dict]) -> list[tuple[str, str]]:
    """The same for the operator events: one issue for each SDK with a finding, one for the jobs that failed without any."""
    issues, others = [], [job["name"] for job in jobs if job["conclusion"] not in ("success", "skipped")]
    for sdk, name in NAMES.items():
        found = [(one["summary"], finding) for one in reports.get(sdk, []) for finding in one["findings"]]
        if not found:
            continue
        lines = [f"[The nightly run]({run['url']}) of `conformance/operator-events` has {len(found)} findings with the {name} SDK, seed `{found[0][0]['seed']}`:", ""]
        for summary, finding in found[:MOST]:
            detail = " ".join(finding["detail"].split())[-300:].replace("`", "'")
            lines.append(f"- {summary['scenario']}, {finding['kind']}: `{finding['what']}`: `{detail}`")
        if len(found) > MOST:
            lines.append(f"- and {len(found) - MOST} more")
        lines += ["", f"The histories are in the run's artifacts `operator-events-{sdk}-…`. None of these is a fault from `known-faults.json`."]
        issues.append((f"Nightly operator events have a finding with the {name} SDK", "\n".join(lines)))
        others = [job for job in others if not job.startswith(f"{name}, ")]
    if others:
        lines = [f"[The nightly run]({run['url']}) of `conformance/operator-events` failed in these jobs, but their reports have no finding. Their logs say why:", ""]
        issues.append(("The nightly operator events fail", "\n".join(lines + [f"- {job}" for job in others])))
    return issues


def events_kept(directory: Path) -> dict[str, list[dict]]:
    return {sdk: [json.loads(file.read_text(encoding="utf-8")) for file in sorted(directory.glob(f"operator-events-{sdk}-*/*/report.json"))] for sdk in NAMES}


def follow(workflow: str, prefix: str, issues) -> None:
    """Writes the issues that `issues` makes of a workflow's reports, its last scheduled run and its jobs."""
    runs = json.loads(gh("run", "list", "--workflow", workflow, "--event", "schedule", "--limit", "5", "--json", "databaseId,createdAt,status,conclusion,url"))
    run = last_night(runs, datetime.now(timezone.utc))
    print(run["url"], run["conclusion"])
    if run["conclusion"] == "success":
        return
    number = str(run["databaseId"])
    jobs = json.loads(gh("run", "view", number, "--json", "jobs"))["jobs"]
    kept = json.loads(gh("api", f"repos/{REPOSITORY}/actions/runs/{number}/artifacts?per_page=100"))["artifacts"]
    with tempfile.TemporaryDirectory() as directory:
        if any(one["name"].startswith(prefix) for one in kept):
            gh("run", "download", number, "--pattern", f"{prefix}*", "--dir", directory)
        for title, body in issues(Path(directory), run, jobs):
            tell(title, body)


def main() -> int:
    follow("cancellation-matrix.yml", "messages-", report)
    follow("operator-events.yml", "operator-events-", lambda directory, run, jobs: events_report(events_kept(directory), run, jobs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
