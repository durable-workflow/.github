"""The one result of release-suites.yml: how every suite ended, and which known failures the new version no longer has."""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from no_longer_fails import TITLE  # noqa: E402
from use_sdk import IN_USE  # noqa: E402

# Neither Go nor TypeScript takes part in these. Any other suite that was skipped makes the result red.
WITHOUT_GO_AND_TYPESCRIPT = {"polyglot-validation", "sdk-external-effects", "sdk-namespaces", "sdk-search-attributes", "sdk-unversioned-timers"}


def outcome(sdk: str, suites: dict[str, str]) -> tuple[list[str], bool]:
    """A line for each suite, and whether all of them passed."""
    lines, good = [], True
    for suite, result in sorted(suites.items()):
        absent = suite in WITHOUT_GO_AND_TYPESCRIPT and sdk in ("go", "typescript")
        fine = result == ("skipped" if absent else "success")
        said = result if fine else f"**{result}**"
        lines.append(f"- {suite}: " + ("takes no part" if absent and fine else said))
        good = good and fine
    return lines, good


def installed(sdk: str, source: str, jobs: dict[str, list[list[str]]]) -> tuple[str, bool]:
    """Which version the jobs tested, and whether it's this one in all of them. A pinned version would pass just as well."""
    said = {job: [text for title, text in notices if title == IN_USE] for job, notices in jobs.items()}
    versions = {text for texts in said.values() for text in texts}
    if len(versions) == 1 and all(said.values()):
        version = versions.pop()
        if version.startswith(f"{sdk} ") and version.endswith(f" from {source}"):
            return f"All {len(said)} jobs tested {version}.", True
    return "\n".join(["**Not every job tested this version:**", *(f"- {job}: {', '.join(texts) or 'named none'}" for job, texts in sorted(said.items()))]), False


def jobs_of_this_run() -> dict[str, list[list[str]]]:
    """The title and the text of each notice, for each job that ran."""
    def api(path: str, query: str) -> list[list[str]]:
        command = ["gh", "api", "--paginate", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", "--jq", query]
        return [json.loads(line) for line in subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout.splitlines()]

    jobs = api(f"actions/runs/{os.environ['GITHUB_RUN_ID']}/jobs", '.jobs[] | select(.conclusion != "skipped" and .name != "Result") | [.id, .name]')
    return {name: api(f"check-runs/{job}/annotations", ".[] | [.title, .message]") for job, name in jobs}


def main() -> int:
    sdk, source = os.environ["SDK"], os.environ["SOURCE"]
    lines, passed = outcome(sdk, {suite: need["result"] for suite, need in json.loads(os.environ["NEEDS"]).items()})
    jobs = jobs_of_this_run()
    version, right = installed(sdk, source, jobs)
    fixed = sorted({f"- {text}" for notices in jobs.values() for title, text in notices if title == TITLE})
    good = passed and right
    title = f"{sdk} {source}: " + ("every suite passed" if good else "not ready for a release")
    text = "\n".join([f"## {title}", "", version, "", *lines, "", "Known failures to remove together with the move of the pin:", "", *(fixed or ["- none"])])
    print(text)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        summary.write(text + "\n")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
