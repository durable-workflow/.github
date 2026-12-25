"""Loads the Server candidate from the artifact of a run in durable-workflow/server and gives it the release's name."""
import hashlib, json, os, pathlib, subprocess, urllib.request, zipfile
def call(url): return urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"], "Accept": "application/vnd.github+json"})
found = json.load(urllib.request.urlopen(call("https://api.github.com/repos/durable-workflow/server/actions/runs/51721501308/artifacts"), timeout=60))["artifacts"]
found = [a for a in found if a["name"] == "image"]; assert len(found) == 1
class Plain(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, new): return urllib.request.Request(new)
w = pathlib.Path(os.environ["RUNNER_TEMP"]) / "server"; w.mkdir(); z = w / "a.zip"; tar = w / "image.tar.gz"
z.write_bytes(urllib.request.build_opener(Plain).open(call(found[0]["archive_download_url"]), timeout=300).read()); zipfile.ZipFile(z).extractall(w); z.unlink()
have = hashlib.sha256(tar.read_bytes()).hexdigest(); assert have == "fbf6c66a859601bc77d30e466425d12af200f055a07115a62f1f77e5311230d8", have
loaded = subprocess.run(["docker", "load", "-q", "-i", str(tar)], check=True, capture_output=True, text=True).stdout.split("Loaded image: ")[1].strip(); tar.unlink()
(w / "Dockerfile").write_text("FROM " + loaded + "\nLABEL dev.durable-workflow.release.tag=3.78.0 org.opencontainers.image.version=3.78.0\n")
subprocess.run(["docker", "build", "-q", "-t", "ghcr.io/durable-workflow/server:3.78.0", str(w)], check=True)
print("CANDIDATE", loaded, "archive sha256", have, flush=True)
