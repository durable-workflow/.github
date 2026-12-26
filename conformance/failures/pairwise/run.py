"""Run the installed SDK activity-failure matrix on disposable Native."""

import argparse
from contextlib import contextmanager
from hashlib import sha256
from itertools import permutations
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tarfile
import tempfile
import time
from urllib.parse import urlunsplit
from urllib.request import urlopen
from uuid import uuid4
from zipfile import ZipFile

NATIVE_VERSION = "3.80.0"
NATIVE_DIGEST = "8155f760d486f924efc438c82548c57f69966dcf3ae0ce2cbcb2f8450e869a37"
NATIVE_IMAGE = f"ghcr.io/durable-workflow/server@sha256:{NATIVE_DIGEST}"
PACKAGES = {
    "go": ("v1.28.1", "d4a3f375aeaf062b9879adf7af9f31bfae32d8a012e0902ad132873c9d3bb1cc"),
    "php": ("3.71.1", "b866d8e8cc6abc8b53a210d1614c6bcc8ee5e01269757494756dc4e8106266c9"),
    "python": ("2.65.1", "32291a1f90daf31ffb68781d601ceb47c813d43b4a5c80279b371b27587971d9"),
    "rust": ("6.18.1", "a46c1d92d846eeaa4ea6b5320e11922a1d1605f0e51ed6c5ee9ed733006ea39f"),
}
GO_MODULE = "go.durable-workflow.com/sdk"
PHP_REFERENCE = "4f0bbc58ca8be182d7ed5b9062919ae0bd1c013f"
SOURCES = {
    "php": "785a26c5e0c648992fbc5c13a7c69496c1c25704e43dda3c9a18144328dadad8",
    "python": "457f0a1b24fdbabca6426d89509d2211f79457ffbc0770ba66314be6fbe66bcd",
}
IDENTITIES = {
    "go": {"module": GO_MODULE, "version": PACKAGES["go"][0], "sum": "h1:GYCJS2ijgKiH4WEDkkKG8zOUB72tQi7PwJ6MNvWxTow="},
    "php": {"version": PACKAGES["php"][0], "reference": PHP_REFERENCE, "dist_reference": PHP_REFERENCE,
            "dist_type": "zip", "installation_source": "dist", "archive_sha256": PACKAGES["php"][1],
            "sources_sha256": SOURCES["php"]},
    "python": {"version": PACKAGES["python"][0], "index_install": True, "sources_sha256": SOURCES["python"]},
    "rust": {"version": PACKAGES["rust"][0], "checksum": PACKAGES["rust"][1]},
}
# The TypeScript adapter installs the published @durable-workflow/sdk tarball
# from npm. The runner pins the registry tarball's SHA-256, the digest of
# every file in it, and the digest of its src/ and package.json, which must
# equal the release tag's commit. The adapter scripts are not in the package,
# so they come from a checkout of that commit.
TYPESCRIPT = "typescript"
TYPESCRIPT_REVISION = "1bb4c2131caf254d21a1ea0eb1ac58fccfc8cfa5"
TYPESCRIPT_PACKAGE = ("0.8.0", "40c51c196c0a38fa22882fb7365a89678936990ec59c19687eee8e52e298f01c")
TYPESCRIPT_SOURCES = "5d15517c01bc0ee9a1253695a2742f7766c2d74dd087da74e993d9c22f3c7e53"
TYPESCRIPT_INSTALLED = "124622bee9f36eebcf1fca52695f27a222b010931098ee4f9d949570b33ad2dc"
TYPESCRIPT_ADAPTER = "scripts/conformance/failure_envelope/adapter.ts"
TYPESCRIPT_ADAPTER_FILES = (TYPESCRIPT_ADAPTER, "scripts/conformance/support.ts")
IDENTITIES[TYPESCRIPT] = {"version": TYPESCRIPT_PACKAGE[0], "source_revision": TYPESCRIPT_REVISION,
                          "tarball_sha256": TYPESCRIPT_PACKAGE[1], "installed_sha256": TYPESCRIPT_INSTALLED}
CASE = "retryable_outer_classification_keeps_inner_stop"
FIXTURE = Path(__file__).resolve().parents[1] / "failure-envelope-v1.json"
PYTHON_IDENTITY = Path(__file__).resolve().with_name("python_identity.py")
RUN_ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
LANGUAGES = (*PACKAGES, TYPESCRIPT)
ALL_PAIRS = {f"{producer}->{consumer}" for producer, consumer in permutations(LANGUAGES, 2)}


def execute(command, **kwargs):
    return subprocess.run(command, check=True, timeout=60, **kwargs)


def manifest_digest(files):
    manifest = "".join(f"{name}\0{digest}\n" for name, digest in sorted(files.items()))
    return sha256(manifest.encode()).hexdigest()


def archive_source_digest(language, artifact):
    files = {}
    with ZipFile(artifact) as archive:
        for entry in archive.infolist():
            if entry.is_dir():
                continue
            parts = entry.filename.split("/")
            if language == "php" and len(parts) > 2 and parts[1] == "src":
                name = "/".join(parts[2:])
            elif language == "python" and len(parts) > 1 and parts[0] == "durable_workflow":
                name = "/".join(parts[1:])
            else:
                continue
            if name in files:
                raise ValueError(f"duplicate source in the {language} archive")
            files[name] = sha256(archive.read(entry)).hexdigest()
    return manifest_digest(files)


def tarball_digests(artifact):
    """Digests of a packed npm tarball: every package file, and src/ with package.json."""
    files = {}
    with tarfile.open(artifact, "r:gz") as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            parts = member.name.split("/")
            if not member.isfile() or parts[0] != "package" or len(parts) < 2 or "" in parts or ".." in parts:
                raise ValueError("the TypeScript tarball must hold regular files under package/")
            name = "/".join(parts[1:])
            if name in files:
                raise ValueError("duplicate file in the TypeScript tarball")
            files[name] = sha256(archive.extractfile(member).read()).hexdigest()
    sources = {name: digest for name, digest in files.items() if name == "package.json" or name.startswith("src/")}
    return manifest_digest(files), manifest_digest(sources)


def git_blob(checkout, revision, path):
    return execute(["git", "-C", str(checkout), "show", f"{revision}:{path}"], capture_output=True).stdout


def git_source_digest(checkout, revision):
    """The digest of src/ and package.json in the commit, as tarball_digests measures them."""
    listing = execute(["git", "-C", str(checkout), "ls-tree", "-r", "-z", revision, "--", "src", "package.json"],
                      capture_output=True).stdout
    files = {}
    for entry in filter(None, listing.split(b"\0")):
        meta, name = entry.split(b"\t", 1)
        mode, kind, _ = meta.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError("the TypeScript sources must be regular files")
        files[name.decode()] = sha256(git_blob(checkout, revision, name.decode())).hexdigest()
    return manifest_digest(files)


def load_typescript_adapter(adapter):
    """Checks the tarball, its sources against the pinned commit, and the adapter scripts."""
    with Path(adapter["artifact"]).open("rb") as package:
        actual_digest = sha256(package.read()).hexdigest()
    if (adapter["version"], actual_digest) != TYPESCRIPT_PACKAGE or adapter.get("source_revision") != TYPESCRIPT_REVISION:
        raise ValueError("wrong package identity for typescript")
    if tarball_digests(adapter["artifact"]) != (TYPESCRIPT_INSTALLED, TYPESCRIPT_SOURCES):
        raise ValueError("wrong file tree in the typescript tarball")
    checkout = Path(adapter.get("source_checkout") or "")
    if not checkout.is_absolute() or not checkout.is_dir():
        raise ValueError("expected the absolute sdk-typescript source_checkout")
    try:
        if git_source_digest(checkout, TYPESCRIPT_REVISION) != TYPESCRIPT_SOURCES:
            raise ValueError("the typescript tarball's sources differ from the release commit")
        argv = adapter["argv"]
        if (not isinstance(argv, list) or len(argv) != 2 or not all(isinstance(part, str) for part in argv)
                or not Path(argv[0]).is_absolute() or not Path(argv[0]).is_file()
                or Path(argv[1]) != checkout / TYPESCRIPT_ADAPTER):
            raise ValueError("TypeScript adapter command must be Node.js and the checkout's adapter")
        for name in TYPESCRIPT_ADAPTER_FILES:
            if (checkout / name).read_bytes() != git_blob(checkout, TYPESCRIPT_REVISION, name):
                raise ValueError(f"the typescript {name} differs from the pinned commit")
    except subprocess.CalledProcessError:
        raise ValueError("the typescript source_checkout lacks the pinned commit") from None


def load_adapters(path):
    adapters = json.loads(path.read_text())
    if set(adapters) != set(LANGUAGES):
        raise ValueError("supply all five installed SDK adapters")
    load_typescript_adapter(adapters[TYPESCRIPT])
    for name, (version, digest) in PACKAGES.items():
        adapter = adapters[name]
        with Path(adapter["artifact"]).open("rb") as package:
            actual_digest = sha256(package.read()).hexdigest()
        if adapter["version"] != version or actual_digest != digest:
            raise ValueError(f"wrong package identity for {name}")
        if name in SOURCES and archive_source_digest(name, adapter["artifact"]) != SOURCES[name]:
            raise ValueError(f"wrong source tree for the {name} archive")
        argv = adapter["argv"]
        if not isinstance(argv, list) or not argv or not all(isinstance(part, str) and part for part in argv):
            raise ValueError(f"invalid adapter command for {name}")
        if not Path(argv[0]).is_absolute() or not Path(argv[0]).is_file():
            raise ValueError(f"expected an absolute adapter executable for {name}")
        if name == "go" and len(argv) != 1:
            raise ValueError("Go adapter command must be the installed executable")
        if name == "python" and (len(argv) != 3 or argv[1] != "-I"):
            raise ValueError("Python adapter command must use the installed interpreter with -I")
    return adapters


@contextmanager
def native(work, prefix, image=NATIVE_IMAGE, environment=()):
    name = f"{prefix}-failure-matrix-{uuid4().hex[:10]}"
    token = work / "runtime-token"
    token.write_text(secrets.token_hex(24))
    token.chmod(0o600)
    uid, gid = os.getuid(), os.getgid()
    args = [
        "docker", "run", "-d", "--rm", "--init", "--name", name, "--user", f"{uid}:{gid}",
        "--cpus", "1.5", "--memory", "1g", "--pids-limit", "256",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "-p", "127.0.0.1::8080",
        "--tmpfs", f"/fixture:rw,size=100m,uid={uid},gid={gid},mode=0700",
        "--mount", f"type=bind,src={token},dst=/fixture-token,readonly",
        "-e", "DB_CONNECTION=sqlite", "-e", "DB_DATABASE=/fixture/server.sqlite",
        *(flag for setting in environment for flag in ("-e", setting)),
        "--entrypoint", "/bin/sh", image, "-ec",
        'DW_AUTH_TOKEN=$(cat /fixture-token); export DW_AUTH_TOKEN; exec /usr/local/bin/durable-workflow-server',
    ]
    try:
        execute(args, stdout=subprocess.DEVNULL)
        address = execute(["docker", "port", name, "8080/tcp"], capture_output=True, text=True).stdout.strip()
        if not re.fullmatch(r"127\.0\.0\.1:\d+", address, re.ASCII):
            raise RuntimeError("Native did not map to loopback")
        endpoint = urlunsplit(("http", address, "", "", ""))
        deadline = time.monotonic() + 30
        while True:
            try:
                with urlopen(endpoint + "/api/ready", timeout=1):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Native did not become ready") from None
                time.sleep(0.2)
        yield {"PATH": os.environ.get("PATH", os.defpath), "DW_REPLAY_ENDPOINT": endpoint,
               "DW_REPLAY_TOKEN_FILE": str(token)}
    finally:
        subprocess.run(["docker", "stop", "-t", "4", name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False, timeout=12)


@contextmanager
def worker(adapter, role, queue, env, logs):
    with logs.open("wb") as output:
        process = subprocess.Popen([*adapter["argv"], "worker", role, queue], env=env,
                                   stdin=subprocess.DEVNULL, stdout=output, stderr=output)
        try:
            yield
            if process.poll() is not None:
                raise RuntimeError(f"{logs.stem} exited while the cell was running")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def invoke(adapter, env, *args):
    result = subprocess.run([*adapter["argv"], *args], env=env, capture_output=True,
                            check=False, text=True, timeout=50)
    if result.returncode != 0:
        raise RuntimeError(f"adapter {args[0]} exited {result.returncode}")
    return json.loads(result.stdout)


def go_identity(executable, env):
    report = execute(["go", "version", "-m", executable], env=env, capture_output=True, text=True)
    rows = [line.split() for line in report.stdout.splitlines()]
    dependencies = [(index, row) for index, row in enumerate(rows)
                    if row[:2] == ["dep", GO_MODULE]]
    if len(dependencies) != 1:
        raise RuntimeError("Go adapter must link the published SDK module exactly once")
    index, row = dependencies[0]
    following = rows[index + 1:index + 2]
    if len(row) != 4 or (following and following[0][:1] == ["=>"]):
        raise RuntimeError("Go adapter must link a public SDK version without a replacement")
    return {"module": row[1], "version": row[2], "sum": row[3]}


def installed_identity(language, adapter, env):
    if language == TYPESCRIPT:
        observed = invoke(adapter, env, "identity")
        with Path(adapter["artifact"]).open("rb") as package:
            tarball = sha256(package.read()).hexdigest()
        identity = {"version": observed.get("version"), "source_revision": adapter.get("source_revision"),
                    "tarball_sha256": tarball, "installed_sha256": observed.get("installed_sha256")}
    elif language == "go":
        identity = go_identity(adapter["argv"][0], env)
    elif language == "python":
        identity = invoke({"argv": [adapter["argv"][0], "-I", str(PYTHON_IDENTITY)]}, env)
    elif language == "php":
        identity = invoke(adapter, {**env, "DW_MATRIX_PACKAGE_ARCHIVE": adapter["artifact"]}, "identity")
    else:
        identity = invoke(adapter, env, "identity")
    assert_equal(identity, IDENTITIES[language], f"{language} installed SDK identity")
    return identity


def assert_equal(actual, expected, label):
    # JSON booleans must not compare equal to integer values.
    if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise RuntimeError(f"{label} differs from the golden fixture")


def expected_catch(expected):
    return {"exception_type": expected["exception_type"], "message": expected["message"],
            "non_retryable": expected["non_retryable"], "details_value": 7}


def check_cell(receipt, export, expected):
    events = [(event.get("event_type") or event["type"], event["payload"])
              for event in export["history_events"]]
    for kind in ("ActivityStarted", "ActivityFailed", "WorkflowCompleted"):
        if sum(event_type == kind for event_type, _ in events) != 1:
            raise RuntimeError(f"expected exactly one {kind}")
    if any(event_type == "ActivityRetryScheduled" for event_type, _ in events):
        raise RuntimeError("a non-retryable failure scheduled a retry")
    assert_equal(export["workflow"]["run_id"], receipt["run_id"], "export run identity")
    failure = next(payload for event_type, payload in events if event_type == "ActivityFailed")
    assert_equal(failure["attempt_number"], 1, "terminal activity attempt")
    persisted = {
        "exception_type": failure["exception_type"],
        "message": failure["message"],
        "non_retryable": failure["non_retryable"],
        "details": (failure.get("exception") or {}).get("details"),
    }
    assert_equal(persisted, expected, "committed failure envelope")
    assert_equal(receipt["observed"], expected_catch(expected), "SDK workflow catch")
    return {"run_id": receipt["run_id"], "attempts": 1, "committed": persisted, "caught": receipt["observed"]}


def run_cell(producer, consumer, adapters, env, work, expected):
    unique = f"failure-{producer}-{consumer}-{uuid4().hex[:10]}"
    workflow_queue = f"{unique}-workflow"
    activity_queue = f"{unique}-activity"
    identities = {role: installed_identity(language, adapters[language], env)
                  for role, language in (("producer", producer), ("consumer", consumer))}
    with (
        worker(adapters[producer], "activity", activity_queue, env, work / f"{unique}-producer.log"),
        worker(adapters[consumer], "workflow", workflow_queue, env, work / f"{unique}-consumer.log"),
    ):
        result = invoke(adapters[consumer], env, "run", workflow_queue, activity_queue, unique)
        assert_equal(result["workflow_id"], unique, "started workflow identity")
        export = invoke(adapters["rust"], env, "export", unique, result["run_id"])
        return {**check_cell(result, export, expected), "installed": identities}


def expected_failure():
    fixture = json.loads(FIXTURE.read_text())
    case = next(row for row in fixture["application_cases"] if row["id"] == CASE)
    if case["input"]["details_golden_case"] != "long_7":
        raise RuntimeError("the SDK observation must use the fixture's Avro long 7")
    return case["expected"]


def receipt_identity(scope, selected):
    packages = {sdk: {"version": version, "artifact_sha256": digest} for sdk, (version, digest) in PACKAGES.items()}
    packages[TYPESCRIPT] = {"version": TYPESCRIPT_PACKAGE[0], "artifact_sha256": TYPESCRIPT_PACKAGE[1],
                            "source_revision": TYPESCRIPT_REVISION}
    return {
        "schema": "durable-workflow.failure-envelope-pairwise/v1",
        "scope": scope,
        "selected_pairs": sorted(selected),
        "case": CASE,
        "runtime": {"version": NATIVE_VERSION, "image_index": f"sha256:{NATIVE_DIGEST}"},
        "packages": packages,
    }


def validate_receipt(receipt, *, allow_partial=False):
    scope = receipt.get("scope")
    if scope != "full" and (scope != "partial" or not allow_partial):
        raise RuntimeError("expected a full installed failure matrix receipt")
    selected = receipt["selected_pairs"]
    if not isinstance(selected, list) or not all(isinstance(pair, str) for pair in selected):
        raise RuntimeError("invalid pair selection")
    required = set(selected)
    if not required or not required <= ALL_PAIRS or len(required) != len(selected):
        raise RuntimeError("invalid pair selection")
    if scope == "full" and required != ALL_PAIRS:
        raise RuntimeError(f"full receipt must select all {len(ALL_PAIRS)} directions")
    metadata = {key: value for key, value in receipt.items() if key != "pairs"}
    assert_equal(metadata, receipt_identity(scope, required), "receipt metadata")
    if set(receipt["pairs"]) != required:
        raise RuntimeError("receipt directions differ from the selection")
    expected = expected_failure()
    for pair, cell in receipt["pairs"].items():
        producer, consumer = pair.split("->")
        run_id = cell.get("run_id")
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            raise RuntimeError(f"{pair}: run identity is not portable")
        assert_equal(cell, {
            "run_id": run_id,
            "attempts": 1,
            "committed": expected,
            "caught": expected_catch(expected),
            "installed": {"producer": IDENTITIES[producer], "consumer": IDENTITIES[consumer]},
        }, f"{pair} receipt")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("adapters", type=Path)
    parser.add_argument("--work", type=Path, required=True, help="private directory for local worker logs")
    parser.add_argument("--container-prefix", required=True)
    parser.add_argument("--pair", action="append", choices=[f"{a}:{b}" for a, b in permutations(LANGUAGES, 2)])
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", args.container_prefix):
        parser.error("container prefix must start with a letter and contain only lowercase letters, digits or dashes")
    adapters = load_adapters(args.adapters)
    expected = expected_failure()
    if args.pair:
        scope, pairs = "partial", [tuple(pair.split(":")) for pair in dict.fromkeys(args.pair)]
    else:
        scope, pairs = "full", list(permutations(LANGUAGES, 2))
    receipt = {
        **receipt_identity(scope, (f"{a}->{b}" for a, b in pairs)),
        "pairs": {},
    }
    args.work.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_dir = Path(tempfile.mkdtemp(dir=args.work, prefix="failure-matrix-"))
    with (
        tempfile.TemporaryDirectory(dir=args.work, prefix="native-") as runtime_dir,
        native(Path(runtime_dir), args.container_prefix) as env,
    ):
        for producer, consumer in pairs:
            key = f"{producer}->{consumer}"
            try:
                receipt["pairs"][key] = run_cell(producer, consumer, adapters, env, log_dir, expected)
            except (RuntimeError, subprocess.TimeoutExpired, KeyError, ValueError) as error:
                raise RuntimeError(f"{key}: {error}. Worker logs: {log_dir}") from None
            print(f"{key}: preserved the failure envelope in one attempt", flush=True)
    output = log_dir / "receipt.json"
    validate_receipt(receipt, allow_partial=True)
    output.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    print(f"Receipt: {output}")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
