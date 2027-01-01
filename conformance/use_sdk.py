"""Makes every shared suite use another version of one SDK.

python3 -I conformance/use_sdk.py SDK SOURCE

SDK     go, php, python, rust or typescript.
SOURCE  a full commit hash of the SDK's repository, or `main`.
        RUN:SHA256 for python and typescript: the wheel or npm tarball with this checksum from a GitHub Actions run of
        the SDK's repository, such as its release candidate. Needs GH_TOKEN.
        A published version, such as 2.72.0. This is how the pins move after a release.

It changes the checkout: each manifest and lock file that names the SDK's version in qualified-artifact-tuple.json,
and then the tuple itself. So the suites need no second way to install an SDK, and none of them can install the
version from before by mistake. The new version is the one that the package says it has, and not one that the caller
gives. Users of Rust get a packaged crate and not the commit; the SDK's own release candidate tests that crate.
For a commit of the Go SDK it's Go's pseudo version, because only a tag gives a Go module another one.

It needs the SDK's own package manager: go, composer, cargo, npm or pip.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TUPLE = ROOT / "polyglot/qualified-artifact-tuple.json"
# The file that names the SDK, and the line in it. VERSION stands for the version in the tuple.
MANIFESTS = {
    "go": ("go.mod", r"(?m)^require go\.durable-workflow\.com/sdk v(VERSION)$"),
    "php": ("composer.json", r'(?m)^ *"durable-workflow/sdk": "(VERSION|\^.*)",?$'),
    "python": ("requirements.txt", r"(?m)^durable-workflow==(VERSION)(?: \\\n +--hash=sha256:[0-9a-f]{64})?$"),
    "rust": ("Cargo.toml", r'(?m)^durable-workflow = "=?(VERSION)"$'),
    "typescript": ("package.json", r'(?m)^ *"@durable-workflow/sdk": "(VERSION)",?$'),
}
# Each job says this, and release_suites.py compares it.
IN_USE = "SDK in use"
PUBLISHED = re.compile(r"\d+\.\d+\.\d+")
COMMIT = re.compile(r"[0-9a-f]{40}|main")
PACKAGE = re.compile(r"(\d+):([0-9a-f]{64})")


def run(*command: str, cwd: Path, **settings: str) -> str:
    return subprocess.run(command, cwd=cwd, env={**os.environ, **settings}, check=True, stdout=subprocess.PIPE, text=True).stdout


def read(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as answer:
        return answer.read()


def commit_of(sdk: str, source: str) -> str:
    return source if source != "main" else run("git", "ls-remote", repository(sdk), "refs/heads/main", cwd=ROOT).split()[0]


def repository(sdk: str) -> str:
    return f"https://github.com/durable-workflow/sdk-{sdk}"


def checkout(sdk: str, source: str, folder: Path) -> None:
    run("git", "init", "--quiet", ".", cwd=folder)
    run("git", "fetch", "--quiet", "--depth", "1", repository(sdk), commit_of(sdk, source), cwd=folder)
    run("git", "checkout", "--quiet", "FETCH_HEAD", cwd=folder)


def download(sdk: str, source: str, artifact: str, folder: Path) -> Path:
    """The file with this checksum from the run's artifact."""
    number, checksum = PACKAGE.fullmatch(source).groups()
    run("gh", "run", "download", number, "--repo", repository(sdk), "--pattern", artifact, "--dir", ".", cwd=folder)
    for file in filter(Path.is_file, folder.rglob("*")):
        if hashlib.sha256(file.read_bytes()).hexdigest() == checksum:
            return file
    raise SystemExit(f"run {number} of sdk-{sdk} has no file with the checksum {checksum} in {artifact}")


def replace(manifest: Path, pattern: str, text: str) -> None:
    manifest.write_text(re.sub(pattern, lambda _: text, manifest.read_text()))


def go(source: str, manifests: list[Path], pattern: str) -> str:
    # Right after a tag, the module proxy can still say that there is no such version.
    direct = {"GOPROXY": "https://proxy.golang.org|direct" if PUBLISHED.fullmatch(source) else "direct", "GOFLAGS": "-mod=mod", "GONOSUMDB": "go.durable-workflow.com"}
    wanted = f"v{source}" if PUBLISHED.fullmatch(source) else commit_of("go", source)
    version = json.loads(run("go", "mod", "download", "-json", f"go.durable-workflow.com/sdk@{wanted}", cwd=ROOT, **direct))["Version"]
    for manifest in manifests:
        replace(manifest, pattern, f"require go.durable-workflow.com/sdk {version}")
        run("go", "mod", "tidy", cwd=manifest.parent, **direct)
    return version.removeprefix("v")


def php(source: str, manifests: list[Path], pattern: str) -> str:
    package = None
    version = source
    if not PUBLISHED.fullmatch(source):
        commit = commit_of("php", source)
        package = json.loads(read(f"https://raw.githubusercontent.com/durable-workflow/sdk-php/{commit}/composer.json"))
        version = package["version"] = package["extra"]["durable-workflow"]["product-train"]
        package["dist"] = {"type": "zip", "url": f"https://api.github.com/repos/durable-workflow/sdk-php/zipball/{commit}", "reference": commit}
    for manifest in manifests:
        content = json.loads(manifest.read_text())
        if not content["require"]["durable-workflow/sdk"].startswith("^"):
            content["require"]["durable-workflow/sdk"] = version
        if package:
            content["repositories"] = [{"type": "package", "package": package}]
        manifest.write_text(json.dumps(content, indent=4, ensure_ascii=False).replace("\\/", "/") + "\n")
        if manifest.with_name("composer.lock").exists():
            run("composer", "update", f"durable-workflow/sdk:{version}", "--with-dependencies", "--minimal-changes", "--no-install", "--no-interaction", "--no-progress",
                "--ignore-platform-reqs", "--no-scripts", cwd=manifest.parent)
    return version


def rust(source: str, manifests: list[Path], pattern: str) -> str:
    version = source
    needs = f'"={source}"'
    if not PUBLISHED.fullmatch(source):
        needs = f'{{ git = "{repository("rust")}", rev = "{commit_of("rust", source)}" }}'
    for manifest in manifests:
        replace(manifest, pattern, f"durable-workflow = {needs}")
        found = json.loads(run("cargo", "metadata", "--format-version", "1", cwd=manifest.parent))["packages"]
        version = next(package["version"] for package in found if package["name"] == "durable-workflow")
    return version


def python(source: str, manifests: list[Path], pattern: str) -> str:
    with tempfile.TemporaryDirectory() as folder:
        if PUBLISHED.fullmatch(source):
            files = json.loads(read(f"https://pypi.org/pypi/durable-workflow/{source}/json"))["urls"]
            wheel, version = None, source
            digest = next(file["digests"]["sha256"] for file in files if file["packagetype"] == "bdist_wheel")
        else:
            if PACKAGE.fullmatch(source):
                wheel = download("python", source, "dist", Path(folder))
            else:
                checkout("python", source, Path(folder))
                run(sys.executable, "-m", "pip", "wheel", "--quiet", "--no-deps", ".", cwd=Path(folder))
                wheel = next(Path(folder).glob("*.whl"))
            version, digest = wheel.name.split("-")[1], hashlib.sha256(wheel.read_bytes()).hexdigest()
        for manifest in manifests:
            hashed = "--hash=" in manifest.read_text()
            line = f"durable-workflow=={version}"
            if wheel:
                shutil.copy(wheel, manifest.parent)
                # Without a hash, pip could take a published wheel with the same version.
                line = f"--find-links .\n{line}" if hashed else f"./{wheel.name}"
            replace(manifest, pattern, line + (f" \\\n    --hash=sha256:{digest}" if hashed else ""))
    return version


def npm_package(source: str, folder: Path) -> Path:
    if PACKAGE.fullmatch(source):
        return download("typescript", source, "release-candidate-*", folder)
    checkout("typescript", source, folder)
    for command in (["ci", "--ignore-scripts", "--no-audit", "--no-fund"], ["run", "build"], ["pack", "--ignore-scripts", "--silent"]):
        run("npm", *command, cwd=folder)
    return next(folder.glob("*.tgz"))


def typescript(source: str, manifests: list[Path], pattern: str) -> str:
    with tempfile.TemporaryDirectory() as folder:
        if PUBLISHED.fullmatch(source):
            about = json.loads(read(f"https://registry.npmjs.org/@durable-workflow/sdk/{source}"))
            tarball, version = None, about["version"]
            resolved, integrity = about["dist"]["tarball"], about["dist"]["integrity"]
        else:
            tarball = npm_package(source, Path(folder))
            version = json.loads(run("tar", "-xzOf", str(tarball), "package/package.json", cwd=ROOT))["version"]
            resolved = f"file:{tarball.name}"
            integrity = "sha512-" + base64.b64encode(hashlib.sha512(tarball.read_bytes()).digest()).decode()
        for manifest in manifests:
            lock = manifest.with_name("package-lock.json")
            if tarball:
                shutil.copy(tarball, manifest.parent)
            content = json.loads(manifest.read_text())
            # Without a lock file, npm could take a published package with the same version.
            content["dependencies"]["@durable-workflow/sdk"] = version if lock.exists() or not tarball else resolved
            manifest.write_text(json.dumps(content, indent=2, ensure_ascii=False) + "\n")
            if lock.exists():
                content = json.loads(lock.read_text())
                content["packages"][""]["dependencies"]["@durable-workflow/sdk"] = version
                content["packages"]["node_modules/@durable-workflow/sdk"].update(version=version, resolved=resolved, integrity=integrity)
                lock.write_text(json.dumps(content, indent=2, ensure_ascii=False) + "\n")
    return version


def manifests_of(sdk: str, version: str) -> tuple[list[Path], str]:
    """The manifests that name this version, and the pattern of the line that does."""
    name, pattern = MANIFESTS[sdk]
    pattern = pattern.replace("VERSION", re.escape(version))
    installed = {"node_modules", "vendor", "target", "venv"}
    return sorted(path for path in ROOT.rglob(name) if not installed & set(path.parts) and re.search(pattern, path.read_text())), pattern


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in MANIFESTS or not sys.argv[2]:
        raise SystemExit(__doc__)
    sdk, source = sys.argv[1:]
    if not any(form.fullmatch(source) for form in (PUBLISHED, COMMIT, *([PACKAGE] if sdk in ("python", "typescript") else []))):
        raise SystemExit(f"{source} is no source for the {sdk} SDK\n{__doc__}")
    if source == "main" and os.environ.get("GITHUB_WORKFLOW") == "Release suites":
        raise SystemExit("give the commit: each job would look up main for itself, and they could test different ones")
    pins = json.loads(TUPLE.read_text())
    manifests, pattern = manifests_of(sdk, pins["artifacts"][f"sdk-{sdk}"])
    if not manifests:
        raise SystemExit(f"no manifest names {sdk} {pins['artifacts'][f'sdk-{sdk}']}")
    version = {"go": go, "php": php, "python": python, "rust": rust, "typescript": typescript}[sdk](source, manifests, pattern)
    pins["artifacts"][f"sdk-{sdk}"] = version
    # A suite that lists what an SDK can't do yet reads this: a fix in an unpublished version isn't a mistake in the list.
    pins.pop("unpublished", None)
    if not PUBLISHED.fullmatch(source):
        pins["unpublished"] = sdk
    TUPLE.write_text(json.dumps(pins, indent=2) + "\n")
    print((f"::notice title={IN_USE}::" if "GITHUB_ACTIONS" in os.environ else "") + f"{sdk} {version} from {source}")
    for manifest in manifests:
        print(f"  {manifest.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
