#!/usr/bin/env python3
"""Daily watch for first-party Laravel durable workflows for PHP.

Laravel ships first-party durable workflows for Go and Rust. When a PHP
version appears, the embedded Laravel library (durable-workflow/workflow)
moves to maintenance mode with migration notes, and Durable Workflow
continues as a standalone service. This script reads public signals and, on
a hit, opens one issue in durable-workflow/.github (or comments on it when
the detected signal set changes).

Signals:
1. laravel/framework, on its default branch and the two newest `N.x`
   branches: a `composer.json` `replace` key for an `illuminate/workflow`,
   `illuminate/workflows` or `illuminate/durable*` component, or a matching
   directory under `src/Illuminate`.
2. A laravel organization repository whose name or description mentions
   durable workflows, excluding Go and Rust repositories.
3. A Packagist package named laravel/workflow or laravel/durable-workflow.
4. One of the latest 10 laravel/framework release notes mentioning
   "durable workflow" or `Workflow::`.

The scheduled `.github/workflows/laravel-workflow-watch.yml` runs it with the
read-only contents token plus `issues: write`. API errors are retried with a
bounded backoff and then fail the run, so a broken watch is visible in
Actions. Errors never open an issue. Run it locally with
`python3 -I scripts/laravel_workflow_watch.py --system-trust --dry-run`.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
if __package__ in {None, ""}:
    sys.path.insert(0, str(ROOT))

from scripts import php_linux_bootstrap as bootstrap  # noqa: E402

# The shared authenticated clean-store predecessor (bootstrap-patched-pip),
# the same reviewed output scripts/php_linux_upstream_pins.py consumes.
CA_SHA256 = "50f79f98dac192b20dbf73f35c56f0b0c557ab267ff5199d1117cc1180b70785"
API = "https://api.github.com"
PACKAGIST = "https://packagist.org"
FRAMEWORK = "laravel/framework"
ORGANIZATION = "laravel"
REPOSITORY = "durable-workflow/.github"
TITLE = "Laravel first-party PHP durable workflows detected"
BOT_LOGIN = "github-actions[bot]"
PACKAGES = ("laravel/workflow", "laravel/durable-workflow")

REPLACE = re.compile(r"illuminate/(?:workflow|workflows|durable.*)", re.IGNORECASE)
COMPONENT_DIRECTORY = re.compile(r"(?:workflows?|durable.*)", re.IGNORECASE)
REPOSITORY_TERMS = re.compile(r"durable|workflow", re.IGNORECASE)
RELEASE_TERMS = re.compile(r"durable workflow|workflow::", re.IGNORECASE)
VERSION_BRANCH = re.compile(r"([1-9][0-9]{0,3})\.x")
NON_PHP_LANGUAGES = {"Go", "Rust"}
NON_PHP_NAME = re.compile(r"(?:^|[-_.])(?:go|golang|rust)(?:$|[-_.])", re.IGNORECASE)
# Known laravel repositories that are not PHP or not durable workflows. They
# do not match today; listing them keeps a description edit from firing.
IGNORED_REPOSITORIES = frozenset({
    "go", "go-framework", "rust", "rust-framework", "forge-monitor-go", "vite-rust",
    "cloud-starter-go", "cloud-starter-laravel-go", "cloud-starter-laravel-rust", "laravel-rust-flux-react",
})
# The reported signal set is base64 of its canonical JSON. That alphabet has
# no "-", "<" or ">", so upstream text can never close the HTML comment.
MARKER = re.compile(r"<!-- laravel-workflow-watch signals: ([A-Za-z0-9+/]{0,65536}={0,2}) -->")

ATTEMPTS = 4
BACKOFF = (5, 20, 60)
MAX_RETRY_AFTER = 120
RETRY_STATUSES = {429, 500, 502, 503, 504}
TIMEOUT = 30
MAX_RESPONSE = 8 * 1024 * 1024
MAX_PAGES = 20
MAX_TOKEN = 4096
EVIDENCE_LENGTH = 200
EVIDENCE_SUBSTITUTES = str.maketrans({"`": "'", "@": "(at)", "<": "\u2039", ">": "\u203a"})


class WatchError(RuntimeError):
    """The watch could not read its signals; the run fails and opens nothing."""


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, target):
        raise WatchError(f"{request.get_method()} {request.full_url} redirected (HTTP {code}); redirects are refused")


class Client:
    """HTTPS client for api.github.com and packagist.org with bounded retries."""

    def __init__(self, token: str, context, opener_factory=build_opener, sleep=time.sleep, clock=time.time):
        # Actions GITHUB_TOKEN is a `ghs_` installation token of variable
        # length. Bound it only to keep the header sane.
        if token and not re.fullmatch(rf"[A-Za-z0-9_.-]{{20,{MAX_TOKEN}}}", token):
            raise WatchError("The workflow token is malformed")
        self._token = token
        self._opener = opener_factory(ProxyHandler({}), HTTPSHandler(context=context), NoRedirects())
        self._sleep = sleep
        self._clock = clock

    def get_json(self, url: str, *, missing_ok: bool = False):
        raw = self._send("GET", url, None, missing_ok=missing_ok)
        return None if raw is None else _decode(raw, url)

    def get_raw(self, url: str, *, accept: str) -> bytes:
        return self._send("GET", url, None, accept=accept)

    def post_json(self, url: str, payload: dict):
        return _decode(self._send("POST", url, json.dumps(payload).encode()), url)

    def _send(self, method, url, data, *, missing_ok=False, accept=None):
        if not url.startswith((API + "/", PACKAGIST + "/")):
            raise WatchError(f"Request outside the watched hosts: {url}")
        github = url.startswith(API + "/")
        headers = {"User-Agent": "durable-workflow-laravel-workflow-watch",
                   "Accept": accept or ("application/vnd.github+json" if github else "application/json")}
        if github:
            headers["X-GitHub-Api-Version"] = "2022-11-28"
            if self._token:
                headers["Authorization"] = f"Bearer {self._token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(1, ATTEMPTS + 1):
            request = Request(url, data=data, method=method, headers=headers)
            try:
                with self._opener.open(request, timeout=TIMEOUT) as response:
                    raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE:
                    raise WatchError(f"{method} {url} exceeds its byte bound")
                return raw
            except HTTPError as error:
                try:
                    if error.code == 404 and missing_ok:
                        return None
                    delay = self._retry_delay(error, attempt, method)
                finally:
                    error.close()
                if delay is None:
                    raise WatchError(f"{method} {url} returned HTTP {error.code}") from None
                failure = f"HTTP {error.code}"
            except (URLError, TimeoutError, ConnectionError, http.client.HTTPException) as error:
                # A POST that may have reached GitHub is not repeated; the next
                # run finds the issue it created.
                if method != "GET":
                    raise WatchError(f"{method} {url} failed: {type(error).__name__}") from None
                delay, failure = BACKOFF[min(attempt, len(BACKOFF)) - 1], type(error).__name__
            if attempt == ATTEMPTS:
                raise WatchError(f"{method} {url} failed after {ATTEMPTS} attempts: {failure}")
            print(f"Retrying {method} {url} in {delay}s after {failure}", file=sys.stderr)
            self._sleep(delay)
        raise AssertionError("unreachable")

    def _retry_delay(self, error: HTTPError, attempt: int, method: str) -> int | None:
        headers = error.headers or {}
        limited = error.code == 429 or (error.code == 403 and (
            headers.get("x-ratelimit-remaining") == "0" or headers.get("retry-after") is not None
            or b"rate limit" in (error.read(64 * 1024) or b"").lower()))
        if not limited and (error.code not in RETRY_STATUSES or method != "GET"):
            return None
        delay = BACKOFF[min(attempt, len(BACKOFF)) - 1]
        retry_after = headers.get("retry-after")
        reset = headers.get("x-ratelimit-reset")
        if retry_after is not None and retry_after.isdigit():
            delay = int(retry_after)
        elif limited and headers.get("x-ratelimit-remaining") == "0" and reset is not None and reset.isdigit():
            delay = max(1, int(reset) - int(self._clock()) + 1)
        if delay > MAX_RETRY_AFTER:
            return None
        return delay


def _decode(raw: bytes, url: str):
    try:
        return json.loads(raw)
    except (UnicodeError, ValueError) as error:
        raise WatchError(f"{url} returned invalid JSON") from error


def _pages(client: Client, url: str) -> list:
    records = []
    separator = "&" if "?" in url else "?"
    for page in range(1, MAX_PAGES + 1):
        batch = client.get_json(f"{url}{separator}per_page=100&page={page}")
        if not isinstance(batch, list):
            raise WatchError(f"{url} did not return a list")
        records.extend(batch)
        if len(batch) < 100:
            return records
    raise WatchError(f"{url} exceeds its page bound")


def _evidence(text: object) -> str:
    """Untrusted text as one bounded inline-code span.

    Every upstream-derived string reaches issue text only through this. It
    removes line breaks and control characters, replaces backticks so the
    span cannot close early, replaces "@" so no mention can fire, and
    replaces angle brackets so no HTML comment or tag can start or end.
    """
    printable = "".join(character if character.isprintable() else " " for character in str(text or ""))
    flat = " ".join(printable.split()).translate(EVIDENCE_SUBSTITUTES)
    if len(flat) > EVIDENCE_LENGTH:
        flat = flat[:EVIDENCE_LENGTH - 3] + "..."
    return f"`{flat}`" if flat else "(empty)"


def _signal(identifier: str, source: str, url: str, evidence: str) -> dict:
    return {"id": identifier, "source": source, "url": url, "evidence": evidence}


def framework_refs(client: Client) -> list[str]:
    """The default branch plus the two newest `N.x` release branches."""
    repository = client.get_json(f"{API}/repos/{FRAMEWORK}")
    default = repository.get("default_branch") if isinstance(repository, dict) else None
    if not isinstance(default, str) or not default:
        raise WatchError(f"{FRAMEWORK} has no default branch")
    versions = sorted(
        ((int(match.group(1)), branch["name"]) for branch in _pages(client, f"{API}/repos/{FRAMEWORK}/branches")
         if isinstance(branch, dict) and isinstance(branch.get("name"), str)
         and (match := VERSION_BRANCH.fullmatch(branch["name"]))),
        reverse=True)
    if len(versions) < 2:
        raise WatchError(f"{FRAMEWORK} lists fewer than two N.x branches")
    return list(dict.fromkeys([default] + [name for _, name in versions[:2]]))


def framework_signals(client: Client, ref: str) -> list[dict]:
    signals = []
    query = urlencode({"ref": ref})
    manifest = client.get_raw(f"{API}/repos/{FRAMEWORK}/contents/composer.json?{query}",
                              accept="application/vnd.github.raw+json")
    composer = _decode(manifest, f"{FRAMEWORK}@{ref}/composer.json")
    replace = composer.get("replace") if isinstance(composer, dict) else None
    if not isinstance(replace, dict):
        raise WatchError(f"{FRAMEWORK}@{ref} composer.json has no replace map")
    blob = f"https://github.com/{FRAMEWORK}/blob/{quote(ref, safe='')}/composer.json"
    for package in sorted(replace):
        if REPLACE.fullmatch(package):
            signals.append(_signal(f"framework-replace:{ref}:{package.lower()}", f"{FRAMEWORK} {ref} composer.json",
                                   blob, f"replace lists {_evidence(package)}"))
    listing = client.get_json(f"{API}/repos/{FRAMEWORK}/contents/src/Illuminate?{query}")
    if not isinstance(listing, list):
        raise WatchError(f"{FRAMEWORK}@{ref} src/Illuminate is not a directory listing")
    for entry in listing:
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str) and entry.get("type") == "dir" and COMPONENT_DIRECTORY.fullmatch(name):
            tree = f"https://github.com/{FRAMEWORK}/tree/{quote(ref, safe='')}/src/Illuminate/{quote(name, safe='')}"
            signals.append(_signal(f"framework-directory:{ref}:src/Illuminate/{name}",
                                   f"{FRAMEWORK} {ref} source tree", tree,
                                   f"directory {_evidence('src/Illuminate/' + name)} exists"))
    return signals


def non_php(repository: dict) -> bool:
    name = repository["name"]
    return (name.lower() in IGNORED_REPOSITORIES or repository.get("language") in NON_PHP_LANGUAGES
            or NON_PHP_NAME.search(name) is not None)


def organization_signals(client: Client) -> list[dict]:
    signals = []
    for repository in _pages(client, f"{API}/orgs/{ORGANIZATION}/repos?type=public"):
        if not isinstance(repository, dict) or not isinstance(repository.get("name"), str):
            raise WatchError(f"{ORGANIZATION} repository listing has an invalid record")
        description = repository.get("description") or ""
        if not REPOSITORY_TERMS.search(f"{repository['name']} {description}") or non_php(repository):
            continue
        name = repository["name"]
        signals.append(_signal(f"org-repository:{ORGANIZATION}/{name.lower()}", f"{ORGANIZATION}/{name}",
                               f"https://github.com/{ORGANIZATION}/{quote(name, safe='')}",
                               f"language {_evidence(repository.get('language') or 'none')}, "
                               f"description {_evidence(description)}"))
    return signals


def packagist_signals(client: Client) -> list[dict]:
    signals = []
    for package in PACKAGES:
        if client.get_json(f"{PACKAGIST}/packages/{package}.json", missing_ok=True) is not None:
            signals.append(_signal(f"packagist:{package}", f"Packagist {package}",
                                   f"{PACKAGIST}/packages/{package}", "package metadata returns HTTP 200"))
    return signals


def release_signals(client: Client) -> list[dict]:
    releases = client.get_json(f"{API}/repos/{FRAMEWORK}/releases?per_page=10")
    if not isinstance(releases, list):
        raise WatchError(f"{FRAMEWORK} releases did not return a list")
    signals = []
    for release in releases:
        if not isinstance(release, dict) or not isinstance(release.get("tag_name"), str):
            raise WatchError(f"{FRAMEWORK} releases include an invalid record")
        body = release.get("body") or ""
        match = RELEASE_TERMS.search(body)
        if match:
            excerpt = body[max(0, match.start() - 80):match.end() + 80]
            signals.append(_signal(f"release:{release['tag_name']}", f"{FRAMEWORK} release {release['tag_name']}",
                                   f"https://github.com/{FRAMEWORK}/releases/tag/{quote(release['tag_name'], safe='')}",
                                   f"release notes mention {_evidence(excerpt)}"))
    return signals


def collect(client: Client) -> dict:
    refs = framework_refs(client)
    signals = []
    for ref in refs:
        signals.extend(framework_signals(client, ref))
    signals.extend(organization_signals(client))
    signals.extend(packagist_signals(client))
    signals.extend(release_signals(client))
    return {"schema": "durable-workflow.laravel-workflow-watch/v1", "framework_refs": refs,
            "signals": sorted(signals, key=lambda signal: signal["id"])}


def find_issue(client: Client) -> dict | None:
    """The oldest open or closed issue with the exact title.

    Search covers issues anyone opened. The creator listing is not subject to
    search-index delay, so a run right after a detection still finds it.
    """
    query = urlencode({"q": f'repo:{REPOSITORY} is:issue in:title "{TITLE}"', "per_page": 100})
    found = client.get_json(f"{API}/search/issues?{query}")
    if not isinstance(found, dict) or not isinstance(found.get("items"), list):
        raise WatchError("Issue search did not return items")
    creator = quote(BOT_LOGIN)
    listed = _pages(client, f"{API}/repos/{REPOSITORY}/issues?state=all&creator={creator}")
    matches = [issue for issue in found["items"] + listed
               if isinstance(issue, dict) and issue.get("title") == TITLE and "pull_request" not in issue
               and type(issue.get("number")) is int]
    return min(matches, key=lambda issue: issue["number"]) if matches else None


def encode_marker(identifiers) -> str:
    canonical = json.dumps(sorted(identifiers), ensure_ascii=True, separators=(",", ":"))
    return f"<!-- laravel-workflow-watch signals: {base64.b64encode(canonical.encode('ascii')).decode('ascii')} -->"


def _marker(text: object) -> list[str] | None:
    matches = MARKER.findall(text) if isinstance(text, str) else []
    if not matches:
        return None
    try:
        value = json.loads(base64.b64decode(matches[-1], validate=True))
    except ValueError:
        return None
    return sorted(value) if isinstance(value, list) and all(isinstance(item, str) for item in value) else None


def reported_signals(client: Client, issue: dict) -> list[str] | None:
    """The signal set this watch last reported; only its own posts count."""
    reported = None
    if (issue.get("user") or {}).get("login") == BOT_LOGIN:
        reported = _marker(issue.get("body"))
    for comment in _pages(client, f"{API}/repos/{REPOSITORY}/issues/{issue['number']}/comments"):
        if isinstance(comment, dict) and (comment.get("user") or {}).get("login") == BOT_LOGIN:
            reported = _marker(comment.get("body")) or reported
    return reported


def _signal_lines(signals: list[dict]) -> list[str]:
    return [f"- **{_evidence(signal['source'])}**: {signal['evidence']}. [Source]({signal['url']})"
            for signal in signals]


def _footer(signals: list[dict], run_url: str | None) -> list[str]:
    lines = [f"Detected by [this watch run]({run_url})." if run_url else "Detected by a local watch run."]
    return lines + ["", encode_marker(signal["id"] for signal in signals)]


def issue_body(signals: list[dict], run_url: str | None) -> str:
    lines = [
        "The scheduled Laravel workflow watch (`.github/workflows/laravel-workflow-watch.yml`) found signals "
        "that Laravel is shipping first-party durable workflows for PHP.",
        "", "## Signals", "", *_signal_lines(signals), "",
        "## Plan", "",
        "- Laravel already ships first-party durable workflows for Go and Rust. A PHP version changes the "
        "position of the embedded Laravel library.",
        "- The embedded library, durable-workflow/workflow, moves to maintenance mode. Its documentation adds "
        "notes on moving to Laravel's first-party workflows.",
        "- Durable Workflow continues as a standalone service: self-hosted Server, Cloud and the polyglot SDKs.",
        "", "## Completion", "",
        "1. General verifies each signal against Laravel's published code, packages and documentation, "
        "and records the result here.",
        "2. General hands the maintenance-mode and migration-notes work to the durable-workflow/workflow "
        "owner in a linked workflow issue.",
        "",
        "Close this issue when the signals are verified and that handoff is linked. If verification shows a "
        "false positive, record why, close this issue and adjust the watch.",
        "", *_footer(signals, run_url),
    ]
    return "\n".join(lines) + "\n"


def change_comment(signals: list[dict], previous: list[str] | None, run_url: str | None) -> str:
    current = {signal["id"] for signal in signals}
    lines = ["The detected signal set changed.", ""]
    if previous is not None:
        added = sorted(current - set(previous))
        removed = sorted(set(previous) - current)
        lines += [f"Added: {', '.join(_evidence(item) for item in added) or 'none'}.",
                  f"No longer detected: {', '.join(_evidence(item) for item in removed) or 'none'}.", ""]
    lines += ["Current signals:", "", *_signal_lines(signals), "", *_footer(signals, run_url)]
    return "\n".join(lines) + "\n"


def _issue_url(issue: object) -> str | None:
    number = issue.get("number") if isinstance(issue, dict) else None
    return f"https://github.com/{REPOSITORY}/issues/{number}" if type(number) is int else None


def report_detection(client: Client, signals: list[dict], run_url: str | None) -> dict:
    issue = find_issue(client)
    if issue is None:
        created = client.post_json(f"{API}/repos/{REPOSITORY}/issues",
                                   {"title": TITLE, "body": issue_body(signals, run_url)})
        return {"action": "opened", "issue": _issue_url(created)}
    previous = reported_signals(client, issue)
    if previous == sorted(signal["id"] for signal in signals):
        return {"action": "unchanged", "issue": _issue_url(issue)}
    client.post_json(f"{API}/repos/{REPOSITORY}/issues/{issue['number']}/comments",
                     {"body": change_comment(signals, previous, run_url)})
    return {"action": "commented", "issue": _issue_url(issue)}


def summary_markdown(report: dict) -> str:
    refs = ", ".join(_evidence(ref) for ref in report["framework_refs"])
    if not report["signals"]:
        return f"No Laravel first-party PHP durable workflow signals. Checked laravel/framework {refs}.\n"
    lines = [f"Laravel first-party PHP durable workflow signals detected. Checked laravel/framework {refs}.", "",
             *_signal_lines(report["signals"])]
    issue = report.get("issue") or {}
    if issue.get("issue"):
        lines += ["", f"Issue {issue['action']}: {issue['issue']}"]
    return "\n".join(lines) + "\n"


def _run_url(environment: dict) -> str | None:
    server, repository, run = (environment.get(name) for name in
                               ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    if server == "https://github.com" and repository == REPOSITORY and run and run.isdigit():
        return f"{server}/{repository}/actions/runs/{run}"
    return None


def _context(arguments, environment: dict):
    if environment.get("GITHUB_ACTIONS") == "true":
        if arguments.system_trust:
            raise WatchError("Actions runs use the authenticated bootstrap CA, not the host trust store")
        if environment.get("DW_CI_CA_SHA256") != CA_SHA256:
            raise WatchError("The authenticated shared bootstrap CA predecessor is missing or differs")
        try:
            return bootstrap.explicit_trust(Path(environment.get("SSL_CERT_FILE", "")), CA_SHA256)
        except ValueError as error:
            raise WatchError(str(error)) from error
    if not arguments.system_trust:
        raise WatchError("Outside Actions, pass --system-trust to use this host's CA store")
    return ssl.create_default_context()


def main(argv: list[str] | None = None, environment: dict | None = None, client_factory=Client) -> int:
    parser = argparse.ArgumentParser(description="Watch for first-party Laravel durable workflows for PHP.")
    parser.add_argument("--system-trust", action="store_true", help="local runs: use this host's CA store")
    parser.add_argument("--dry-run", action="store_true", help="report signals without reading or writing issues")
    arguments = parser.parse_args(argv)
    environment = dict(os.environ if environment is None else environment)
    try:
        if environment.get("GITHUB_ACTIONS") == "true" and not environment.get("WATCH_TOKEN"):
            raise WatchError("WATCH_TOKEN is required in Actions")
        client = client_factory(environment.get("WATCH_TOKEN", ""), _context(arguments, environment))
        report = collect(client)
        if report["signals"] and not arguments.dry_run:
            report["issue"] = report_detection(client, report["signals"], _run_url(environment))
    except WatchError as error:
        print(f"Laravel workflow watch failed: {str(error)[:500]}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    if environment.get("GITHUB_STEP_SUMMARY"):
        with open(environment["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            output.write(summary_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
