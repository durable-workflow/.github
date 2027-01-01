"""The one result of release-suites.yml: how every suite ended, and which known failures the new version no longer has."""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from no_longer_fails import TITLE  # noqa: E402

# Neither Go nor TypeScript takes part in these. Any other suite that was skipped makes the result red.
WITHOUT_GO_AND_TYPESCRIPT = {"polyglot-validation", "sdk-external-effects", "sdk-namespaces", "sdk-search-attributes", "sdk-unversioned-timers"}


def outcome(sdk: str, suites: dict[str, str]) -> tuple[list[str], bool]:
    """A line for each suite, and whether all of them passed."""
    lines, good = [], True
    for suite, result in sorted(suites.items()):
        absent = suite in WITHOUT_GO_AND_TYPESCRIPT and sdk in ("go", "typescript")
        fine = result == ("skipped" if absent else "success")
        lines.append(f"- {suite}: " + ("takes no part" if absent and fine else result if fine else f"**{result}**"))
        good = good and fine
    return lines, good


def fixed() -> list[str]:
    """What the suites of this run said about known failures that no longer show."""
    def api(path: str, query: str) -> list[str]:
        command = ["gh", "api", "--paginate", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", "--jq", query]
        return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout.splitlines()

    jobs = api(f"actions/runs/{os.environ['GITHUB_RUN_ID']}/jobs", ".jobs[].id")
    return sorted({line for job in jobs for line in api(f"check-runs/{job}/annotations", f'.[] | select(.title == "{TITLE}") | .message')})


def main() -> int:
    lines, good = outcome(os.environ["SDK"], {suite: need["result"] for suite, need in json.loads(os.environ["NEEDS"]).items()})
    title = f"{os.environ['SDK']} {os.environ['SOURCE']}: " + ("every suite passed" if good else "not ready for a release")
    text = "\n".join([f"## {title}", "", *lines, "", "Known failures to remove together with the move of the pin:", "", *([f"- {line}" for line in fixed()] or ["- none"])])
    print(text)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        summary.write(text + "\n")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
