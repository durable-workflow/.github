import base64
import importlib.util
import io
import json
import pathlib
import unittest
import urllib.error
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dockerhub_pull_counts", ROOT / "scripts/dockerhub_pull_counts.py")
counts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(counts)


def http_error(code):
    return urllib.error.HTTPError("https://api.github.com/x", code, "err", {}, io.BytesIO(b""))


class FakeGitHub:
    def __init__(self, branch=True, csv=None):
        self.branch, self.csv, self.calls = branch, csv, []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and path.endswith(f"/branches/{counts.BRANCH}"):
            if not self.branch:
                raise http_error(404)
            return {}
        if method == "GET" and "/git/ref/heads/main" in path:
            return {"object": {"sha": "abc"}}
        if method == "POST":
            return {}
        if method == "GET" and "/contents/" in path:
            if self.csv is None:
                raise http_error(404)
            return {"sha": "s1", "content": base64.b64encode(self.csv.encode()).decode()}
        if method == "PUT":
            self.csv = base64.b64decode(body["content"]).decode()
            return {}
        raise AssertionError((method, path))


class PullCountsTest(unittest.TestCase):
    def run_main(self, fake, today="2026-12-15"):
        hub = [("server", 10), ("waterline", 2)]
        with mock.patch.object(counts, "github", fake), mock.patch.object(counts, "hub_counts", return_value=hub), \
                mock.patch.object(counts.dt, "datetime") as clock:
            clock.now.return_value.date.return_value.isoformat.return_value = today
            counts.main()

    def test_first_run_creates_branch_and_file(self):
        fake = FakeGitHub(branch=False)
        self.run_main(fake)
        self.assertIn(("POST", f"/repos/{counts.REPO}/git/refs", {"ref": "refs/heads/metrics", "sha": "abc"}), fake.calls)
        self.assertEqual(fake.csv, counts.HEADER + "2026-12-15,server,10\n2026-12-15,waterline,2\n")
        put = [c for c in fake.calls if c[0] == "PUT"][0][2]
        self.assertNotIn("sha", put)

    def test_appends_to_existing_file(self):
        fake = FakeGitHub(csv=counts.HEADER + "2026-12-14,server,9\n")
        self.run_main(fake)
        self.assertTrue(fake.csv.endswith("2026-12-15,waterline,2\n"))
        self.assertIn("2026-12-14,server,9", fake.csv)
        put = [c for c in fake.calls if c[0] == "PUT"][0][2]
        self.assertEqual(put["sha"], "s1")

    def test_same_day_is_recorded_once(self):
        fake = FakeGitHub(csv=counts.HEADER + "2026-12-15,server,10\n")
        self.run_main(fake)
        self.assertFalse([c for c in fake.calls if c[0] == "PUT"])

    def test_unexpected_errors_propagate(self):
        def broken(method, path, body=None):
            raise http_error(500)
        with mock.patch.object(counts, "github", broken), self.assertRaises(urllib.error.HTTPError):
            counts.ensure_branch()

    def test_hub_counts_reads_public_api(self):
        payload = json.dumps({"results": [{"name": "waterline", "pull_count": 2}, {"name": "server", "pull_count": 10}]})
        with mock.patch.object(counts.urllib.request, "urlopen", return_value=io.BytesIO(payload.encode())):
            self.assertEqual(counts.hub_counts(), [("server", 10), ("waterline", 2)])

    def test_github_sends_token_only_to_api(self):
        captured = {}

        def fake_urlopen(req, timeout):
            captured["url"], captured["auth"] = req.full_url, req.headers.get("Authorization")
            return io.BytesIO(b"{}")
        with mock.patch.dict(counts.os.environ, {"METRICS_TOKEN": "t"}), \
                mock.patch.object(counts.urllib.request, "urlopen", fake_urlopen):
            counts.github("GET", "/x")
        self.assertTrue(captured["url"].startswith("https://api.github.com/"))
        self.assertEqual(captured["auth"], "Bearer t")


if __name__ == "__main__":
    unittest.main()
