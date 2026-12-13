#!/usr/bin/env python3
"""Validate receipts from an installed worker against the shared lifecycle cases."""

import argparse
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
SCHEMA = "durable-workflow.worker-lifecycle-receipts/v1"
RECOVERY = {
    "shutdown_deregistration": ("shutdown_delivery", "deregistration_retry_reason"),
    "shutdown_expiry": ("shutdown_delivery", "expiry_retry_reason"),
    "fenced_worker_release": ("worker_lease_loss", "fenced_release_type"),
    "stale_report": ("worker_lease_loss", None),
}
CASES = {"sigterm_drain", "terminal_report", "cancellation_latency", *RECOVERY}
PROVISIONAL = "shutdown_provisional_delivery"
PROVISIONAL_EXPIRY = "shutdown_provisional_expiry"
# A worker that negotiates activity delivery admission never starts an attempt
# for a held delivery, so its two delivery-during-shutdown cells are the
# provisional release and the expiry of an unadmitted reservation.
PROVISIONAL_CASES = (CASES - {"shutdown_deregistration", "shutdown_expiry"}) | {PROVISIONAL, PROVISIONAL_EXPIRY}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def count(value):
    return type(value) is int and value >= 0


def identity(value):
    return isinstance(value, str) and bool(value.strip())


def check_artifact(artifact):
    require(all(identity(artifact[k]) for k in ("name", "version")), "missing artifact identity")
    require(
        isinstance(artifact["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"]),
        "expected an artifact SHA-256",
    )


def ordered(timeline, *points):
    ticks = [timeline[point] for point in points]
    require(all(count(tick) for tick in ticks), "timeline must contain integer milliseconds")
    require(ticks == sorted(ticks), "timeline points are out of order")
    return ticks[-1] - ticks[0]


def check_outcomes(receipt, expected_kind, expected_attempt):
    original = receipt["original_attempt"]
    require(identity(receipt["activity_id"]) and identity(receipt["run_id"]), "missing run or activity")
    require(identity(original["id"]) and identity(original["owner"]), "missing original attempt fence")
    require(
        count(original["number"]) and original["number"] == 1 and count(original["callbacks"]),
        "expected original attempt one and callback count",
    )
    outcome, = receipt["terminal_outcomes"]
    require(outcome["run_id"] == receipt["run_id"], "outcome changed run identity")
    require(outcome["activity_id"] == receipt["activity_id"], "outcome changed activity identity")
    require(outcome["attempt_id"] == expected_attempt, "outcome changed attempt identity")
    require(outcome["kind"] == expected_kind, "wrong durable terminal outcome")
    return outcome


def check_recovery(case, receipt, fixture):
    section, reason_key = RECOVERY[case]
    expected = fixture[section]["expected"]
    recovery = receipt["retry"]
    original = receipt["original_attempt"]
    replacement = receipt["replacement_attempt"]
    check_outcomes(receipt, "completed", replacement["id"])
    require(recovery["activity_id"] == receipt["activity_id"], "retry changed activity identity")
    require(recovery["attempt_id"] == original["id"], "retry changed original attempt")
    if reason_key is None:
        shutdown = fixture["shutdown_delivery"]["expected"]
        reasons = {shutdown["expiry_retry_reason"], shutdown["deregistration_retry_reason"]}
    else:
        reasons = {expected[reason_key]}
    require(recovery["reason"] in reasons, "wrong recovery reason")
    require(
        identity(replacement["id"]) and replacement["id"] != original["id"]
        and identity(replacement["owner"]) and replacement["owner"] != original["owner"]
        and count(replacement["number"]) and replacement["number"] == expected["replacement_attempt"]
        and count(replacement["callbacks"]) and replacement["callbacks"] == 1,
        "expected a distinct replacement fence and one callback on attempt two",
    )
    if case in ("shutdown_deregistration", "shutdown_expiry"):
        require(original["callbacks"] == 0, "held poll invoked the original callback")
        if case == "shutdown_deregistration":
            ordered(receipt["timeline_ms"], "claim", "sigterm", "reply_released", "deregistered", "retry")
        else:
            ordered(receipt["timeline_ms"], "claim", "process_stopped", "lease_expired", "retry")
    elif case == "fenced_worker_release":
        require(original["callbacks"] == 1, "release did not follow a running original callback")
        require(recovery["recorded"] is True, "worker_lost was not accepted with the original fence")
    else:
        require(
            receipt["stale_report"] == {"attempt_id": original["id"], "recorded": False},
            "expected refusal of the stale original fence",
        )


def check_provisional_delivery(receipt, fixture):
    expected = fixture["expected"]
    original = receipt["original_attempt"]
    replacement = receipt["replacement_attempt"]
    check_outcomes(receipt, "completed", replacement["id"])
    require(original["callbacks"] == expected["original_callbacks"], "provisional delivery entered the original callback")
    require(
        identity(replacement["id"]) and replacement["id"] != original["id"]
        and identity(replacement["owner"]) and replacement["owner"] != original["owner"]
        and count(replacement["number"]) and replacement["number"] == expected["replacement_attempt"]
        and count(replacement["callbacks"]) and replacement["callbacks"] == expected["replacement_callbacks"],
        "replacement must hold a distinct delivery and invoke one callback at attempt one",
    )
    require(receipt["release"] == {
        "attempt_id": original["id"], "owner": original["owner"], "outcome": "released",
    }, "expected the exact provisional release acknowledgement")
    require(count(receipt["max_attempts"]) and receipt["max_attempts"] == fixture["max_attempts"],
            "the fixture needs a single application attempt")
    for key in ("activity_starts", "scheduled_retries", "exit_status"):
        require(count(receipt[key]) and receipt[key] == expected[key], f"wrong {key}")
    timeline = receipt["timeline_ms"]
    ordered(timeline, "claim", "sigterm", "drain_started", "reply_released", "release_acknowledged",
            "exit", "replacement_started", "outcome_recorded")
    require(timeline["exit"] - timeline["sigterm"] <= fixture["exit_limit_ms"],
            "SIGTERM drain exceeded its exit budget")


def check_provisional_expiry(receipt, fixture):
    expected = fixture["expected"]
    original = receipt["original_attempt"]
    replacement = receipt["replacement_attempt"]
    check_outcomes(receipt, "completed", replacement["id"])
    require(original["callbacks"] == expected["original_callbacks"], "unadmitted delivery entered the original callback")
    require(
        identity(replacement["id"]) and replacement["id"] != original["id"]
        and identity(replacement["owner"]) and replacement["owner"] != original["owner"]
        and count(replacement["number"]) and replacement["number"] == expected["replacement_attempt"]
        and count(replacement["callbacks"]) and replacement["callbacks"] == expected["replacement_callbacks"],
        "replacement must hold a distinct delivery and invoke one callback at attempt one",
    )
    require("release" not in receipt and "retry" not in receipt,
            "an expired reservation is neither released nor retried")
    require(count(receipt["max_attempts"]) and receipt["max_attempts"] == fixture["max_attempts"],
            "the fixture needs a single application attempt")
    for key in ("activity_starts", "scheduled_retries"):
        require(count(receipt[key]) and receipt[key] == expected[key], f"wrong {key}")
    ordered(receipt["timeline_ms"], "claim", "process_stopped", "replacement_started", "outcome_recorded")


def check_receipt(case, receipt, fixture, failures):
    if case == PROVISIONAL:
        check_provisional_delivery(receipt, fixture[PROVISIONAL])
        return
    if case == PROVISIONAL_EXPIRY:
        check_provisional_expiry(receipt, fixture[PROVISIONAL_EXPIRY])
        return
    if case in RECOVERY:
        check_recovery(case, receipt, fixture)
        return
    expected = fixture[case]
    original = receipt["original_attempt"]
    require(count(original["callbacks"]) and original["callbacks"] == 1, "expected one original callback")
    timeline = receipt["timeline_ms"]
    if case == "sigterm_drain":
        check_outcomes(receipt, "completed", original["id"])
        ordered(timeline, "callback_started", "sigterm", "drain_started", "outcome_recorded", "exit")
        elapsed = ordered(timeline, "sigterm", "exit")
        require(elapsed <= expected["exit_limit_ms"], "SIGTERM drain exceeded its exit budget")
        for key in ("exit_status", "new_polls_after_drain_starts"):
            require(count(receipt[key]) and receipt[key] == expected["expected"][key], f"wrong {key}")
    elif case == "terminal_report":
        outcome = check_outcomes(receipt, "failed", original["id"])
        ordered(timeline, "outcome_selected", "sigterm", "report_released", "outcome_recorded")
        shutdown = next(row for row in failures["shutdown_cases"] if row["id"] == expected["shutdown_case"])
        application = next(row for row in failures["application_cases"] if row["id"] == shutdown["application_case"])
        for key in ("exception_type", "non_retryable"):
            value = application["expected"][key]
            require(type(outcome[key]) is type(value) and outcome[key] == value, f"recorded failure changed {key}")
        policy = receipt["retry_policy"]
        require(policy == expected["retry_policy"] and count(policy["max_attempts"]), "wrong terminal retry policy")
        require(
            count(receipt["scheduled_retries"]) and receipt["scheduled_retries"] == expected["expected"]["scheduled_retries"],
            "terminal report was retried",
        )
    else:
        check_outcomes(receipt, "cancelled", original["id"])
        ordered(timeline, "callback_started", "request_accepted", "canonical_delivery", "callback_stopped")
        observation = receipt["observation"]
        for key, value in expected["expected_observation"].items():
            require(observation[key] is value, f"wrong canonical observation: {key}")
        budget = receipt["budget_ms"]
        keys = expected["callback_stop_budget"]
        require(set(budget) == set(keys) and all(count(budget[key]) for key in keys), "invalid cancellation budget")
        elapsed = ordered(timeline, "canonical_delivery", "callback_stopped")
        require(elapsed <= sum(budget.values()), "cancellation exceeded its callback-stop budget")


def validate(document, fixture, failures, selected=CASES):
    require(document["schema"] == SCHEMA, "unknown lifecycle receipt schema")
    check_artifact(document["sdk"])
    check_artifact(document["runtime"])
    receipts = document["cases"]
    require(
        len({receipt["run_id"] for receipt in receipts.values()}) == len(receipts),
        "each case requires a fresh run",
    )
    require(set(receipts) == set(selected), "missing or unexpected lifecycle cases")
    for case, receipt in receipts.items():
        try:
            check_receipt(case, receipt, fixture, failures)
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(f"{case}: {error}") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt", type=Path)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--case", action="append", choices=sorted(CASES | PROVISIONAL_CASES),
                           help="validate a focused subset")
    selection.add_argument("--provisional-matrix", action="store_true",
                           help="validate the seven cells of a worker that negotiates delivery admission")
    args = parser.parse_args()
    try:
        document = json.loads(args.receipt.read_text())
        fixture = json.loads((HERE / "worker-lifecycle-v1.json").read_text())
        failures = json.loads((HERE.parent / "failures" / "failure-envelope-v1.json").read_text())
        validate(document, fixture, failures, PROVISIONAL_CASES if args.provisional_matrix else args.case or CASES)
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Passed {len(document['cases'])} worker lifecycle cases")


if __name__ == "__main__":
    main()
