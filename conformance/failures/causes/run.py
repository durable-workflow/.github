"""Run the cross-SDK portable activity failure cause pairings on a disposable Native."""

import argparse
from contextlib import contextmanager
from itertools import product
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time
from urllib.parse import urlunsplit
from urllib.request import Request, urlopen
from uuid import uuid4

FIXTURE = Path(__file__).resolve().parents[1] / "activity-failure-causes-v1.json"
LANGUAGES = ("go", "php", "python", "rust")
ENVELOPE_SCHEMA = "durable-workflow.portable.history-export"
ENVELOPE_QUERY = f"?schema={ENVELOPE_SCHEMA}&schema_version=1"
ENVELOPE_MEMBERS = {"schema", "schema_version", "replay_body", "integrity"}
TOP_LEVEL = {"exception_type": "ledger.limit_exceeded", "message": "The ledger limit was exceeded"}
# The shared Avro golden vector long_7, as in failure-envelope-v1.json.
DETAILS = {"codec": "avro", "blob": "wwHioz3/VYAiNwQO"}
IMAGE_REFERENCE = re.compile(r"[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9._-]+)?(@sha256:[0-9a-f]{64})?", re.ASCII)


def execute(command, **kwargs):
    return subprocess.run(command, check=True, timeout=60, **kwargs)


def load_fixture():
    fixture = json.loads(FIXTURE.read_text())
    if encoded_bytes(fixture["causes"]) != fixture["encoded_causes_bytes"]:
        raise RuntimeError("the fixture's encoded byte count is stale")
    return fixture


def encoded_bytes(causes):
    """Compact JSON with literal non-ASCII and solidus, as Native measures."""
    return len(json.dumps(causes, ensure_ascii=False, separators=(",", ":")).encode())


def expected_catch(fixture):
    return {**TOP_LEVEL, "non_retryable": True, "details_value": 7, "causes": fixture["causes"]}


def load_adapters(path):
    adapters = json.loads(path.read_text())
    if not isinstance(adapters, dict) or len(adapters) < 2 or not set(adapters) <= set(LANGUAGES):
        raise ValueError(f"supply at least two adapters keyed by {', '.join(LANGUAGES)}")
    for name, adapter in adapters.items():
        argv = adapter.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(part, str) and part for part in argv):
            raise ValueError(f"invalid adapter command for {name}")
        if not Path(argv[0]).is_absolute() or not Path(argv[0]).is_file():
            raise ValueError(f"expected an absolute adapter executable for {name}")
        if not isinstance(adapter.get("version"), str) or not adapter["version"]:
            raise ValueError(f"name the {name} SDK version or commit under version")
    return adapters


@contextmanager
def native(work, prefix, image):
    name = f"{prefix}-failure-causes-{uuid4().hex[:10]}"
    token = work / "runtime-token"
    token.write_text(secrets.token_hex(24))
    token.chmod(0o600)
    uid, gid = os.getuid(), os.getgid()
    args = [
        "docker", "run", "-d", "--rm", "--init", "--name", name, "--user", f"{uid}:{gid}",
        "--cpus", "2", "--memory", "1g", "--pids-limit", "256",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "-p", "127.0.0.1::8080",
        "--tmpfs", f"/fixture:rw,size=100m,uid={uid},gid={gid},mode=0700",
        "--mount", f"type=bind,src={token},dst=/fixture-token,readonly",
        "-e", "DB_CONNECTION=sqlite", "-e", "DB_DATABASE=/fixture/server.sqlite",
        "-e", "DW_ACTIVITY_FAILURE_CAUSES_ENABLED=true", "-e", "DW_ENV_AUDIT_STRICT=1",
        "-e", "DW_RUST_EXPERIMENTAL=1",
        "--entrypoint", "/bin/sh", image, "-ec",
        'DW_AUTH_TOKEN=$(cat /fixture-token); export DW_AUTH_TOKEN; exec /usr/local/bin/durable-workflow-server',
    ]
    try:
        execute(args, stdout=subprocess.DEVNULL)
        address = execute(["docker", "port", name, "8080/tcp"], capture_output=True, text=True).stdout.split()[0]
        if not re.fullmatch(r"127\.0\.0\.1:\d+", address, re.ASCII):
            raise RuntimeError("Native did not map to loopback")
        endpoint = urlunsplit(("http", address, "", "", ""))
        deadline = time.monotonic() + 60
        while True:
            try:
                with urlopen(endpoint + "/api/ready", timeout=1):
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Native did not become ready") from None
                time.sleep(0.2)
        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": os.environ.get("HOME", "/tmp"),
               "DW_REPLAY_ENDPOINT": endpoint, "DW_REPLAY_TOKEN_FILE": str(token)}
        descriptor = server_json(env, "/api/cluster/info")["worker_protocol"]["server_capabilities"]
        if (descriptor.get("activity_failure_cause_chain") or {}).get("version") != 1:
            raise RuntimeError("Native does not advertise the v1 cause descriptor")
        yield env
    finally:
        subprocess.run(["docker", "stop", "-t", "4", name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False, timeout=12)


def server_json(env, path):
    token = Path(env["DW_REPLAY_TOKEN_FILE"]).read_text().strip()
    request = Request(env["DW_REPLAY_ENDPOINT"] + path, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json",
        "X-Durable-Workflow-Control-Plane-Version": "2"})
    with urlopen(request, timeout=10) as response:
        return json.loads(response.read())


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
                            check=False, text=True, timeout=90)
    if result.returncode != 0:
        raise RuntimeError(f"adapter {args[0]} exited {result.returncode}")
    lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
    if not lines:
        raise RuntimeError(f"adapter {args[0]} printed no JSON")
    return json.loads(lines[-1])


def assert_equal(actual, expected, label):
    # JSON booleans must not compare equal to integer values.
    if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise RuntimeError(f"{label} differs from the fixture")


def check_envelope(envelope, run_id, fixture):
    """The retained retry and terminal events of one portable export."""
    if not isinstance(envelope, dict) or set(envelope) != ENVELOPE_MEMBERS:
        raise RuntimeError("the export is not the four-member portable envelope")
    assert_equal([envelope["schema"], envelope["schema_version"]], [ENVELOPE_SCHEMA, 1], "envelope revision")
    body = envelope["replay_body"]
    assert_equal(body["workflow"]["run_id"], run_id, "export run identity")
    events = [(event.get("event_type") or event.get("type"), event["payload"]) for event in body["history_events"]]
    retries = [payload for kind, payload in events if kind == "ActivityRetryScheduled"]
    failures = [payload for kind, payload in events if kind == "ActivityFailed"]
    if len(retries) != 1 or len(failures) != 1:
        raise RuntimeError("expected one ActivityRetryScheduled and one ActivityFailed")
    retry, failure = retries[0], failures[0]
    assert_equal(retry["retry_after_attempt"], 1, "retried attempt")
    assert_equal(failure["attempt_number"], 2, "terminal attempt")
    assert_equal(retry["retry_policy"]["non_retryable_error_types"], [fixture["nested_type_in_retry_policy"]],
                 "retry policy")
    for payload, stop, label in ((retry, False, "ActivityRetryScheduled"), (failure, True, "ActivityFailed")):
        exception = payload["exception"]
        assert_equal(exception.get("causes"), fixture["causes"], f"{label} causes")
        assert_equal(encoded_bytes(exception["causes"]), fixture["encoded_causes_bytes"], f"{label} cause bytes")
        assert_equal({"exception_type": exception["type"], "message": exception["message"]}, TOP_LEVEL,
                     f"{label} outer exception")
        # Some producers omit a false flag; absence means retryable.
        assert_equal(exception.get("non_retryable", False), stop, f"{label} flag")
        assert_equal(exception["details"], DETAILS, f"{label} Avro details")
    for payload in (retry, failure):
        if "causes" in ((payload.get("activity") or {}).get("exception") or {}):
            raise RuntimeError("the activity snapshot copied the cause list")
    return body


def without_export_time(body):
    return {key: value for key, value in body.items() if key != "exported_at"}


def run_cell(producer, consumer, adapters, env, logs, fixture):
    unique = f"causes-{producer}-{consumer}-{uuid4().hex[:10]}"
    workflow_queue, activity_queue = f"{unique}-workflow", f"{unique}-activity"
    with (
        worker(adapters[producer], "activity", activity_queue, env, logs / f"{unique}-producer.log"),
        worker(adapters[consumer], "workflow", workflow_queue, env, logs / f"{unique}-consumer.log"),
    ):
        result = invoke(adapters[consumer], env, "run", workflow_queue, activity_queue, unique)
    assert_equal(result["workflow_id"], unique, "started workflow identity")
    run_id = result["run_id"]
    assert_equal(result["observed"], expected_catch(fixture), f"{consumer} workflow catch")
    served = server_json(env, f"/api/workflows/{unique}/runs/{run_id}/history/export{ENVELOPE_QUERY}")
    (logs / f"{unique}-export-native.json").write_text(json.dumps(served, ensure_ascii=False))
    reference = check_envelope(served, run_id, fixture)
    exports = {}
    for exporter in adapters:
        path = logs / f"{unique}-export-{exporter}.json"
        invoke(adapters[exporter], env, "export", unique, run_id, str(path))
        body = check_envelope(json.loads(path.read_text()), run_id, fixture)
        # Each fetch stamps its own exported_at; everything else must match.
        assert_equal(without_export_time(body), without_export_time(reference), f"{exporter} export body")
        exports[exporter] = path
    replays = []
    for exporter, replayer in product(adapters, repeat=2):
        observed = invoke(adapters[replayer], env, "replay", str(exports[exporter]))["observed"]
        assert_equal(observed, expected_catch(fixture), f"{exporter} export replayed by {replayer}")
        replays.append(f"{exporter}->{replayer}")
    return {"run_id": run_id, "attempts": 2, "retained_events": ["ActivityRetryScheduled", "ActivityFailed"],
            "caught": expected_catch(fixture), "export_replay": replays}


def receipt_identity(image, image_id, server_commit, adapters, pairs):
    return {
        "schema": "durable-workflow.activity-failure-causes-pairwise/v1",
        "fixture": FIXTURE.name,
        "runtime": {"image": image, "image_id": image_id, "server_commit": server_commit,
                    "settings": {"DW_ACTIVITY_FAILURE_CAUSES_ENABLED": "true",
                                 "DW_ENV_AUDIT_STRICT": "1"}},
        "sdks": {name: adapter["version"] for name, adapter in sorted(adapters.items())},
        "selected_pairs": sorted(f"{a}->{b}" for a, b in pairs),
    }


def validate_receipt(receipt, fixture):
    selected = receipt["selected_pairs"]
    if set(receipt["pairs"]) != set(selected):
        raise RuntimeError("receipt directions differ from the selection")
    sdks = sorted(receipt["sdks"])
    for pair, cell in receipt["pairs"].items():
        if "error" in cell:
            raise RuntimeError(f"{pair} failed: {cell['error']}")
        assert_equal(cell["caught"], expected_catch(fixture), f"{pair} catch")
        assert_equal(sorted(cell["export_replay"]), sorted(f"{a}->{b}" for a, b in product(sdks, repeat=2)),
                     f"{pair} export and replay grid")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("adapters", type=Path)
    parser.add_argument("--image", required=True, help="Native image with the cause gates")
    parser.add_argument("--server-commit", required=True, help="server commit the image was built from")
    parser.add_argument("--work", type=Path, required=True, help="private directory for logs and exports")
    parser.add_argument("--container-prefix", required=True)
    parser.add_argument("--pair", action="append", help="producer:reader; default every ordered pair")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", args.container_prefix):
        parser.error("container prefix must start with a letter and contain only lowercase letters, digits or dashes")
    if not IMAGE_REFERENCE.fullmatch(args.image):
        parser.error("expected a Docker image reference")
    fixture = load_fixture()
    adapters = load_adapters(args.adapters)
    pairs = (list(dict.fromkeys(tuple(pair.split(":")) for pair in args.pair)) if args.pair
             else list(product(sorted(adapters), repeat=2)))
    if any(len(pair) != 2 or not set(pair) <= set(adapters) for pair in pairs):
        parser.error("pairs must name two supplied adapters as producer:reader")
    image_id = execute(["docker", "image", "inspect", args.image, "--format", "{{.Id}}"],
                       capture_output=True, text=True).stdout.strip()
    receipt = {**receipt_identity(args.image, image_id, args.server_commit, adapters, pairs), "pairs": {}}
    args.work.mkdir(mode=0o700, parents=True, exist_ok=True)
    logs = Path(tempfile.mkdtemp(dir=args.work, prefix="causes-"))
    with (
        tempfile.TemporaryDirectory(dir=args.work, prefix="native-") as runtime,
        native(Path(runtime), args.container_prefix, args.image) as env,
    ):
        for producer, consumer in pairs:
            key = f"{producer}->{consumer}"
            try:
                receipt["pairs"][key] = run_cell(producer, consumer, adapters, env, logs, fixture)
                print(f"{key}: causes preserved through retry, catch, export and replay", flush=True)
            except (RuntimeError, subprocess.TimeoutExpired, KeyError, TypeError, ValueError) as error:
                receipt["pairs"][key] = {"error": str(error)}
                print(f"{key}: FAILED {error}", flush=True)
    output = logs / "receipt.json"
    output.write_text(json.dumps(receipt, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    print(f"Receipt: {output}. Logs: {logs}")
    validate_receipt(receipt, fixture)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
