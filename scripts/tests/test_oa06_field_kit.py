"""Offline guardrails for the proposed OA-06 field kit."""
from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

from scripts import oa06_field_check as field_check, outcome_measurement as om
from scripts.tests.test_outcome_measurement import _prereg

ROOT = Path(__file__).resolve().parents[2]
COMPANION = ROOT / "docs/plans/agentops/oa06-field-companion.template.json"


def complete_synthetic_companion():
    doc = _prereg()
    doc["oa06_field"] = json.loads(COMPANION.read_text())["oa06_field"]
    doc["expected_case_ids"] = list(field_check.CASES)
    templates = {(case["arm_id"], case["case_id"]): case for case in doc["cases"]}
    doc["cases"] = []
    for arm in field_check.ARMS:
        for case_id in field_check.CASES:
            case = copy.deepcopy(templates[(arm, "c1")])
            case["case_id"] = case_id
            doc["cases"].append(case)
    doc["oa06_field"].update({
        "cohort_admission_ref": "synthetic:admission",
        "case_oracle_set_ref": "synthetic:oracles",
        "runtime_qualification_ref": "synthetic:runtimes",
    })
    for arm in field_check.ARMS:
        record = doc["oa06_field"]["arms"][arm]
        record.update({
            "attention_log_ref": f"synthetic:{arm}:log",
            "overnight_absence_evidence_ref": f"synthetic:{arm}:overnight",
            "case_set_ref": f"synthetic:{arm}:case-set",
            "population_denominator": len(field_check.CASES),
        })
        for metric in record["attention"].values():
            metric["evidence_ref"] = f"synthetic:{arm}:metric"
            if "value" in metric:
                metric["value"] = 1.0
            else:
                metric["count"] = 0
        record["cases"] = {}
        for case_id in field_check.CASES:
            record["cases"][case_id] = {
                "current_request": {"outcome": "current", "evidence_ref": f"synthetic:{arm}:{case_id}:list"},
                "overnight_start": {"outcome": "success", "evidence_ref": f"synthetic:{arm}:{case_id}:overnight"},
                "operator_action_evidence_ref": f"synthetic:{arm}:{case_id}:action",
                "independent_oracle_result_ref": f"synthetic:{arm}:{case_id}:oracle",
                "affected_work": [{
                    "work_ref": f"synthetic:{arm}:{case_id}:work",
                    "request_ref": f"synthetic:{arm}:{case_id}:request",
                    "disposition": "resumed",
                    "disposition_evidence_ref": f"synthetic:{arm}:{case_id}:disposition",
                }],
                "negative_checks": {
                    check: {
                        "result": "pass",
                        "oracle_ref": f"synthetic:oracle:{check}",
                        "evidence_ref": f"synthetic:{arm}:{case_id}:{check}",
                    }
                    for check in field_check.NEGATIVE_CHECKS
                },
            }
    return doc


class OA06FieldKitTests(unittest.TestCase):
    def setUp(self):
        self.document = json.loads(COMPANION.read_text())

    def test_candidate_case_slots_are_fixed_and_unadmitted(self):
        expected = {
            "codex-auth", "codex-procedure", "codex-authorization",
            "claude-auth", "claude-procedure", "claude-authorization",
        }
        self.assertEqual(set(self.document["expected_case_ids"]), expected)
        self.assertEqual(self.document["cases"], [])
        self.assertEqual(self.document["comparison"]["thresholds"], [])
        report = om.assess(self.document)
        self.assertEqual(report["state"], "not-preregistered")
        self.assertFalse(report["preregistration_ready"])
        self.assertFalse(report["outcome_improvement_claim_allowed"])
        with self.assertRaisesRegex(field_check.FieldCheckError, "preregistration is not ready"):
            field_check.assess(self.document)

    def test_duplicate_case_slots_are_rejected(self):
        self.document["expected_case_ids"].append("codex-auth")
        with self.assertRaisesRegex(om.OutcomeMeasurementError, "must be unique"):
            om.assess(self.document)

    def test_positive_synthetic_field_evidence_is_ready_but_not_claim_authority(self):
        report = field_check.assess(complete_synthetic_companion())
        self.assertTrue(report["field_evidence_ready"])
        self.assertEqual(report["arms"]["candidate"]["attention"]["operator_minutes"], 1.0)
        self.assertFalse(report["improvement_claim_authorized"])
        self.assertEqual(report["state"], "field-evidence-complete")

    def test_first_list_coverage_counts_cases_and_preserves_unknowns(self):
        doc = complete_synthetic_companion()
        cases = doc["oa06_field"]["arms"]["baseline"]["cases"]
        cases["codex-auth"]["current_request"]["outcome"] = "missing"
        report = field_check.assess(doc)["arms"]
        self.assertEqual(report["baseline"]["current_request_coverage"], {
            "current": 5, "missing": 1, "unknown": 0, "denominator": 6, "rate": 5 / 6,
        })
        self.assertEqual(report["candidate"]["current_request_coverage"]["rate"], 1)
        cases["claude-auth"]["current_request"]["outcome"] = "unknown"
        coverage = field_check.assess(doc)["arms"]["baseline"]["current_request_coverage"]
        self.assertEqual(coverage["unknown"], 1)
        self.assertIsNone(coverage["rate"])

    def test_first_list_observation_requires_outcome_and_evidence(self):
        for value in (None, {}, {"outcome": "current", "evidence_ref": " "},
                      {"outcome": "recovered", "evidence_ref": "late"}):
            doc = complete_synthetic_companion()
            case = doc["oa06_field"]["arms"]["candidate"]["cases"]["claude-auth"]
            case["current_request"] = value
            with self.subTest(value=value), self.assertRaisesRegex(field_check.FieldCheckError, "current_request"):
                field_check.assess(doc)

    def test_missing_negative_evidence_refuses_readiness(self):
        doc = complete_synthetic_companion()
        del doc["oa06_field"]["arms"]["candidate"]["cases"]["claude-auth"]["negative_checks"]["dead_requester"]
        with self.assertRaisesRegex(field_check.FieldCheckError, "every required adversarial"):
            field_check.assess(doc)

    def test_missing_affected_work_disposition_evidence_refuses_readiness(self):
        doc = complete_synthetic_companion()
        doc["oa06_field"]["arms"]["baseline"]["cases"]["codex-auth"]["affected_work"][0]["disposition_evidence_ref"] = None
        with self.assertRaisesRegex(field_check.FieldCheckError, "disposition_evidence_ref"):
            field_check.assess(doc)

    def test_unpaired_or_unregistered_case_id_refuses_readiness(self):
        doc = complete_synthetic_companion()
        doc["cases"][0]["case_id"] = "unregistered"
        with self.assertRaisesRegex(field_check.FieldCheckError, "existing preregistration check failed"):
            field_check.assess(doc)

    def test_unknown_negative_result_refuses_readiness(self):
        doc = complete_synthetic_companion()
        doc["oa06_field"]["arms"]["candidate"]["cases"]["codex-procedure"]["negative_checks"]["stale_target"]["result"] = "unknown"
        with self.assertRaisesRegex(field_check.FieldCheckError, "must pass"):
            field_check.assess(doc)

    def test_baseline_failures_are_reported_but_candidate_must_pass(self):
        doc = complete_synthetic_companion()
        baseline = doc["oa06_field"]["arms"]["baseline"]["cases"]["codex-auth"]
        baseline["overnight_start"]["outcome"] = "unavailable"
        baseline["affected_work"][0]["disposition"] = "blocked"
        baseline["negative_checks"]["dead_requester"]["result"] = "fail"
        report = field_check.assess(doc)
        self.assertTrue(report["field_evidence_ready"])
        self.assertEqual(report["arms"]["baseline"]["overnight_outcomes"]["unavailable"], 1)
        self.assertEqual(report["arms"]["baseline"]["negative_check_results"]["fail"], 1)
        candidate = doc["oa06_field"]["arms"]["candidate"]["cases"]["codex-auth"]
        candidate["overnight_start"]["outcome"] = "unavailable"
        with self.assertRaisesRegex(field_check.FieldCheckError, "must succeed"):
            field_check.assess(doc)

    def test_rejects_missing_dates_wrong_revisions_and_unverified_candidate_work(self):
        for path, value in (
            (("observed_at",), None),
            (("observed_at",), "2020-01-01T00:00:00Z"),
            (("artifact_revision_ref",), "wrong"),
            (("independent_requirements", "status"), "fail"),
            (("independent_requirements", "unknown_required_checks"), ["missing"]),
            (("actual_use", "status"), "not-observed"),
        ):
            doc = complete_synthetic_companion()
            case = next(row for row in doc["cases"] if row["arm_id"] == "candidate")
            target = case if len(path) == 1 else case[path[0]]
            target[path[-1]] = value
            with self.subTest(path=path, value=value), self.assertRaises(field_check.FieldCheckError):
                field_check.assess(doc)

    def test_strict_json_rejects_duplicate_keys_and_nonstandard_numbers(self):
        for raw in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}'):
            with self.subTest(raw=raw), self.assertRaises(field_check.FieldCheckError):
                field_check.load_document(raw)

    def test_unhashable_case_ids_are_refused_without_type_error(self):
        doc = complete_synthetic_companion()
        doc["cases"][0]["case_id"] = []
        with self.assertRaises(field_check.FieldCheckError):
            field_check.assess(doc)

    def test_overflow_minutes_are_refused(self):
        doc = complete_synthetic_companion()
        doc["oa06_field"]["arms"]["candidate"]["attention"]["operator_minutes"]["value"] = float("inf")
        with self.assertRaisesRegex(field_check.FieldCheckError, "finite non-negative"):
            field_check.assess(doc)

    def test_huge_integer_minutes_are_refused_without_overflow(self):
        doc = complete_synthetic_companion()
        doc["oa06_field"]["arms"]["candidate"]["attention"]["operator_minutes"]["value"] = 10 ** 1000
        with self.assertRaisesRegex(field_check.FieldCheckError, "finite non-negative"):
            field_check.assess(doc)

    def test_unhashable_expected_ids_are_refused_without_type_error(self):
        doc = complete_synthetic_companion()
        doc["expected_case_ids"][0] = []
        with self.assertRaisesRegex(field_check.FieldCheckError, "exactly match"):
            field_check.assess(doc)


if __name__ == "__main__":
    unittest.main()
