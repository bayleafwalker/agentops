#!/usr/bin/env python3
"""Validate OA-06 per-arm field evidence completeness; never authorizes claims."""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

if __package__:
    from . import outcome_measurement
else:
    import outcome_measurement

ARMS = ("baseline", "candidate")
CASES = (
    "codex-auth", "codex-procedure", "codex-authorization",
    "claude-auth", "claude-procedure", "claude-authorization",
)
NEGATIVE_CHECKS = (
    "dead_requester", "shared_request_withdrawal", "stale_target",
    "partial_failure", "unavailable_source", "missed_or_duplicate_delivery",
    "other_session_completed",
)


class FieldCheckError(ValueError):
    pass


def _check_measurements(doc: dict[str, Any]) -> None:
    """Reuse the measurement owner's coverage, revision and independent-use gates."""
    try:
        report = outcome_measurement.assess(doc)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise FieldCheckError("existing preregistration check failed") from exc
    if not report["preregistration_ready"]:
        raise FieldCheckError("existing outcome-measurement preregistration is not ready")
    if report["state"] == "not-preregistered":
        raise FieldCheckError("dated observations inside the registered window are required")
    if any(arm["unbound_revision_case_ids"] for arm in report["arms"].values()):
        raise FieldCheckError("observations must match the registered arm revisions")
    if report["arms"]["candidate"]["metrics"]["useful_verified_rate"]["value"] != 1:
        raise FieldCheckError("all candidate cases need verified independent passes and observed use")


def _ref(value: Any, where: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise FieldCheckError(f"{where} must be a non-empty evidence reference")


def _count(value: Any, where: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= (1 << 53) - 1:
        raise FieldCheckError(f"{where} must be a non-negative integer")


def _minutes(value: Any, where: str) -> None:
    try:
        valid = (not isinstance(value, bool) and isinstance(value, (int, float))
                 and math.isfinite(value) and value >= 0)
    except OverflowError:
        valid = False
    if not valid:
        raise FieldCheckError(f"{where} must be a finite non-negative number")


def assess(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict) or doc.get("artifact_kind") != "outcome-measurement-companion":
        raise FieldCheckError("expected an outcome-measurement-companion object")
    expected = doc.get("expected_case_ids")
    if (not isinstance(expected, list) or any(not isinstance(item, str) for item in expected)
            or set(expected) != set(CASES) or len(expected) != len(CASES)):
        raise FieldCheckError("expected_case_ids must exactly match the six OA-06 candidate case IDs")
    _check_measurements(doc)
    field = doc.get("oa06_field")
    if not isinstance(field, dict):
        raise FieldCheckError("oa06_field object is required")
    _ref(field.get("cohort_admission_ref"), "oa06_field.cohort_admission_ref")
    _ref(field.get("case_oracle_set_ref"), "oa06_field.case_oracle_set_ref")
    _ref(field.get("runtime_qualification_ref"), "oa06_field.runtime_qualification_ref")
    records = field.get("arms")
    if not isinstance(records, dict) or set(records) != set(ARMS):
        raise FieldCheckError("oa06_field.arms must contain baseline and candidate")
    companion_cases = doc.get("cases")
    if not isinstance(companion_cases, list):
        raise FieldCheckError("cases must be an array")
    pairs = {(case.get("arm_id"), case.get("case_id")) for case in companion_cases if isinstance(case, dict)}
    required_pairs = {(arm, case_id) for arm in ARMS for case_id in CASES}
    if pairs != required_pairs or len(companion_cases) != len(required_pairs):
        raise FieldCheckError("measurement cases must contain exactly one paired registered case per arm and case ID")

    reports = {}
    for arm in ARMS:
        record = records[arm]
        where = f"oa06_field.arms.{arm}"
        if not isinstance(record, dict):
            raise FieldCheckError(f"{where} must be an object")
        for key in ("attention_log_ref", "overnight_absence_evidence_ref", "case_set_ref"):
            _ref(record.get(key), f"{where}.{key}")
        _count(record.get("population_denominator"), f"{where}.population_denominator")
        if record["population_denominator"] != len(CASES):
            raise FieldCheckError(f"{where}.population_denominator must equal six registered cases")
        metrics = record.get("attention")
        if not isinstance(metrics, dict):
            raise FieldCheckError(f"{where}.attention is required")
        attention = {}
        for key in ("operator_minutes", "human_wait_minutes", "post_resolution_delay_minutes"):
            metric = metrics.get(key)
            if not isinstance(metric, dict):
                raise FieldCheckError(f"{where}.attention.{key} is required")
            _minutes(metric.get("value"), f"{where}.attention.{key}.value")
            attention[key] = metric["value"]
            _ref(metric.get("evidence_ref"), f"{where}.attention.{key}.evidence_ref")
        for key in ("stale_requests", "unnecessary_requests", "repeated_prompts"):
            metric = metrics.get(key)
            if not isinstance(metric, dict):
                raise FieldCheckError(f"{where}.attention.{key} is required")
            _count(metric.get("count"), f"{where}.attention.{key}.count")
            attention[key] = metric["count"]
            _ref(metric.get("evidence_ref"), f"{where}.attention.{key}.evidence_ref")
        cases = record.get("cases")
        if not isinstance(cases, dict) or any(not isinstance(k, str) for k in cases) or set(cases) != set(CASES):
            raise FieldCheckError(f"{where}.cases must match the paired registered cohort case IDs")
        coverage = {"current": 0, "missing": 0, "unknown": 0}
        for case_id, result in cases.items():
            path = f"{where}.cases.{case_id}"
            if not isinstance(result, dict):
                raise FieldCheckError(f"{path} must be an object")
            overnight = result.get("overnight_start")
            if not isinstance(overnight, dict) or overnight.get("outcome") not in ("success", "failed", "unavailable"):
                raise FieldCheckError(f"{path}.overnight_start.outcome must document success, failed, or unavailable")
            _ref(overnight.get("evidence_ref"), f"{path}.overnight_start.evidence_ref")
            if arm == "candidate" and overnight["outcome"] != "success":
                raise FieldCheckError(f"{path}.overnight_start must succeed for the candidate arm")
            request = result.get("current_request")
            if not isinstance(request, dict) or request.get("outcome") not in ("current", "missing", "unknown"):
                raise FieldCheckError(f"{path}.current_request.outcome must document current, missing, or unknown")
            _ref(request.get("evidence_ref"), f"{path}.current_request.evidence_ref")
            coverage[request["outcome"]] += 1
            for key in ("operator_action_evidence_ref", "independent_oracle_result_ref"):
                _ref(result.get(key), f"{path}.{key}")
            affected = result.get("affected_work")
            if not isinstance(affected, list) or not affected:
                raise FieldCheckError(f"{path}.affected_work must list every affected work item")
            for index, item in enumerate(affected):
                item_path = f"{path}.affected_work[{index}]"
                allowed_dispositions = {"resumed", "continuation-ready"}
                if arm == "baseline":
                    allowed_dispositions |= {"blocked", "unavailable"}
                if not isinstance(item, dict) or not isinstance(item.get("disposition"), str) or item["disposition"] not in allowed_dispositions:
                    raise FieldCheckError(f"{item_path}.disposition is invalid for {arm}")
                for key in ("work_ref", "request_ref", "disposition_evidence_ref"):
                    _ref(item.get(key), f"{item_path}.{key}")
            checks = result.get("negative_checks")
            if not isinstance(checks, dict) or set(checks) != set(NEGATIVE_CHECKS):
                raise FieldCheckError(f"{path}.negative_checks must contain every required adversarial case")
            for check, evidence in checks.items():
                check_path = f"{path}.negative_checks.{check}"
                if not isinstance(evidence, dict) or evidence.get("result") not in ("pass", "fail", "unknown"):
                    raise FieldCheckError(f"{check_path}.result must be pass, fail, or unknown")
                _ref(evidence.get("oracle_ref"), f"{check_path}.oracle_ref")
                _ref(evidence.get("evidence_ref"), f"{check_path}.evidence_ref")
                if arm == "candidate" and evidence["result"] != "pass":
                    raise FieldCheckError(f"{check_path} must pass for field readiness")
        reports[arm] = {
            "attention": attention,
            "population_denominator": len(CASES),
            "case_count": len(cases),
            "current_request_coverage": {
                **coverage,
                "denominator": len(cases),
                "rate": None if coverage["unknown"] else coverage["current"] / len(cases),
            },
            "overnight_outcomes": {
                outcome: sum(row["overnight_start"]["outcome"] == outcome for row in cases.values())
                for outcome in ("success", "failed", "unavailable")
            },
            "affected_work_dispositions": {
                disposition: sum(
                    item["disposition"] == disposition
                    for row in cases.values() for item in row["affected_work"]
                )
                for disposition in ("resumed", "continuation-ready", "blocked", "unavailable")
            },
            "negative_check_results": {
                outcome: sum(
                    check["result"] == outcome
                    for row in cases.values() for check in row["negative_checks"].values()
                )
                for outcome in ("pass", "fail", "unknown")
            },
        }
    return {
        "artifact_kind": "oa06-field-preflight-report",
        "state": "field-evidence-complete",
        "field_evidence_ready": True,
        "arms": reports,
        "improvement_claim_authorized": False,
        "note": "Use outcome_measurement.py for separate preregistration and improvement-claim gates. This checker does not admit cohorts, qualify runtimes, or authorize claims.",
    }


def load_document(raw: str) -> Any:
    def reject_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise FieldCheckError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(value):
        raise FieldCheckError(f"non-standard JSON number: {value}")

    return json.loads(raw, object_pairs_hook=reject_duplicates, parse_constant=reject_constant)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("companion", type=Path)
    args = parser.parse_args(argv)
    try:
        report = assess(load_document(args.companion.read_text(encoding="utf-8")))
    except FieldCheckError as exc:
        print(json.dumps({"state": "incomplete-or-invalid", "error": str(exc)}), file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        print(json.dumps({"state": "incomplete-or-invalid", "error": "invalid field document"}), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
