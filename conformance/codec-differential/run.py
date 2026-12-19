#!/usr/bin/env python3
"""Cross-SDK codec differential check.

Decodes every Avro payload blob in the shared fixtures, and probes derived
from them, with the published Go, PHP, Python, Rust and TypeScript SDKs and
with the independent reference reader in ``avro_frame.py``. Fails when the
decoders disagree: one accepts a blob that another refuses, accepted values
differ, or an SDK refuses without its typed codec error. It first runs the
strict fixture validator (``validate.py``) over the same roots.

    run.py [--server-fixtures DIR] [--save-images]
           [--container-prefix codec-differential|general-diffcodec]

Each SDK's decoder is a small program in ``drivers/<sdk>`` whose lockfile pins
the published package. It is built into a Docker image tagged with the hash
of that directory and reads the corpus on standard input. Saved images in
``build/codec-differential/images.tar`` are loaded before building;
``--save-images`` saves them there again after a build, for a CI cache. The
full JSON report is written to ``build/codec-differential/report.json`` and a
Markdown summary is appended to ``$GITHUB_STEP_SUMMARY`` when it is set.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import avro_frame  # noqa: E402
import corpus  # noqa: E402
import validate  # noqa: E402

REPOSITORY = HERE.parents[1]
DRIVERS = HERE / "drivers"
OUTPUT = REPOSITORY / "build" / "codec-differential"
CONTAINER_PREFIXES = ("codec-differential", "general-diffcodec")
SDKS = ("go", "php", "python", "rust", "typescript")
REFERENCE = "reference"
KNOWN_DIVERGENCES = HERE / "known-divergences.json"
TUPLE = REPOSITORY / "conformance" / "polyglot" / "qualified-artifact-tuple.json"
TUPLE_NAMES = {"go": "sdk-go", "php": "sdk-php", "python": "sdk-python", "rust": "sdk-rust", "typescript": "sdk-typescript"}
UNTYPED = "untyped_error"


def image_tag(sdk: str) -> str:
    digest = hashlib.sha256()
    for path in sorted((DRIVERS / sdk).rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(DRIVERS).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return f"durable-workflow-codec-differential-{sdk}:{digest.hexdigest()[:16]}"


def pinned_versions() -> dict[str, str]:
    """The SDK version each driver's lockfile pins."""
    versions: dict[str, str] = {}
    for line in (DRIVERS / "go" / "go.mod").read_text().splitlines():
        if line.strip().startswith("require go.durable-workflow.com/sdk "):
            versions["go"] = line.split()[-1].removeprefix("v")
    composer = json.loads((DRIVERS / "php" / "composer.lock").read_text())
    versions["php"] = next(p["version"] for p in composer["packages"] if p["name"] == "durable-workflow/sdk")
    for line in (DRIVERS / "python" / "requirements.txt").read_text().splitlines():
        if line.startswith("durable-workflow=="):
            versions["python"] = line.split("==", 1)[1].split()[0]
    cargo = tomllib.loads((DRIVERS / "rust" / "Cargo.lock").read_text())
    versions["rust"] = next(p["version"] for p in cargo["package"] if p["name"] == "durable-workflow")
    npm = json.loads((DRIVERS / "typescript" / "package-lock.json").read_text())
    versions["typescript"] = npm["packages"]["node_modules/@durable-workflow/sdk"]["version"]
    return versions


def tuple_drift(versions: dict[str, str]) -> list[str]:
    """SDKs whose pinned version differs from the qualified polyglot tuple."""
    try:
        artifacts = json.loads(TUPLE.read_text())["artifacts"]
    except (OSError, KeyError, json.JSONDecodeError):
        return []
    return [
        f"{sdk} {versions[sdk]} (qualified tuple: {artifacts[TUPLE_NAMES[sdk]]})"
        for sdk in SDKS
        if TUPLE_NAMES[sdk] in artifacts and artifacts[TUPLE_NAMES[sdk]] != versions.get(sdk)
    ]


def docker(*arguments: str, **options: Any) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *arguments], check=True, **options)


def image_exists(tag: str) -> bool:
    return subprocess.run(["docker", "image", "inspect", tag], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0


def ensure_images(save: bool) -> dict[str, str]:
    tags = {sdk: image_tag(sdk) for sdk in SDKS}
    archive = OUTPUT / "images.tar"
    if archive.is_file() and not all(image_exists(tag) for tag in tags.values()):
        docker("load", "--input", str(archive), stdout=subprocess.DEVNULL)
    built = False
    for sdk, tag in tags.items():
        if image_exists(tag):
            continue
        build_arguments = []
        for name in ("CARGO_BUILD_JOBS", "GOFLAGS"):
            if os.environ.get(name):
                build_arguments += ["--build-arg", f"{name}={os.environ[name]}"]
        print(f"Building the {sdk} decoder image {tag}", file=sys.stderr, flush=True)
        docker("build", "--pull", *build_arguments, "--tag", tag, str(DRIVERS / sdk))
        built = True
    if built and save:
        archive.parent.mkdir(parents=True, exist_ok=True)
        docker("save", "--output", str(archive), *tags.values())
    return tags


def run_driver(sdk: str, tag: str, corpus_text: str, prefix: str, ids: list[str]) -> dict[str, dict]:
    name = f"{prefix}-{sdk}-{os.getpid()}"
    completed = subprocess.run(
        ["docker", "run", "--rm", "--interactive", "--name", name, "--network", "none", "--read-only",
         "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "1g",
         "--pids-limit", "256", tag],
        input=corpus_text, capture_output=True, text=True, timeout=600,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"{sdk} decoder exited {completed.returncode}: {completed.stderr[-2000:]}")
    try:
        output = json.loads(completed.stdout)
        results = {result["id"]: result for result in output["results"]}
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise RuntimeError(f"{sdk} decoder printed unreadable output ({error}): {completed.stdout[:2000]}") from None
    if output.get("sdk") != sdk or sorted(results) != sorted(ids):
        raise RuntimeError(f"{sdk} decoder did not return exactly one result per case")
    return results


def reference_result(case: corpus.Case) -> dict:
    try:
        return {"id": case.id, "accepted": True, "value": avro_frame.decode_blob(case.blob)}
    except avro_frame.FrameError as error:
        return {"id": case.id, "accepted": False, "code": error.code, "message": str(error)}


def load_known_divergences(path: Path = KNOWN_DIVERGENCES) -> list[dict]:
    return json.loads(path.read_text())["divergences"]


def divergence_key(entry: dict) -> str:
    return entry.get("probe") or entry["location"]


def known_divergence(case: corpus.Case, accepted: set[str], known: list[dict]) -> dict | None:
    """The recorded divergence this split matches, if any.

    An entry names one derived probe or one fixture location, and the SDKs
    that accept it. It matches only when the reference refuses and every
    accepting SDK is listed.
    """
    if REFERENCE in accepted:
        return None
    labels = {location.label() for location in case.locations}
    for entry in known:
        if "probe" in entry:
            matches = case.probe is not None and case.probe == entry["probe"]
        else:
            matches = entry["location"] in labels
        if matches and accepted <= set(entry["accepted_by"]):
            return entry
    return None


def value_mismatch(case: corpus.Case, results: dict[str, dict]) -> list[dict]:
    """A failure when the decoders that all accepted a case decoded different values."""
    first = results[REFERENCE]["value"]
    if all(avro_frame.canonical_equal(result["value"], first) for result in results.values()):
        return []
    return [{"case": case.id, "kind": "value_mismatch",
             "values": {voter: result["value"] for voter, result in results.items()}}]


def refusal_code_difference(case: corpus.Case, results: dict[str, dict]) -> list[dict]:
    codes = {voter: result.get("code") for voter, result in results.items()}
    return [{"case": case.id, "codes": codes}] if len(set(codes.values())) > 1 else []


def compare(cases: list[corpus.Case], outcomes: dict[str, dict[str, dict]], known: list[dict]) -> dict[str, Any]:
    """Classify every case's outcomes across the decoders."""
    failures: list[dict] = []
    known_seen: dict[str, set[str]] = {}
    code_differences: list[dict] = []
    warnings: list[dict] = []
    voters = [*SDKS, REFERENCE]
    for case in cases:
        results = {voter: outcomes[voter][case.id] for voter in voters}
        accepted = {voter for voter, result in results.items() if result["accepted"]}
        refused = set(voters) - accepted
        warnings.extend({"case": case.id, "sdk": voter, "warnings": result["warnings"]}
                        for voter, result in results.items() if result.get("warnings"))
        untyped = sorted(voter for voter in refused if results[voter].get("code") == UNTYPED)
        if untyped:
            failures.append({"case": case.id, "kind": "untyped_refusal", "sdks": untyped,
                             "messages": {voter: results[voter].get("message") for voter in untyped}})
        if accepted and refused:
            entry = known_divergence(case, accepted, known)
            if entry is not None:
                known_seen.setdefault(divergence_key(entry), set()).update(accepted)
            else:
                failures.append({"case": case.id, "kind": "accept_refuse_split", "accepted": sorted(accepted),
                                 "refused": {voter: results[voter].get("code") for voter in sorted(refused)}})
        elif accepted:
            failures.extend(value_mismatch(case, results))
        else:
            code_differences.extend(refusal_code_difference(case, results))
    stale = [entry for entry in known
             if set(entry["accepted_by"]) - known_seen.get(divergence_key(entry), set())]
    return {"failures": failures, "known": {key: sorted(sdks) for key, sdks in known_seen.items()},
            "stale_known": stale, "code_differences": code_differences, "warnings": warnings}


def summarize(report: dict) -> str:
    comparison = report["comparison"]
    lines = ["# Codec differential", ""]
    lines.append("| SDK | Version |")
    lines.append("| --- | --- |")
    for sdk in SDKS:
        lines.append(f"| {sdk} | {report['versions'][sdk]} |")
    lines += ["", f"- Fixture blobs: {report['blobs']} (from {report['locations']} locations), "
              f"derived probes: {report['probes']}",
              f"- Fixture validator: {report['validation']['schema_documents']} documents checked against "
              f"published schemas, {len(report['validation']['problems'])} problems",
              f"- Disagreements: {len(comparison['failures'])}"]
    for drift in report["tuple_drift"]:
        lines.append(f"- Pinned version differs from the qualified tuple: {drift}")
    for problem in report["validation"]["problems"][:50]:
        lines.append(f"- Fixture problem: {problem}")
    if comparison["failures"]:
        lines += ["", "## Disagreements", "", "| Case | Kind | Detail |", "| --- | --- | --- |"]
        for failure in comparison["failures"][:100]:
            detail = {key: value for key, value in failure.items() if key not in ("case", "kind")}
            lines.append(f"| `{failure['case']}` | {failure['kind']} | `{json.dumps(detail)[:300]}` |")
    if comparison["known"] or comparison["stale_known"]:
        lines += ["", "## Recorded divergences", ""]
        for entry in load_known_divergences():
            seen = comparison["known"].get(divergence_key(entry), [])
            lines.append(f"- `{divergence_key(entry)}`: accepted by {', '.join(seen) or 'no SDK'} "
                         f"(recorded: {', '.join(entry['accepted_by'])}; {entry['issue']})")
        for entry in comparison["stale_known"]:
            lines.append(f"- `{divergence_key(entry)}` is no longer accepted by every recorded SDK; narrow the entry.")
    if comparison["code_differences"]:
        lines += ["", f"Refusal codes differ for {len(comparison['code_differences'])} refused cases "
                  "(reported, not failing)."]
    if comparison["warnings"]:
        lines += ["", f"{len(comparison['warnings'])} decodes raised runtime warnings (reported, not failing)."]
    return "\n".join(lines) + "\n"


def roots_for(server_fixtures: Path | None) -> list[tuple[str, Path]]:
    roots = list(validate.DEFAULT_ROOTS)
    if server_fixtures is not None:
        if not server_fixtures.is_dir():
            raise SystemExit(f"--server-fixtures is not a directory: {server_fixtures}")
        roots.append(("server", server_fixtures))
    return roots


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server-fixtures", type=Path, help="the Server's tests/Fixtures directory")
    parser.add_argument("--save-images", action="store_true",
                        help="save the decoder images to build/codec-differential/images.tar after a build")
    parser.add_argument("--container-prefix", choices=CONTAINER_PREFIXES, default=CONTAINER_PREFIXES[0],
                        help="name the decoder containers <prefix>-<sdk>-<pid>")
    arguments = parser.parse_args(argv)
    prefix = next(known for known in CONTAINER_PREFIXES if known == arguments.container_prefix)

    roots = roots_for(arguments.server_fixtures)
    validation = validate.validate(roots)
    cases, _unreadable = corpus.collect(roots)
    probes = corpus.derive(cases)
    everything = cases + probes
    ids = [case.id for case in everything]

    tags = ensure_images(arguments.save_images)
    corpus_text = json.dumps({"cases": [{"id": case.id, "blob": case.blob} for case in everything]})
    outcomes: dict[str, dict[str, dict]] = {}
    for sdk in SDKS:
        outcomes[sdk] = run_driver(sdk, tags[sdk], corpus_text, prefix, ids)
    outcomes[REFERENCE] = {case.id: reference_result(case) for case in everything}

    comparison = compare(everything, outcomes, load_known_divergences())
    versions = pinned_versions()
    report = {
        "versions": versions,
        "tuple_drift": tuple_drift(versions),
        "blobs": len(cases),
        "locations": sum(len(case.locations) for case in cases),
        "probes": len(probes),
        "validation": validation,
        "comparison": comparison,
        "cases": [
            {"id": case.id, "blob": case.blob, "probe": case.probe, "derived_from": case.derived_from,
             "location_count": len(case.locations),
             "locations": [location.label() for location in case.locations[:20]],
             "outcomes": {voter: {key: value for key, value in outcomes[voter][case.id].items()
                                  if key in ("accepted", "code", "warnings")}
                          for voter in (*SDKS, REFERENCE)}}
            for case in everything
        ],
    }
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "report.json").write_text(json.dumps(report, ensure_ascii=False) + "\n")
    summary = summarize(report)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as handle:
            handle.write(summary)
    print(summary)
    return 1 if comparison["failures"] or validation["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
