"""Inert controls for the scheduled Laravel PHP durable workflow watch; no network."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from scripts import laravel_workflow_watch as watch

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/laravel-workflow-watch.yml"
API = watch.API
FRAMEWORK = f"{API}/repos/laravel/framework"
ISSUES = f"{API}/repos/durable-workflow/.github/issues"
SEARCH = f"{API}/search/issues?" + watch.urlencode(
    {"q": 'repo:durable-workflow/.github is:issue in:title "Laravel first-party PHP durable workflows detected"',
     "per_page": 100})
CREATED = f"{ISSUES}?state=all&creator=github-actions%5Bbot%5D&per_page=100&page=1"
REPLACE = {f"illuminate/{name}": "self.version" for name in ("auth", "bus", "queue", "support")}
DIRECTORIES = ["Auth", "Bus", "Queue", "Support"]


def composer(replace=None) -> bytes:
    return json.dumps({"name": "laravel/framework", "replace": dict(REPLACE, **(replace or {}))}).encode()


def listing(names, kind="dir"):
    return [{"name": name, "type": kind} for name in names]


class FakeClient:
    """Exact URL responses; an unexpected request fails the test."""

    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.requests, self.posts = [], []

    def _take(self, url):
        self.requests.append(url)
        if url not in self.responses:
            raise AssertionError(f"unexpected request {url}")
        value = self.responses[url]
        if isinstance(value, Exception):
            raise value
        return value

    def get_json(self, url, *, missing_ok=False):
        value = self._take(url)
        if value is None and not missing_ok:
            raise AssertionError(f"missing resource {url} without missing_ok")
        return value

    def get_raw(self, url, *, accept):
        assert accept == "application/vnd.github.raw+json"
        return self._take(url)

    def post_json(self, url, payload):
        self.posts.append((url, payload))
        return {"html_url": "https://github.com/durable-workflow/.github/issues/900", "number": 900}


def live_like(**overrides):
    """Today's shape: 13.x default, 12.x and 13.x branches, no workflow signals."""
    responses = {
        FRAMEWORK: {"default_branch": "13.x"},
        f"{FRAMEWORK}/branches?per_page=100&page=1": [{"name": name} for name in (
            "4.2", "5.8", "11.x", "12/SECO-463", "12.x", "13/SECO-813", "13.x", "master",
            "split-workflow-12.x", "consistent-numeric-normalization-13.x", "9.x", "10.x")],
        f"{API}/orgs/laravel/repos?type=public&per_page=100&page=1": [
            {"name": "framework", "language": "PHP", "description": "The Laravel Framework."},
            {"name": "go-framework", "language": "Go", "description": "Laravel Go durable workflows."},
            {"name": "rust-framework", "language": "Rust", "description": "Rust framework with workflows."},
            {"name": "horizon", "language": "PHP", "description": None},
        ],
        f"{watch.PACKAGIST}/packages/laravel/workflow.json": None,
        f"{watch.PACKAGIST}/packages/laravel/durable-workflow.json": None,
        f"{FRAMEWORK}/releases?per_page=10": [
            {"tag_name": "v13.45.0", "body": "Fix queue retries.", "html_url": "https://github.com/laravel/framework/releases/tag/v13.45.0"},
            {"tag_name": "v13.44.0", "body": None},
        ],
    }
    for ref in ("13.x", "12.x"):
        responses[f"{FRAMEWORK}/contents/composer.json?ref={ref}"] = composer()
        responses[f"{FRAMEWORK}/contents/src/Illuminate?ref={ref}"] = listing(DIRECTORIES) + listing(
            ["Workflow.php"], "file")
    responses.update(overrides)
    return responses


class SignalTest(unittest.TestCase):
    def test_todays_state_reports_no_signal_and_touches_no_issue(self):
        client = FakeClient(live_like())
        report = watch.collect(client)
        self.assertEqual(["13.x", "12.x"], report["framework_refs"])
        self.assertEqual([], report["signals"])
        self.assertFalse(any("durable-workflow/.github" in url for url in client.requests))

    def test_refs_are_the_default_and_two_newest_numeric_branches(self):
        client = FakeClient(live_like(**{FRAMEWORK: {"default_branch": "master"}}))
        self.assertEqual(["master", "13.x", "12.x"], watch.framework_refs(client))

    def test_refs_need_two_version_branches(self):
        client = FakeClient(live_like(**{f"{FRAMEWORK}/branches?per_page=100&page=1": [{"name": "13.x"}]}))
        with self.assertRaises(watch.WatchError):
            watch.framework_refs(client)

    def test_composer_replace_component_is_a_signal(self):
        for package in ("illuminate/workflow", "illuminate/Workflows", "illuminate/durable-workflow",
                        "illuminate/durable"):
            with self.subTest(package=package):
                client = FakeClient(live_like(**{
                    f"{FRAMEWORK}/contents/composer.json?ref=13.x": composer({package: "self.version"})}))
                signals = watch.framework_signals(client, "13.x")
                self.assertEqual([f"framework-replace:13.x:{package.lower()}"], [s["id"] for s in signals])
                self.assertIn("https://github.com/laravel/framework/blob/13.x/composer.json", signals[0]["url"])
        client = FakeClient(live_like(**{
            f"{FRAMEWORK}/contents/composer.json?ref=13.x": composer({"illuminate/workflowish": "self.version",
                                                                       "laravel/workflow": "self.version"})}))
        self.assertEqual([], watch.framework_signals(client, "13.x"))

    def test_component_directory_is_a_signal(self):
        for name in ("Workflow", "Workflows", "Durable", "DurableWorkflow"):
            with self.subTest(name=name):
                client = FakeClient(live_like(**{
                    f"{FRAMEWORK}/contents/src/Illuminate?ref=12.x": listing(DIRECTORIES + [name])}))
                signals = watch.framework_signals(client, "12.x")
                self.assertEqual([f"framework-directory:12.x:src/Illuminate/{name}"], [s["id"] for s in signals])
                self.assertEqual(f"https://github.com/laravel/framework/tree/12.x/src/Illuminate/{name}",
                                 signals[0]["url"])

    def test_branch_names_are_query_encoded(self):
        ref = "13/feature workflow"
        client = FakeClient({
            f"{FRAMEWORK}/contents/composer.json?ref=13%2Ffeature+workflow": composer(),
            f"{FRAMEWORK}/contents/src/Illuminate?ref=13%2Ffeature+workflow": listing(DIRECTORIES)})
        self.assertEqual([], watch.framework_signals(client, ref))

    def test_framework_shape_changes_fail_instead_of_passing(self):
        for override in ({f"{FRAMEWORK}/contents/composer.json?ref=13.x": b"{}"},
                         {f"{FRAMEWORK}/contents/composer.json?ref=13.x": b"not json"},
                         {f"{FRAMEWORK}/contents/src/Illuminate?ref=13.x": {"type": "file"}}):
            with self.subTest(override=list(override)), self.assertRaises(watch.WatchError):
                watch.framework_signals(FakeClient(live_like(**override)), "13.x")

    def test_php_organization_repository_is_a_signal(self):
        repos = f"{API}/orgs/laravel/repos?type=public&per_page=100&page=1"
        client = FakeClient(live_like(**{repos: [
            {"name": "workflow", "language": "PHP", "description": "Durable workflows for Laravel."},
            {"name": "durable", "language": None, "description": None},
            {"name": "queue-tools", "language": "PHP", "description": "Durable Workflow helpers"},
            {"name": "workflow-go", "language": "PHP", "description": "Generated"},
            {"name": "rust-durable", "language": None, "description": None},
            {"name": "durable-go-sdk", "language": "Go", "description": None},
            {"name": "go", "language": "PHP", "description": "Laravel Go with workflows"},
        ]}))
        ids = [signal["id"] for signal in watch.organization_signals(client)]
        self.assertEqual(["org-repository:laravel/workflow", "org-repository:laravel/durable",
                          "org-repository:laravel/queue-tools"], ids)

    def test_organization_listing_paginates(self):
        page = [{"name": f"repo-{index}", "language": "PHP", "description": ""} for index in range(100)]
        client = FakeClient(live_like(**{
            f"{API}/orgs/laravel/repos?type=public&per_page=100&page=1": page,
            f"{API}/orgs/laravel/repos?type=public&per_page=100&page=2": [
                {"name": "durable-workflows", "language": "PHP", "description": ""}]}))
        self.assertEqual(["org-repository:laravel/durable-workflows"],
                         [signal["id"] for signal in watch.organization_signals(client)])

    def test_packagist_package_is_a_signal(self):
        client = FakeClient(live_like(**{
            f"{watch.PACKAGIST}/packages/laravel/durable-workflow.json":
                {"package": {"name": "laravel/durable-workflow"}}}))
        self.assertEqual(["packagist:laravel/durable-workflow"],
                         [signal["id"] for signal in watch.packagist_signals(client)])

    def test_release_notes_are_a_signal(self):
        for body in ("Adds Durable Workflow support", "New `Workflow::start()` facade", "use workflow::run"):
            with self.subTest(body=body):
                client = FakeClient(live_like(**{f"{FRAMEWORK}/releases?per_page=10": [
                    {"tag_name": "v13.46.0", "body": body + " @someone",
                     "html_url": "https://github.com/laravel/framework/releases/tag/v13.46.0"},
                    {"tag_name": "v13.45.0", "body": "Workflow fixes for CI"}]}))
                signals = watch.release_signals(client)
                self.assertEqual(["release:v13.46.0"], [signal["id"] for signal in signals])
                self.assertEqual("https://github.com/laravel/framework/releases/tag/v13.46.0", signals[0]["url"])
                self.assertEqual(1, signals[0]["evidence"].count("`") // 2)

    def test_evidence_is_one_bounded_code_span(self):
        text = watch._evidence("line one\n```\n@someone [x](https://example.invalid) " + "a" * 400)
        self.assertTrue(text.startswith("`") and text.endswith("`"))
        self.assertEqual(2, text.count("`"))
        self.assertNotIn("\n", text)
        for character in "@<>\x00\x1b":
            self.assertNotIn(character, watch._evidence("a" + character + "b"))
        self.assertLessEqual(len(text), watch.EVIDENCE_LENGTH + 2)


class IssueTest(unittest.TestCase):
    signals = [{"id": "packagist:laravel/workflow", "source": "Packagist laravel/workflow",
                "url": "https://packagist.org/packages/laravel/workflow",
                "evidence": "package metadata returns HTTP 200"},
               {"id": "release:v13.46.0", "source": "laravel/framework release v13.46.0",
                "url": "https://github.com/laravel/framework/releases/tag/v13.46.0", "evidence": "`Workflow::`"}]
    run_url = "https://github.com/durable-workflow/.github/actions/runs/1"

    def issue(self, number=7, login=watch.BOT_LOGIN, ids=("packagist:laravel/workflow",), state="closed"):
        return {"number": number, "title": watch.TITLE, "state": state, "user": {"login": login},
                "html_url": f"https://github.com/durable-workflow/.github/issues/{number}",
                "body": "x\n" + watch.encode_marker(ids) + "\n"}

    def client(self, search=(), created=(), comments=()):
        responses = {SEARCH: {"items": list(search)}, CREATED: list(created)}
        for issue in {issue["number"]: issue for issue in [*search, *created]}.values():
            responses[f"{ISSUES}/{issue['number']}/comments?per_page=100&page=1"] = list(comments)
        return FakeClient(responses)

    def test_first_detection_opens_one_issue_with_plan_and_marker(self):
        client = self.client(search=[{"number": 3, "title": "Laravel first-party PHP durable workflows", "user": {}}])
        result = watch.report_detection(client, self.signals, self.run_url)
        self.assertEqual("opened", result["action"])
        [(url, payload)] = client.posts
        self.assertEqual(ISSUES, url)
        self.assertEqual(watch.TITLE, payload["title"])
        body = payload["body"]
        for text in ("maintenance mode", "migration", "standalone service", "General verifies",
                     "durable-workflow/workflow", self.run_url, "https://packagist.org/packages/laravel/workflow"):
            self.assertIn(text, body)
        self.assertEqual(sorted(s["id"] for s in self.signals), watch._marker(body))

    def test_unchanged_signals_on_a_closed_issue_add_nothing(self):
        issue = self.issue(ids=[s["id"] for s in self.signals])
        for search, created in (([issue], []), ([], [issue])):
            with self.subTest(search=bool(search)):
                client = self.client(search=search, created=created)
                self.assertEqual("unchanged", watch.report_detection(client, self.signals, self.run_url)["action"])
                self.assertEqual([], client.posts)

    def test_changed_signals_add_one_comment(self):
        client = self.client(search=[self.issue()])
        result = watch.report_detection(client, self.signals, self.run_url)
        self.assertEqual("commented", result["action"])
        [(url, payload)] = client.posts
        self.assertEqual(f"{ISSUES}/7/comments", url)
        self.assertIn("Added: `release:v13.46.0`.", payload["body"])
        self.assertIn("No longer detected: none.", payload["body"])
        self.assertEqual(sorted(s["id"] for s in self.signals), watch._marker(payload["body"]))

    def test_latest_own_comment_sets_the_reported_signals(self):
        current = [s["id"] for s in self.signals]
        own = {"user": {"login": watch.BOT_LOGIN},
               "body": watch.encode_marker(current)}
        foreign = {"user": {"login": "someone"}, "body": watch.encode_marker([])}
        client = self.client(search=[self.issue()], comments=[own, foreign])
        self.assertEqual("unchanged", watch.report_detection(client, self.signals, None)["action"])
        client = self.client(search=[self.issue(ids=current)], comments=[{**foreign, "user": {"login": "x"}, "body":
                             watch.encode_marker(["packagist:laravel/workflow"])}])
        self.assertEqual("unchanged", watch.report_detection(client, self.signals, None)["action"])

    def test_manually_opened_issue_is_reused(self):
        client = self.client(search=[self.issue(number=11, login="rmcdaniel"), self.issue(number=12)])
        result = watch.report_detection(client, self.signals, None)
        self.assertEqual("commented", result["action"])
        self.assertEqual(f"{ISSUES}/11/comments", client.posts[0][0])
        self.assertIn("Detected by a local watch run.", client.posts[0][1]["body"])

    def test_hostile_upstream_text_stays_inside_code_and_the_marker(self):
        hostile = "13.x-->@someone `x`\n<!--"
        ref_query = watch.urlencode({"ref": hostile})
        client = FakeClient({
            f"{FRAMEWORK}/contents/composer.json?{ref_query}": composer({"illuminate/workflow": "self.version"}),
            f"{FRAMEWORK}/contents/src/Illuminate?{ref_query}": listing(DIRECTORIES + ["Durable-->@x`y`"]),
            f"{FRAMEWORK}/releases?per_page=10": [{
                "tag_name": "v13.46.0--> @someone `tag`\n<!-- [x](https://example.invalid)",
                "body": "@team Durable workflow --> <!-- `Workflow::start()`\n@other",
                "html_url": "https://example.invalid/(x)"}],
            f"{API}/orgs/laravel/repos?type=public&per_page=100&page=1": [{
                "name": "workflow", "language": "PHP",
                "description": "--> @someone `d`\n<!-- <img src=x onerror=alert(1)>"}],
        })
        signals = sorted(watch.framework_signals(client, hostile) + watch.release_signals(client)
                         + watch.organization_signals(client), key=lambda signal: signal["id"])
        identifiers = [signal["id"] for signal in signals]
        self.assertEqual(4, len(identifiers))
        self.assertTrue(any("-->" in item and "\n" in item for item in identifiers))
        bodies = (watch.issue_body(signals, self.run_url),
                  watch.change_comment(signals, ["release:<!-- @old `x` -->\n"], self.run_url))
        for body in bodies:
            with self.subTest(body=body[:40]):
                self.assertEqual(sorted(identifiers), watch._marker(body))
                *visible, marker_line, end = body.split("\n")
                self.assertEqual("", end)
                self.assertEqual(watch.encode_marker(identifiers), marker_line)
                visible = "\n".join(visible)
                for code in re.findall(r"`[^`\n]*`", visible):
                    self.assertNotIn("@", code)
                    self.assertLessEqual(len(code), watch.EVIDENCE_LENGTH + 2)
                outside = re.sub(r"`[^`\n]*`", "", visible)
                for text in ("@", "<!--", "-->", "`", "<img", "https://example.invalid", "(x)", "\n<"):
                    self.assertNotIn(text, outside)
                for line in visible.split("\n"):
                    if line.startswith("- **"):
                        self.assertRegex(line, r"\[Source\]\(https://github\.com/[A-Za-z0-9%._/~-]+\)$")
                self.assertEqual(1, body.count("<!--"))
                self.assertEqual(1, body.count("-->"))

    def test_marker_round_trips_and_rejects_tampering(self):
        identifiers = ["release:a-->b", "framework-replace:x\n@y:`z`", "org-repository:laravel/<!--"]
        marker = watch.encode_marker(identifiers)
        self.assertRegex(marker, r"^<!-- laravel-workflow-watch signals: [A-Za-z0-9+/]*={0,2} -->$")
        self.assertEqual(sorted(identifiers), watch._marker(marker))
        self.assertIsNone(watch._marker(marker.replace("signals: ", "signals: !")))
        self.assertIsNone(watch._marker("<!-- laravel-workflow-watch signals: e30= -->"))

    def test_pull_requests_with_the_title_are_ignored(self):
        client = self.client(created=[{**self.issue(number=5), "pull_request": {}}])
        self.assertEqual("opened", watch.report_detection(client, self.signals, None)["action"])


def http_error(code, headers=None, body=b""):
    return HTTPError("https://api.github.com/x", code, "error", headers or {}, io.BytesIO(body))


class FakeResponse(io.BytesIO):
    status = 200


class ClientTest(unittest.TestCase):
    def setUp(self):
        quiet = patch("sys.stderr", new_callable=io.StringIO)
        quiet.start()
        self.addCleanup(quiet.stop)

    def client(self, outcomes, token="ghs_" + "a" * 40):
        self.sent, self.slept = [], []
        outcomes = list(outcomes)

        class Opener:
            def open(opener, request, timeout):
                self.sent.append(request)
                outcome = outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return FakeResponse(outcome)

        return watch.Client(token, ssl.create_default_context(), opener_factory=lambda *handlers: Opener(),
                            sleep=self.slept.append, clock=lambda: 1000)

    def test_server_errors_retry_with_bounded_backoff(self):
        client = self.client([http_error(503), URLError("reset"), http_error(502), b"[1]"])
        self.assertEqual([1], client.get_json(f"{API}/repos/laravel/framework/releases"))
        self.assertEqual([5, 20, 60], self.slept)

    def test_persistent_errors_fail_after_the_attempt_bound(self):
        client = self.client([http_error(500) for _ in range(watch.ATTEMPTS)])
        with self.assertRaisesRegex(watch.WatchError, "after 4 attempts"):
            client.get_json(f"{API}/repos/laravel/framework")
        self.assertEqual(3, len(self.slept))

    def test_rate_limits_wait_for_their_reset_within_bound(self):
        client = self.client([http_error(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1030"}),
                              http_error(429, {"retry-after": "7"}),
                              http_error(403, {}, b'{"message": "You have exceeded a secondary rate limit"}'),
                              b"{}"])
        self.assertEqual({}, client.get_json(f"{API}/repos/laravel/framework"))
        self.assertEqual([31, 7, 60], self.slept)

    def test_long_rate_limit_resets_fail_now(self):
        client = self.client([http_error(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "4600"})])
        with self.assertRaises(watch.WatchError):
            client.get_json(f"{API}/repos/laravel/framework")
        self.assertEqual([], self.slept)

    def test_other_client_errors_fail_without_retry(self):
        for code in (401, 403, 404, 422):
            with self.subTest(code=code):
                client = self.client([http_error(code)])
                with self.assertRaisesRegex(watch.WatchError, f"HTTP {code}"):
                    client.get_json(f"{API}/repos/laravel/framework")
                self.assertEqual([], self.slept)

    def test_missing_resource_is_none_only_when_allowed(self):
        client = self.client([http_error(404)])
        self.assertIsNone(client.get_json(f"{watch.PACKAGIST}/packages/laravel/workflow.json", missing_ok=True))

    def test_posts_do_not_repeat_after_server_errors(self):
        for outcome in (http_error(502), URLError("reset")):
            with self.subTest(outcome=type(outcome).__name__):
                client = self.client([outcome])
                with self.assertRaises(watch.WatchError):
                    client.post_json(ISSUES, {"title": "t"})
                self.assertEqual([], self.slept)
        client = self.client([http_error(429, {"retry-after": "2"}), b"{}"])
        self.assertEqual({}, client.post_json(ISSUES, {"title": "t"}))

    def test_token_reaches_only_github(self):
        client = self.client([b"{}", b"{}"])
        client.get_json(f"{API}/repos/laravel/framework")
        client.get_json(f"{watch.PACKAGIST}/packages/laravel/workflow.json")
        self.assertTrue(self.sent[0].get_header("Authorization").startswith("Bearer ghs_"))
        self.assertIsNone(self.sent[1].get_header("Authorization"))

    def test_other_hosts_and_bad_tokens_are_refused(self):
        with self.assertRaises(watch.WatchError):
            self.client([]).get_json("https://example.invalid/x")
        with self.assertRaises(watch.WatchError):
            self.client([], token="bad token\n")

    def test_redirects_are_refused(self):
        with self.assertRaisesRegex(watch.WatchError, "redirect"):
            watch.NoRedirects().redirect_request(
                watch.Request(f"{API}/repos/laravel/framework"), None, 301, "moved", {}, "https://example.invalid")


class MainTest(unittest.TestCase):
    def run_main(self, argv, environment, responses):
        client = FakeClient(responses)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(watch.bootstrap, "explicit_trust", return_value=object()) as trust, \
                patch("sys.stdout", new_callable=io.StringIO) as printed, \
                patch("sys.stderr", new_callable=io.StringIO) as errors:
            summary = Path(directory) / "summary.md"
            environment = {"GITHUB_STEP_SUMMARY": str(summary), **environment}
            code = watch.main(argv, environment, client_factory=lambda token, context: client)
            written = summary.read_text() if summary.exists() else ""
        return code, client, printed.getvalue(), errors.getvalue(), written, trust

    actions = {"GITHUB_ACTIONS": "true", "WATCH_TOKEN": "ghs_" + "a" * 40, "DW_CI_CA_SHA256": watch.CA_SHA256,
               "SSL_CERT_FILE": "/inert/ca.pem", "GITHUB_SERVER_URL": "https://github.com",
               "GITHUB_REPOSITORY": "durable-workflow/.github", "GITHUB_RUN_ID": "42"}

    def test_actions_run_with_no_signal_succeeds_quietly(self):
        code, client, printed, _, summary, trust = self.run_main([], self.actions, live_like())
        self.assertEqual(0, code)
        trust.assert_called_once_with(Path("/inert/ca.pem"), watch.CA_SHA256)
        self.assertEqual([], json.loads(printed)["signals"])
        self.assertIn("No Laravel first-party PHP durable workflow signals", summary)
        self.assertEqual([], client.posts)
        self.assertNotIn("ghs_", printed)

    def test_actions_run_with_a_signal_opens_the_issue(self):
        responses = live_like(**{f"{watch.PACKAGIST}/packages/laravel/workflow.json": {"package": {}},
                                 SEARCH: {"items": []}, CREATED: []})
        code, client, printed, _, summary, _ = self.run_main([], self.actions, responses)
        self.assertEqual(0, code)
        self.assertEqual("opened", json.loads(printed)["issue"]["action"])
        self.assertIn("https://github.com/durable-workflow/.github/actions/runs/42", client.posts[0][1]["body"])
        self.assertIn("Issue opened: https://github.com/durable-workflow/.github/issues/900", summary)

    def test_dry_run_never_reads_or_writes_issues(self):
        responses = live_like(**{f"{watch.PACKAGIST}/packages/laravel/workflow.json": {"package": {}}})
        code, client, printed, _, _, _ = self.run_main(["--dry-run"], self.actions, responses)
        self.assertEqual(0, code)
        self.assertEqual(1, len(json.loads(printed)["signals"]))
        self.assertEqual([], client.posts)

    def test_api_errors_fail_without_an_issue(self):
        responses = live_like(**{f"{FRAMEWORK}/releases?per_page=10": watch.WatchError("HTTP 503 after 4 attempts"),
                                 f"{watch.PACKAGIST}/packages/laravel/workflow.json": {"package": {}}})
        code, client, printed, errors, summary, _ = self.run_main([], self.actions, responses)
        self.assertEqual(1, code)
        self.assertIn("HTTP 503", errors)
        self.assertEqual("", printed + summary)
        self.assertEqual([], client.posts)
        self.assertFalse(any("durable-workflow/.github" in url for url in client.requests))

    def test_trust_selection_is_explicit(self):
        refusals = (
            ([], {**self.actions, "DW_CI_CA_SHA256": "0" * 64}),
            (["--system-trust"], self.actions),
            ([], {**self.actions, "WATCH_TOKEN": ""}),
            ([], {}),
        )
        for argv, environment in refusals:
            with self.subTest(argv=argv, environment=sorted(environment)):
                code, client, _, errors, _, _ = self.run_main(argv, environment, live_like())
                self.assertEqual(1, code)
                self.assertEqual([], client.requests)
                self.assertIn("failed", errors)

    def test_local_runs_use_the_host_store_only_when_asked(self):
        code, _, _, _, _, trust = self.run_main(["--system-trust", "--dry-run"], {}, live_like())
        self.assertEqual(0, code)
        trust.assert_not_called()

    def test_ca_pin_matches_the_shared_bootstrap_consumers(self):
        from scripts import php_linux_upstream_pins as pins
        self.assertEqual(pins.CA_SHA256, watch.CA_SHA256)


class WorkflowTest(unittest.TestCase):
    def test_workflow_is_scheduled_minimal_and_policy_clean(self):
        import yaml

        from scripts import protected_policy_context as policy_context
        from scripts.qualification_policy import load_policy, scan_workflow_sources
        raw = (ROOT / WORKFLOW).read_bytes()
        document = yaml.load(raw, Loader=yaml.BaseLoader)
        self.assertEqual({"schedule", "workflow_dispatch"}, set(document["on"]))
        self.assertEqual([{"cron": "17 6 * * *"}], document["on"]["schedule"])
        self.assertEqual({"contents": "read"}, document["permissions"])
        self.assertEqual(["watch"], list(document["jobs"]))
        job = document["jobs"]["watch"]
        self.assertEqual({"contents": "read", "issues": "write"}, job["permissions"])
        self.assertEqual("github.ref == 'refs/heads/main'", job["if"])
        self.assertNotIn("environment", job)
        self.assertNotIn("secrets", raw.decode())
        self.assertEqual("false", job["steps"][0]["with"]["persist-credentials"])
        self.assertEqual("python3 -I scripts/laravel_workflow_watch.py", job["steps"][-1]["run"])
        self.assertEqual({"WATCH_TOKEN": "${{ github.token }}"}, job["steps"][-1]["env"])
        self.assertNotIn(WORKFLOW, policy_context.reviewed_context_hashes("github-control-plane"))
        policy_context.validate_context({WORKFLOW: raw})
        policy = load_policy(ROOT / "qualification/policy.json")
        evidence = scan_workflow_sources(policy, "github-control-plane", {WORKFLOW: raw.decode()})
        self.assertEqual(["watch"], evidence[WORKFLOW]["privileged_jobs"])


if __name__ == "__main__":
    unittest.main()
