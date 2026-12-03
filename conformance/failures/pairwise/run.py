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
import tempfile
import time
from urllib.parse import urlunsplit
from urllib.request import urlopen
from uuid import uuid4
from zipfile import ZipFile

NATIVE_VERSION = "3.35.0"
NATIVE_DIGEST = "c23dd7b7e288fab2c69d04e6e837998d3f4684e4140a02247d8db16aa5097ec0"
NATIVE_IMAGE = f"ghcr.io/durable-workflow/server@sha256:{NATIVE_DIGEST}"
PACKAGES = {
    "go": ("v0.1.0", "e4770f181606c9121fbad36547c30a955d74254c4306e0e4d511f51d37b752f7"),
    "php": ("3.46.0", "86de7495ef2e2d6bdefe315fdb2fa2e45078b7b1c0e3d4a8ea3d2e296a5da984"),
    "python": ("2.39.0", "acbe89fdb3d9ae142e1602b70544261bc7648f8fbe8529f2014db6ca7f2d6a90"),
    "rust": ("5.5.2", "3e1944c3a2a2bdb882108e0ee1f8cdbff3136e0cc0da13f295b759dda1b73bb7"),
}
GO_MODULE = "go.durable-workflow.com/sdk"
PHP_REFERENCE = "bbb47d6a6fdb7f3a27e301584db8a7a1949ed253"
SOURCES = {
    "php": "26e135ca1b684f21c42a4f6b99509001b349ea89e57dc3bd6063fa0e0d2e9c85",
    "python": "9e7eb1016cbf8bfda719df39ce6539350baea8f7db84462f8a6729dc7265f608",
}
IDENTITIES = {
    "go": {"module": GO_MODULE, "version": "v0.1.0", "sum": "h1:ptLKJE9/qwv0zJIrTz5IM4/eiu+APK2xm/pK7ycXpG4="},
    "php": {"version": "3.46.0", "reference": PHP_REFERENCE, "dist_reference": PHP_REFERENCE,
            "dist_type": "zip", "installation_source": "dist", "archive_sha256": PACKAGES["php"][1],
            "sources_sha256": SOURCES["php"]},
    "python": {"version": "2.39.0", "index_install": True, "sources_sha256": SOURCES["python"]},
    "rust": {"version": "5.5.2", "checksum": PACKAGES["rust"][1]},
}
CASE = "retryable_outer_classification_keeps_inner_stop"
GO_RECEIVER_GAP = "Go v0.1.0 cannot catch a terminal activity failure in a workflow."
CAUSE_GAP = "The portable cause carrier is tracked in durable-workflow/server#1477."
FIXTURE = Path(__file__).resolve().parents[1] / "failure-envelope-v1.json"
PYTHON_IDENTITY = Path(__file__).resolve().with_name("python_identity.py")
RUN_ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
ALL_PAIRS = {f"{producer}->{consumer}" for producer, consumer in permutations(PACKAGES, 2)}


def execute(command, **kwargs):
    return subprocess.run(command, check=True, timeout=60, **kwargs)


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
    manifest = "".join(f"{name}\0{digest}\n" for name, digest in sorted(files.items()))
    return sha256(manifest.encode()).hexdigest()


def load_adapters(path):
    adapters = json.loads(path.read_text())
    if set(adapters) != PACKAGES.keys():
        raise ValueError("supply all four installed SDK adapters")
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
def native(work, prefix):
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
        "--entrypoint", "/bin/sh", NATIVE_IMAGE, "-ec",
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
        raise RuntimeError("Go producer must link the published SDK module exactly once")
    index, row = dependencies[0]
    following = rows[index + 1:index + 2]
    if len(row) != 4 or (following and following[0][:1] == ["=>"]):
        raise RuntimeError("Go producer must link a public SDK version without a replacement")
    return {"module": row[1], "version": row[2], "sum": row[3]}


def installed_identity(language, adapter, env):
    if language == "go":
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
    return {
        "schema": "durable-workflow.failure-envelope-pairwise/v1",
        "scope": scope,
        "selected_pairs": sorted(selected),
        "case": CASE,
        "runtime": {"version": NATIVE_VERSION, "image_index": f"sha256:{NATIVE_DIGEST}"},
        "packages": {sdk: {"version": version, "artifact_sha256": digest}
                     for sdk, (version, digest) in PACKAGES.items()},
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
        raise RuntimeError("full receipt must select all 12 directions")
    metadata = {key: value for key, value in receipt.items() if key not in {"pairs", "unqualified"}}
    assert_equal(metadata, receipt_identity(scope, required), "receipt metadata")
    go_gaps = {pair: GO_RECEIVER_GAP for pair in required if pair.endswith("->go")}
    assert_equal(receipt["unqualified"], {"portable_cause": CAUSE_GAP, **go_gaps}, "open qualification gaps")
    if set(receipt["pairs"]) != required - go_gaps.keys():
        raise RuntimeError("receipt is missing a supported direction or claims an unqualified direction")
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
    parser.add_argument("--pair", action="append", choices=[f"{a}:{b}" for a, b in permutations(PACKAGES, 2)])
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", args.container_prefix):
        parser.error("container prefix must start with a letter and contain only lowercase letters, digits or dashes")
    adapters = load_adapters(args.adapters)
    expected = expected_failure()
    pairs = [tuple(pair.split(":")) for pair in dict.fromkeys(args.pair)] if args.pair else list(permutations(PACKAGES, 2))
    receipt = {
        **receipt_identity("partial" if args.pair else "full", (f"{a}->{b}" for a, b in pairs)),
        "pairs": {},
        "unqualified": {"portable_cause": CAUSE_GAP},
    }
    args.work.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_dir = Path(tempfile.mkdtemp(dir=args.work, prefix="failure-matrix-"))
    with (
        tempfile.TemporaryDirectory(dir=args.work, prefix="native-") as runtime_dir,
        native(Path(runtime_dir), args.container_prefix) as env,
    ):
        for producer, consumer in pairs:
            key = f"{producer}->{consumer}"
            if consumer == "go":
                receipt["unqualified"][key] = GO_RECEIVER_GAP
                continue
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
