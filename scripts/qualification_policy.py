#!/usr/bin/env python3
"""Validate and audit GitHub-owned public target qualification."""

from __future__ import annotations

import argparse
import contextlib
import email.utils
import errno
import hashlib
import http.client
import json
import os
import re
import shlex
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC
from pathlib import Path
from typing import Any

import yaml

SCHEMA = "durable-workflow.github-target-qualification/v1"
CENTRAL_ACTION_REPOSITORY = "durable-workflow/.github"
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
JOB_STEP_ID_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
SUPPORTED_JAVASCRIPT_ACTION_RUNTIMES = ["node24"]
PROTECTED_POLICY_EXCEPTION = {
    "target": "github-control-plane",
    "path": ".github/workflows/protected-policy.yml",
    "sha256": "642d204ea939ca5eba7ef51be9e4ae56a35177413caabe849315086d3d9d2d31",
}
EXPECTED_TARGETS = {
    "ai": ("ai", "main"),
    "cli": ("cli", "main"),
    "cloud": ("cloud", "main"),
    "documentation": ("durable-workflow.github.io", "main"),
    "github-control-plane": (".github", "main"),
    "sample-app": ("sample-app", "main"),
    "sdk-php": ("sdk-php", "main"),
    "sdk-python": ("sdk-python", "main"),
    "sdk-rust": ("sdk-rust", "main"),
    "server": ("server", "main"),
    "waterline": ("waterline", "main"),
    "workflow": ("workflow", "main"),
}
EXPECTED_PUBLIC_AUDIT_TARGETS = set(EXPECTED_TARGETS) - {"cloud"}
SDK_GO_LOCAL_TARGET = {
    "repository": "sdk-go",
    "branch": "main",
    "workflows": [{
        "path": "action-policy.yml",
        "required_check": "Go Actions policy",
        "matrix_independent": False,
        "action_policy_preflight": True,
    }],
}
SDK_TYPESCRIPT_LOCAL_TARGET = {
    "repository": "sdk-typescript",
    "branch": "main",
    "workflows": [{
        "path": "action-policy.yml",
        "required_check": "TypeScript Actions policy",
        "matrix_independent": False,
        "action_policy_preflight": True,
    }],
}
# The PHP 2.3.x line of the CLI, maintained on its own branch until 2027-02-28.
CLI_MAINTENANCE_LOCAL_TARGET = {
    "repository": "cli",
    "branch": "2.3.x",
    "composer_trust_required": True,
    "workflows": [{
        "path": "action-policy.yml",
        "required_check": "CLI 2.3.x Actions policy",
        "matrix_independent": False,
        "action_policy_preflight": True,
    }],
}
# Repositories, and one maintenance branch, that run the shared validator
# outside the audit roster. Each uses the complete pinned preflight profile
# with an exact central commit.
LOCAL_TARGETS = {
    "cli-2.3.x": CLI_MAINTENANCE_LOCAL_TARGET,
    "sdk-go": SDK_GO_LOCAL_TARGET,
    "sdk-typescript": SDK_TYPESCRIPT_LOCAL_TARGET,
}
GITHUB_API_MAX_ATTEMPTS = 5
GITHUB_API_RETRY_BASE_SECONDS = 2.0
GITHUB_API_RETRY_MAX_SECONDS = 120.0
GITHUB_API_REQUEST_TIMEOUT_SECONDS = 30.0
GITHUB_API_AUDIT_TIMEOUT_SECONDS = 600.0
CHECK_RUN_MAX_ATTEMPTS = 20
CHECK_RUN_POLL_SECONDS = 30.0
INFRASTRUCTURE_EXIT_CODE = 75
SAFE_VALIDATOR_ENVIRONMENT_NAMES = {
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "REQUESTED_RUN_ATTEMPT",
    "REQUESTED_RUN_ID",
}
SAFE_VALIDATOR_ACTION_REPOSITORIES = {
    "actions/checkout",
    "actions/download-artifact",
    "actions/setup-python",
}
SAFE_VALIDATOR_RUNNERS = {"ubuntu-latest"}


class PolicyError(RuntimeError):
    """A qualification or protection contract is not satisfied."""


class ResourceNotFound(PolicyError):
    """A required GitHub resource does not exist."""


class GitHubInfrastructureError(RuntimeError):
    """A bounded set of transient GitHub API attempts was exhausted."""

    def __init__(
        self,
        path: str,
        attempts: Mapping[str, int],
        failures: Mapping[str, str],
        *,
        reason: str,
    ) -> None:
        evidence = ["classification=github-api-transient", f"endpoint=GET {path}", f"reason={reason}"]
        for client in ("authenticated", "credential_free"):
            if client in attempts:
                evidence.append(f"{client}_attempts={attempts[client]}")
            if client in failures:
                evidence.append(f"{client}_{failures[client]}")
        super().__init__(f"GitHub API transient failure exhausted ({', '.join(evidence)})")


class _TransientGitHubFailure(RuntimeError):
    """One GitHub API client attempt encountered retryable infrastructure."""

    def __init__(
        self,
        *,
        status: int | None = None,
        transport: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.status = status
        self.transport = transport
        self.headers = headers or {}
        super().__init__(self.evidence)

    @property
    def evidence(self) -> str:
        if self.status is not None:
            return f"status={self.status}"
        return f"transport={self.transport}"


class _AuditDeadlineExceeded(RuntimeError):
    """The shared qualification API deadline elapsed during one request."""


def _http_origin(url: str) -> tuple[str, str, int]:
    try:
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            raise ValueError("unsupported authority")
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        return parsed.scheme, parsed.hostname, port
    except ValueError as error:
        raise PolicyError("GitHub API redirect has an invalid origin") from error


class _APIOriginRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, api_url: str):
        self.origin = _http_origin(api_url)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _http_origin(newurl) != self.origin:
            raise PolicyError("GitHub API redirect changed origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class GitHubClient:
    def __init__(
        self,
        token: str | None = None,
        api_url: str = "https://api.github.com",
        *,
        max_attempts: int = GITHUB_API_MAX_ATTEMPTS,
        retry_base_seconds: float = GITHUB_API_RETRY_BASE_SECONDS,
        retry_max_seconds: float = GITHUB_API_RETRY_MAX_SECONDS,
        request_timeout_seconds: float = GITHUB_API_REQUEST_TIMEOUT_SECONDS,
        audit_timeout_seconds: float = GITHUB_API_AUDIT_TIMEOUT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            max_attempts < 1
            or retry_base_seconds < 0
            or retry_max_seconds < retry_base_seconds
            or request_timeout_seconds <= 0
            or audit_timeout_seconds <= 0
        ):
            raise ValueError("invalid GitHub API retry configuration")
        self.api_url = api_url.rstrip("/")
        self.opener = urllib.request.build_opener(_APIOriginRedirect(self.api_url))
        self.max_attempts = max_attempts
        self.retry_base_seconds = retry_base_seconds
        self.retry_max_seconds = retry_max_seconds
        self.request_timeout_seconds = request_timeout_seconds
        self.sleep = sleep
        self.now = now
        self.monotonic = monotonic
        self.deadline = monotonic() + audit_timeout_seconds
        self.headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "durable-workflow-target-qualification/1",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    @staticmethod
    def _error_detail(error: urllib.error.HTTPError) -> str:
        try:
            return error.read().decode("utf-8", errors="replace")[:500]
        except OSError:
            return "response body unavailable"

    @staticmethod
    def _is_rate_limited(
        error: urllib.error.HTTPError,
        detail: str,
    ) -> bool:
        headers = error.headers or {}
        return error.code == 429 or (
            error.code in {401, 403}
            and (
                headers.get("Retry-After") is not None
                or headers.get("X-RateLimit-Remaining") == "0"
                or "rate limit" in detail.lower()
            )
        )

    @staticmethod
    def _transport_name(error: BaseException) -> str | None:
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        if isinstance(
            reason,
            ConnectionError | TimeoutError | http.client.IncompleteRead | http.client.RemoteDisconnected,
        ):
            return type(reason).__name__
        if isinstance(reason, OSError) and reason.errno in {
            errno.ECONNABORTED,
            errno.ECONNRESET,
            errno.EPIPE,
            errno.ETIMEDOUT,
        }:
            return type(reason).__name__
        return None

    def _server_retry_delay(self, headers: Mapping[str, str]) -> float | None:
        delays: list[float] = []
        retry_after = headers.get("Retry-After")
        if retry_after:
            try:
                delays.append(float(retry_after))
            except ValueError:
                try:
                    retry_at = email.utils.parsedate_to_datetime(retry_after)
                except (TypeError, ValueError):
                    pass
                else:
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)
                    delays.append(retry_at.timestamp() - self.now())
        rate_limit_reset = headers.get("X-RateLimit-Reset")
        if rate_limit_reset:
            with contextlib.suppress(ValueError):
                delays.append(float(rate_limit_reset) - self.now())
        return max((delay for delay in delays if delay > 0), default=None)

    def _retry_delay(self, attempt: int, failures: Mapping[str, _TransientGitHubFailure]) -> float:
        backoff = min(self.retry_base_seconds * (2 ** (attempt - 1)), self.retry_max_seconds)
        server_delays = [self._server_retry_delay(failure.headers) for failure in failures.values()]
        return max(backoff, *(server_delay or 0 for server_delay in server_delays))

    @staticmethod
    def _failure_evidence(failures: Mapping[str, _TransientGitHubFailure]) -> dict[str, str]:
        return {client: failure.evidence for client, failure in failures.items()}

    def _infrastructure_error(
        self,
        path: str,
        attempts: Mapping[str, int],
        failures: Mapping[str, _TransientGitHubFailure],
        *,
        reason: str,
    ) -> GitHubInfrastructureError:
        return GitHubInfrastructureError(
            path,
            attempts,
            self._failure_evidence(failures),
            reason=reason,
        )

    def _remaining_time(self) -> float:
        return self.deadline - self.monotonic()

    def _retry(
        self,
        path: str,
        attempt: int,
        attempts: Mapping[str, int],
        failures: Mapping[str, _TransientGitHubFailure],
    ) -> None:
        delay = self._retry_delay(attempt, failures)
        if delay >= self._remaining_time():
            raise self._infrastructure_error(
                path,
                attempts,
                failures,
                reason="audit-deadline",
            )
        failure_summary = " ".join(
            f"{client.replace('_', '-')}={failure.evidence}" for client, failure in failures.items()
        )
        print(
            f"qualification GitHub API retry: endpoint=GET {path} {failure_summary} "
            f"attempt={attempt}/{self.max_attempts} delay={delay:g}s",
            file=sys.stderr,
        )
        self.sleep(delay)

    def _request_once(self, path: str, *, accept: str | None, authenticated: bool) -> bytes:
        headers = dict(self.headers)
        if not authenticated:
            headers.pop("Authorization", None)
        if accept:
            headers["Accept"] = accept
        request = urllib.request.Request(f"{self.api_url}{path}", headers=headers)
        remaining = self._remaining_time()
        if remaining <= 0:
            raise _AuditDeadlineExceeded
        timeout = min(self.request_timeout_seconds, remaining)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                payload = response.read()
            if self._remaining_time() <= 0:
                raise _AuditDeadlineExceeded
            return payload
        except urllib.error.HTTPError as error:
            detail = self._error_detail(error)
            if error.code == 404:
                raise ResourceNotFound(f"GitHub API 404 for {path}: {detail}") from error
            if 500 <= error.code <= 599 or self._is_rate_limited(error, detail):
                raise _TransientGitHubFailure(status=error.code, headers=error.headers) from error
            raise PolicyError(f"GitHub API {error.code} for {path}: {detail}") from error
        except (urllib.error.URLError, ConnectionError, TimeoutError, http.client.IncompleteRead) as error:
            transport = self._transport_name(error)
            if transport is None:
                reason = error.reason if isinstance(error, urllib.error.URLError) else error
                raise PolicyError(f"GitHub API request failed for {path}: {reason}") from error
            raise _TransientGitHubFailure(transport=transport) from error

    def _request(self, path: str, *, accept: str | None = None) -> bytes:
        authenticated = "Authorization" in self.headers
        clients = ("authenticated", "credential_free") if authenticated else ("credential_free",)
        attempts = dict.fromkeys(clients, 0)
        for attempt in range(1, self.max_attempts + 1):
            failures: dict[str, _TransientGitHubFailure] = {}
            for client in clients:
                if self._remaining_time() <= 0:
                    raise self._infrastructure_error(path, attempts, failures, reason="audit-deadline")
                attempts[client] += 1
                try:
                    return self._request_once(path, accept=accept, authenticated=client == "authenticated")
                except _AuditDeadlineExceeded:
                    raise self._infrastructure_error(path, attempts, failures, reason="audit-deadline") from None
                except _TransientGitHubFailure as error:
                    failures[client] = error
                    if client == "authenticated":
                        print(
                            f"qualification GitHub API fallback: endpoint=GET {path} "
                            f"authenticated={error.evidence} attempt={attempt}/{self.max_attempts} "
                            "client=credential-free",
                            file=sys.stderr,
                        )
            if attempt == self.max_attempts:
                raise self._infrastructure_error(
                    path,
                    attempts,
                    failures,
                    reason="retry-exhausted",
                )
            self._retry(path, attempt, attempts, failures)
        raise AssertionError("GitHub API retry loop ended unexpectedly")

    def json(self, path: str) -> Any:
        try:
            return json.loads(self._request(path))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise PolicyError(f"GitHub API response for {path} is not valid JSON") from error

    def bytes(self, path: str) -> bytes:
        return self._request(path, accept="application/vnd.github.raw+json")

    def collection(self, path: str, key: str) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        separator = "&" if "?" in path else "?"
        for page in range(1, 11):
            payload = self.json(f"{path}{separator}per_page=100&page={page}")
            page_records = payload.get(key)
            if not isinstance(page_records, list):
                raise PolicyError(f"GitHub API response for {path} has no {key!r} collection")
            records.extend(page_records)
            if len(page_records) < 100:
                return records
        raise PolicyError(f"GitHub API pagination exceeded the audit bound for {path}")

    def list_collection(self, path: str) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        separator = "&" if "?" in path else "?"
        for page in range(1, 11):
            page_records = self.json(f"{path}{separator}per_page=100&page={page}")
            if not isinstance(page_records, list):
                raise PolicyError(f"GitHub API response for {path} is not a collection")
            records.extend(page_records)
            if len(page_records) < 100:
                return records
        raise PolicyError(f"GitHub API pagination exceeded the audit bound for {path}")


def load_policy(path: Path) -> dict[str, Any]:
    try:
        policy = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PolicyError(f"Cannot read qualification policy {path}: {error}") from error
    validate_policy(policy)
    return policy


def _validate_composer_scopes(name: str, target: dict[str, Any]) -> None:
    whole = target.get("composer_trust_required", False)
    scopes = target.get("composer_trust_scopes", [])
    if not isinstance(whole, bool) or not isinstance(scopes, list):
        raise PolicyError(f"{name} has invalid Composer enforcement settings")
    seen = set()
    for scope in scopes:
        if not isinstance(scope, dict) or set(scope) != {"workflow", "job", "required"}:
            raise PolicyError(f"{name} Composer scope requires workflow, job and required")
        if (not isinstance(scope["workflow"], str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.yml", scope["workflow"])
                or not isinstance(scope["job"], str)
                or not JOB_STEP_ID_PATTERN.fullmatch(scope["job"])
                or not isinstance(scope["required"], bool)):
            raise PolicyError(f"{name} has an invalid Composer workflow/job scope")
        if whole and not scope["required"]:
            raise PolicyError(f"{name} whole-target Composer enforcement cannot be scoped down")
        identity = scope["workflow"], scope["job"]
        if identity in seen:
            raise PolicyError(f"{name} has duplicate Composer workflow/job scopes")
        seen.add(identity)


def validate_policy(policy: dict[str, Any]) -> None:
    if policy.get("schema") != SCHEMA:
        raise PolicyError(f"qualification policy schema must be {SCHEMA}")
    if policy.get("organization") != "durable-workflow":
        raise PolicyError("qualification policy organization must be durable-workflow")
    if policy.get("required_status_checks_strict") is not True:
        raise PolicyError("qualification policy must require strict status checks")

    action_runtime = policy.get("action_runtime")
    if not isinstance(action_runtime, dict) or set(action_runtime) != {
        "allowed_container_images",
        "allowed_releases",
        "supported_javascript_runtimes",
    }:
        raise PolicyError("qualification policy must declare the complete action runtime contract")
    if action_runtime["supported_javascript_runtimes"] != SUPPORTED_JAVASCRIPT_ACTION_RUNTIMES:
        raise PolicyError(
            f"qualification policy supported JavaScript action runtimes must be {SUPPORTED_JAVASCRIPT_ACTION_RUNTIMES}"
        )
    allowed_releases = action_runtime["allowed_releases"]
    if not isinstance(allowed_releases, dict) or not allowed_releases:
        raise PolicyError("qualification policy must declare allowed action releases")
    for repository, releases in allowed_releases.items():
        if not isinstance(repository, str) or not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", repository):
            raise PolicyError(f"invalid action repository {repository!r}")
        if (
            not isinstance(releases, dict)
            or not releases
            or not all(
                isinstance(commit, str)
                and COMMIT_PATTERN.fullmatch(commit)
                and isinstance(version, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", version)
                for commit, version in releases.items()
            )
        ):
            raise PolicyError(f"{repository} must map immutable action commits to readable versions")

    allowed_containers = action_runtime["allowed_container_images"]
    if not isinstance(allowed_containers, dict) or not allowed_containers:
        raise PolicyError("qualification policy must declare allowed container image digests")
    for image, releases in allowed_containers.items():
        if not isinstance(image, str) or not re.fullmatch(r"[a-z0-9._/-]+", image):
            raise PolicyError(f"invalid container image {image!r}")
        if (
            not isinstance(releases, dict)
            or not releases
            or not all(
                isinstance(digest, str)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                and isinstance(version, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", version)
                for digest, version in releases.items()
            )
        ):
            raise PolicyError(f"{image} must map immutable image digests to readable versions")

    workflow_trust = policy.get("workflow_trust")
    if not isinstance(workflow_trust, dict) or set(workflow_trust) != {
        "privileged_artifact_handoffs",
        "privileged_tag_dispatch_workflows",
        "privileged_workflow_run_consumers",
        "pull_request_target_exceptions",
    }:
        raise PolicyError("qualification policy must declare the complete workflow trust contract")
    if workflow_trust["pull_request_target_exceptions"] not in ([], [PROTECTED_POLICY_EXCEPTION]):
        raise PolicyError("pull_request_target exceptions require a separately reviewed policy revision")
    artifact_handoffs = workflow_trust["privileged_artifact_handoffs"]
    if not isinstance(artifact_handoffs, dict) or set(artifact_handoffs) != {
        "validator_command",
        "validator_environment",
        "validator_preceding_steps",
        "validator_runner",
    }:
        raise PolicyError("qualification policy must declare the complete privileged artifact handoff contract")
    if (
        not isinstance(artifact_handoffs["validator_command"], str)
        or not artifact_handoffs["validator_command"].strip()
        or artifact_handoffs["validator_environment"]
        != [
            "ARTIFACT_DIRECTORY",
            "EXPECTED_ARTIFACT_DIGEST",
            "EXPECTED_ARTIFACT_ID",
            "EXPECTED_SOURCE_RUN_ATTEMPT",
            "EXPECTED_SOURCE_RUN_ID",
        ]
        or artifact_handoffs["validator_runner"] not in SAFE_VALIDATOR_RUNNERS
    ):
        raise PolicyError("qualification policy has an invalid privileged artifact handoff contract")
    preceding_steps = artifact_handoffs["validator_preceding_steps"]
    if not isinstance(preceding_steps, list) or len(preceding_steps) != 1:
        raise PolicyError("privileged artifact validation must have one reviewed predecessor")
    checkout = preceding_steps[0]
    if (
        not isinstance(checkout, dict)
        or set(checkout) != {"uses", "with"}
        or not isinstance(checkout["uses"], str)
        or _split_action_reference(checkout["uses"]) is None
        or _split_action_reference(checkout["uses"])[0] != "actions/checkout"
        or checkout["with"]
        != {
            "fetch-depth": "0",
            "persist-credentials": "false",
            "ref": "${{ github.sha }}",
        }
    ):
        raise PolicyError("privileged artifact validation predecessor must be the reviewed safe checkout")
    _checkout_repository, _checkout_directory, checkout_commit = _split_action_reference(checkout["uses"])
    checkout_releases = action_runtime["allowed_releases"].get("actions/checkout")
    if (
        not COMMIT_PATTERN.fullmatch(checkout_commit)
        or not isinstance(checkout_releases, dict)
        or checkout_commit not in checkout_releases
    ):
        raise PolicyError("privileged artifact validation predecessor must use an approved checkout release")
    _validate_tag_dispatch_bindings(policy, workflow_trust["privileged_tag_dispatch_workflows"])
    consumers = workflow_trust["privileged_workflow_run_consumers"]
    if not isinstance(consumers, dict):
        raise PolicyError("privileged workflow_run consumers must be an object")
    required_consumer_fields = {
        "artifact_digest_validator_command",
        "artifact_digest_validator_environment",
        "artifact_digest_validator_preceding_steps",
        "event",
        "identity_validator_command",
        "identity_validator_environment",
        "identity_validator_preceding_steps",
        "privileged_job_condition",
        "protected_ref",
        "repository",
        "validator_runner",
        "workflow",
    }
    for path, consumer in consumers.items():
        if not isinstance(path, str) or not re.fullmatch(r"[a-z0-9-]+/[a-z0-9][a-z0-9.-]*\.yml", path):
            raise PolicyError(f"invalid privileged workflow_run consumer path {path!r}")
        if not isinstance(consumer, dict) or set(consumer) != required_consumer_fields:
            raise PolicyError(f"{path} must declare the complete workflow_run trust binding")
        if consumer["event"] not in {"push", "workflow_dispatch"}:
            raise PolicyError(f"{path} source event is not a reviewed trusted event")
        if (
            not isinstance(consumer["validator_runner"], str)
            or consumer["validator_runner"] not in SAFE_VALIDATOR_RUNNERS
        ):
            raise PolicyError(f"{path} validator runner must be a reviewed GitHub-hosted runner")
        string_fields = required_consumer_fields - {
            "artifact_digest_validator_environment",
            "artifact_digest_validator_preceding_steps",
            "identity_validator_environment",
            "identity_validator_preceding_steps",
        }
        if not all(isinstance(consumer[field], str) and consumer[field].strip() for field in string_fields):
            raise PolicyError(f"{path} workflow_run trust binding values must be non-empty strings")
        for field in ("artifact_digest_validator_environment", "identity_validator_environment"):
            environment = consumer[field]
            if (
                not isinstance(environment, list)
                or not all(
                    isinstance(name, str) and name in SAFE_VALIDATOR_ENVIRONMENT_NAMES for name in environment
                )
                or len(environment) != len(set(environment))
            ):
                raise PolicyError(f"{path} {field} must contain only reviewed safe environment names")
        for field in (
            "artifact_digest_validator_preceding_steps",
            "identity_validator_preceding_steps",
        ):
            steps = consumer[field]
            if not isinstance(steps, list) or not 1 <= len(steps) <= 4:
                raise PolicyError(f"{path} {field} must declare one to four reviewed immutable action steps")
            for step in steps:
                if (
                    not isinstance(step, dict)
                    or set(step) != {"uses", "with"}
                    or not isinstance(step["uses"], str)
                    or not isinstance(step["with"], dict)
                    or not step["with"]
                    or not all(
                        isinstance(name, str)
                        and isinstance(value, str)
                        and value
                        for name, value in step["with"].items()
                    )
                ):
                    raise PolicyError(f"{path} {field} must contain only reviewed immutable action steps")
                parsed = _split_action_reference(step["uses"])
                if parsed is None:
                    raise PolicyError(f"{path} {field} must contain only reviewed immutable action steps")
                repository, _manifest_directory, commit = parsed
                releases = action_runtime["allowed_releases"].get(repository)
                if (
                    repository not in SAFE_VALIDATOR_ACTION_REPOSITORIES
                    or not COMMIT_PATTERN.fullmatch(commit)
                    or not isinstance(releases, dict)
                    or commit not in releases
                ):
                    raise PolicyError(f"{path} {field} must contain only reviewed immutable action steps")
                settings = step["with"]
                if repository == "actions/checkout":
                    trusted_controller = settings == {"persist-credentials": "false"}
                    qualified_source = (
                        consumer["event"] == "push"
                        and field == "artifact_digest_validator_preceding_steps"
                        and settings
                        == {
                            "fetch-depth": "0",
                            "ref": "${{ needs.bind.outputs.source_head_sha }}",
                        }
                    )
                    if not trusted_controller and not qualified_source:
                        raise PolicyError(
                            f"{path} {field} checkout must select only the trusted controller"
                        )
                if repository == "actions/setup-python" and (
                    set(settings) != {"python-version"}
                    or re.fullmatch(r"3\.\d+", settings["python-version"]) is None
                ):
                    raise PolicyError(f"{path} {field} Python setup must select one reviewed runtime")
                if repository == "actions/download-artifact":
                    selectors = {"artifact-ids", "name", "pattern"}.intersection(settings)
                    if (
                        len(selectors) != 1
                        or set(settings)
                        != selectors | {"digest-mismatch", "github-token", "path", "run-id"}
                        or settings["digest-mismatch"] != "error"
                        or settings["github-token"] != "${{ github.token }}"
                        or re.fullmatch(r"[a-z0-9][a-z0-9_-]*", settings["path"]) is None
                        or re.fullmatch(
                            r"\$\{\{ needs\.[A-Za-z0-9_-]+\.outputs\.[A-Za-z0-9_-]+ }}",
                            settings["run-id"],
                        )
                        is None
                    ):
                        raise PolicyError(f"{path} {field} artifact download must bind one exact source run")
        if any(
            _split_action_reference(step["uses"])[0] == "actions/download-artifact"
            for step in consumer["identity_validator_preceding_steps"]
        ):
            raise PolicyError(f"{path} identity validation must precede artifact downloads")
        has_artifact_download = any(
            _split_action_reference(step["uses"])[0] == "actions/download-artifact"
            for step in consumer["artifact_digest_validator_preceding_steps"]
        )
        if consumer["event"] == "workflow_dispatch" and not has_artifact_download:
            raise PolicyError(f"{path} artifact validation must follow a reviewed artifact download")

    targets = policy.get("targets")
    if not isinstance(targets, dict) or set(targets) != set(EXPECTED_TARGETS):
        missing = sorted(set(EXPECTED_TARGETS) - set(targets or {}))
        extra = sorted(set(targets or {}) - set(EXPECTED_TARGETS))
        raise PolicyError(f"qualification target inventory mismatch; missing={missing}, extra={extra}")

    for name, (expected_repository, expected_branch) in EXPECTED_TARGETS.items():
        target = targets[name]
        _validate_composer_scopes(name, target)
        if target.get("repository") != expected_repository or target.get("branch") != expected_branch:
            raise PolicyError(
                f"{name} must target {expected_repository}@{expected_branch}, got "
                f"{target.get('repository')}@{target.get('branch')}"
            )
        expected_public_audit = name in EXPECTED_PUBLIC_AUDIT_TARGETS
        if target.get("public_audit", True) is not expected_public_audit:
            raise PolicyError(f"{name} public_audit must be {expected_public_audit}")
        workflows = target.get("workflows")
        if not isinstance(workflows, list) or not workflows:
            raise PolicyError(f"{name} must declare at least one qualification workflow")
        checks: set[str] = set()
        paths: set[str] = set()
        preflight_workflows: list[str] = []
        for workflow in workflows:
            path = workflow.get("path")
            check = workflow.get("required_check")
            if not isinstance(path, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.yml", path):
                raise PolicyError(f"{name} has invalid workflow path {path!r}")
            if not isinstance(check, str) or not check.strip():
                raise PolicyError(f"{name}/{path} has no required check context")
            if not isinstance(workflow.get("matrix_independent"), bool):
                raise PolicyError(f"{name}/{path} must declare matrix_independent")
            action_policy_preflight = workflow.get("action_policy_preflight", False)
            if not isinstance(action_policy_preflight, bool):
                raise PolicyError(f"{name}/{path} action_policy_preflight must be a boolean")
            if action_policy_preflight:
                preflight_workflows.append(path)
            if path in paths or check in checks:
                raise PolicyError(f"{name} has duplicate workflow paths or check contexts")
            paths.add(path)
            checks.add(check)

        expected_preflight_count = 0 if name == "github-control-plane" else 1
        if len(preflight_workflows) != expected_preflight_count:
            raise PolicyError(
                f"{name} must declare exactly {expected_preflight_count} central action policy "
                f"preflight workflow(s), got {sorted(preflight_workflows)}"
            )


def _normalized_shell(value: object) -> str:
    return re.sub(r"\s+", " ", value.strip()) if isinstance(value, str) else ""


def _is_action_step(step: object, repository: str) -> bool:
    if not isinstance(step, dict) or not isinstance(step.get("uses"), str):
        return False
    parsed = _split_action_reference(step["uses"])
    return (
        parsed is not None
        and parsed[0] == repository
        and parsed[1] == ""
        and COMMIT_PATTERN.fullmatch(parsed[2]) is not None
    )


PINNED_POLICY_HEAD_CHECK = (
    'set -euo pipefail\n'
    'test "$(git -C .central-action-policy rev-parse HEAD)" = "$POLICY_CENTRAL_SHA"'
)
PINNED_POLICY_INSTALL = (
    "python -I -m pip --disable-pip-version-check install --require-hashes --no-deps "
    "--only-binary=:all: -r .central-action-policy/qualification/requirements.lock"
)
PINNED_POLICY_READBACK = (
    "python -I -c 'import sys, yaml; assert sys.version_info[:3] == (3, 13, 18); "
    'assert yaml.__version__ == "6.0.2"; print(sys.version.split()[0], yaml.__version__)\''
)
CLEAN_POLICY_BOOTSTRAP = "75587fc33ff40c34f32ef777293dad56bb6f48c7"
POLICY_BOOTSTRAP_ACTION = "durable-workflow/.github/.github/actions/bootstrap-patched-pip"
CLOUD_ROUTE_ENV_KEYS = frozenset((
    "APP_ENV", "APP_KEY", "BCRYPT_ROUNDS", "BROADCAST_CONNECTION", "CACHE_STORE",
    "DB_CONNECTION", "DB_DATABASE", "MAIL_MAILER", "QUEUE_CONNECTION", "SESSION_DRIVER",
))
# Bind the private consumer's finite synthetic mapping without publishing its values.
CLOUD_ROUTE_ENV_SHA256 = "e2cf2b25c8d4e5096b87acee26f0b10b95f4bf2e9ec3b0b5d0bf49e7ad161c5f"


def _policy_preflight_job(label, jobs):
    preflight = jobs.get("action-policy")
    if not isinstance(preflight, dict):
        raise PolicyError(f"{label} has no central action policy preflight job")
    accepted_conditions = {"", "github.server_url == 'https://github.com'"}
    if (
        preflight.get("name") != "Central action policy preflight"
        or _condition_without_expression_wrapper(preflight.get("if", "")) not in accepted_conditions
        or preflight.get("runs-on") != "ubuntu-latest"
        or preflight.get("timeout-minutes") != "5"
        or preflight.get("needs") is not None
        or preflight.get("permissions") is not None
        or preflight.get("env") is not None
    ):
        raise PolicyError(f"{label} central action policy preflight job is not the reviewed read-only shape")

    return preflight


def _verify_policy_checkouts(label, candidate, central, central_ref="main"):
    if (
        not _is_action_step(candidate, "actions/checkout")
        or candidate.get("with") != {"persist-credentials": "false"}
    ):
        raise PolicyError(f"{label} central action policy preflight must check out credential-free candidate source")
    if (
        not _is_action_step(central, "actions/checkout")
        or central.get("with")
        != {
            "repository": CENTRAL_ACTION_REPOSITORY,
            "ref": central_ref,
            "path": ".central-action-policy",
            "persist-credentials": "false",
        }
    ):
        raise PolicyError(f"{label} central action policy preflight must use protected central policy source")


def _verify_policy_python(label, setup_python, version):
    if (
        not _is_action_step(setup_python, "actions/setup-python")
        or setup_python.get("with") != {"python-version": version}
    ):
        raise PolicyError(f"{label} central action policy preflight must use the reviewed Python runtime")


def _verify_policy_validation(label, validate, target_name, interpreter):
    expected = (
        f"{interpreter} .central-action-policy/scripts/qualification_policy.py validate "
        f"--policy .central-action-policy/qualification/policy.json --target {target_name} "
        "--workflow-directory .github/workflows"
    )
    if set(validate) - {"name", "run"} or _normalized_shell(validate.get("run")) != expected:
        raise PolicyError(f"{label} central action policy preflight does not invoke the reviewed validator")


def _verify_pinned_policy_head(label, step):
    expected = step.get("env")
    source = step.get("run")
    lines = "\n".join(line.strip() for line in source.strip().splitlines()) if isinstance(source, str) else ""
    if (set(step) - {"name", "run", "env"} or not isinstance(expected, dict)
            or set(expected) != {"POLICY_CENTRAL_SHA"}
            or not isinstance(expected["POLICY_CENTRAL_SHA"], str)
            or COMMIT_PATTERN.fullmatch(expected["POLICY_CENTRAL_SHA"]) is None
            or lines != PINNED_POLICY_HEAD_CHECK):
        raise PolicyError(f"{label} requires immediate exact effective central HEAD binding")


def _verify_pinned_policy_steps(target_name, label, preflight, steps, approved_bootstraps):
    if set(preflight) - {"name", "if", "runs-on", "timeout-minutes", "steps"}:
        raise PolicyError(f"{label} pinned central preflight has an unreviewed job context")
    candidate, central, head_check, setup_python, bootstrap, install, readback, validate = steps
    if any(set(step) - {"name", "uses", "with"} for step in (candidate, central, setup_python)):
        raise PolicyError(f"{label} pinned central preflight has an unreviewed action context")
    _verify_pinned_policy_head(label, head_check)
    central_ref = head_check["env"]["POLICY_CENTRAL_SHA"] if target_name in LOCAL_TARGETS else "main"
    _verify_policy_checkouts(label, candidate, central, central_ref)
    _verify_policy_python(label, setup_python, "3.13.18")
    revisions = {CLEAN_POLICY_BOOTSTRAP} if approved_bootstraps is None else approved_bootstraps
    expected = f"{POLICY_BOOTSTRAP_ACTION}@{CLEAN_POLICY_BOOTSTRAP}"
    if (CLEAN_POLICY_BOOTSTRAP not in revisions or set(bootstrap) - {"name", "uses", "with"}
            or bootstrap.get("uses") != expected
            or bootstrap.get("with") not in (None, {"clients": "pip,python"})):
        raise PolicyError(f"{label} pinned central preflight requires the reviewed clean-trust bootstrap")
    for step, command in ((install, PINNED_POLICY_INSTALL), (readback, PINNED_POLICY_READBACK)):
        if set(step) - {"name", "run"} or _normalized_shell(step.get("run")) != command:
            raise PolicyError(f"{label} pinned central dependency install/readback is not the reviewed isolated shape")
    _verify_policy_validation(label, validate, target_name, "python -I")


def _verify_legacy_policy_steps(target_name, label, steps, approved_bootstraps):
    if isinstance(steps, list) and len(steps) == 6:
        bootstrap = steps[3]
        revisions = approved_bootstraps if approved_bootstraps is not None else {"ff93e15dd3d3aa0b5ba8991fe5101a9e1be49c10"}
        references = {f"{POLICY_BOOTSTRAP_ACTION}@{sha}" for sha in revisions}
        if (
            not isinstance(bootstrap, dict)
            or set(bootstrap) - {"name", "uses"}
            or bootstrap.get("uses")
            not in references
        ):
            raise PolicyError(f"{label} central action policy preflight has an unreviewed pip bootstrap")
        steps = steps[:3] + steps[4:]
    if not isinstance(steps, list) or len(steps) != 5 or not all(isinstance(step, dict) for step in steps):
        raise PolicyError(f"{label} central action policy preflight must contain the five reviewed steps")
    candidate, central, setup_python, install, validate = steps
    _verify_policy_checkouts(label, candidate, central)
    _verify_policy_python(label, setup_python, "3.13")
    reviewed_install_commands = {
        "python -m pip install PyYAML==6.0.2",
        "python -m pip install --only-binary :all: PyYAML==6.0.2",
    }
    if set(install) - {"name", "run"} or _normalized_shell(install.get("run")) not in reviewed_install_commands:
        raise PolicyError(f"{label} central action policy preflight must install the reviewed policy dependency")
    _verify_policy_validation(label, validate, target_name, "python")



def _verify_native_server_policy_steps(label, preflight, steps, approved_bootstraps):
    if (set(preflight) - {"name", "runs-on", "timeout-minutes", "steps"}
            or not isinstance(steps, list) or len(steps) != 6
            or not all(isinstance(step, dict) for step in steps)):
        raise PolicyError(f"{label} Native source preflight must contain the six reviewed steps")
    candidate, central, setup_python, bootstrap, install, validate = steps
    if any(set(step) - {"name", "uses", "with"} for step in (candidate, central, setup_python)):
        raise PolicyError(f"{label} Native source preflight has an unreviewed action context")
    _verify_policy_checkouts(label, candidate, central)
    _verify_policy_python(label, setup_python, "3.13")
    revisions = {CLEAN_POLICY_BOOTSTRAP} if approved_bootstraps is None else approved_bootstraps
    expected = f"{POLICY_BOOTSTRAP_ACTION}@{CLEAN_POLICY_BOOTSTRAP}"
    if (CLEAN_POLICY_BOOTSTRAP not in revisions or set(bootstrap) - {"name", "uses"}
            or bootstrap.get("uses") != expected):
        raise PolicyError(f"{label} Native source preflight requires the reviewed clean-trust bootstrap")
    if (set(install) - {"name", "run", "env"}
            or install.get("env") != {"PIP_USE_DEPRECATED": "legacy-certs"}
            or _normalized_shell(install.get("run")) != PINNED_POLICY_INSTALL):
        raise PolicyError(f"{label} Native source preflight requires the isolated hash-closed dependency install")
    _verify_policy_validation(label, validate, "server", "python -I")


def _verify_pinned_policy_context(label, document):
    if (set(document) - {"name", "on", "permissions", "concurrency", "jobs"}
            or document.get("permissions") != {"contents": "read"}):
        raise PolicyError(f"{label} pinned central preflight has an unreviewed workflow context")


def _verify_cloud_route_environment(label, environment):
    if (not isinstance(environment, dict) or set(environment) != CLOUD_ROUTE_ENV_KEYS
            or any(not isinstance(value, str) for value in environment.values())):
        raise PolicyError(f"{label} Cloud route gate has an unreviewed environment shape")
    encoded = json.dumps(environment, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if hashlib.sha256(encoded).hexdigest() != CLOUD_ROUTE_ENV_SHA256:
        raise PolicyError(f"{label} Cloud route gate environment differs from the exact reviewed mapping")


def _verify_cloud_hotfix_dependencies(label, jobs):
    hotfix = jobs.get("hotfix-build")
    if (not isinstance(hotfix, dict)
            or _condition_without_expression_wrapper(hotfix.get("if", "")) !=
                "github.event_name == 'workflow_dispatch' && inputs.hotfix_build"
            or hotfix.get("needs") not in ("action-policy", ["action-policy"])):
        raise PolicyError(f"{label} Cloud hotfix must retain its separate successful policy dependency")
    for job in jobs.values():
        condition = _condition_without_expression_wrapper(job.get("if", "")) if isinstance(job, dict) else ""
        if ("inputs.hotfix_build" not in condition
                or condition in {"!inputs.hotfix_build", "always() && !inputs.hotfix_build"}):
            continue
        if (condition != "github.event_name == 'workflow_dispatch' && inputs.hotfix_build"
                or job.get("needs") not in ("action-policy", ["action-policy"])):
            raise PolicyError(f"{label} Cloud hotfix path lost its separate policy dependency")


def _verify_pinned_policy_gate(label, gate, cloud_route=False):
    allowed = {"name", "needs", "if", "runs-on", "timeout-minutes", "steps"}
    condition, timeout = "always()", "5"
    if cloud_route:
        allowed.add("env")
        condition, timeout = "always() && !inputs.hotfix_build", "20"
        _verify_cloud_route_environment(label, gate.get("env"))
    if (set(gate) - allowed
            or _condition_without_expression_wrapper(gate.get("if", "")) != condition
            or gate.get("runs-on") != "ubuntu-latest"
            or gate.get("timeout-minutes") != timeout
            or gate.get("needs") not in ("action-policy", ["action-policy"])):
        raise PolicyError(f"{label} pinned central preflight requires an unconditional closed result gate")
    assertion = {
        "env": {"ACTION_POLICY_RESULT": "${{ needs.action-policy.result }}"},
        "run": 'test "$ACTION_POLICY_RESULT" = success',
    }
    steps = gate.get("steps")
    first = steps[0] if isinstance(steps, list) and steps else None
    if (not isinstance(first, dict) or set(first) - {"name", "env", "run"}
            or first.get("env") != assertion["env"]
            or _normalized_shell(first.get("run")) != assertion["run"]):
        raise PolicyError(f"{label} pinned central preflight requires a closed unconditional result assertion")


def _verify_native_server_policy_gate(label, gate):
    allowed = {"name", "needs", "if", "runs-on", "timeout-minutes", "env", "steps"}
    expected_env = {
        "CONTRACTS_RESULT": "${{ needs.contracts.result }}",
        "NEEDS_CODEC_PROOFS": "${{ needs.contracts.outputs.needs_codec_proofs }}",
        "PROOFS_RESULT": "${{ needs.codec-counterfactual.result }}",
    }
    condition = gate.get("if")
    if (set(gate) - allowed
            or not isinstance(condition, str)
            or _condition_without_expression_wrapper(condition) != "always()"
            or gate.get("runs-on") != "ubuntu-latest"
            or gate.get("timeout-minutes") != "3"
            or gate.get("needs") != ["action-policy", "contracts", "codec-counterfactual"]
            or gate.get("env") != expected_env):
        raise PolicyError(f"{label} Native source requires the unconditional closed result gate")

    assertions = (
        ({"ACTION_POLICY_RESULT": "${{ needs.action-policy.result }}"}, 'test "$ACTION_POLICY_RESULT" = success'),
        (None,
         'test "$CONTRACTS_RESULT" = success\n'
         'if [[ "$NEEDS_CODEC_PROOFS/$PROOFS_RESULT" == true/success ]] ||\n'
         '  [[ "$NEEDS_CODEC_PROOFS/$PROOFS_RESULT" == false/skipped ]]; then\n'
         '  exit 0\n'
         'fi\n'
         'printf \'Unexpected Native codec proof result: %s/%s\\n\' "$NEEDS_CODEC_PROOFS" "$PROOFS_RESULT" >&2\n'
         'exit 1'),
    )
    steps = gate.get("steps")
    if not isinstance(steps, list) or len(steps) != len(assertions):
        raise PolicyError(f"{label} Native source requires both reviewed result assertions")
    for step, (environment, command) in zip(steps, assertions):
        if (not isinstance(step, dict) or set(step) - {"name", "env", "run"}
                or step.get("env") != environment
                or not isinstance(step.get("run"), str) or step["run"].strip() != command):
            raise PolicyError(f"{label} Native source requires both reviewed result assertions")


def _verify_policy_result_gate(label, jobs, gate_job_name, pinned=False, target_name=None):
    accepted_conditions = {"", "github.server_url == 'https://github.com'"}
    gate = jobs[gate_job_name]
    if pinned:
        cloud_route = (target_name == "cloud" and gate_job_name == "route-drift-guard"
                       and gate.get("name") == "Route Drift Guard")
        _verify_pinned_policy_gate(label, gate, cloud_route)
        if cloud_route:
            _verify_cloud_hotfix_dependencies(label, jobs)
    if "action-policy" not in _job_needs(gate, f"{label} required check gate"):
        raise PolicyError(f"{label} required check does not depend on the central action policy preflight")
    condition = gate.get("if")
    if not isinstance(condition, str) or "always()" not in _condition_without_expression_wrapper(condition):
        raise PolicyError(f"{label} required check must run after a failed central action policy preflight")
    reviewed_gate = {
        "env": {"ACTION_POLICY_RESULT": "${{ needs.action-policy.result }}"},
        "run": 'test "$ACTION_POLICY_RESULT" = success',
    }
    if not any(
        isinstance(step, dict)
        and _condition_without_expression_wrapper(step.get("if", "")) in accepted_conditions
        and step.get("env") == reviewed_gate["env"]
        and _normalized_shell(step.get("run")) == reviewed_gate["run"]
        for step in gate.get("steps") or []
    ):
        raise PolicyError(f"{label} required check does not fail closed on the central action policy result")


def _verify_action_policy_preflight(
    target_name: str,
    label: str,
    jobs: dict[str, Any],
    gate_job_name: str,
    approved_bootstraps: set[str] | None = None,
) -> bool:
    preflight = _policy_preflight_job(label, jobs)
    steps = preflight.get("steps")
    native_server = target_name == "server" and label == "server/.github/workflows/native-source.yml"
    pinned = isinstance(steps, list) and len(steps) == 8 and all(isinstance(step, dict) for step in steps)
    if target_name in LOCAL_TARGETS and not pinned:
        raise PolicyError(f"{label} local preflight requires the complete pinned profile")
    if native_server:
        _verify_native_server_policy_steps(label, preflight, steps, approved_bootstraps)
        _verify_native_server_policy_gate(label, jobs[gate_job_name])
        return True
    if pinned:
        _verify_pinned_policy_steps(target_name, label, preflight, steps, approved_bootstraps)
    else:
        _verify_legacy_policy_steps(target_name, label, steps, approved_bootstraps)
    _verify_policy_result_gate(label, jobs, gate_job_name, pinned, target_name)
    return pinned


def _stable_check_jobs(jobs: dict[str, Any], required_check: str) -> list[str]:
    stable_jobs = []
    for job_id, job in jobs.items():
        if not isinstance(job_id, str) or not isinstance(job, dict):
            continue
        job_name = job.get("name", job_id)
        strategy = job.get("strategy")
        has_matrix = isinstance(strategy, dict) and "matrix" in strategy
        if isinstance(job_name, str) and job_name == required_check and "${{" not in job_name and not has_matrix:
            stable_jobs.append(job_id)
    return stable_jobs


def verify_workflow_source(name: str, branch: str, workflow: dict[str, Any], source: str, approved_bootstraps: set[str] | None = None) -> None:
    label = f"{name}/.github/workflows/{workflow['path']}"
    if not re.search(r"(?m)^  push:\s*$", source):
        raise PolicyError(f"{label} does not run automatically on target pushes")
    if branch not in source:
        raise PolicyError(f"{label} does not name target branch {branch!r}")
    if not re.search(r"(?m)^  pull_request:\s*$", source):
        raise PolicyError(f"{label} does not qualify changes before target-branch updates")
    if not re.search(r"(?m)^  workflow_dispatch:\s*$", source):
        raise PolicyError(f"{label} has no GitHub-owned manual recovery trigger")
    if "timeout-minutes:" not in source:
        raise PolicyError(f"{label} has no bounded job timeout")
    if workflow["matrix_independent"] and not re.search(r"(?m)^\s+fail-fast:\s*false\s*$", source):
        raise PolicyError(f"{label} does not keep matrix cells independent")

    document = _parse_yaml(source, label)
    jobs = document.get("jobs") if isinstance(document, dict) else None
    if not isinstance(jobs, dict) or not jobs:
        raise PolicyError(f"{label} must declare jobs")
    required_check = workflow["required_check"]
    stable_jobs = _stable_check_jobs(jobs, required_check)
    if len(stable_jobs) != 1:
        raise PolicyError(
            f"{label} does not emit required check {required_check!r} as exactly one stable non-matrix job; "
            f"matching jobs={stable_jobs}"
        )
    if workflow.get("action_policy_preflight") is True:
        if _verify_action_policy_preflight(name, label, jobs, stable_jobs[0], approved_bootstraps):
            _verify_pinned_policy_context(label, document)
            _parse_yaml(source, label, reject_duplicates=True)


class PinnedPolicyLoader(yaml.BaseLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise PolicyError("Pinned policy mapping has a duplicate or non-string key")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def _parse_yaml(source: str, label: str, reject_duplicates=False) -> Any:
    try:
        loader = PinnedPolicyLoader if reject_duplicates else yaml.BaseLoader
        return yaml.load(source, Loader=loader)
    except yaml.YAMLError as error:
        raise PolicyError(f"cannot parse {label} as YAML: {error}") from error


def _workflow_action_references(source: str, label: str) -> list[str]:
    document = _parse_yaml(source, label)
    references: list[str] = []

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "uses":
                    if not isinstance(value, str):
                        raise PolicyError(f"{label} has a non-string action reference")
                    references.append(value)
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(document)
    return references


def _split_action_reference(specification: str) -> tuple[str, str, str] | None:
    if specification.startswith(("./", "docker://")):
        return None
    action, separator, reference = specification.rpartition("@")
    if not separator or not reference or "${{" in specification:
        raise PolicyError(f"action reference must be static and versioned: {specification!r}")
    parts = action.split("/")
    if len(parts) < 2 or not all(parts[:2]):
        raise PolicyError(f"invalid action reference {specification!r}")
    repository = "/".join(parts[:2]).lower()
    manifest_directory = "/".join(parts[2:])
    return repository, manifest_directory, reference


def _split_container_reference(specification: str) -> tuple[str, str] | None:
    if not specification.startswith("docker://"):
        return None
    image, separator, digest = specification.removeprefix("docker://").rpartition("@")
    if not separator or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise PolicyError(f"container action must use an immutable sha256 digest: {specification!r}")
    if not re.fullmatch(r"[a-z0-9._/-]+", image):
        raise PolicyError(f"invalid container action image {image!r}")
    return image, digest


def _permissions_with_write(permissions: Any, label: str) -> set[str]:
    if not isinstance(permissions, dict):
        raise PolicyError(f"{label} permissions must be an explicit mapping")
    writes: set[str] = set()
    for scope, access in permissions.items():
        if not isinstance(scope, str) or access not in {"read", "write", "none"}:
            raise PolicyError(f"{label} has invalid permission {scope!r}: {access!r}")
        if access == "write":
            writes.add(scope)
    return writes


def _reference_source_lines(source: str, specification: str) -> list[str]:
    pattern = re.compile(rf"(?:^|[{{,\s-])uses\s*:\s*['\"]?{re.escape(specification)}(?:['\"]|[\s,}}#]|$)")
    return [line for line in source.splitlines() if pattern.search(line)]


def _require_reference_comment(source: str, specification: str, version: str, label: str) -> None:
    lines = _reference_source_lines(source, specification)
    if not lines:
        raise PolicyError(f"{label} cannot locate source for action reference {specification!r}")
    comment = re.compile(rf"#\s*{re.escape(version)}(?:\s|$)")
    if any(not comment.search(line) for line in lines):
        raise PolicyError(f"{label} action {specification} must carry readable version comment '# {version}'")


def _job_action_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps") or []
    if not isinstance(steps, list):
        return []
    return [step for step in steps if isinstance(step, dict) and isinstance(step.get("uses"), str)]


def _job_needs(job: dict[str, Any], label: str) -> set[str]:
    needs = job.get("needs")
    if needs is None:
        return set()
    if isinstance(needs, str) and needs:
        return {needs}
    if isinstance(needs, list) and all(isinstance(name, str) and name for name in needs):
        return set(needs)
    raise PolicyError(f"{label} has an invalid needs dependency")


def _string_values(value: Any) -> list[str]:
    values: list[str] = []
    if isinstance(value, dict):
        for nested in value.values():
            values.extend(_string_values(nested))
    elif isinstance(value, list):
        for nested in value:
            values.extend(_string_values(nested))
    elif isinstance(value, str):
        values.append(value)
    return values


def _references_secret_context(value: Any) -> bool:
    for scalar in _string_values(value):
        for expression in re.findall(r"\$\{\{(.*?)}}", scalar, flags=re.DOTALL):
            if re.search(r"(?i)\bsecrets\b", expression):
                return True
    return False


def _main_sonar_coverage_condition(job: dict[str, Any]) -> bool:
    condition = job.get("if")
    return (
        isinstance(condition, str)
        and _condition_without_expression_wrapper(condition)
        == "github.event_name != 'pull_request' && github.ref == 'refs/heads/main'"
        and job.get("needs") == ["coverage"]
    )


def _sonar_report_download(step: object) -> bool:
    return (
        isinstance(step, dict)
        and set(step).issubset({"name", "uses", "with"})
        and _is_action_step(step, "actions/download-artifact")
        and step.get("with") == {
            "artifact-ids": "${{ needs.coverage.outputs.sonar_artifact_id }}",
            "path": ".sonar-coverage",
            "digest-mismatch": "error",
        }
    )


def _isolated_sonar_job(job: dict[str, Any]) -> bool:
    """Keep the analysis credential on trusted branches and on the final scanner step."""
    condition = job.get("if")
    report_import = _main_sonar_coverage_condition(job)
    standalone = (
        isinstance(condition, str)
        and _condition_without_expression_wrapper(condition)
        == "github.event_name != 'pull_request' || "
        "github.event.pull_request.head.repo.full_name == github.repository"
        and job.get("needs") is None
    )
    if not standalone and not report_import:
        return False
    if not set(job).issubset({"name", "if", "runs-on", "timeout-minutes", "steps", "needs"}):
        return False
    if job.get("runs-on") != "ubuntu-latest" or job.get("timeout-minutes") != "15":
        return False
    steps = job.get("steps")
    if not isinstance(steps, list) or len(steps) < 2:
        return False
    if report_import and (len(steps) != 3 or not _sonar_report_download(steps[1])):
        return False
    checkout, scanner = steps[0], steps[-1]
    if any(not isinstance(step, dict) or _references_secret_context(step) for step in steps[1:-1]):
        return False
    if not isinstance(checkout, dict) or not isinstance(scanner, dict):
        return False
    if (
        _references_secret_context({key: value for key, value in job.items() if key != "steps"})
        or _references_secret_context(checkout)
        or _references_secret_context({key: value for key, value in scanner.items() if key != "env"})
    ):
        return False
    if not set(checkout).issubset({"name", "uses", "with"}):
        return False
    reference = _split_action_reference(checkout.get("uses", ""))
    if reference is None or reference[0] != "actions/checkout" or reference[1]:
        return False
    if checkout.get("with") != {"fetch-depth": "0", "persist-credentials": "false"}:
        return False
    if not set(scanner).issubset({"name", "uses", "env", "with"}):
        return False
    reference = _split_action_reference(scanner.get("uses", ""))
    if reference is None or reference[0] != "sonarsource/sonarqube-scan-action" or reference[1]:
        return False
    arguments = "-Dsonar.qualitygate.wait=true -Dsonar.qualitygate.timeout=300"
    allowed_arguments = {arguments}
    if standalone:
        allowed_arguments.add(arguments + " -Dsonar.coverage.exclusions=**/*")
    settings = scanner.get("with")
    return (
        scanner.get("env") == {"SONAR_TOKEN": "${{ secrets.SONAR_TOKEN }}"}
        and isinstance(settings, dict) and set(settings) == {"args"}
        and isinstance(settings.get("args"), str)
        and settings.get("args") in allowed_arguments
    )


def _merge_queue_sonar_workflow(document: dict[str, Any], target: str, path: str) -> bool:
    """Allow one default-branch static scanner, with no candidate execution."""
    if target != "server" or Path(path).name != "queue-sonar.yml":
        return False
    if set(document) != {"name", "on", "permissions", "concurrency", "jobs"}:
        return False
    # Allow each exact producer separately while Server moves the required check.
    if document["on"] not in (
        {"workflow_run": {"workflows": ["PHPUnit Feature"], "types": ["completed"]}},
        {"workflow_run": {"workflows": ["Native source"], "types": ["completed"]}},
    ):
        return False
    if document["permissions"] != {"contents": "read"} or document["concurrency"] != {
        "group": "queue-sonar-${{ github.event.workflow_run.head_sha }}", "cancel-in-progress": "false",
    }:
        return False
    jobs = document["jobs"]
    if not isinstance(jobs, dict) or set(jobs) != {"queue-analysis"}:
        return False
    job = jobs["queue-analysis"]
    if not isinstance(job, dict) or set(job) != {"name", "if", "runs-on", "timeout-minutes", "steps"}:
        return False
    if job["runs-on"] != "ubuntu-latest" or job["timeout-minutes"] != "20" or job["if"] != (
        "github.event_name == 'workflow_run' && "
        "github.event.workflow_run.event == 'merge_group' && "
        "github.event.workflow_run.conclusion == 'success'"
    ):
        return False
    steps = job["steps"]
    if not isinstance(steps, list) or len(steps) != 5:
        return False
    normalized = []
    for name in [document["name"], job["name"], *[step.get("name", "") for step in steps if isinstance(step, dict)]]:
        if not isinstance(name, str) or "${{" in name:
            return False
    for step in steps:
        if not isinstance(step, dict):
            return False
        value = {key: content for key, content in step.items() if key != "name"}
        if "uses" in value:
            reference = _split_action_reference(value["uses"])
            if reference is None or reference[1]:
                return False
            # Immutable action approval is checked before this trust profile.
            value["uses"] = reference[0]
        normalized.append(value)
    return normalized == [
        {"uses": "actions/checkout", "with": {
            "ref": "${{ github.workflow_sha }}", "path": ".sonar-control", "persist-credentials": "false",
        }},
        {"id": "candidate", "run": "node .sonar-control/scripts/ci/merge-queue-sonar.mjs validate"},
        {"uses": "actions/checkout", "with": {
            "ref": "${{ steps.candidate.outputs.sha }}", "path": ".sonar-candidate", "fetch-depth": "0",
            "persist-credentials": "false", "submodules": "false", "lfs": "false",
        }},
        {"run": "node .sonar-control/scripts/ci/merge-queue-sonar.mjs prepare"},
        {"uses": "sonarsource/sonarqube-scan-action", "env": {"SONAR_TOKEN": "${{ secrets.SONAR_TOKEN }}"},
         "with": {"projectBaseDir": ".sonar-candidate", "args": (
             "-Dsonar.branch.name=${{ steps.candidate.outputs.branch }} "
             "-Dsonar.scm.revision=${{ steps.candidate.outputs.sha }} "
             "-Dsonar.scm.exclusions.disabled=true "
             "-Dsonar.rust.clippy.enabled=false "
             "-Dsonar.working.directory=${{ runner.temp }}/queue-sonar-work "
             "-Dsonar.qualitygate.wait=false"
         )}},
    ]


def _sonar_coverage_handoff(
    jobs: dict[str, Any],
    job: dict[str, Any],
    download_index: int,
    target: str,
) -> bool:
    """Accept only approved coverage data from the same build's named producer."""
    if download_index != 1 or not _main_sonar_coverage_condition(job) or not _isolated_sonar_job(job):
        return False
    producer = jobs.get("coverage")
    if not isinstance(producer, dict):
        return False
    outputs = producer.get("outputs")
    steps = producer.get("steps")
    if not isinstance(outputs, dict) or outputs.get("sonar_artifact_id") != (
        "${{ steps.sonar_coverage.outputs.artifact-id }}"
    ) or not isinstance(steps, list):
        return False
    uploads = [step for step in steps if isinstance(step, dict)
               and step.get("id") == "sonar_coverage"]
    if len(uploads) != 1:
        return False
    return _sonar_report_upload(uploads[0], target)


def _sonar_report_upload(upload: dict[str, Any], target: str) -> bool:
    if set(upload) - {"id", "name", "uses", "with"} or not _is_action_step(upload, "actions/upload-artifact"):
        return False
    settings = upload.get("with")
    if not isinstance(settings, dict) or set(settings) != {"name", "path", "if-no-files-found", "retention-days"}:
        return False
    if settings.get("name") != "sonar-coverage" or settings.get("if-no-files-found") != "error" \
            or settings.get("retention-days") != "1":
        return False
    paths = settings.get("path")
    if not isinstance(paths, str) or not paths.strip():
        return False
    if target == "sdk-go":
        return paths.strip() == "coverage.out"
    return all(
        path == "coverage.xml" or re.fullmatch(r"build/[a-zA-Z0-9_/-]+-coverage\.xml", path) is not None
        for path in (line.strip() for line in paths.splitlines())
    )


def _unsafe_cache_path(path: str) -> bool:
    paths = [candidate.strip() for candidate in path.splitlines() if candidate.strip()]
    if not paths:
        return True
    for candidate in paths:
        candidate = candidate.removeprefix("!").strip().replace("\\", "/")
        compact = re.sub(r"\s+", "", candidate)
        if compact in {
            ".",
            "./",
            "..",
            "/",
            "/*",
            "/**",
            "**",
            "./**",
            "~",
            "~/",
            "$HOME",
            "${HOME}",
            "$GITHUB_WORKSPACE",
            "${GITHUB_WORKSPACE}",
            "${{github.workspace}}",
            "${{env.HOME}}",
            "${{env.GITHUB_WORKSPACE}}",
        }:
            return True
        broad_roots = (
            "~",
            "$HOME",
            "${HOME}",
            "$GITHUB_WORKSPACE",
            "${GITHUB_WORKSPACE}",
            "${{github.workspace}}",
            "${{env.HOME}}",
            "${{env.GITHUB_WORKSPACE}}",
        )
        if any(
            compact.startswith(f"{root}/")
            and compact.removeprefix(f"{root}/") in {"*", "**", "**/*"}
            for root in broad_roots
        ):
            return True
        if re.match(r"(?i)^[a-z]:/?$", candidate):
            return True
        if re.search(r"(?i)(secret|credential|\.ssh|\.npmrc|\.pypirc|\.docker)", candidate):
            return True
    return False


def _cache_keys_partition_events(value: str) -> bool:
    event_partition = re.compile(r"\$\{\{\s*github\.event_name\s*}}")
    keys = [key.strip() for key in value.splitlines() if key.strip()]
    return bool(keys) and all(event_partition.search(key) for key in keys)


def _requires_protected_push(condition: object, protected_ref: str) -> bool:
    """Whether a step condition can be true only for a push to the protected ref.

    The condition must be a top-level conjunction, with no top-level ``||``,
    that includes both ``github.event_name == 'push'`` and
    ``github.ref == '<protected ref>'``. Other terms may narrow it further.
    """

    if not isinstance(condition, str) or not condition.strip():
        return False
    expression = _strip_balanced_parentheses(_condition_without_expression_wrapper(condition))
    if _split_condition(expression, "||"):
        return False
    terms = _split_condition(expression, "&&") or [expression]
    normalized = {
        re.sub(r"\s+", " ", _strip_balanced_parentheses(term)).replace('"', "'") for term in terms
    }
    return (
        "github.event_name == 'push'" in normalized
        and f"github.ref == '{protected_ref}'" in normalized
    )


def _condition_without_expression_wrapper(condition: str) -> str:
    condition = condition.strip()
    if condition.startswith("${{") and condition.endswith("}}"):
        return condition[3:-2].strip()
    return condition


def _strip_balanced_parentheses(expression: str) -> str:
    expression = expression.strip()
    while expression.startswith("(") and expression.endswith(")"):
        depth = 0
        quote: str | None = None
        encloses_all = True
        for index, character in enumerate(expression):
            if quote is not None:
                if character == quote:
                    quote = None
                continue
            if character in {"'", '"'}:
                quote = character
            elif character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 0 and index != len(expression) - 1:
                    encloses_all = False
                    break
        if not encloses_all or depth != 0 or quote is not None:
            break
        expression = expression[1:-1].strip()
    return expression


def _split_condition(expression: str, operator: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    index = 0
    while index < len(expression):
        character = expression[index]
        if quote is not None:
            if character == quote:
                quote = None
            index += 1
            continue
        if character in {"'", '"'}:
            quote = character
            index += 1
            continue
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
        elif depth == 0 and expression.startswith(operator, index):
            parts.append(expression[start:index].strip())
            start = index + len(operator)
            index = start
            continue
        index += 1
    if parts:
        parts.append(expression[start:].strip())
    return parts


def _supports_condition_negation(operand: str) -> bool:
    # ! binds before comparison. Only invert a grouped expression or literal.
    return operand.lower() in {"true", "false"} or (
        operand.startswith("(") and _strip_balanced_parentheses(operand) != operand
    )


def _condition_truth_for_unprotected_dispatch(expression: str, protected_ref: str) -> tuple[bool, bool]:
    """Return whether an expression can be true/false for a dispatch from another ref."""

    expression = _strip_balanced_parentheses(expression)
    disjunction = _split_condition(expression, "||")
    if disjunction:
        values = [_condition_truth_for_unprotected_dispatch(part, protected_ref) for part in disjunction]
        return any(value[0] for value in values), all(value[1] for value in values)
    conjunction = _split_condition(expression, "&&")
    if conjunction:
        values = [_condition_truth_for_unprotected_dispatch(part, protected_ref) for part in conjunction]
        return all(value[0] for value in values), any(value[1] for value in values)
    if expression.startswith("!") and not expression.startswith("!="):
        operand = expression[1:].strip()
        if not _supports_condition_negation(operand):
            return True, True
        can_be_true, can_be_false = _condition_truth_for_unprotected_dispatch(operand, protected_ref)
        return can_be_false, can_be_true
    if expression.lower() in {"true", "false"}:
        value = expression.lower() == "true"
        return value, not value

    comparison = re.fullmatch(
        r"github\.(event_name|ref)\s*(==|!=)\s*(['\"])(.*?)\3",
        expression,
        flags=re.DOTALL,
    )
    if comparison is None:
        return True, True
    field, operator, _quote, expected = comparison.groups()
    if field == "event_name":
        # GitHub event names are ASCII; other literals cannot establish trust.
        if not expected.isascii():
            return True, True
        equality = expected.lower() == "workflow_dispatch"
        value = equality if operator == "==" else not equality
        return value, not value
    if expected != protected_ref:
        return True, True
    equality = False
    value = equality if operator == "==" else not equality
    return value, not value


def _condition_truth_for_external_fork(expression: str) -> tuple[bool, bool]:
    """Return possible truth values for an external fork's pull-request event.

    Only the event and unequal repository identities are fixed. Ref checks and
    other terms remain unknown, so a main-looking ref cannot establish trust.
    """

    expression = _strip_balanced_parentheses(expression)
    disjunction = _split_condition(expression, "||")
    if disjunction:
        values = [_condition_truth_for_external_fork(part) for part in disjunction]
        return any(value[0] for value in values), all(value[1] for value in values)
    conjunction = _split_condition(expression, "&&")
    if conjunction:
        values = [_condition_truth_for_external_fork(part) for part in conjunction]
        return all(value[0] for value in values), any(value[1] for value in values)
    if expression.startswith("!") and not expression.startswith("!="):
        operand = expression[1:].strip()
        # ! binds before comparison in Actions expressions. Only invert a
        # grouped expression or literal, never an ungrouped comparison.
        if not _supports_condition_negation(operand):
            return True, True
        can_be_true, can_be_false = _condition_truth_for_external_fork(operand)
        return can_be_false, can_be_true
    if expression.lower() in {"true", "false"}:
        value = expression.lower() == "true"
        return value, not value

    event = re.fullmatch(r"github\.event_name\s*(==|!=)\s*(['\"])(.*?)\2", expression)
    if event is not None:
        operator, _quote, expected = event.groups()
        if not expected.isascii():
            return True, True
        equality = expected.lower() == "pull_request"
        value = equality if operator == "==" else not equality
        return value, not value
    repository = re.fullmatch(
        r"(github\.event\.pull_request\.head\.repo\.full_name|github\.repository)\s*"
        r"(==|!=)\s*(github\.event\.pull_request\.head\.repo\.full_name|github\.repository)",
        expression,
    )
    if repository is not None:
        left, operator, right = repository.groups()
        if left != right:
            value = operator == "!="
            return value, not value
    return True, True


def _cache_restore_excludes_external_forks(job: Mapping[str, Any], step: Mapping[str, Any]) -> bool:
    # Both guards must pass before a step runs; either can exclude a fork.
    for scope in (job, step):
        condition = scope.get("if")
        if isinstance(condition, str) and condition.strip():
            can_run, _can_skip = _condition_truth_for_external_fork(
                _condition_without_expression_wrapper(condition)
            )
            if not can_run:
                return True
    return False


def _protects_manual_dispatch(job: dict[str, Any], protected_ref: str) -> bool:
    condition = job.get("if")
    if not isinstance(condition, str) or not condition.strip():
        return False
    expression = _condition_without_expression_wrapper(condition)
    can_run_unprotected, _can_skip_unprotected = _condition_truth_for_unprotected_dispatch(
        expression,
        protected_ref,
    )
    return not can_run_unprotected


def _run_defaults(scope: Mapping[str, Any]) -> Mapping[str, Any]:
    defaults = scope.get("defaults")
    if not isinstance(defaults, dict):
        return {}
    run = defaults.get("run")
    return run if isinstance(run, dict) else {}


def _uses_only_allowed_environment(
    scopes: tuple[Mapping[str, Any], ...], allowed_environment: object
) -> bool:
    if not isinstance(allowed_environment, list) or not all(isinstance(name, str) for name in allowed_environment):
        return False
    allowed_names = set(allowed_environment)
    for scope in scopes:
        environment = scope.get("env")
        if environment is None:
            continue
        if not isinstance(environment, dict) or not set(environment).issubset(allowed_names):
            return False
    return True


def _trusted_validator_action_step(step: object, expected_step: object) -> bool:
    if (
        not isinstance(step, dict)
        or not isinstance(expected_step, dict)
        or set(expected_step) != {"uses", "with"}
        or not set(step).issubset({"name", "uses", "with"})
    ):
        return False
    return step.get("uses") == expected_step["uses"] and step.get("with") == expected_step["with"]


def _step_invokes(
    workflow: Mapping[str, Any],
    job: Mapping[str, Any],
    step: dict[str, Any],
    expected_command: str,
    allowed_environment: object,
) -> bool:
    """Accept a reviewed validator only as the step's sole, unconditional command."""

    command = step.get("run")
    return (
        isinstance(command, str)
        and command == expected_command
        and "if" not in step
        and step.get("continue-on-error") in (None, False, "false")
        and not any(
            key in execution_scope
            for key in ("shell", "working-directory")
            for execution_scope in (step, _run_defaults(job), _run_defaults(workflow))
        )
        and _uses_only_allowed_environment((workflow, job, step), allowed_environment)
    )


def _reviewed_validator_step(
    workflow: Mapping[str, Any],
    job: dict[str, Any],
    expected_command: str,
    allowed_environment: object,
    preceding_steps: object,
    runner: object,
) -> dict[str, Any] | None:
    if job.get("runs-on") != runner or "container" in job or "services" in job:
        return None
    steps = job.get("steps") or []
    if (
        not isinstance(steps, list)
        or not isinstance(preceding_steps, list)
        or not all(isinstance(step, dict) for step in preceding_steps)
        or len(steps) <= len(preceding_steps)
    ):
        return None
    if not all(
        _trusted_validator_action_step(step, expected_step)
        for step, expected_step in zip(steps[: len(preceding_steps)], preceding_steps, strict=True)
    ):
        return None
    validator = steps[len(preceding_steps)]
    if not isinstance(validator, dict) or not _step_invokes(
        workflow,
        job,
        validator,
        expected_command,
        allowed_environment,
    ):
        return None
    return validator


def _job_invokes_after_trusted_actions(
    workflow: Mapping[str, Any],
    job: dict[str, Any],
    expected_command: str,
    allowed_environment: object,
    preceding_steps: object,
    runner: object,
) -> bool:
    return _reviewed_validator_step(
        workflow,
        job,
        expected_command,
        allowed_environment,
        preceding_steps,
        runner,
    ) is not None


def _identity_validator_binds_requested_run(step: Mapping[str, Any]) -> bool:
    environment = step.get("env")
    if not isinstance(environment, dict):
        return False

    def normalized(value: object) -> str:
        return re.sub(r"\s+", " ", value.strip()) if isinstance(value, str) else ""

    return (
        normalized(environment.get("GH_TOKEN")) == "${{ github.token }}"
        and normalized(environment.get("REQUESTED_RUN_ID"))
        == "${{ inputs.source_run_id || github.event.workflow_run.id }}"
        and normalized(environment.get("REQUESTED_RUN_ATTEMPT"))
        == "${{ inputs.source_run_attempt || github.event.workflow_run.run_attempt }}"
    )


def _exact_expression(value: object, pattern: str) -> re.Match[str] | None:
    if not isinstance(value, str):
        return None
    expression = re.fullmatch(r"\$\{\{\s*(.*?)\s*}}", value, flags=re.DOTALL)
    if expression is None:
        return None
    return re.fullmatch(pattern, expression.group(1).strip())


def _direct_artifact_handoff(
    workflow: dict[str, Any],
    jobs: dict[str, Any],
    job: dict[str, Any],
    download_index: int,
    settings: dict[str, Any],
    handoff_policy: dict[str, Any],
    label: str,
) -> bool:
    """Prove one direct, digest-bound artifact handoff before privileged use."""

    if job.get("runs-on") != handoff_policy["validator_runner"] or "container" in job or "services" in job:
        return False
    if workflow.get("env") is not None or job.get("env") is not None:
        return False
    if set(settings) != {
        "artifact-ids",
        "digest-mismatch",
        "github-token",
        "path",
        "repository",
        "run-id",
    }:
        return False
    download_directory = settings.get("path")
    if (
        settings.get("digest-mismatch") != "error"
        or settings.get("github-token") != "${{ github.token }}"
        or settings.get("repository") != "${{ github.repository }}"
        or not isinstance(download_directory, str)
        or re.fullmatch(r"isolated-[a-z0-9][a-z0-9._-]*", download_directory) is None
    ):
        return False

    artifact_id = _exact_expression(
        settings.get("artifact-ids"),
        r"needs\.([A-Za-z0-9_-]+)\.outputs\.([A-Za-z0-9_-]+)",
    )
    if artifact_id is None:
        return False
    producer_name, artifact_id_output = artifact_id.groups()
    needs = _job_needs(job, label)
    producer = jobs.get(producer_name)
    if producer_name not in needs or not isinstance(producer, dict):
        return False
    outputs = producer.get("outputs")
    if not isinstance(outputs, dict):
        return False
    upload_reference = _exact_expression(
        outputs.get(artifact_id_output),
        r"steps\.([A-Za-z0-9_-]+)\.outputs\.artifact-id",
    )
    if upload_reference is None:
        return False
    upload_id = upload_reference.group(1)
    upload_step = None
    for step in producer.get("steps") or []:
        if not isinstance(step, dict) or step.get("id") != upload_id:
            continue
        parsed = _split_action_reference(step.get("uses")) if isinstance(step.get("uses"), str) else None
        if parsed is not None and parsed[0] == "actions/upload-artifact":
            upload_step = step
            break
    if upload_step is None or not set(upload_step).issubset({"id", "name", "uses", "with"}):
        return False
    upload_settings = upload_step.get("with")
    if (
        not isinstance(upload_settings, dict)
        or set(upload_settings) != {"archive", "if-no-files-found", "path"}
        or upload_settings.get("archive") != "false"
        or upload_settings.get("if-no-files-found") != "error"
        or not isinstance(upload_settings.get("path"), str)
        or re.fullmatch(r"[a-z0-9][a-z0-9._-]*", upload_settings["path"]) is None
    ):
        return False

    def output_name_for(expected: str) -> str | None:
        names = [
            name
            for name, value in outputs.items()
            if isinstance(name, str)
            and _exact_expression(value, re.escape(expected)) is not None
        ]
        return names[0] if len(names) == 1 else None

    digest_output = output_name_for(f"steps.{upload_id}.outputs.artifact-digest")
    run_id_output = output_name_for("github.run_id")
    run_attempt_output = output_name_for("github.run_attempt")
    if None in {digest_output, run_id_output, run_attempt_output}:
        return False
    expected_run_id = f"${{{{ needs.{producer_name}.outputs.{run_id_output} }}}}"
    if settings.get("run-id") != expected_run_id:
        return False

    steps = job.get("steps") or []
    preceding_steps = handoff_policy["validator_preceding_steps"]
    if (
        not isinstance(steps, list)
        or not isinstance(preceding_steps, list)
        or download_index != len(preceding_steps)
        or download_index + 1 >= len(steps)
        or not all(
            _trusted_validator_action_step(step, expected_step)
            for step, expected_step in zip(steps[:download_index], preceding_steps, strict=True)
        )
    ):
        return False
    download_step = steps[download_index]
    if not isinstance(download_step, dict) or not set(download_step).issubset({"name", "uses", "with"}):
        return False
    validator = steps[download_index + 1]
    if not isinstance(validator, dict) or not set(validator).issubset({"env", "name", "run"}):
        return False
    expected_environment = {
        "ARTIFACT_DIRECTORY": download_directory,
        "EXPECTED_ARTIFACT_DIGEST": f"${{{{ needs.{producer_name}.outputs.{digest_output} }}}}",
        "EXPECTED_ARTIFACT_ID": settings["artifact-ids"],
        "EXPECTED_SOURCE_RUN_ATTEMPT": f"${{{{ needs.{producer_name}.outputs.{run_attempt_output} }}}}",
        "EXPECTED_SOURCE_RUN_ID": expected_run_id,
    }
    if validator.get("env") != expected_environment:
        return False
    return _step_invokes(
        workflow,
        job,
        validator,
        handoff_policy["validator_command"],
        handoff_policy["validator_environment"],
    )


TAG_DISPATCH_BINDING_FIELDS = {
    "environment",
    "jobs",
    "plan_job",
    "plan_verifier",
    "tag_input",
    "tag_ref_condition",
}
# Any explicit status function replaces the implicit success() check, so a job could run after a
# failed plan (for example `success() == false`). Admitted jobs must rely on the implicit check.
STATUS_FUNCTION_PATTERN = re.compile(r"\b(?:always|failure|cancelled|success)\s*\(", re.IGNORECASE)


def _tag_ref_condition(tag_input: str) -> str:
    return f"github.ref == format('refs/tags/{{0}}', inputs.{tag_input})"


def _validate_tag_dispatch_bindings(policy: dict[str, Any], bindings: object) -> None:
    """Validate reviewed workflows whose privileged dispatch jobs run from a release tag ref.

    Each binding names one workflow, one environment and the exact privileged jobs. The
    ref predicate is fixed by code, so policy data cannot loosen it.
    """

    if not isinstance(bindings, dict):
        raise PolicyError("privileged tag dispatch workflows must be an object")
    for path, binding in bindings.items():
        if not isinstance(path, str) or not re.fullmatch(r"[a-z0-9.-]+/[a-z0-9][a-z0-9.-]*\.yml", path):
            raise PolicyError(f"invalid privileged tag dispatch workflow path {path!r}")
        if path.split("/", 1)[0] not in policy.get("targets", {}):
            raise PolicyError(f"{path} names an unknown workflow trust target")
        if (not isinstance(binding, dict) or not TAG_DISPATCH_BINDING_FIELDS <= set(binding)
                or set(binding) - TAG_DISPATCH_BINDING_FIELDS - {"optional", "optional_jobs"}):
            raise PolicyError(f"{path} must declare the complete tag dispatch trust binding")
        jobs = binding["jobs"]
        if (
            not isinstance(jobs, list)
            or not jobs
            or not all(isinstance(job, str) and re.fullmatch(r"[A-Za-z0-9_-]+", job) for job in jobs)
            or jobs != sorted(set(jobs))
        ):
            raise PolicyError(f"{path} tag dispatch jobs must be a sorted list of unique job names")
        if type(binding.get("optional", False)) is not bool:
            raise PolicyError(f"{path} optional workflow presence must be boolean")
        optional_jobs = binding.get("optional_jobs", [])
        if (not isinstance(optional_jobs, list)
                or not all(isinstance(job, str) and job in jobs for job in optional_jobs)
                or optional_jobs != sorted(set(optional_jobs))):
            raise PolicyError(f"{path} optional jobs must be a sorted unique subset of bound jobs")
        plan_job = binding["plan_job"]
        if not isinstance(plan_job, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", plan_job) or plan_job in jobs:
            raise PolicyError(f"{path} tag dispatch plan job must be a separate job name")
        environment = binding["environment"]
        if not isinstance(environment, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", environment):
            raise PolicyError(f"{path} tag dispatch environment must be one environment name")
        tag_input = binding["tag_input"]
        if not isinstance(tag_input, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tag_input):
            raise PolicyError(f"{path} tag dispatch input must be a workflow input name")
        if binding["tag_ref_condition"] != _tag_ref_condition(tag_input):
            raise PolicyError(f"{path} tag dispatch condition must be the reviewed exact tag-ref predicate")
        verifier = binding["plan_verifier"]
        if (
            not isinstance(verifier, dict)
            or set(verifier) != {"env", "run"}
            or not isinstance(verifier["run"], str)
            or not verifier["run"].strip()
            or not isinstance(verifier["env"], dict)
            or not all(
                isinstance(name, str) and isinstance(value, str) and value
                for name, value in verifier["env"].items()
            )
        ):
            raise PolicyError(f"{path} tag dispatch plan verifier must declare its exact run command and env")


def _job_environment_name(job: Mapping[str, Any]) -> str | None:
    environment = job.get("environment")
    if isinstance(environment, str):
        return environment
    if isinstance(environment, dict) and isinstance(environment.get("name"), str):
        return environment["name"]
    return None


def _requires_exact_tag_ref(job: Mapping[str, Any], expected: str) -> bool:
    """Return whether the job condition requires the exact tag-ref predicate as a top-level conjunct."""

    condition = job.get("if")
    if not isinstance(condition, str) or not condition.strip():
        return False
    expression = _strip_balanced_parentheses(_condition_without_expression_wrapper(condition))
    if STATUS_FUNCTION_PATTERN.search(expression) or _split_condition(expression, "||"):
        return False
    conjuncts = _split_condition(expression, "&&") or [expression]
    normalized = " ".join(expected.split())
    return any(" ".join(_strip_balanced_parentheses(part).split()) == normalized for part in conjuncts)


def _check_tag_dispatch_verifier(
    label: str, document: Mapping[str, Any], plan: Mapping[str, Any], verifier: Mapping[str, Any]
) -> None:
    """Require the plan job to check out the dispatch commit and then run the exact reviewed verifier.

    Nothing may run before the verifier, change how it runs, or let the plan succeed after it fails.
    """

    if "continue-on-error" in plan:
        raise PolicyError(f"{label} tag dispatch plan job must not continue on error")
    for scope_label, scope in (("workflow", document), ("plan job", plan)):
        if _run_defaults(scope):
            raise PolicyError(f"{label} tag dispatch {scope_label} must not override run defaults")
    steps = plan.get("steps")
    if not isinstance(steps, list) or len(steps) < 2:
        raise PolicyError(f"{label} tag dispatch plan job must check out and then run its verifier")
    checkout, step = steps[0], steps[1]
    checkout_action = (
        _split_action_reference(checkout["uses"])
        if isinstance(checkout, dict) and isinstance(checkout.get("uses"), str)
        else None
    )
    if (
        checkout_action is None
        or checkout_action[0] != "actions/checkout"
        or set(checkout) - {"name", "uses", "with"}
        or checkout.get("with") != {"ref": "${{ github.sha }}", "persist-credentials": "false"}
    ):
        raise PolicyError(f"{label} tag dispatch plan job must first check out the dispatch commit")
    if (
        not isinstance(step, dict)
        or set(step) - {"name", "env", "run"}
        or step.get("run") != verifier["run"]
        or step.get("env") != verifier["env"]
    ):
        raise PolicyError(f"{label} tag dispatch plan job must run the exact reviewed verifier next")


def _check_tag_dispatch_workflow(
    label: str,
    document: Mapping[str, Any],
    triggers: Mapping[str, Any],
    jobs: Mapping[str, Any],
    binding: Mapping[str, Any],
) -> None:
    if set(triggers) != {"workflow_dispatch"}:
        raise PolicyError(f"{label} tag dispatch workflow must be triggered only by workflow_dispatch")
    dispatch = triggers["workflow_dispatch"]
    inputs = dispatch.get("inputs") if isinstance(dispatch, dict) else None
    tag_input = inputs.get(binding["tag_input"]) if isinstance(inputs, dict) else None
    # Workflow YAML scalars load as strings; dispatch inputs default to type string.
    if (
        not isinstance(tag_input, dict)
        or tag_input.get("required") not in {True, "true"}
        or tag_input.get("type", "string") != "string"
    ):
        raise PolicyError(f"{label} tag dispatch input {binding['tag_input']!r} must be a required string")
    plan = jobs.get(binding["plan_job"])
    if not isinstance(plan, dict):
        raise PolicyError(f"{label} tag dispatch plan job {binding['plan_job']!r} is missing")
    plan_writes = (
        _permissions_with_write(plan.get("permissions"), f"{label} job {binding['plan_job']!r}")
        if plan.get("permissions") is not None
        else set()
    )
    if "if" in plan:
        raise PolicyError(f"{label} tag dispatch plan job must run unconditionally so a wrong ref fails")
    if plan_writes or "environment" in plan or "secrets" in plan or _references_secret_context(plan):
        raise PolicyError(f"{label} tag dispatch plan job must not be privileged")
    _check_tag_dispatch_verifier(label, document, plan, binding["plan_verifier"])
    for job_name in binding["jobs"]:
        job = jobs.get(job_name)
        if isinstance(job, dict) and "continue-on-error" in job:
            raise PolicyError(f"{label} tag dispatch job {job_name!r} must not continue on error")
    missing = sorted(set(binding["jobs"]) - set(binding.get("optional_jobs", [])) - set(jobs))
    if missing:
        raise PolicyError(f"{label} is missing policy-bound tag dispatch jobs {missing}")


def _admits_tag_dispatch_job(
    label: str, job_name: str, job: dict[str, Any], binding: Mapping[str, Any] | None
) -> bool:
    return (
        binding is not None
        and job_name in binding["jobs"]
        and _job_environment_name(job) == binding["environment"]
        and binding["plan_job"] in _job_needs(job, f"{label} job {job_name!r}")
        and _requires_exact_tag_ref(job, binding["tag_ref_condition"])
    )


def _scan_workflow_trust(
    policy: dict[str, Any],
    target_name: str,
    workflow_path: str,
    source: str,
) -> dict[str, Any]:
    label = f"{target_name}/{workflow_path}"
    document = _parse_yaml(source, label)
    if not isinstance(document, dict):
        raise PolicyError(f"{label} must contain a workflow mapping")
    triggers = document.get("on")
    if not isinstance(triggers, dict):
        raise PolicyError(f"{label} must declare explicit workflow triggers")
    reviewed_pilot = (
        policy["workflow_trust"]["pull_request_target_exceptions"] == [PROTECTED_POLICY_EXCEPTION]
        and target_name == PROTECTED_POLICY_EXCEPTION["target"]
        and Path(workflow_path).parts[-3:] == Path(PROTECTED_POLICY_EXCEPTION["path"]).parts
        and hashlib.sha256(source.encode("utf-8")).hexdigest() == PROTECTED_POLICY_EXCEPTION["sha256"]
    )
    if "pull_request_target" in triggers and not reviewed_pilot:
        raise PolicyError(f"{label} uses forbidden pull_request_target execution")

    top_writes = _permissions_with_write(document.get("permissions"), f"{label} top-level")
    if top_writes:
        raise PolicyError(f"{label} grants top-level write permissions {sorted(top_writes)}")

    action_runtime = policy["action_runtime"]
    references = _workflow_action_references(source, label)
    external_actions: set[str] = set()
    container_actions: set[str] = set()
    local_actions: set[str] = set()
    for specification in references:
        if specification.startswith("./"):
            local_actions.add(specification)
            _require_reference_comment(source, specification, "local", label)
            continue
        container = _split_container_reference(specification)
        if container is not None:
            image, digest = container
            releases = action_runtime["allowed_container_images"].get(image)
            if not isinstance(releases, dict) or digest not in releases:
                raise PolicyError(f"{label} container action {specification} is not centrally approved")
            _require_reference_comment(source, specification, releases[digest], label)
            container_actions.add(specification)
            continue
        parsed = _split_action_reference(specification)
        if parsed is None:
            raise PolicyError(f"{label} has unsupported action reference {specification!r}")
        repository, manifest_directory, commit = parsed
        releases = action_runtime["allowed_releases"].get(repository)
        if not COMMIT_PATTERN.fullmatch(commit):
            raise PolicyError(f"{label} action {specification} is not pinned to a full commit SHA")
        if not isinstance(releases, dict) or commit not in releases:
            raise PolicyError(f"{label} action {specification} is not centrally approved")
        _verify_action_release_path(repository, manifest_directory, releases[commit])
        _require_reference_comment(source, specification, releases[commit], label)
        external_actions.add(specification)

    pull_request = "pull_request" in triggers
    manual_dispatch = "workflow_dispatch" in triggers
    protected_ref = f"refs/heads/{policy['targets'][target_name]['branch']}"
    workflow_run = triggers.get("workflow_run")
    consumer_key = f"{target_name}/{Path(workflow_path).name}"
    consumer_policy = policy["workflow_trust"]["privileged_workflow_run_consumers"].get(consumer_key)
    reviewed_workflow_run = workflow_run is not None and consumer_policy is not None
    workflow_values = {key: value for key, value in document.items() if key != "jobs"}
    if pull_request and _references_secret_context(workflow_values):
        raise PolicyError(f"{label} pull-request workflow references a secret")
    jobs = document.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise PolicyError(f"{label} must declare jobs")
    tag_binding = policy["workflow_trust"]["privileged_tag_dispatch_workflows"].get(consumer_key)
    tag_dispatch_admitted = False
    privileged_jobs: list[str] = []
    for job_name, job in jobs.items():
        if not isinstance(job_name, str) or not isinstance(job, dict):
            raise PolicyError(f"{label} has an invalid job declaration")
        job_permissions = job.get("permissions")
        job_writes = (
            _permissions_with_write(job_permissions, f"{label} job {job_name!r}")
            if job_permissions is not None
            else set()
        )
        job_privileged = bool(
            job_writes or "environment" in job or "secrets" in job or _references_secret_context(job)
        )
        if job_privileged:
            privileged_jobs.append(job_name)
        if manual_dispatch and job_privileged and not _protects_manual_dispatch(job, protected_ref):
            if not _admits_tag_dispatch_job(label, job_name, job, tag_binding):
                raise PolicyError(
                    f"{label} privileged workflow_dispatch job {job_name!r} can run outside {protected_ref}"
                )
            tag_dispatch_admitted = True
        if pull_request and job_writes:
            raise PolicyError(f"{label} pull-request job {job_name!r} grants write permissions")
        if pull_request and "environment" in job:
            raise PolicyError(f"{label} pull-request job {job_name!r} requests an environment")
        if pull_request and ("secrets" in job or _references_secret_context(job)) and not _isolated_sonar_job(job):
            raise PolicyError(f"{label} pull-request job {job_name!r} references a secret")

        action_steps_by_identity = {id(step): index for index, step in enumerate(job.get("steps") or [])}
        for step in _job_action_steps(job):
            specification = step["uses"]
            parsed = _split_action_reference(specification)
            repository = parsed[0] if parsed is not None else None
            if repository == "actions/cache":
                settings = step.get("with")
                if not isinstance(settings, dict):
                    raise PolicyError(f"{label} cache step in job {job_name!r} must declare settings")
                path = settings.get("path")
                if not isinstance(path, str) or _unsafe_cache_path(path):
                    raise PolicyError(f"{label} cache step in job {job_name!r} has an unsafe cache path")
                if pull_request:
                    variant = parsed[1] if parsed is not None else ""
                    if variant != "save" and not _cache_restore_excludes_external_forks(job, step):
                        raise PolicyError(
                            f"{label} pull-request cache restore in job {job_name!r} "
                            "must exclude external forks at the job or step condition"
                        )
                    # Trusted reads and protected writes may share one exact
                    # key. A broad restore prefix could substitute stale output.
                    shared_key = variant == "restore" or (
                        variant == "save" and _requires_protected_push(step.get("if"), protected_ref)
                    )
                    key = settings.get("key")
                    exact_shared_key = (
                        shared_key
                        and isinstance(key, str)
                        and bool(key.strip())
                        and "\n" not in key.strip()
                        and "restore-keys" not in settings
                    )
                    for key_name in ("key", "restore-keys"):
                        value = settings.get(key_name)
                        if key_name == "key" and exact_shared_key:
                            continue
                        if value is not None and (
                            not isinstance(value, str) or not _cache_keys_partition_events(value)
                        ):
                            raise PolicyError(
                                f"{label} pull-request cache {key_name} in job {job_name!r} "
                                "must partition trusted and untrusted events"
                            )
                    if "key" not in settings:
                        raise PolicyError(f"{label} pull-request cache in job {job_name!r} has no explicit key")
            if repository == "actions/download-artifact" and job_privileged:
                settings = step.get("with")
                if not isinstance(settings, dict) or not ({"artifact-ids", "name", "pattern"} & set(settings)):
                    raise PolicyError(
                        f"{label} privileged artifact consumer {job_name!r} has no exact artifact selector"
                    )
                if not reviewed_workflow_run and not _sonar_coverage_handoff(
                    jobs, job, action_steps_by_identity[id(step)], target_name
                ) and not _direct_artifact_handoff(
                    document,
                    jobs,
                    job,
                    action_steps_by_identity[id(step)],
                    settings,
                    policy["workflow_trust"]["privileged_artifact_handoffs"],
                    f"{label} privileged artifact consumer {job_name!r}",
                ):
                    raise PolicyError(
                        f"{label} privileged artifact consumer {job_name!r} has no exact producer, "
                        "immutable artifact identity, and pre-use digest validation"
                    )

    if workflow_run is not None and not _merge_queue_sonar_workflow(document, target_name, workflow_path):
        if not isinstance(workflow_run, dict) or consumer_policy is None:
            raise PolicyError(f"{label} has no reviewed privileged workflow_run trust binding")
        if workflow_run.get("workflows") != [consumer_policy["workflow"]]:
            raise PolicyError(f"{label} workflow_run source identity differs from policy")
        if workflow_run.get("types") != ["completed"]:
            raise PolicyError(f"{label} workflow_run must accept only completed runs")
        binders: set[str] = set()
        for job_name, job in jobs.items():
            if not isinstance(job_name, str) or not isinstance(job, dict):
                continue
            validator_step = _reviewed_validator_step(
                document,
                job,
                consumer_policy["identity_validator_command"],
                consumer_policy["identity_validator_environment"],
                consumer_policy["identity_validator_preceding_steps"],
                consumer_policy["validator_runner"],
            )
            if validator_step is not None and _identity_validator_binds_requested_run(validator_step):
                binders.add(job_name)
        if not binders:
            raise PolicyError(f"{label} does not invoke its reviewed source identity validator")
        for job_name in privileged_jobs:
            job = jobs[job_name]
            needs = _job_needs(job, f"{label} privileged workflow_run job {job_name!r}")
            if not needs.intersection(binders) or "environment" not in job:
                raise PolicyError(f"{label} privileged workflow_run job {job_name!r} is not isolated behind a binder")
            condition = job.get("if")
            if (
                not isinstance(condition, str)
                or _condition_without_expression_wrapper(condition)
                != consumer_policy["privileged_job_condition"]
            ):
                raise PolicyError(
                    f"{label} privileged workflow_run job {job_name!r} "
                    "does not enforce its reviewed privilege condition"
                )
            if not _job_invokes_after_trusted_actions(
                document,
                job,
                consumer_policy["artifact_digest_validator_command"],
                consumer_policy["artifact_digest_validator_environment"],
                consumer_policy["artifact_digest_validator_preceding_steps"],
                consumer_policy["validator_runner"],
            ):
                raise PolicyError(f"{label} does not invoke its reviewed artifact digest validator")
            for step in _job_action_steps(job):
                parsed = _split_action_reference(step["uses"])
                if parsed is not None and parsed[0] == "actions/download-artifact":
                    settings = step.get("with") or {}
                    run_id = settings.get("run-id") if isinstance(settings, dict) else None
                    source_binders = (
                        set(re.findall(r"\bneeds\.([A-Za-z0-9_-]+)\.outputs\.", run_id))
                        if isinstance(run_id, str)
                        else set()
                    )
                    if not source_binders.intersection(binders):
                        raise PolicyError(
                            f"{label} privileged workflow_run job {job_name!r} does not select an exact run"
                        )
    elif workflow_run is None and consumer_policy is not None:
        raise PolicyError(f"{label} is policy-bound as a workflow_run consumer but has no workflow_run trigger")
    if tag_dispatch_admitted:
        # Jobs admitted from a tag ref depend on the whole reviewed workflow shape.
        _check_tag_dispatch_workflow(label, document, triggers, jobs, tag_binding)

    return {
        "containers": sorted(container_actions),
        "external_actions": sorted(external_actions),
        "local_actions": sorted(local_actions),
        "privileged_jobs": sorted(privileged_jobs),
    }


def scan_workflow_sources(
    policy: dict[str, Any], target_name: str, workflow_sources: Mapping[str, str]
) -> dict[str, dict[str, Any]]:
    if target_name not in policy["targets"]:
        raise PolicyError(f"unknown workflow trust target {target_name!r}")
    evidence: dict[str, dict[str, Any]] = {}
    for path, source in sorted(workflow_sources.items()):
        evidence[path] = _scan_workflow_trust(policy, target_name, path, source)
    expected_consumers = {
        key.rsplit("/", 1)[1]
        for key in policy["workflow_trust"]["privileged_workflow_run_consumers"]
        if key.startswith(f"{target_name}/")
    }
    present = {Path(path).name for path in workflow_sources}
    expected_tag_dispatch = {
        key.rsplit("/", 1)[1]
        for key in policy["workflow_trust"]["privileged_tag_dispatch_workflows"]
        if key.startswith(f"{target_name}/")
        and not policy["workflow_trust"]["privileged_tag_dispatch_workflows"][key].get("optional", False)
    }
    missing_tag_dispatch = expected_tag_dispatch - present
    if missing_tag_dispatch:
        raise PolicyError(
            f"{target_name} is missing policy-bound tag dispatch workflows {sorted(missing_tag_dispatch)}"
        )
    missing = expected_consumers - present
    if missing:
        raise PolicyError(f"{target_name} is missing policy-bound workflow_run consumers {sorted(missing)}")
    return evidence


def _action_runtime(source: str, specification: str) -> str:
    manifest = _parse_yaml(source, f"action manifest for {specification}")
    if isinstance(manifest, dict):
        runs = manifest.get("runs")
        if isinstance(runs, dict):
            runtime = runs.get("using")
            if isinstance(runtime, str) and re.fullmatch(r"[A-Za-z0-9._-]+", runtime):
                return runtime.lower()
    raise PolicyError(f"action {specification} has no runs.using declaration")


def _load_workflow_sources(client: GitHubClient, slug: str, commit: str) -> dict[str, str]:
    directory = ".github/workflows"
    encoded_directory = urllib.parse.quote(directory, safe="/")
    records = client.json(f"/repos/{slug}/contents/{encoded_directory}?ref={commit}")
    if not isinstance(records, list):
        raise PolicyError(f"{slug}@{commit} has no workflow directory listing")

    sources: dict[str, str] = {}
    for record in records:
        path = record.get("path")
        if record.get("type") != "file" or not isinstance(path, str) or not path.endswith((".yml", ".yaml")):
            continue
        if not path.startswith(f"{directory}/"):
            raise PolicyError(f"{slug}@{commit} returned workflow outside {directory}: {path!r}")
        encoded_path = urllib.parse.quote(path, safe="/")
        sources[path] = client.bytes(f"/repos/{slug}/contents/{encoded_path}?ref={commit}").decode("utf-8")
    if not sources:
        raise PolicyError(f"{slug}@{commit} has no public workflow sources")
    return sources


def _inspect_action_release(
    client: GitHubClient,
    specification: str,
    repository: str,
    manifest_directory: str,
    reference: str,
) -> dict[str, Any]:
    encoded_reference = urllib.parse.quote(reference, safe="")
    commit_data = client.json(f"/repos/{repository}/commits/{encoded_reference}")
    commit = commit_data.get("sha")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise PolicyError(f"action {specification} did not resolve to an exact commit")
    if reference != commit:
        raise PolicyError(f"action {specification} resolved to unexpected commit {commit}")

    if manifest_directory.startswith(".github/workflows/"):
        return {
            "action": f"{repository}/{manifest_directory}",
            "commit": commit,
            "reference": reference,
            "repository": repository,
            "runtime": "reusable-workflow",
        }

    prefix = f"{manifest_directory}/" if manifest_directory else ""
    source = None
    for filename in ("action.yml", "action.yaml"):
        path = urllib.parse.quote(f"{prefix}{filename}", safe="/")
        try:
            source = client.bytes(f"/repos/{repository}/contents/{path}?ref={commit}").decode("utf-8")
            break
        except ResourceNotFound:
            continue
    if source is None:
        raise PolicyError(f"action {specification}@{commit} has no action manifest")
    return {
        "action": f"{repository}/{manifest_directory}".rstrip("/"),
        "commit": commit,
        "reference": reference,
        "repository": repository,
        "runtime": _action_runtime(source, specification),
    }


def _verify_action_release_path(repository: str, directory: str, version: str) -> None:
    if (repository == CENTRAL_ACTION_REPOSITORY and directory == ".github/actions/verify-composer-container-trust"
            and version != "composer-container-trust"):
        raise PolicyError("The Composer container verifier requires its dedicated reviewed release")
    if (repository == CENTRAL_ACTION_REPOSITORY and version == "bound-linux-php"
            and directory != ".github/actions/setup-php-linux"):
        raise PolicyError("The bound Linux PHP release approves only its setup-php-linux action path")
    if (repository == CENTRAL_ACTION_REPOSITORY and version == "composer-container-trust"
            and directory != ".github/actions/verify-composer-container-trust"):
        raise PolicyError("The Composer container release approves only its verify-composer-container-trust action path")


def audit_action_releases(
    policy: dict[str, Any],
    client: GitHubClient,
    workflow_sources: dict[str, str],
    cache: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    usages: dict[str, set[str]] = {}
    for path, source in workflow_sources.items():
        for specification in _workflow_action_references(source, path):
            if _split_action_reference(specification) is not None:
                usages.setdefault(specification, set()).add(path)

    runtime_policy = policy["action_runtime"]
    allowed_releases = runtime_policy["allowed_releases"]
    supported_runtimes = set(runtime_policy["supported_javascript_runtimes"])
    evidence: list[dict[str, Any]] = []
    for specification, workflows in sorted(usages.items()):
        parsed = _split_action_reference(specification)
        if parsed is None:
            continue
        repository, manifest_directory, reference = parsed
        if repository not in allowed_releases:
            raise PolicyError(f"action {repository} has no centrally approved release")
        if reference not in allowed_releases[repository]:
            raise PolicyError(
                f"action {specification} is not centrally approved; allowed references are "
                f"{sorted(allowed_releases[repository])}"
            )
        _verify_action_release_path(repository, manifest_directory, allowed_releases[repository][reference])
        if specification not in cache:
            cache[specification] = _inspect_action_release(
                client,
                specification,
                repository,
                manifest_directory,
                reference,
            )
        release = cache[specification]
        runtime = release["runtime"]
        if runtime.startswith("node") and runtime not in supported_runtimes:
            raise PolicyError(
                f"action {specification}@{release['commit']} uses retired JavaScript runtime {runtime}; "
                f"supported runtimes are {sorted(supported_runtimes)}"
            )
        evidence.append(
            {
                **release,
                "version": allowed_releases[repository][reference],
                "workflows": sorted(workflows),
            }
        )
    return evidence


COMPOSER_LOCAL_COMMANDS = {"about", "help", "list"}
TRUST_ACTION_PREFIX = "durable-workflow/.github/.github/actions/"
COMPOSER_TRUST_FIELDS = {"SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "GIT_SSL_NO_VERIFY", "COMPOSER_CAFILE", "COMPOSER_CAPATH", "COMPOSER_DISABLE_TLS", "COMPOSER", "COMPOSER_HOME", "DW_CI_CA_SHA256", "PIP_CERT", "REQUESTS_CA_BUNDLE"}


def _composer_subcommand_needs_network(arguments: list[str]) -> bool:
    remaining = iter(arguments)
    for argument in remaining:
        if re.fullmatch(r"[;&|()]+", argument):
            break
        if argument in {"--version", "-V", "--help", "-h"}:
            return False
        if argument in {"--working-dir", "--directory", "-d"}:
            next(remaining, None)
        elif not argument.startswith("-"):
            return argument not in COMPOSER_LOCAL_COMMANDS
    return False


def _composer_network_commands(source: str) -> bool:
    source = source.replace("\\\n", "")
    try:
        lexer = shlex.shlex(source, posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        tokens = [token.replace("\n", ";") for token in lexer]
    except ValueError:
        return re.search(r"\bcomposer(?:\.phar|\.exe|\.bat)?\b", source) is not None
    for index, token in enumerate(tokens):
        if re.match(r"^[A-Za-z_]\w*=", token, flags=re.ASCII):
            continue
        executable = Path(token.replace("\\", "/")).name
        if index and tokens[index - 1] in {"-v", "which", "type"}:
            continue
        if executable in {"composer", "composer.phar", "composer.exe", "composer.bat"} and _composer_subcommand_needs_network(tokens[index + 1:]):
            return True
    return False


def _is_composer_shell_helper(path: Path, contents: str) -> bool:
    return path.suffix in {"", ".sh", ".bash", ".ksh", ".zsh"} or re.match(r"^#![^\n]*\b(?:bash|sh|dash|ksh|zsh)\b", contents) is not None


def _composer_step_source(source: str, root: Path, visited: set[Path] | None = None) -> str:
    contents = [source]
    visited = set() if visited is None else visited
    for name in re.findall(r"(?:\./)?(?:scripts|\.github)/[A-Za-z0-9_./-]+", source):
        path = (root / name).resolve()
        if not path.is_relative_to(root.resolve()):
            raise PolicyError("Composer source contract must not read outside the candidate repository")
        if path.is_file() and path not in visited:
            visited.add(path)
            helper = path.read_text(encoding="utf-8")
            if _is_composer_shell_helper(path, helper):
                contents.append(_composer_step_source(helper, root, visited))
    return "\n".join(contents)


def _composer_trust_modified(source: str, runtime_fields: set[str] | None = None) -> bool:
    fields = "|".join(sorted(COMPOSER_TRUST_FIELDS | (runtime_fields or set())))
    assignment = r"\b(?:" + fields + r")\b[\"']?\s*(?::?=)|\bunset\s+[^\n]*(?:" + fields + ")"
    configuration = r"\bcomposer\b[^;\n]*\bconfig\b[^;\n]*\b(?:cafile|capath|disable-tls|secure-http)\b"
    return re.search(assignment, source) is not None or re.search(configuration, source) is not None


def _reviewed_composer_action(uses: str, action: str, approved: set[str], local: bool) -> bool:
    prefix = TRUST_ACTION_PREFIX + action + "@"
    return (local and uses == "./.github/actions/" + action) or (uses.startswith(prefix) and uses[len(prefix):] in approved)


def _bound_composer_setup(step: dict[str, Any], approved: set[str], local: bool) -> bool:
    if not _reviewed_composer_action(step.get("uses", ""), "setup-php-linux", approved, local):
        return False
    inputs = step.get("with") or {}
    required = {"php-version": "8.3", "tools": "composer:2.10.3,phpunit:11.5.57", "coverage": "none"}
    optional = {"ini-file": "production", "extensions": "", "ini-values": ""}
    return (all(inputs.get(name) == value for name, value in required.items())
            and set(inputs) <= required.keys() | optional.keys()
            and all(inputs.get(name, value) == value for name, value in optional.items()))


def _advance_composer_trust(step: dict[str, Any], state: tuple[bool, bool, bool, bool], approved: set[str], bound_setups: set[str], local: bool) -> tuple[bool, bool, bool, bool]:
    clean, checked, setup_safe, python_clean = state
    uses = step.get("uses", "")
    unconditional = not step.get("if") and str(step.get("continue-on-error", "false")) == "false"
    if _reviewed_composer_action(uses, "bootstrap-patched-pip", approved, local):
        clients = {value.strip() for value in step.get("with", {}).get("clients", "pip").split(",")}
        clean = unconditional and {"composer", "curl", "git"} <= clients
        python_clean = clean and "python" in clients
        checked = False
    elif uses.startswith("shivammathur/setup-php@"):
        tools = {value.strip() for value in step.get("with", {}).get("tools", "").split(",")}
        setup_safe = clean and unconditional and "composer:2.10.3" in tools
        checked = False
    elif _reviewed_composer_action(uses, "setup-php-linux", bound_setups, local):
        setup_safe = python_clean and unconditional and _bound_composer_setup(step, bound_setups, local)
        checked = False
    elif _reviewed_composer_action(uses, "verify-composer-trust", approved, local):
        checked = clean and setup_safe and unconditional
    else:
        # Verification authorizes only the next request step. Any intervening
        # action or shell step can change paths, configuration or GITHUB_ENV.
        checked = False
    return clean, checked, setup_safe, python_clean


def _require_composer_request_trust(step: dict[str, Any], state: tuple[bool, bool, bool, bool], label: str, source: str,
                                    runtime_fields: set[str] | None = None) -> None:
    clean, checked, _, _ = state
    if not clean or not checked:
        raise PolicyError(f"{label} Composer requests lack the reviewed clean bootstrap and live verifier")
    if re.search(r"(?:always|failure|cancelled)\s*\(", step.get("if", "")):
        raise PolicyError(f"{label} Composer requests may run after trust refusal")
    overrides = set(step.get("env") or {}) & (COMPOSER_TRUST_FIELDS | (runtime_fields or set()))
    if overrides:
        raise PolicyError(f"{label} overrides Composer trust after verification")
    if _composer_trust_modified(source, runtime_fields):
        raise PolicyError(f"{label} changes Composer trust inside its request step or helper")


def _composer_runtime_setups(catalog: dict[str, Any], target: str, filename: str, job: str) -> list[dict[str, Any]]:
    return [recipe for recipe in catalog.get("runtime_setups", {}).values()
            if recipe["target"] == target and job in recipe["workflows"].get(Path(filename).name, [])]


def _require_composer_runtime_matrix(step: dict[str, Any], job: dict[str, Any], recipe: dict[str, Any]) -> None:
    for dimension, allowed in recipe.get("matrix", {}).items():
        if "${{ matrix." + dimension + " }}" not in step["run"]:
            continue
        matrix = (job.get("strategy") or {}).get("matrix")
        if (not isinstance(matrix, dict) or "include" in matrix or "exclude" in matrix
                or not isinstance(matrix.get(dimension), list) or matrix[dimension] != allowed):
            raise PolicyError("Composer runtime setup requires its reviewed literal PHP matrix")


def _composer_runtime_path(root: Path, name: str) -> Path:
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise PolicyError("Composer runtime recipe path must stay inside the repository")
    path = root / relative
    if (not path.resolve().is_relative_to(root.resolve())
            or any(parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents)):
        raise PolicyError("Composer runtime recipe path must not traverse symlinks")
    return path


def _require_composer_runtime_file(root: Path, name: str, expected: dict[str, Any]) -> None:
    path = _composer_runtime_path(root, name)
    try:
        metadata = path.lstat()
        mode = stat.S_IMODE(metadata.st_mode)
        # Git binds executability, while the checkout umask may remove read
        # permissions. Keep private 0600/0700 and canonical 0644/0755 valid,
        # without admitting extra execute, group/other write, or special bits.
        if (not stat.S_ISREG(metadata.st_mode) or mode & ~expected["mode"]
                or bool(mode & stat.S_IXUSR) != bool(expected["mode"] & stat.S_IXUSR)
                or hashlib.sha256(path.read_bytes()).hexdigest() != expected["sha256"]):
            raise PolicyError(f"Reviewed Composer runtime source differs: {name}")
    except OSError as error:
        raise PolicyError(f"Reviewed Composer runtime source is unavailable: {name}") from error


def _require_composer_runtime_sources(root: Path, recipe: dict[str, Any]) -> None:
    if not recipe["files"]:
        raise PolicyError("Composer runtime setup has no reviewed source files")
    for name in recipe.get("absent_files", []):
        path = _composer_runtime_path(root, name)
        if path.exists() or path.is_symlink():
            raise PolicyError(f"Unreviewed Composer runtime input is present: {name}")
    for name, expected in recipe["files"].items():
        _require_composer_runtime_file(root, name, expected)


def _reviewed_composer_runtime(step: dict[str, Any], root: Path, recipes: list[dict[str, Any]], job: dict[str, Any]) -> bool:
    """Recognize setup only; the next request still requires its live verifier."""
    matching = [recipe for recipe in recipes if step.get("run", "").strip() in recipe["commands"]]
    if not matching:
        return False
    if len(matching) != 1:
        raise PolicyError("Composer runtime setup has ambiguous reviewed recipes")
    if (step.get("uses") or step.get("if") or step.get("env") or step.get("working-directory")
            or step.get("shell", "bash") != "bash"
            or str(step.get("continue-on-error", "false")) != "false"):
        raise PolicyError("Composer runtime setup must run unconditionally without overrides")
    _require_composer_runtime_matrix(step, job, matching[0])
    _require_composer_runtime_sources(root, matching[0])
    return True


def _composer_job_sinks(job: dict[str, Any], root: Path, approved: set[str], bound_setups: set[str], local: bool, label: str,
                        runtime_setups: list[dict[str, Any]] | None = None) -> list[str]:
    recipes = runtime_setups or []
    runtime_fields = {name for recipe in recipes for name in recipe["environment"]}
    if set(job.get("env") or {}) & (COMPOSER_TRUST_FIELDS | runtime_fields):
        raise PolicyError(f"{label} declares unverified job-level Composer trust overrides")
    evidence = []
    state = (False, False, False, False)
    for index, step in enumerate(job.get("steps") or []):
        step_label = f"{label}:step-{index + 1}"
        if _reviewed_composer_runtime(step, root, recipes, job):
            clean, _, _, python_clean = state
            state = (clean, False, clean and python_clean, python_clean)
            continue
        command = step.get("run", "")
        expanded = _composer_step_source(command, root)
        # A registered runtime can bind a request implemented in a non-shell
        # program, whose subprocess calls are outside shell token recognition.
        registered_request = any(command.strip() in recipe.get("request_commands", ()) for recipe in recipes)
        if registered_request or _composer_network_commands(expanded):
            _require_composer_request_trust(step, state, step_label, expanded, runtime_fields)
            evidence.append(step_label)
        if (set(step.get("env") or {}) & runtime_fields
                or runtime_fields and _composer_trust_modified(expanded, runtime_fields)):
            clean, _, _, python_clean = state
            state = (clean, False, False, python_clean)
        state = _advance_composer_trust(step, state, approved, bound_setups, local)
    return evidence


COMPOSER_GUARD_PATHS = (".github/actions/verify-composer-trust", ".github/actions/verify-composer-container-trust")


def _has_composer_guard(source: str) -> bool:
    return any(path in source for path in COMPOSER_GUARD_PATHS)


def _composer_scope_candidate(scope: dict[str, Any], documents: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    candidates = [(filename, document) for filename, document in documents.items()
                  if Path(filename).name == scope["workflow"]]
    if len(candidates) > 1:
        raise PolicyError("A scoped Composer workflow has ambiguous source identities")
    if candidates:
        filename, document = candidates[0]
        job = (document.get("jobs") or {}).get(scope["job"])
        if isinstance(job, dict):
            return filename, job
    if scope["required"]:
        raise PolicyError("A required scoped Composer workflow/job is missing")
    return None


def _composer_scoped_jobs(scopes: list[dict[str, Any]], documents: dict[str, Any], bound_setups: set[str], local: bool,
                          catalog: dict[str, Any], target: str, root: Path) -> set[tuple[str, str]]:
    selected = set()
    for scope in scopes:
        candidate = _composer_scope_candidate(scope, documents)
        if candidate is None:
            continue
        filename, job = candidate
        steps = job.get("steps", [])
        bound = any(_reviewed_composer_action(step.get("uses", ""), "setup-php-linux", bound_setups, local)
                    for step in steps)
        if scope["required"] and any(step.get("uses", "").startswith("shivammathur/setup-php@") for step in steps):
            raise PolicyError("A required scoped Composer job cannot use the unbound hosted PHP installer")
        recipes = _composer_runtime_setups(catalog, target, filename, scope["job"])
        if bound or any(_reviewed_composer_runtime(step, root, recipes, job) for step in steps):
            selected.add((filename, scope["job"]))
        elif scope["required"]:
            raise PolicyError("A required scoped Composer job lacks a reviewed PHP setup")
    return selected


def _unscoped_composer_guard(documents: dict[str, Any], selected: set[tuple[str, str]]) -> bool:
    for filename, document in documents.items():
        remainder = {**document, "jobs": {name: job for name, job in (document.get("jobs") or {}).items()
                                         if (filename, name) not in selected}}
        if _has_composer_guard(json.dumps(remainder)):
            return True
    return False


def _composer_document_sinks(documents: dict[str, Any], root: Path, approved: set[str], bound_setups: set[str], local: bool,
                            selected: set[tuple[str, str]] | None, catalog: dict[str, Any], target: str) -> list[str]:
    evidence = []
    for filename, document in documents.items():
        jobs = {name: job for name, job in (document.get("jobs") or {}).items()
                if selected is None or (filename, name) in selected}
        if not jobs:
            continue
        runtime_fields = {field for name in jobs for recipe in _composer_runtime_setups(catalog, target, filename, name)
                          for field in recipe["environment"]}
        if set(document.get("env") or {}) & (COMPOSER_TRUST_FIELDS | runtime_fields):
            raise PolicyError(f"{filename} declares unverified workflow-level Composer trust overrides")
        for name, job in jobs.items():
            recipes = _composer_runtime_setups(catalog, target, filename, name)
            requests = _composer_job_sinks(job, root, approved, bound_setups, local, f"{filename}:{name}", recipes)
            if selected is not None and not requests:
                raise PolicyError("A scoped Composer job has no enumerated dependency request")
            evidence.extend(requests)
    return evidence


def _composer_container_catalog() -> dict[str, Any]:
    return json.loads((Path(__file__).resolve().parents[1] / "qualification/composer-container-trust.json").read_text())


def verify_composer_network_sinks(policy: dict[str, Any], target: str, sources: dict[str, str], root: Path) -> list[str]:
    configuration = policy["targets"][target]
    whole = configuration.get("composer_trust_required", False)
    catalog = _composer_container_catalog()
    required_by_target = catalog.get("required_runtime_scopes", {})
    if not isinstance(required_by_target, dict):
        raise PolicyError("The Composer runtime catalog requires a target-to-scope mapping")
    required = required_by_target.get(target, [])
    _validate_composer_scopes(target, {"composer_trust_required": True, "composer_trust_scopes": required})
    scopes = [*configuration.get("composer_trust_scopes", []), *required]
    if not scopes and not whole and not any(_has_composer_guard(source) for source in sources.values()):
        return []
    releases = policy["action_runtime"]["allowed_releases"][CENTRAL_ACTION_REPOSITORY]
    approved = {sha for sha, label in releases.items() if label == "clean-trust"}
    container_approved = {sha for sha, label in releases.items() if label == "composer-container-trust"}
    bound_setups = {sha for sha, label in releases.items() if label == "bound-linux-php"}
    documents = {filename: _parse_yaml(source, filename) for filename, source in sources.items()}
    selected = _composer_scoped_jobs(scopes, documents, bound_setups, target == "github-control-plane",
                                     catalog, target, root)
    full = whole or not scopes or _unscoped_composer_guard(documents, selected)
    evidence = _composer_document_sinks(documents, root, approved, bound_setups, target == "github-control-plane",
                                        None if full else selected, catalog, target)
    evidence.extend(verify_composer_container_callers(target, sources, approved, catalog, root,
                                                     verifier_approved=container_approved))
    return evidence


def _docker_build_command(source: str) -> bool:
    try:
        lexer = shlex.shlex(source.replace("\\\n", ""), posix=True, punctuation_chars=";&|()\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return "docker" in source
    for index, token in enumerate(tokens):
        if Path(token).name not in {"docker", "docker-compose"}:
            continue
        arguments = []
        for value in tokens[index + 1:]:
            if re.fullmatch(r"[;&|()\n]+", value):
                break
            arguments.append(value)
        if {"build", "bake", "--build"} & set(arguments):
            return True
    return False


def _require_bootstrap_binding(steps: list[dict[str, Any]], guard: dict[str, Any], approved: set[str], local: bool, request_id: str) -> None:
    if set(guard.get("env", {})) & COMPOSER_TRUST_FIELDS:
        raise PolicyError(f"{request_id} overrides trust on its container guard")
    inputs = guard.get("with", {})
    candidates = [step for step in steps if _reviewed_composer_action(step.get("uses", ""), "bootstrap-patched-pip", approved, local)]
    for bootstrap in candidates:
        identity = bootstrap.get("id", "")
        unconditional = not bootstrap.get("if") and bootstrap.get("continue-on-error", False) in (False, "false")
        if not unconditional or not JOB_STEP_ID_PATTERN.fullmatch(identity):
            continue
        if all(inputs.get(field) == "${{ steps." + identity + ".outputs." + field + " }}" for field in ("ca-file", "ca-sha256")):
            return
    raise PolicyError(f"{request_id} must bind its CA file and digest to the same reviewed unconditional clean bootstrap")


def _require_only_registered_build(steps: list[dict[str, Any]], selected: int, root: Path, request_id: str,
                                   job: dict[str, Any], isolated_setup: dict[str, Any] | None) -> None:
    setup_seen = False
    for index, step in enumerate(steps):
        if index == selected:
            continue
        if isolated_setup is not None and _reviewed_composer_runtime(step, root, [isolated_setup], job):
            if setup_seen or index > selected:
                raise PolicyError(f"{request_id} contains an additional unguarded Docker build")
            setup_seen = True
            continue
        source = _composer_step_source(step.get("run", ""), root)
        build_action = step.get("uses", "").startswith(("docker/build-push-action@", "docker/bake-action@"))
        if _docker_build_command(source) or build_action:
            raise PolicyError(f"{request_id} contains an additional unguarded Docker build")


def _require_container_caller(job: dict[str, Any], request_id: str, request: dict[str, Any], approved: set[str],
                             local: bool, root: Path, verifier_approved: set[str],
                             isolated_setup: dict[str, Any] | None) -> None:
    steps = job.get("steps", [])
    matches = [index for index, step in enumerate(steps) if step.get("run", "").strip() == request["command"]]
    if len(matches) != 1 or matches[0] == 0:
        raise PolicyError(f"{request_id} must retain its single registered Compose build command")
    build, guard = steps[matches[0]], steps[matches[0] - 1]
    _require_bootstrap_binding(steps[:matches[0] - 1], guard, approved, local, request_id)
    _require_only_registered_build(steps, matches[0], root, request_id, job, isolated_setup)
    if not _reviewed_composer_action(guard.get("uses", ""), "verify-composer-container-trust", verifier_approved, local):
        raise PolicyError(f"{request_id} lacks the immediately preceding reviewed container verifier")
    if any(step.get("if") or str(step.get("continue-on-error", "false")) != "false" for step in (guard, build)):
        raise PolicyError(f"{request_id} cannot skip or ignore the verifier or build refusal")
    inputs, identity = guard.get("with", {}), guard.get("id", "")
    if (inputs.get("request") != request_id or not JOB_STEP_ID_PATTERN.fullmatch(identity)
            or not all(inputs.get(field) for field in ("source-directory", "source-commit", "compose-directory", "provenance"))
            or inputs["compose-directory"] != build.get("working-directory")):
        raise PolicyError(f"{request_id} must bind its source and actual Compose directory")
    bindings = {"DWF_COMPOSER_TRUST_CONTEXT": "context-directory", "COMPOSER_CAFILE": "ca-file",
                "DW_CI_CA_SHA256": "ca-sha256", "DW_SERVER_SOURCE_COMMIT": "source-commit",
                "DW_SERVER_DOCKERFILE_SHA256": "dockerfile-sha256", "COMPOSE_FILE": "compose-file"}
    environment = build.get("env", {})
    for name, output in bindings.items():
        if environment.get(name) != "${{ steps." + identity + ".outputs." + output + " }}":
            raise PolicyError(f"{request_id} must build with the verifier's {output} output")
    if (set(environment) & COMPOSER_TRUST_FIELDS) - set(bindings):
        raise PolicyError(f"{request_id} has additional unverified trust overrides")


def verify_composer_container_callers(target: str, sources: dict[str, str], approved: set[str], catalog: dict[str, Any], root: Path, *, verifier_approved: set[str] | None = None) -> list[str]:
    verifier_approved = approved if verifier_approved is None else verifier_approved
    evidence = []
    for request_id, request in catalog["requests"].items():
        if request.get("target") != target:
            continue
        candidates = [source for name, source in sources.items() if Path(name).name == request["workflow"]]
        if len(candidates) != 1:
            raise PolicyError(f"{request_id} is missing its registered workflow")
        job = _parse_yaml(candidates[0], request["workflow"]).get("jobs", {}).get(request["job"])
        if not isinstance(job, dict):
            raise PolicyError(f"{request_id} is missing its registered build job")
        isolated_setup = None
        if "isolated_runtime_setup" in request:
            isolated_setup = catalog.get("runtime_setups", {}).get(request["isolated_runtime_setup"])
            scoped = _composer_runtime_setups(catalog, target, request["workflow"], request["job"])
            if isolated_setup is None or isolated_setup not in scoped:
                raise PolicyError(f"{request_id} has an invalid isolated runtime setup binding")
        _require_container_caller(job, request_id, request, approved, target == "github-control-plane",
                                  root, verifier_approved, isolated_setup)
        evidence.append(f"{request['workflow']}:{request['job']}:container-{request_id}")
    return evidence


def validate_local_action_references(
    policy: dict[str, Any], directory: Path, target_name: str = "github-control-plane"
) -> list[str]:
    if target_name in LOCAL_TARGETS:
        # The repository check uses the shared validator outside the audit roster.
        policy = {**policy, "targets": {**policy["targets"], target_name: LOCAL_TARGETS[target_name]}}
    sources = {
        path.as_posix(): (
            path.read_bytes().decode("utf-8") if target_name == "github-control-plane"
            and path.name == "protected-policy.yml" else path.read_text(encoding="utf-8")
        ) for path in sorted(directory.glob("*.y*ml")) if path.is_file()
    }
    evidence = scan_workflow_sources(policy, target_name, sources)
    verify_composer_network_sinks(policy, target_name, sources, directory.parent.parent)
    target = policy["targets"][target_name]
    for workflow in target["workflows"]:
        if workflow.get("action_policy_preflight") is not True:
            continue
        workflow_path = (directory / workflow["path"]).as_posix()
        source = sources.get(workflow_path)
        if source is None:
            raise PolicyError(f"{target_name} is missing action policy preflight workflow {workflow['path']}")
        verify_workflow_source(target_name, target["branch"], workflow, source, set(policy["action_runtime"]["allowed_releases"].get(CENTRAL_ACTION_REPOSITORY, {})))
    return sorted(
        {
            specification
            for workflow in evidence.values()
            for specification in workflow["external_actions"] + workflow["containers"]
        }
    )


def _latest_check_runs(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for record in records:
        name = record.get("name")
        if not isinstance(name, str):
            continue
        if name not in latest or int(record.get("id", 0)) > int(latest[name].get("id", 0)):
            latest[name] = record
    return latest


def _successful_check_runs(
    client: GitHubClient,
    slug: str,
    head_sha: str,
    required_checks: set[str],
    *,
    max_attempts: int,
    poll_seconds: float,
    sleep: Callable[[float], None],
) -> dict[str, int]:
    if max_attempts < 1 or poll_seconds < 0:
        raise ValueError("invalid check-run convergence configuration")

    path = f"/repos/{slug}/commits/{head_sha}/check-runs?filter=latest"
    for attempt in range(1, max_attempts + 1):
        latest = _latest_check_runs(client.collection(path, "check_runs"))
        pending: list[str] = []
        successful: dict[str, int] = {}
        for check in sorted(required_checks):
            record = latest.get(check)
            if record is None:
                pending.append(f"{check!r} has not been created")
                continue
            status = record.get("status")
            conclusion = record.get("conclusion")
            if status != "completed":
                pending.append(f"{check!r} is {status}/{conclusion}")
                continue
            if conclusion != "success":
                raise PolicyError(f"{slug}@{head_sha} check {check!r} is {status}/{conclusion}")
            successful[check] = int(record.get("id", 0))

        if not pending:
            return successful
        if attempt == max_attempts:
            raise PolicyError(
                f"{slug}@{head_sha} required checks did not converge after {max_attempts} attempts: "
                + "; ".join(pending)
            )
        print(
            f"qualification check wait: target={slug}@{head_sha} attempt={attempt}/{max_attempts} "
            f"delay={poll_seconds:g}s pending={'; '.join(pending)}",
            file=sys.stderr,
        )
        sleep(poll_seconds)

    raise AssertionError("check-run convergence loop ended unexpectedly")


def audit_policy(
    policy: dict[str, Any],
    client: GitHubClient,
    *,
    expected_commits: dict[str, str] | None = None,
    skip_check_runs_for: set[str] | None = None,
    check_run_max_attempts: int = CHECK_RUN_MAX_ATTEMPTS,
    check_run_poll_seconds: float = CHECK_RUN_POLL_SECONDS,
    check_run_sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    validate_policy(policy)
    organization = policy["organization"]
    skipped = skip_check_runs_for or set()
    pinned = expected_commits or {}
    unknown_skips = skipped - set(policy["targets"])
    if unknown_skips:
        raise PolicyError(f"unknown skipped qualification targets: {sorted(unknown_skips)}")
    unknown_pins = set(pinned) - set(policy["targets"])
    if unknown_pins:
        raise PolicyError(f"unknown pinned qualification targets: {sorted(unknown_pins)}")
    invalid_pins = {name: commit for name, commit in pinned.items() if not COMMIT_PATTERN.fullmatch(commit)}
    if invalid_pins:
        raise PolicyError(f"invalid pinned qualification commits: {invalid_pins}")

    evidence: dict[str, Any] = {"schema": SCHEMA, "targets": {}}
    action_cache: dict[str, dict[str, Any]] = {}
    for name, target in policy["targets"].items():
        if target.get("public_audit", True) is False:
            continue
        repository = target["repository"]
        branch = target["branch"]
        slug = f"{organization}/{repository}"
        encoded_branch = urllib.parse.quote(branch, safe="")

        repository_data = client.json(f"/repos/{slug}")
        if repository_data.get("default_branch") != branch:
            raise PolicyError(
                f"{slug} default branch is {repository_data.get('default_branch')!r}; expected {branch!r}"
            )
        branch_data = client.json(f"/repos/{slug}/branches/{encoded_branch}")
        head_sha = branch_data.get("commit", {}).get("sha")
        if not isinstance(head_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
            raise PolicyError(f"{slug}@{branch} did not resolve to an exact commit")
        if name in pinned and head_sha != pinned[name]:
            raise PolicyError(
                f"{slug}@{branch} advanced to {head_sha}; the requested release plan pins {pinned[name]}"
            )

        workflow_sources = _load_workflow_sources(client, slug, head_sha)
        workflow_trust = scan_workflow_sources(policy, name, workflow_sources)
        action_releases = audit_action_releases(policy, client, workflow_sources, action_cache)
        workflow_evidence = []
        for workflow in target["workflows"]:
            workflow_path = workflow["path"]
            encoded_workflow = urllib.parse.quote(workflow_path, safe="")
            metadata = client.json(f"/repos/{slug}/actions/workflows/{encoded_workflow}")
            expected_path = f".github/workflows/{workflow_path}"
            if metadata.get("state") != "active" or metadata.get("path") != expected_path:
                raise PolicyError(f"{slug} does not expose active workflow {expected_path}")
            source = workflow_sources.get(expected_path)
            if source is None:
                raise PolicyError(f"{slug}@{head_sha} does not contain {expected_path}")
            verify_workflow_source(name, branch, workflow, source, set(policy["action_runtime"]["allowed_releases"].get(CENTRAL_ACTION_REPOSITORY, {})))
            workflow_evidence.append(
                {
                    "path": expected_path,
                    "required_check": workflow["required_check"],
                    "workflow_id": metadata.get("id"),
                }
            )

        required_checks = {workflow["required_check"] for workflow in target["workflows"]}
        successful_checks: dict[str, int] = {}
        if name not in skipped:
            successful_checks = _successful_check_runs(
                client,
                slug,
                head_sha,
                required_checks,
                max_attempts=check_run_max_attempts,
                poll_seconds=check_run_poll_seconds,
                sleep=check_run_sleep,
            )

        rules = client.list_collection(f"/repos/{slug}/rules/branches/{encoded_branch}")
        protected_checks: set[str] = set()
        strict = False
        for rule in rules:
            if rule.get("type") != "required_status_checks":
                continue
            parameters = rule.get("parameters") or {}
            strict = strict or parameters.get("strict_required_status_checks_policy") is True
            for check in parameters.get("required_status_checks") or []:
                context = check.get("context")
                if isinstance(context, str):
                    protected_checks.add(context)
        missing_protection = required_checks - protected_checks
        if missing_protection:
            raise PolicyError(f"{slug}@{branch} does not protect checks {sorted(missing_protection)}")
        if policy["required_status_checks_strict"] and not strict:
            raise PolicyError(f"{slug}@{branch} does not enforce strict required status checks")

        evidence["targets"][name] = {
            "action_releases": action_releases,
            "branch": branch,
            "commit": head_sha,
            "protected_checks": sorted(required_checks),
            "successful_check_runs": successful_checks,
            "workflow_trust": workflow_trust,
            "workflows": workflow_evidence,
        }
    return evidence


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "audit"))
    parser.add_argument("--policy", type=Path, default=Path("qualification/policy.json"))
    parser.add_argument("--github-token", default=os.environ.get("GITHUB_TOKEN"))
    parser.add_argument("--evidence", type=Path)
    parser.add_argument(
        "--target",
        default="github-control-plane",
        help="public target name when validating a local workflow directory",
    )
    parser.add_argument(
        "--workflow-directory",
        type=Path,
        default=Path(".github/workflows"),
        help="portable local workflow inventory to validate",
    )
    parser.add_argument(
        "--expected-commits",
        type=Path,
        help="JSON object mapping qualification target names to exact expected target-branch commits",
    )
    parser.add_argument("--skip-check-runs-for", action="append", default=[])
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    try:
        policy = load_policy(args.policy)
        if args.command == "validate":
            actions = validate_local_action_references(policy, args.workflow_directory, args.target)
            result: dict[str, Any] = {
                "actions": actions,
                "schema": policy["schema"],
                "targets": sorted(policy["targets"]),
            }
        else:
            expected_commits = None
            if args.expected_commits:
                try:
                    expected_commits = json.loads(args.expected_commits.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as error:
                    raise PolicyError(f"cannot read expected qualification commits: {error}") from error
                if not isinstance(expected_commits, dict) or not all(
                    isinstance(name, str) and isinstance(commit, str)
                    for name, commit in expected_commits.items()
                ):
                    raise PolicyError("expected qualification commits must be a JSON string-to-string object")
            result = audit_policy(
                policy,
                GitHubClient(args.github_token),
                expected_commits=expected_commits,
                skip_check_runs_for=set(args.skip_check_runs_for),
            )
        output = json.dumps(result, indent=2, sort_keys=True) + "\n"
        if args.evidence:
            args.evidence.write_text(output, encoding="utf-8")
        print(output, end="")
        return 0
    except GitHubInfrastructureError as error:
        print(f"qualification infrastructure failed: {error}", file=sys.stderr)
        return INFRASTRUCTURE_EXIT_CODE
    except PolicyError as error:
        print(f"qualification policy failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
