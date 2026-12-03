"""Run the replay-clock conformance case against exact published SDK releases.

Each binding replays the shared vectors-v1.json history with each case's
WorkerReplayClock v1 carrier and reports replay_now() at entry, after an
activity and after each timer in a deadline loop. This script installs the selected releases in
throwaway containers, runs the thin per-binding runners and compares every
observation with the vectors. A release that predates the entry carrier is
reported as not yet released rather than failed.

``--case condition-resolution --live`` also starts disposable Native Servers
and runs each service SDK's live scenarios against them. Each scenario's
first-execution, cold-replacement and offline-replay reads are checked against
the run's own exported history.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
VECTORS = HERE / "vectors-v1.json"
CASES = {
    "scalar": HERE / "vectors-v1.json",
    "grouped-child": HERE / "vectors-grouped-child-v1.json",
    "mixed-group": HERE / "vectors-mixed-group-v1.json",
    "selection": HERE / "vectors-selection-v1.json",
    "condition": HERE / "vectors-condition-v1.json",
    "signal": HERE / "vectors-signal-v1.json",
    "condition-resolution": HERE / "vectors-condition-resolution-v1.json",
}
SCHEMAS = {
    "durable-workflow.replay-clock-conformance/v1",
    "durable-workflow.replay-clock-grouped-child-conformance/v1",
    "durable-workflow.replay-clock-mixed-group-conformance/v1",
    "durable-workflow.replay-clock-selection-conformance/v1",
    "durable-workflow.replay-clock-condition-conformance/v1",
    "durable-workflow.replay-clock-signal-conformance/v1",
    "durable-workflow.replay-clock-condition-resolution-conformance/v1",
}
BINDINGS = ("python", "rust", "php", "embedded-worker-protocol")
VERSION_ENV = {
    "python": "DW_PYTHON_SDK_VERSION",
    "rust": "DW_RUST_SDK_VERSION",
    "php": "DW_PHP_SDK_VERSION",
    "embedded-worker-protocol": "DW_WORKFLOW_PHP_VERSION",
}
_VERSION = re.compile(r"\d+\.\d+\.\d+")
# Same patched pip the published cancellation runners pin before installing.
_PIP = ("pip @ https://files.pythonhosted.org/packages/3f/06/3e4420302363fbb71be3c7f35ce042f54bfca330e3e66b3a2e3c4cca579f/"
        "pip-26.2.2-py3-none-any.whl#sha256=fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70")


def load_vectors(path: Path = VECTORS) -> dict[str, Any]:
    vectors = json.loads(path.read_text(encoding="utf-8"))
    if vectors.get("schema") not in SCHEMAS:
        raise SystemExit(f"{path}: unexpected schema {vectors.get('schema')!r}")
    return vectors


def version_tuple(version: str) -> tuple[int, int, int]:
    if not isinstance(version, str) or _VERSION.fullmatch(version) is None:
        raise ValueError(f"exact release version required, got {version!r}")
    major, minor, patch = (int(part) for part in version.split("."))
    return major, minor, patch


def released(vectors: dict[str, Any], binding: str, version: str) -> bool:
    """Whether this exact release is newer than the last one without the carrier."""
    return version_tuple(version) > version_tuple(vectors["requires_newer_than"][binding])


def expected_for(vectors: dict[str, Any], binding: str, case_id: str) -> dict[str, Any]:
    case = next(case for case in vectors["cases"] if case["id"] == case_id)
    override = vectors.get("binding_overrides", {}).get(binding, {}).get(case_id, {})
    return {**case["expected"], **override}


def applicable_cases(vectors: dict[str, Any], binding: str) -> list[str]:
    """The case IDs this binding can author; a case without ``bindings`` applies to all."""
    return [case["id"] for case in vectors["cases"] if binding in case.get("bindings", BINDINGS)]


def compare(vectors: dict[str, Any], binding: str, observations: dict[str, Any]) -> list[str]:
    """Return every mismatch between a binding's observations and the vectors."""
    mismatches: list[str] = []
    case_ids = applicable_cases(vectors, binding)
    if sorted(observations) != sorted(case_ids):
        mismatches.append(f"{binding}: observed cases {sorted(observations)} != {sorted(case_ids)}")
    for case_id in case_ids:
        observed = observations.get(case_id)
        if not isinstance(observed, dict):
            mismatches.append(f"{binding}/{case_id}: expected an observation object")
            continue
        for key, value in expected_for(vectors, binding, case_id).items():
            if observed.get(key, "<missing>") != value:
                actual = observed.get(key, "<missing>")
                mismatches.append(f"{binding}/{case_id}/{key}: expected {value!r}, observed {actual!r}")
    return mismatches


# Each container gets a private tmpfs owned by the invoking user. The venv, the
# source copy, HOME and the package caches live there, never in a shared,
# world-writable directory.
SCRATCH = "/scratch"
PROJECT = "/project"
CASE_VECTORS = "/case/vectors-v1.json"


# A live run joins its runner to the Native container's network namespace, so
# the Server is reached on loopback and no port is published.
Live = tuple[str, str]
LIVE_URL = "http://127.0.0.1:8080"
NATIVE_TOKEN = "conformance-token"


def _docker(name: str, image: str, mounts: list[tuple[Path, str, str]], script: str, env: dict[str, str],
            network: str | None = None) -> str:
    uid, gid = os.getuid(), os.getgid()
    command = ["docker", "run", "--rm", "--init", "--cpus", "2", "--memory", "4g", "--pids-limit", "1024", "--name", name,
               "-u", f"{uid}:{gid}",
               "--tmpfs", f"{SCRATCH}:rw,exec,nosuid,nodev,size=2g,mode=0700,uid={uid},gid={gid}",
               "-e", f"HOME={SCRATCH}"]
    if network is not None:
        command += ["--network", f"container:{network}"]
    for key, value in env.items():
        command += ["-e", f"{key}={value}"]
    for source, target, mode in mounts:
        command += ["-v", f"{source}:{target}:{mode}"]
    command += [image, "sh", "-ec", script]
    result = subprocess.run(command, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        # PHP CLI reports fatal errors on stdout, so keep the tail of both streams.
        raise RuntimeError(f"{name} failed ({result.returncode}):\n{result.stdout[-2000:]}\n{result.stderr[-4000:]}")
    lines = result.stdout.strip().splitlines()
    return lines[-1] if lines else ""


def _live_args(live: Live | None) -> tuple[str, dict[str, str], str | None]:
    """The runner arguments, environment and network for a live run (none offline)."""
    if live is None:
        return "", {}, None
    network, profile = live
    return f" --live {LIVE_URL} {profile}", {"DURABLE_WORKFLOW_AUTH_TOKEN": NATIVE_TOKEN}, network


def _run_python(name: str, version: str | None, source: Path | None, vectors_file: str = "vectors-v1.json",
                live: Live | None = None) -> str:
    case = (HERE, "/case", "ro")
    install = f"{SCRATCH}/sdk" if source else f"durable-workflow=={version}"
    mounts = [case] + ([(source, "/sdk", "ro")] if source else [])
    # A source build writes metadata, so it builds from a private copy.
    copy = (f"mkdir {SCRATCH}/sdk && tar -C /sdk --exclude=./.venv --exclude=./.git -cf - . | "
            f"tar -C {SCRATCH}/sdk -xf - && " if source else "")
    venv = f"{SCRATCH}/venv"
    arguments, env, network = _live_args(live)
    script = (f"{copy}python -m venv {venv} && {venv}/bin/pip -q install --disable-pip-version-check "
              f"--no-deps --upgrade '{_PIP}' && {venv}/bin/pip -q install --no-cache-dir '{install}' && "
              f"{venv}/bin/python -I /case/python/runner.py /case/{vectors_file}{arguments}")
    return _docker(name, "python:3.12-slim", mounts, script, env, network)


def _run_rust(name: str, version: str | None, source: Path | None, work: Path,
              vectors_file: str = "vectors-v1.json", live: Live | None = None) -> str:
    project = work / "rust"
    # A second live profile reuses the project and its build.
    shutil.copytree(HERE / "rust", project, dirs_exist_ok=True)
    dependency = '{ path = "/sdk" }' if source else f'"={version}"'
    (project / "Cargo.toml").write_text(
        (project / "Cargo.toml.in").read_text(encoding="utf-8").replace("@DURABLE_WORKFLOW@", dependency),
        encoding="utf-8")
    mounts = [(HERE, "/case", "ro"), (project, PROJECT, "rw")] + ([(source, "/sdk", "ro")] if source else [])
    arguments, env, network = _live_args(live)
    script = f"cd {PROJECT} && cargo run -q --release -- /case/{vectors_file}{arguments}"
    return _docker(name, "rust:1.86.0", mounts, script,
                   {"CARGO_HOME": f"{SCRATCH}/cargo", "CARGO_BUILD_JOBS": "2",
                    "DW_RUST_SDK_VERSION": version or "source", **env}, network)


def _run_php(name: str, binding: str, version: str | None, source: Path | None, work: Path,
             vectors_file: str = "vectors-v1.json", live: Live | None = None) -> str:
    package = "durable-workflow/sdk" if binding == "php" else "durable-workflow/workflow"
    project = work / binding
    if not (project / "vendor").is_dir():
        shutil.copytree(HERE / "php", project, dirs_exist_ok=True)
        repositories = [{"type": "path", "url": "/sdk", "options": {"symlink": False}}] if source else []
        (project / "composer.json").write_text(
            (project / "composer.json.in").read_text(encoding="utf-8")
            .replace("@REQUIRE@", json.dumps({package: "*@dev" if source else version}))
            .replace("@REPOSITORIES@", json.dumps(repositories)), encoding="utf-8")
        mounts = [(project, PROJECT, "rw")] + ([(source, "/sdk", "ro")] if source else [])
        _docker(f"{name}-install", "composer:2.10.3", mounts,
                f"cd {PROJECT} && composer install -q --no-interaction --no-dev --ignore-platform-req=ext-*",
                {"COMPOSER_HOME": f"{SCRATCH}/composer"})
    runner = "sdk-runner.php" if binding == "php" else "embedded-runner.php"
    arguments, env, network = _live_args(live)
    return _docker(name, "php:8.4-cli", [(HERE, "/case", "ro"), (project, PROJECT, "ro")],
                   f"cd {PROJECT} && php {runner} /case/{vectors_file}{arguments}", env, network)


def _run_binding(binding: str, version: str | None, source: Path | None, work: Path,
                 prefix: str = "dw-replay-clock", vectors_file: str = "vectors-v1.json",
                 live: Live | None = None) -> dict[str, Any]:
    name = f"{prefix}-{binding}-{live[1] + '-' if live else ''}{os.getpid()}"
    if binding == "python":
        output = _run_python(name, version, source, vectors_file, live)
    elif binding == "rust":
        output = _run_rust(name, version, source, work, vectors_file, live)
    else:
        output = _run_php(name, binding, version, source, work, vectors_file, live)
    report = json.loads(output)
    if not isinstance(report, dict) or not isinstance(report.get("observations"), dict):
        raise ValueError(f"{binding}: runner printed no observations")
    return report


def evaluate(vectors: dict[str, Any], binding: str, version: str | None, source: Path | None, work: Path,
             prefix: str = "dw-replay-clock", vectors_file: str = "vectors-v1.json",
             natives: dict[str, str] | None = None) -> dict[str, Any]:
    """Run one binding and record its outcome; a crashed binding is an error, not an abort.

    With ``natives`` (live profile -> Native container), the binding runs the
    vectors' live scenarios against those Servers instead of the recorded cases.
    """
    label = "source" if source else version
    live = natives is not None
    if binding not in (LIVE_BINDINGS if live else vectors.get("bindings", BINDINGS)) or (
            live and not live_scenarios(vectors, binding)):
        # The authoring surface has no such primitive (for example a durable
        # signal wait in the Python and PHP SDKs); nothing is replayed.
        return {"status": "not_applicable", "version": label}
    if source is None and not released(vectors, binding, version or ""):
        return {"status": "not_yet_released", "version": version,
                "requires_newer_than": vectors["requires_newer_than"][binding]}
    try:
        if natives is None:
            report = _run_binding(binding, version, source, work, prefix, vectors_file)
        else:
            observations: dict[str, Any] = {}
            profiles = sorted({scenario["native_profile"] for scenario in live_scenarios(vectors, binding)})
            for profile in profiles:
                report = _run_binding(binding, version, source, work, prefix, vectors_file,
                                      (natives[profile], profile))
                observations.update(report["observations"])
            report = {**report, "observations": observations}
    except (OSError, RuntimeError, ValueError) as error:
        return {"status": "error", "version": label, "error": str(error)}
    mismatches = (check_live(vectors, binding, report["observations"]) if live
                  else compare(vectors, binding, report["observations"]))
    return {"status": "fail" if mismatches else "pass", "version": label,
            "reported_version": report.get("sdk_version"), "mismatches": mismatches,
            "observations": _summary(report["observations"]) if live else report["observations"],
            **({"_exports": report["observations"]} if live else {})}


# ---------------------------------------------------------------------------
# Live condition-resolution scenarios (.github#525)
#
# Instants on a live Server differ between runs, so a live scenario is checked
# against the rules applied to its own exported history: a ConditionWaitSatisfied
# carrying a valid v1 clock moves the portable clock to its resolved_at, one
# without a clock keeps the prior value. The first execution's read (persisted
# by the echo activity), the cold replacement's read (the run's result) and the
# offline replay of the export must all equal that value.

LIVE_BINDINGS = ("python", "rust", "php")
RESOLUTION_SCHEMA_ID = "durable-workflow.condition-wait-resolution-clock/v1"
_CANONICAL = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")


def live_scenarios(vectors: dict[str, Any], binding: str) -> list[dict[str, Any]]:
    return [scenario for scenario in vectors.get("live", {}).get("scenarios", []) if binding in scenario["bindings"]]


def _clock(payload: dict[str, Any]) -> str | None:
    """A valid v1 resolution clock's instant, else None."""
    value = payload.get("condition_wait_resolution_clock")
    if not isinstance(value, dict) or value.get("schema") != RESOLUTION_SCHEMA_ID:
        return None
    text = value.get("resolved_at")
    return text if isinstance(text, str) and _CANONICAL.fullmatch(text) else None


def _at(event: dict[str, Any]) -> str:
    """An event's recorded time in the canonical UTC microsecond form."""
    from datetime import UTC, datetime

    text = str(event.get("recorded_at") or event.get("timestamp"))
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _type(event: dict[str, Any]) -> Any:
    """History pages name the type ``event_type``; exports name it ``type``."""
    return event.get("event_type", event.get("type"))


def _of(history: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [event for event in history if _type(event) == event_type]


def _position(history: list[dict[str, Any]], event: dict[str, Any]) -> int:
    return next(index for index, row in enumerate(history) if row is event)


def _summary(observations: dict[str, Any]) -> dict[str, Any]:
    """Keep the results and the clock-bearing events, not whole histories."""
    kept = ("ConditionWaitOpened", "ConditionWaitSatisfied", "ConditionWaitTimedOut", "SignalReceived",
            "TimerFired", "UpdateAccepted", "UpdateApplied", "UpdateCompleted")
    summary = {}
    for scenario_id, observed in observations.items():
        if not isinstance(observed, dict):
            summary[scenario_id] = observed
            continue
        history = observed.get("history") or []
        summary[scenario_id] = {
            "workflow_id": observed.get("workflow_id"), "run_id": observed.get("run_id"),
            "result": observed.get("result"), "offline_result": observed.get("offline_result"),
            **({"false_wake": false_wake_path(history)} if "false-wake" in scenario_id else {}),
            "events": [{"event_type": _type(event), "recorded_at": _at(event),
                        "payload": {key: value for key, value in (event.get("payload") or {}).items()
                                    if key.startswith("condition_") or key in {"timer_kind", "signal_name",
                                                                                  "update_name", "timeout_seconds"}}}
                       for event in history if _type(event) in kept],
        }
    return summary


def check_live(vectors: dict[str, Any], binding: str, observations: dict[str, Any]) -> list[str]:
    """Every contract mismatch in a binding's live observations."""
    mismatches = []
    for scenario in live_scenarios(vectors, binding):
        observed = observations.get(scenario["id"])
        label = f"{binding}/live/{scenario['id']}"
        if not isinstance(observed, dict) or not isinstance(observed.get("result"), dict):
            mismatches.append(f"{label}: no live observation")
            continue
        try:
            mismatches += [f"{label}: {problem}" for problem in _check_scenario(vectors["workflow"], scenario, observed)]
        except (KeyError, StopIteration, TypeError, ValueError) as error:
            mismatches.append(f"{label}: unexpected history or result shape ({error!r})")
    return mismatches


def _check_scenario(spec: dict[str, Any], scenario: dict[str, Any], observed: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    result, history = observed["result"], observed["history"]

    def expect(name: str, actual: Any, wanted: Any) -> None:
        if actual != wanted:
            problems.append(f"{name}: expected {wanted!r}, observed {actual!r}")

    expect("offline replay of the export", observed.get("offline_result"), result)
    opened, satisfied = _of(history, "ConditionWaitOpened"), _of(history, "ConditionWaitSatisfied")
    for opening in opened:
        expect("opening policy", opening["payload"].get("condition_wait_resolution_clock_policy"), "task_start_v1")
    signals = {name: [event for event in _of(history, "SignalReceived")
                      if event["payload"].get("signal_name") == name]
               for name in (spec["approve_signal"], spec["noise_signal"], spec["second_approve_signal"])}
    expect("repeated reads", result.get("repeated_reads_equal", True), True)
    workflow = scenario["workflow"]
    if workflow == "two-waits":
        expect("satisfactions", len(satisfied), 2)
        first, second = satisfied
        expect("clock on the first of two open waits", first["payload"].get("condition_wait_resolution_clock"), None)
        clock = _clock(second["payload"])
        if clock is None:
            problems.append("the wait left open alone recorded no v1 clock")
        expect("after the first wait", result["after_first"], result["before"])
        expect("after the second wait", result["after_second"], clock)
        expect("first execution reads", result["echoed"], [result["after_first"], result["after_second"]])
        return problems
    expect("satisfied", result.get("satisfied"), True)
    expect("satisfactions", len(satisfied), 1)
    if not satisfied:
        return problems
    (settled,) = satisfied[-1:]
    clock = _clock(settled["payload"])
    if workflow == "timer-pass":
        expect("clock on a timer-task confirmation", settled["payload"].get("condition_wait_resolution_clock"), None)
        fired = [event for event in _of(history, "TimerFired") if event["payload"].get("timer_kind") != "condition_timeout"]
        if not fired or _position(history, settled) < _position(history, fired[0]):
            problems.append("the confirmation did not follow the timer that passed the wait")
        late = signals[spec["approve_signal"]]
        if not late or _position(history, late[0]) < _position(history, settled):
            problems.append("the late signal was not received after the confirmation")
        # The clockless confirmation keeps the value its task already read: the
        # concurrent branch's timer fire.
        wanted = _at(fired[0]) if fired else None
    else:
        if clock is None:
            problems.append(f"ConditionWaitSatisfied carries no valid v1 clock: {settled['payload']!r}")
        wanted = clock
        approvals = signals[spec["approve_signal"]]
        if workflow in {"signal", "timed-signal", "fired-then-live", "bare"} and clock is not None:
            if not approvals or not _at(approvals[-1]) <= clock <= _at(settled):
                problems.append("resolved_at is not between the approving signal and the satisfaction")
    expect("cold replacement read after the wait", result["after"], wanted)
    expect("first execution read after the wait", result["echoed"], wanted)
    if wanted is not None and result["before"] == wanted:
        problems.append("the clock did not move past the value read before the wait")
    if scenario["id"] in {"false-wake", "timed-false-wake"}:
        problems += _check_reopens(spec, workflow, opened, signals, history)
    if workflow == "bare":
        loser = [event for event in _of(history, "TimerFired") if event["payload"].get("timer_kind") != "condition_timeout"]
        if loser and _position(history, loser[0]) < _position(history, settled):
            problems.append("the bare confirmation was recorded only after the loser timer fired")
    if workflow == "fired-then-live":
        expect("fired wait result", result["fired_satisfied"], False)
        fires = [event for event in _of(history, "TimerFired") if event["payload"].get("timer_kind") == "condition_timeout"]
        expect("condition-timeout fires", len(fires), 1)
        if fires:
            expect("read after the fired wait", result["after_fired"], _at(fires[0]))
        expect("distinct occurrences", len({o["payload"].get("condition_wait_occurrence_id") for o in opened}), 2)
    if workflow == "ordered-update":
        expect("ordered input", opened[0]["payload"].get("condition_wait_input_order"), "durable_receipt_order")
    return problems


def _check_reopens(spec: dict[str, Any], workflow: str, opened: list[dict[str, Any]],
                   signals: dict[str, list[dict[str, Any]]], history: list[dict[str, Any]]) -> list[str]:
    """A false wake either settles its signal with no commands or reopens the same occurrence once.

    A reopen keeps the key and fingerprint, and a timed wait reports a
    remaining timeout from zero through its original value (server#1450).
    """
    problems = []
    noise = signals[spec["noise_signal"]]
    approvals = signals[spec["approve_signal"]]
    if not noise or not approvals or _position(history, noise[0]) > _position(history, approvals[-1]):
        problems.append("the false wake did not precede the approving signal")
    first = opened[0]["payload"]
    if workflow == "timed-signal" and first.get("timeout_seconds") != spec["timed_wait_timeout_seconds"]:
        problems.append(f"the first opening's timeout is {first.get('timeout_seconds')!r}, "
                        f"not {spec['timed_wait_timeout_seconds']}")
    if len(opened) > 2:
        problems.append(f"one false wake produced {len(opened) - 1} reopens")
    for event in opened[1:]:
        reopen = event["payload"]
        if noise and _position(history, event) < _position(history, noise[0]):
            problems.append("a reopen preceded the false wake")
        for field in ("condition_wait_occurrence_id", "condition_key", "condition_definition_fingerprint"):
            if first.get(field) != reopen.get(field):
                problems.append(f"the reopen changed {field}: {first.get(field)!r} -> {reopen.get(field)!r}")
        remaining = reopen.get("timeout_seconds")
        if workflow == "timed-signal":
            original = spec["timed_wait_timeout_seconds"]
            if not isinstance(remaining, int) or isinstance(remaining, bool) or not 0 <= remaining <= original:
                problems.append(f"the reopen's remaining timeout {remaining!r} is outside 0..={original}")
        elif remaining is not None:
            problems.append(f"an untimed wait was reopened with timeout {remaining!r}")
    return problems


def false_wake_path(history: list[dict[str, Any]]) -> str:
    """How the false wake was settled: ``reopen`` (with its timeout) or ``settled`` with no commands."""
    opened = _of(history, "ConditionWaitOpened")
    if len(opened) < 2:
        return "settled"
    return f"reopen(timeout_seconds={opened[1]['payload'].get('timeout_seconds')!r})"


_COMMIT = re.compile(r"[0-9a-f]{40}")
_REPOSITORY = re.compile(r"durable-workflow/[A-Za-z0-9._-]+")


ARTIFACTS = (HERE / "condition-resolution-artifacts.json",)


def load_artifacts(requested: Path) -> dict[str, dict[str, Any]]:
    """Read a pinned artifact tuple; each entry is an exact commit or an exact published release.

    Only the case's own tuple files are read; any other path is refused.
    """
    path = next((allowed for allowed in ARTIFACTS if allowed == requested.resolve()), None)
    if path is None:
        raise SystemExit(f"artifacts must be one of {[str(allowed) for allowed in ARTIFACTS]}, got {str(requested)!r}")
    document = json.loads(path.read_text(encoding="utf-8"))
    artifacts = {key: value for key, value in document.items() if not key.startswith("_")}
    unknown = set(artifacts) - {"native", *BINDINGS}
    if unknown:
        raise SystemExit(f"{path}: unknown artifact entries {sorted(unknown)}")
    for key, entry in artifacts.items():
        if "commit" in entry:
            if _COMMIT.fullmatch(str(entry["commit"])) is None or _REPOSITORY.fullmatch(str(entry.get("repository"))) is None:
                raise SystemExit(f"{path}: {key} needs a durable-workflow repository and a full commit SHA")
        elif key == "native":
            if not re.fullmatch(r"[\w./-]+@sha256:[0-9a-f]{64}", str(entry.get("image", ""))):
                raise SystemExit(f"{path}: native needs a commit or an image pinned by digest")
        else:
            version_tuple(entry.get("version"))
    return artifacts


def _checkout(repository: str, commit: str, target: Path) -> Path:
    """A shallow checkout of one exact public commit."""
    target.mkdir(parents=True)
    for command in (["git", "init", "-q"], ["git", "fetch", "-q", "--depth", "1", f"https://github.com/{repository}.git", commit],
                    ["git", "checkout", "-q", "FETCH_HEAD"]):
        subprocess.run(command, cwd=target, check=True, capture_output=True, text=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=target, check=True, capture_output=True, text=True)
    if head.stdout.strip() != commit:
        raise SystemExit(f"{repository}: checked out {head.stdout.strip()}, not {commit}")
    return target


def _native_image(entry: dict[str, Any], work: Path) -> str:
    """The published image, or one built from the pinned Server commit's Dockerfile.native."""
    if "image" in entry:
        return str(entry["image"])
    source = _checkout(entry["repository"], entry["commit"], work / "native-source")
    image = f"dw-replay-clock-native:{entry['commit'][:12]}"
    subprocess.run(["docker", "build", "-q", "-f", "Dockerfile.native", "--build-arg", "CARGO_BUILD_JOBS=2",
                    "-t", image, "."], cwd=source, check=True, capture_output=True, text=True)
    return image


def _start_native(name: str, image: str, environment: dict[str, str]) -> None:
    """One disposable Native Server on SQLite in tmpfs, with no published port."""
    command = ["docker", "run", "-d", "--rm", "--init", "--cpus", "2", "--memory", "2g", "--pids-limit", "512",
               "--name", name, "--tmpfs", "/app/database:rw,size=512m,uid=1000,gid=1000,mode=0750",
               "--tmpfs", "/app/storage:rw,size=64m,uid=1000,gid=1000,mode=0750",
               "-e", f"DW_AUTH_TOKEN={NATIVE_TOKEN}", "-e", "DW_RUST_EXPERIMENTAL=1", "-e", "DB_CONNECTION=sqlite"]
    for key, value in environment.items():
        command += ["-e", f"{key}={value}"]
    subprocess.run(command + [image], check=True, capture_output=True, text=True)
    probe = ("import time, urllib.request\n"
             "for _ in range(120):\n"
             "    try:\n"
             f"        urllib.request.urlopen('{LIVE_URL}/api/health', timeout=2).read(); break\n"
             "    except Exception: time.sleep(0.5)\n"
             "else: raise SystemExit('Native did not become healthy')\n")
    _docker(f"{name}-probe", "python:3.12-slim", [], f"python -c \"{probe}\"", {}, name)


def _stop_native(name: str) -> None:
    subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True, text=True)


def _selected(only: str, sources: dict[str, str]) -> list[tuple[str, str | None, Path | None]]:
    selected = []
    for binding in [item for item in only.split(",") if item]:
        if binding not in BINDINGS:
            raise SystemExit(f"unknown binding {binding!r}")
        source = Path(sources[binding]).resolve() if binding in sources else None
        version = os.environ.get(VERSION_ENV[binding])
        if source is None and not version:
            raise SystemExit(f"set {VERSION_ENV[binding]} to the exact published release, or omit {binding}")
        if source is None:
            try:
                version_tuple(version)
            except ValueError as error:
                raise SystemExit(f"{VERSION_ENV[binding]}: {error}") from None
        selected.append((binding, version, source))
    return selected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--case", choices=tuple(CASES), default="scalar", help="conformance case to run")
    parser.add_argument("--only", default=",".join(BINDINGS), help="comma-separated bindings to run")
    parser.add_argument("--source", action="append", default=[], metavar="BINDING=PATH",
                        help="development only: replay an unreleased checkout instead of a release")
    parser.add_argument("--result-dir", type=Path, help="write result.json here")
    parser.add_argument("--container-prefix", default="dw-replay-clock", help="name prefix for the containers")
    parser.add_argument("--live", action="store_true",
                        help="run the case's live scenarios against Native (condition-resolution only)")
    parser.add_argument("--native-image", default=os.environ.get("DW_NATIVE_IMAGE"),
                        help="Native Server image for --live (default: $DW_NATIVE_IMAGE)")
    parser.add_argument("--artifacts", type=Path,
                        help="pinned artifact tuple (exact commits or published releases); overrides versions and --source")
    args = parser.parse_args(argv)
    vectors_path = CASES[args.case]
    vectors = load_vectors(vectors_path)
    artifacts = load_artifacts(args.artifacts) if args.artifacts else {}
    if args.live and ("live" not in vectors or not (args.native_image or "native" in artifacts)):
        raise SystemExit("--live needs a case with live scenarios and a Native image or artifact")
    sources = {binding: path for binding, path in (item.split("=", 1) for item in args.source)}
    natives: dict[str, str] | None = None
    with tempfile.TemporaryDirectory(prefix="dw-replay-clock-") as temporary:
        work = Path(temporary)
        for binding in [item for item in args.only.split(",") if item]:
            entry = artifacts.get(binding)
            if entry and "commit" in entry:
                sources[binding] = str(_checkout(entry["repository"], entry["commit"], work / f"source-{binding}"))
            elif entry:
                os.environ[VERSION_ENV[binding]] = entry["version"]
        selected = _selected(args.only, sources)
        if args.live and "native" in artifacts:
            args.native_image = _native_image(artifacts["native"], work)
        try:
            if args.live:
                natives = {}
                for profile, environment in sorted(vectors["live"]["native_profiles"].items()):
                    natives[profile] = f"{args.container_prefix}-native-{profile}-{os.getpid()}"
                    _start_native(natives[profile], args.native_image, environment)
            results = {binding: evaluate(vectors, binding, version, source, work, args.container_prefix,
                                         vectors_path.name, natives)
                       for binding, version, source in selected}
        finally:
            for name in (natives or {}).values():
                _stop_native(name)
    # Each live run's full export is kept beside result.json, not inside it.
    exports = {binding: result.pop("_exports") for binding, result in results.items() if "_exports" in result}
    if args.result_dir and exports:
        (args.result_dir / "exports").mkdir(parents=True, exist_ok=True)
        for binding, observations in exports.items():
            (args.result_dir / "exports" / f"{binding}.json").write_text(
                json.dumps(observations, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    header: dict[str, Any] = {"schema": vectors["schema"], "mode": "live" if args.live else "offline"}
    if args.live:
        header["native_image"] = args.native_image
    if artifacts:
        header["artifacts"] = artifacts
    document = json.dumps({**header, "bindings": results}, indent=2, sort_keys=True)
    if args.result_dir:
        args.result_dir.mkdir(parents=True, exist_ok=True)
        (args.result_dir / "result.json").write_text(document + "\n", encoding="utf-8")
    print(document)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(step_summary(header, results))
    return 1 if any(result["status"] in {"fail", "error"} for result in results.values()) else 0


def step_summary(header: dict[str, Any], results: dict[str, dict[str, Any]]) -> str:
    """A Markdown table of the binding outcomes for an Actions job summary."""
    lines = [f"### {header['schema']} ({header['mode']})", "", "| Binding | Status | Version | Mismatches |",
             "| --- | --- | --- | --- |"]
    for binding, result in sorted(results.items()):
        lines.append(f"| {binding} | {result['status']} | {result.get('version')} | "
                     f"{len(result.get('mismatches', []))} |")
    problems = [item for result in results.values() for item in result.get("mismatches", [])]
    problems += [f"{binding}: {result['error'][:500]}" for binding, result in sorted(results.items()) if "error" in result]
    if problems:
        lines += ["", *(f"- `{problem}`" for problem in problems[:50])]
    return "\n".join(lines) + "\n\n"


if __name__ == "__main__":
    sys.exit(main())
