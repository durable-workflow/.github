"""Builds the Server image of the trial from the artifact of a run in durable-workflow/server."""
import json, os, pathlib, subprocess, urllib.request, zipfile
api="https://api.github.com/repos/durable-workflow/server/actions/runs/51574792966/artifacts"
def call(url): return urllib.request.Request(url,headers={"Authorization":"Bearer "+os.environ["GH_TOKEN"],"Accept":"application/vnd.github+json"})
found=json.load(urllib.request.urlopen(call(api),timeout=60))["artifacts"]; found=[a for a in found if a["name"] in ("server-2091","image")]; assert len(found)==1
class Plain(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,new): return urllib.request.Request(new)
w=pathlib.Path(os.environ["RUNNER_TEMP"])/"server"; w.mkdir(); z=w/"a.zip"
z.write_bytes(urllib.request.build_opener(Plain).open(call(found[0]["archive_download_url"]),timeout=300).read()); zipfile.ZipFile(z).extractall(w); z.unlink()
label="LABEL dev.durable-workflow.release.tag=3.77.0 org.opencontainers.image.version=3.77.0\n"
if (w/"image.tar.gz").exists():
    loaded=subprocess.run(["docker","load","-q","-i",str(w/"image.tar.gz")],check=True,capture_output=True,text=True).stdout.split("Loaded image: ")[1].strip()
    (w/"image.tar.gz").unlink(); (w/"Dockerfile").write_text("FROM "+loaded+"\n"+label)
    subprocess.run(["docker","build","-q","-t","ghcr.io/durable-workflow/server:3.77.0",str(w)],check=True); raise SystemExit
(w/"durable-workflow-server").chmod(0o755)
(w/"Dockerfile").write_text("FROM ghcr.io/durable-workflow/server:3.76.0\nCOPY --chmod=755 durable-workflow-server /usr/local/bin/durable-workflow-server\n"+label)
subprocess.run(["docker","build","-q","-t","ghcr.io/durable-workflow/server:3.77.0",str(w)],check=True)
