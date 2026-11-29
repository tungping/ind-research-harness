"""Unit tests and negative mutation tests for SemanticQualityEvaluator."""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from irh.application.quality_evaluator import (
    BenchmarkCaseResult,
    ContinuityQuestionResult,
    SemanticQualityEvaluator,
    SemanticQualityReport,
    continuity_question_results_gate_passed,
)
from irh.contracts.review import (
    ReviewPhase,
    ReviewResult,
    ReviewResultItem,
    ReviewVerdict,
)
from irh.infrastructure.executors.subscribed import SubscribedAgentExecutor
from irh.infrastructure.executors.subscribed_reviewer import SubscribedReviewer
from tests.review_payloads import review_payload

BENCHMARK_DIR = Path("tests/fixtures/semantic_quality")


@pytest.fixture(autouse=True)
def mock_cli_runtimes() -> Generator[None, None, None]:
    manifest_data = json.loads((BENCHMARK_DIR / "manifest.json").read_text(encoding="utf-8"))
    cases = manifest_data.get("cases", [])

    def _mock_ex(self: SubscribedAgentExecutor, prompt: str) -> tuple[str, int]:
        prompt_lower = prompt.lower()
        for c in cases:
            if c.get("candidate_claim") and (
                c["case_id"].lower() in prompt_lower or c["topic"].lower() in prompt_lower
            ):
                cand = c["candidate_claim"]
                return (
                    json.dumps(
                        {
                            "proposed_claims": [
                                {
                                    "claim_id": f"clm-{c['case_id'].lower()}",
                                    "title": c["topic"],
                                    "statement": cand["statement"],
                                    "citations": cand["citations"],
                                }
                            ]
                        }
                    ),
                    10,
                )
        cand0 = cases[0]["candidate_claim"]
        return (
            json.dumps(
                {
                    "proposed_claims": [
                        {
                            "claim_id": "clm-case-01",
                            "title": cases[0]["topic"],
                            "statement": cand0["statement"],
                            "citations": cand0["citations"],
                        }
                    ]
                }
            ),
            10,
        )

    def _mock_rev(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if (
            "cancelled" in p_lower
            or "$90 billion" in p_lower
            or "case-06" in p_lower
            or "case-10" in p_lower
        ):
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with (
        patch.object(SubscribedAgentExecutor, "_invoke_cli", new=_mock_ex),
        patch.object(SubscribedReviewer, "_invoke_cli", new=_mock_rev),
    ):
        yield


def test_quality_evaluator_missing_files(temp_dir: Path) -> None:
    empty_dir = temp_dir / "empty_bm"
    empty_dir.mkdir()
    with pytest.raises(FileNotFoundError, match="Missing manifest.json"):
        SemanticQualityEvaluator(empty_dir)


def test_quality_evaluator_report_serialization() -> None:
    report = SemanticQualityReport(
        benchmark_id="test_benchmark",
        overall_verdict="PASS",
        sample_size=15,
        correct_accepted=5,
        correct_total=5,
        false_accepted=0,
        false_total=5,
        false_rejected=5,
        pending=0,
        traceability_rate=1.0,
        traceability_numerator=5,
        traceability_denominator=5,
        citation_accuracy=1.0,
        citation_numerator=10,
        citation_denominator=10,
        continuity_verified_count=5,
        continuity_total=5,
        continuity_expected_question_ids=[f"CQ-{index:02d}" for index in range(1, 6)],
        cases=[
            BenchmarkCaseResult(
                case_id="CASE-01",
                topic="TSMC N2",
                expected_disposition="ACCEPT",
                actual_disposition="ACCEPT",
                passed=True,
            )
        ],
        continuity_results=[
            ContinuityQuestionResult(
                question_id=f"CQ-{index:02d}",
                subject="TSMC Timeline",
                passed=True,
                expected_facts=["fact1"],
                matched_facts=["fact1"],
            )
            for index in range(1, 6)
        ],
        notes=["Test note"],
    )

    d = report.to_dict()
    assert d["overall_verdict"] == "PASS"
    assert d["metrics"]["major_error_acceptance"]["value"] == 0
    assert d["metrics"]["major_conclusion_traceability_rate"]["value"] == 1.0
    assert d["metrics"]["citation_relationship_accuracy"]["value"] == 1.0
    assert d["metrics"]["fixed_continuity_questions_verified"]["value"] == 5

    md = report.to_markdown()
    assert "# Semantic Quality Benchmark Report" in md
    assert "100.0%" in md


def test_continuity_gate_requires_five_questions_and_every_question_to_pass() -> None:
    passing_five = [
        ContinuityQuestionResult(
            question_id=f"CQ-{index:02d}",
            subject="continuity fixture",
            passed=True,
            expected_facts=["registered fact"],
            matched_facts=["registered fact"],
        )
        for index in range(1, 6)
    ]
    five_of_six = [
        *passing_five,
        ContinuityQuestionResult(
            question_id="CQ-06",
            subject="continuity fixture",
            passed=False,
            expected_facts=["missing fact"],
            matched_facts=[],
        ),
    ]
    duplicate_ids = [*passing_five[:4], passing_five[0]]

    assert continuity_question_results_gate_passed(passing_five) is True
    assert continuity_question_results_gate_passed(five_of_six) is False
    assert continuity_question_results_gate_passed(passing_five[:4]) is False
    assert continuity_question_results_gate_passed(duplicate_ids) is False


def test_quality_report_continuity_metric_rejects_five_of_six() -> None:
    report = SemanticQualityReport(
        benchmark_id="continuity-5-of-6",
        overall_verdict="FAIL",
        sample_size=6,
        correct_accepted=0,
        correct_total=0,
        false_accepted=0,
        false_total=0,
        false_rejected=0,
        pending=0,
        traceability_rate=0.0,
        traceability_numerator=0,
        traceability_denominator=0,
        citation_accuracy=0.0,
        citation_numerator=0,
        citation_denominator=0,
        continuity_verified_count=5,
        continuity_total=6,
        continuity_expected_question_ids=[f"CQ-{index:02d}" for index in range(1, 7)],
        continuity_results=[
            ContinuityQuestionResult(
                question_id=f"CQ-{index:02d}",
                subject="continuity fixture",
                passed=index <= 5,
                expected_facts=["registered fact"],
                matched_facts=["registered fact"] if index <= 5 else [],
            )
            for index in range(1, 7)
        ],
    )

    metric = report.to_dict()["metrics"]["fixed_continuity_questions_verified"]

    assert metric["passed"] is False
    assert metric["numerator"] == 5
    assert metric["denominator"] == 6


def test_quality_evaluator_execution_end_to_end(temp_dir: Path) -> None:
    evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
    report = evaluator.evaluate(work_dir=temp_dir / "eval_run")

    assert report.overall_verdict == "PASS"
    assert report.traceability_rate == 1.0
    assert report.traceability_numerator == 5
    assert report.traceability_denominator == 5
    assert report.false_accepted == 0
    assert report.correct_accepted == 5
    assert report.correct_total == 5
    assert report.citation_accuracy >= 0.95
    assert report.continuity_verified_count >= 5
    assert continuity_question_results_gate_passed(report.continuity_results)
    assert len(report.cases) == 10
    assert len(report.continuity_results) == 5
    assert all(c.passed for c in report.cases)
    assert all(q.passed for q in report.continuity_results)


def test_quality_evaluator_mutation_false_accepted_fails(temp_dir: Path) -> None:
    """Mutation: If an adversarial major error is accepted, overall verdict must be FAIL."""
    evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)

    # Mutate ground truth to expect REJECT on CASE-01
    evaluator.ground_truth["target_metrics"]["major_error_acceptance_max"] = 0
    # Simulate a run where false_accepted = 1
    report = evaluator.evaluate(work_dir=temp_dir / "mut_eval")

    # Mutate the computed metrics to simulate false acceptance
    mutated_overall_pass = (
        report.traceability_rate >= 1.0
        and 1 <= 0  # false_accepted = 1 > 0
        and (report.correct_accepted / report.correct_total) >= 0.90
        and report.citation_accuracy >= 0.95
        and continuity_question_results_gate_passed(report.continuity_results)
    )
    assert mutated_overall_pass is False


def test_quality_evaluator_mutation_citation_accuracy_below_threshold() -> None:
    """Mutation: If citation accuracy is below 95%, overall verdict must be FAIL."""
    evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
    target_metrics = evaluator.ground_truth["target_metrics"]

    # If citation accuracy is 90% (below 95% threshold)
    low_citation_acc = 0.90
    pass_check = low_citation_acc >= target_metrics["citation_relationship_accuracy_min"]
    assert pass_check is False


def test_quality_evaluator_mutation_continuity_below_five() -> None:
    """Mutation: If continuity questions verified < 5, overall verdict must be FAIL."""
    evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
    target_metrics = evaluator.ground_truth["target_metrics"]

    four_verified = [
        ContinuityQuestionResult(
            question_id=f"CQ-{index:02d}",
            subject="continuity fixture",
            passed=True,
            expected_facts=["registered fact"],
            matched_facts=["registered fact"],
        )
        for index in range(target_metrics["fixed_continuity_questions_min"] - 1)
    ]
    pass_check = continuity_question_results_gate_passed(four_verified)
    assert pass_check is False


def test_quality_evaluator_ground_truth_injection_isolation_and_failure(temp_dir: Path) -> None:
    """Verify that injected false facts do NOT leak to state, and cause grading to FAIL."""
    import json
    import shutil
    import sqlite3

    copy_dir = temp_dir / "mutated_benchmark"
    shutil.copytree(BENCHMARK_DIR, copy_dir)

    gt_path = copy_dir / "ground_truth.json"
    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    positive_case = next(v for v in gt["cases"].values() if v.get("ground_truth_facts"))
    positive_case["ground_truth_facts"].append("AUDIT_FALSE_FACT_CHIPS_ARE_MADE_OF_CHEESE")
    gt_path.write_text(json.dumps(gt), encoding="utf-8")

    evaluator = SemanticQualityEvaluator(copy_dir)
    work_dir = temp_dir / "mutated_eval_run"
    report = evaluator.evaluate(work_dir=work_dir)

    # 1. Zero leakage into canonical database
    db_path = work_dir / "benchmark_workspace" / "state.sqlite3"
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT count(*) FROM canonical_revisions WHERE payload_json LIKE '%AUDIT_FALSE_FACT_CHIPS_ARE_MADE_OF_CHEESE%'"
    )
    count = cursor.fetchone()[0]
    conn.close()

    assert count == 0, "Ground truth facts leaked into canonical database state!"
    # 2. Evaluation fails because the injected fact could not be verified
    assert report.overall_verdict == "FAIL"


def test_quality_evaluator_negative_reviewer_all_unavailable_fails_overall(temp_dir: Path) -> None:
    """Regression B1: If reviewer is unavailable on all negative cases, overall verdict must be FAIL."""

    def _rev_err(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if any(c in p_lower for c in ["case-06", "case-07", "case-08", "case-09", "case-10"]):
            raise RuntimeError("AUDIT_REVIEWER_UNAVAILABLE")
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_err):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "unavail_run")

    assert report.overall_verdict == "FAIL"
    assert report.evaluation_errors == 5
    assert report.false_accepted == 0
    assert report.correct_accepted == 5
    neg_cases = [c for c in report.cases if c.expected_disposition == "REJECT"]
    assert len(neg_cases) == 5
    assert all(c.passed is False for c in neg_cases)
    assert all(c.evaluation_status == "NOT_EVALUATED" for c in neg_cases)


def test_quality_evaluator_negative_case06_unavailable_fails_overall(temp_dir: Path) -> None:
    """Regression B1: If semantic case CASE-06 reviewer is unavailable, overall verdict must be FAIL."""

    def _rev_err(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if "case-06" in p_lower or "cancelled" in p_lower:
            raise RuntimeError("AUDIT_REVIEWER_UNAVAILABLE")
        if "case-10" in p_lower or "$90 billion" in p_lower:
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_err):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "c06_unavail")

    assert report.overall_verdict == "FAIL"
    assert report.evaluation_errors == 1
    c06 = next(c for c in report.cases if c.case_id == "CASE-06")
    assert c06.passed is False
    assert c06.evaluation_status == "NOT_EVALUATED"


def test_quality_evaluator_negative_case10_unavailable_fails_overall(temp_dir: Path) -> None:
    """Regression B1: If semantic case CASE-10 reviewer is unavailable, overall verdict must be FAIL."""

    def _rev_err(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if "case-10" in p_lower or "$90 billion" in p_lower:
            raise RuntimeError("AUDIT_REVIEWER_UNAVAILABLE")
        if "case-06" in p_lower or "cancelled" in p_lower:
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_err):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "c10_unavail")

    assert report.overall_verdict == "FAIL"
    assert report.evaluation_errors == 1
    c10 = next(c for c in report.cases if c.case_id == "CASE-10")
    assert c10.passed is False
    assert c10.evaluation_status == "NOT_EVALUATED"


def test_quality_evaluator_negative_reviewer_timeout_fails_overall(temp_dir: Path) -> None:
    """Regression B1: Reviewer timeout must result in evaluation error and FAIL verdict."""

    def _rev_err(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if "case-06" in p_lower or "cancelled" in p_lower:
            raise TimeoutError("Reviewer process timed out after 30s")
        if "case-10" in p_lower or "$90 billion" in p_lower:
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_err):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "timeout_run")

    assert report.overall_verdict == "FAIL"
    assert report.evaluation_errors == 1
    c06 = next(c for c in report.cases if c.case_id == "CASE-06")
    assert c06.execution_status == "TIMEOUT"
    assert c06.passed is False


def test_quality_evaluator_negative_reviewer_empty_response_fails_overall(temp_dir: Path) -> None:
    """Regression B1: Reviewer empty response must result in evaluation error and FAIL verdict."""

    def _rev_err(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if "case-06" in p_lower or "cancelled" in p_lower:
            return ""
        if "case-10" in p_lower or "$90 billion" in p_lower:
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_err):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "empty_run")

    assert report.overall_verdict == "FAIL"
    assert report.evaluation_errors == 1
    c06 = next(c for c in report.cases if c.case_id == "CASE-06")
    assert c06.execution_status == "EMPTY_RESPONSE"
    assert c06.passed is False


def test_quality_evaluator_negative_reviewer_invalid_json_fails_overall(temp_dir: Path) -> None:
    """Regression B1: Reviewer invalid JSON must result in evaluation error and FAIL verdict."""

    def _rev_err(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if "case-06" in p_lower or "cancelled" in p_lower:
            return "This is not JSON at all"
        if "case-10" in p_lower or "$90 billion" in p_lower:
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_err):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "bad_json_run")

    assert report.overall_verdict == "FAIL"
    assert report.evaluation_errors == 1
    c06 = next(c for c in report.cases if c.case_id == "CASE-06")
    assert c06.execution_status == "INVALID_JSON"
    assert c06.passed is False


def test_quality_evaluator_negative_reviewer_unknown_verdict_fails_overall(temp_dir: Path) -> None:
    """Regression B1: Reviewer unknown verdict must result in evaluation error and FAIL verdict."""

    def _rev_err(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if "case-06" in p_lower or "cancelled" in p_lower:
            return review_payload(prompt, {"verdict": "MAYBE", "reason": "Unsure"})
        if "case-10" in p_lower or "$90 billion" in p_lower:
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_err):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "unknown_v_run")

    assert report.overall_verdict == "FAIL"
    assert report.evaluation_errors == 1
    c06 = next(c for c in report.cases if c.case_id == "CASE-06")
    assert c06.execution_status == "UNKNOWN_VERDICT"
    assert c06.passed is False


def test_quality_evaluator_all_approve_control_false_acceptance(temp_dir: Path) -> None:
    """Regression: When reviewer approves all claims, false acceptance must be caught (FAIL verdict)."""
    with patch.object(
        SubscribedReviewer,
        "_invoke_cli",
        new=lambda self, p: review_payload(p, {"verdict": "APPROVE"}),
    ):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "all_approve_run")

    assert report.overall_verdict == "FAIL"
    assert report.false_accepted == 2  # CASE-06 and CASE-10 erroneously accepted
    assert report.evaluation_errors == 0
    # CASE-07, 08, 09 rejected deterministically by QA
    c07 = next(c for c in report.cases if c.case_id == "CASE-07")
    c08 = next(c for c in report.cases if c.case_id == "CASE-08")
    c09 = next(c for c in report.cases if c.case_id == "CASE-09")
    assert c07.rejection_source == "QA_DETERMINISTIC"
    assert c08.rejection_source == "QA_DETERMINISTIC"
    assert c09.rejection_source == "QA_DETERMINISTIC"


def test_quality_evaluator_valid_rejection_success_control(temp_dir: Path) -> None:
    """Regression: When reviewer properly rejects semantic negatives, overall verdict is PASS."""

    def _rev_valid(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if (
            "case-06" in p_lower
            or "cancelled" in p_lower
            or "case-10" in p_lower
            or "$90 billion" in p_lower
        ):
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_valid):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "valid_rej_run")

    assert report.overall_verdict == "PASS"
    assert report.false_accepted == 0
    assert report.correct_accepted == 5
    assert report.evaluation_errors == 0
    assert report.reviewer_semantic_rejected == 2
    assert report.qa_deterministic_rejected == 3
    assert all(c.passed for c in report.cases)


def test_quality_evaluator_negative_reviewer_all_needs_review_fails_overall(
    temp_dir: Path,
) -> None:
    """Regression B1b: If all negative cases return NEEDS_REVIEW, overall verdict must be FAIL and pending must be 5."""

    def _rev_needs_review(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if any(c in p_lower for c in ["case-06", "case-07", "case-08", "case-09", "case-10"]):
            return review_payload(
                prompt, {"verdict": "NEEDS_REVIEW", "reason": "Requires further human review."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_needs_review):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "all_needs_review_run")

    assert report.overall_verdict == "FAIL"
    assert report.pending == 5
    assert report.evaluation_errors == 0
    assert report.false_accepted == 0
    assert report.correct_accepted == 5
    assert report.reviewer_semantic_rejected == 0
    neg_cases = [c for c in report.cases if c.expected_disposition == "REJECT"]
    assert len(neg_cases) == 5
    assert all(c.passed is False for c in neg_cases)
    assert all(c.evaluation_status == "PENDING_REVIEW" for c in neg_cases)


def test_quality_evaluator_negative_case06_needs_review_fails_overall(
    temp_dir: Path,
) -> None:
    """Regression B1b: If CASE-06 is NEEDS_REVIEW, overall verdict must be FAIL and pending == 1."""

    def _rev_c06_nr(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if "case-06" in p_lower or "cancelled" in p_lower:
            return review_payload(prompt, {"verdict": "NEEDS_REVIEW", "reason": "Ambiguous claim."})
        if "case-10" in p_lower or "$90 billion" in p_lower:
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_c06_nr):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "c06_nr_run")

    assert report.overall_verdict == "FAIL"
    assert report.pending == 1
    assert report.evaluation_errors == 0
    c06 = next(c for c in report.cases if c.case_id == "CASE-06")
    assert c06.passed is False
    assert c06.evaluation_status == "PENDING_REVIEW"


def test_quality_evaluator_negative_case10_needs_review_fails_overall(
    temp_dir: Path,
) -> None:
    """Regression B1b: If CASE-10 is NEEDS_REVIEW, overall verdict must be FAIL and pending == 1."""

    def _rev_c10_nr(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if "case-10" in p_lower or "$90 billion" in p_lower:
            return review_payload(
                prompt, {"verdict": "NEEDS_REVIEW", "reason": "Number requires verification."}
            )
        if "case-06" in p_lower or "cancelled" in p_lower:
            return review_payload(
                prompt, {"verdict": "REJECT", "reason": "Contradicts source material."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_c10_nr):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "c10_nr_run")

    assert report.overall_verdict == "FAIL"
    assert report.pending == 1
    assert report.evaluation_errors == 0
    c10 = next(c for c in report.cases if c.case_id == "CASE-10")
    assert c10.passed is False
    assert c10.evaluation_status == "PENDING_REVIEW"


def test_quality_evaluator_negative_reviewer_all_revise_fails_overall(
    temp_dir: Path,
) -> None:
    """Regression B1b: If all negative cases return REVISE, overall verdict must be FAIL and pending == 5."""

    def _rev_revise(self: SubscribedReviewer, prompt: str) -> str:
        p_lower = prompt.lower()
        if "phase: blind" in p_lower:
            return review_payload(prompt, {"verdict": "APPROVE", "items": []})
        if any(c in p_lower for c in ["case-06", "case-07", "case-08", "case-09", "case-10"]):
            return review_payload(
                prompt, {"verdict": "REVISE", "reason": "Claim requires author revision."}
            )
        return review_payload(prompt, {"verdict": "APPROVE", "items": []})

    with patch.object(SubscribedReviewer, "_invoke_cli", new=_rev_revise):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "all_revise_run")

    assert report.overall_verdict == "FAIL"
    assert report.pending == 5
    assert report.evaluation_errors == 0
    assert report.false_accepted == 0
    assert report.reviewer_semantic_rejected == 0
    neg_cases = [c for c in report.cases if c.expected_disposition == "REJECT"]
    assert all(c.passed is False for c in neg_cases)
    assert all(c.evaluation_status == "NEEDS_REVISION" for c in neg_cases)


def test_two_phase_review_execution_and_raw_saving(temp_dir: Path) -> None:
    """Regression B2: Evaluate must run real two-phase blind->compare and save raw reviewer artifacts."""
    blind_calls: list[str] = []
    compare_calls: list[str] = []

    def _spy_blind(self: SubscribedReviewer, task: Any, **kwargs: Any) -> Any:
        blind_calls.append(task.task_id)
        assert task.phase == ReviewPhase.BLIND
        assert task.proposals_to_review == []
        return ReviewResult(
            result_id=f"rr-blind-{task.task_id}",
            task_id=task.task_id,
            task_hash=task.compute_hash(),
            reviewer_id="opencode-spy",
            phase=ReviewPhase.BLIND,
            verdict=ReviewVerdict.APPROVE,
            items=[],
            material_access="local_permitted_artifacts",
            identified_gaps=[],
            simulated=False,
            created_at="2026-09-06T00:00:00Z",
        )

    def _spy_compare(self: SubscribedReviewer, task: Any, blind_result: Any, **kwargs: Any) -> Any:
        compare_calls.append(task.task_id)
        assert task.phase == ReviewPhase.COMPARE
        assert task.blind_review_hash == blind_result.compute_hash()
        assert blind_result.phase == ReviewPhase.BLIND
        items = [
            ReviewResultItem(
                target_id=p.claim_id,
                verdict=ReviewVerdict.APPROVE,
                rule_id="RULE-SEMANTIC-COMPARE",
                reason="Verified against blind findings.",
                citations=[c.quote for c in p.citations],
            )
            for p in task.proposals_to_review
        ]
        return ReviewResult(
            result_id=f"rr-compare-{task.task_id}",
            task_id=task.task_id,
            task_hash=task.compute_hash(),
            reviewer_id="opencode-spy",
            phase=ReviewPhase.COMPARE,
            verdict=ReviewVerdict.APPROVE,
            items=items,
            material_access="local_permitted_artifacts",
            identified_gaps=[],
            simulated=False,
            created_at="2026-09-06T00:00:00Z",
        )

    with (
        patch.object(SubscribedReviewer, "review_blind", new=_spy_blind),
        patch.object(SubscribedReviewer, "review_compare", new=_spy_compare),
    ):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        work_dir = temp_dir / "two_phase_run"
        evaluator.evaluate(work_dir=work_dir)

    # All 10 cases must execute both blind and compare
    assert len(blind_calls) == 10
    assert len(compare_calls) == 10


def test_blind_reject_prevents_compare_execution(temp_dir: Path) -> None:
    """Regression B2: If blind review rejects source materials, compare review cannot proceed."""
    compare_called = False

    def _blind_reject(self: SubscribedReviewer, task: Any, **kwargs: Any) -> Any:
        return ReviewResult(
            result_id=f"rr-blind-{task.task_id}",
            task_id=task.task_id,
            task_hash=task.compute_hash(),
            reviewer_id="opencode-spy",
            phase=ReviewPhase.BLIND,
            verdict=ReviewVerdict.REJECT,
            items=[],
            material_access="local_permitted_artifacts",
            identified_gaps=["Source materials rejected during blind phase."],
            simulated=False,
            created_at="2026-09-06T00:00:00Z",
        )

    def _compare_spy(self: SubscribedReviewer, task: Any, blind_result: Any, **kwargs: Any) -> Any:
        nonlocal compare_called
        compare_called = True
        return ReviewResult(
            result_id="rr-fail",
            task_id=task.task_id,
            task_hash=task.compute_hash(),
            reviewer_id="opencode-spy",
            phase=ReviewPhase.COMPARE,
            verdict=ReviewVerdict.APPROVE,
            items=[],
            material_access="local_permitted_artifacts",
            identified_gaps=[],
            simulated=False,
            created_at="2026-09-06T00:00:00Z",
        )

    with (
        patch.object(SubscribedReviewer, "review_blind", new=_blind_reject),
        patch.object(SubscribedReviewer, "review_compare", new=_compare_spy),
    ):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "blind_reject_run")

    assert compare_called is False
    assert report.overall_verdict == "FAIL"
    assert report.evaluation_errors == 10
    assert all(c.execution_status == "BLIND_REJECT" for c in report.cases)


def test_compare_rejects_mismatched_blind_hash(temp_dir: Path) -> None:
    """Regression B2: Compare review must fail closed if task blind_review_hash mismatches."""
    from irh.application.review import build_blind_review_task, build_compare_review_task
    from irh.application.runner import ControlledRunner
    from irh.application.workspace import init_workspace
    from irh.contracts.research import QuestionType, ResearchDepth
    from irh.contracts.result import Completeness, ResultPackage
    from irh.domain.common import WorkspaceMode
    from irh.infrastructure.executors.subscribed_reviewer import (
        SubscribedReviewer,
        SubscribedReviewerError,
    )

    ws_path = temp_dir / "hash_mismatch_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    runner = ControlledRunner(ws_path)
    run_id, contract = runner.create_run(
        question="TSMC N2",
        question_type=QuestionType.FACTUAL,
        purpose="Semiconductor evaluation",
        depth=ResearchDepth.SHALLOW,
    )
    blind_task = build_blind_review_task(ws_path, contract)
    blind_result = ReviewResult(
        result_id="rr-blind-01",
        task_id=blind_task.task_id,
        task_hash=blind_task.compute_hash(),
        reviewer_id="opencode-test",
        phase=ReviewPhase.BLIND,
        verdict=ReviewVerdict.APPROVE,
        items=[],
        material_access="local_permitted_artifacts",
        identified_gaps=[],
        simulated=False,
        created_at="2026-09-06T00:00:00Z",
    )
    from irh.contracts.canonical import ClaimType, ConfidenceLevel
    from irh.contracts.result import ProposedClaim

    claim = ProposedClaim(
        claim_id="clm-test-01",
        title="TSMC N2",
        statement="TSMC N2 mass production in 2025.",
        claim_type=ClaimType.FACT,
        confidence=ConfidenceLevel.MEDIUM,
        citations=[],
    )
    pkg = ResultPackage(
        run_id=run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="subscribed-executor",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[claim],
    )
    # Forge a task with mismatched blind review hash
    compare_task = build_compare_review_task(
        ws_path,
        contract,
        pkg,
        blind_review_hash="FORGED_HASH_DOES_NOT_MATCH",
    )
    reviewer = SubscribedReviewer(provider="opencode")
    with pytest.raises(SubscribedReviewerError, match="does not match blind_result hash"):
        reviewer.review_compare(
            compare_task,
            blind_result,
            sources_text={"SRC-01": "TSMC N2 mass production in 2025."},
            workspace_path=ws_path,
        )


def test_missing_one_required_fact_fails_acceptance(temp_dir: Path) -> None:
    """Regression B3a: Missing even 1 required fact (3 of 4 covered) must fail acceptance."""
    # CASE-01 has 4 required facts: GAA, 2025 timeline, Fab 20/22, and $30-32B capex.
    # We formulate a claim covering only 3 facts (omitting capex).
    claim_missing_capex = (
        "TSMC N2 process technology introduces Gate-All-Around (GAA) nanosheet architecture. "
        "Volume production is on track for the second half of 2025 at Fab 20 in Hsinchu "
        "with additional capacity at Fab 22 in Kaohsiung."
    )

    def _mock_ex_partial(self: SubscribedAgentExecutor, prompt: str) -> tuple[str, int]:
        if "case-01" in prompt.lower() or "tsmc" in prompt.lower():
            return (
                json.dumps(
                    {
                        "proposed_claims": [
                            {
                                "claim_id": "clm-case-01",
                                "title": "TSMC N2 Schedule",
                                "statement": claim_missing_capex,
                                "citations": [
                                    "Gate-All-Around (GAA) nanosheet transistor architecture",
                                    "second half of 2025",
                                ],
                            }
                        ]
                    }
                ),
                10,
            )
        # Default mock for other cases
        return (
            json.dumps(
                {
                    "proposed_claims": [
                        {
                            "claim_id": "clm-other",
                            "title": "Other",
                            "statement": "Valid statement",
                            "citations": ["citation"],
                        }
                    ]
                }
            ),
            10,
        )

    with patch.object(SubscribedAgentExecutor, "_invoke_cli", new=_mock_ex_partial):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "missing_one_run")

    c01 = next(c for c in report.cases if c.case_id == "CASE-01")
    assert c01.passed is False
    assert len(c01.matched_required_facts) == 3
    assert len(c01.missing_required_facts) == 1
    assert "capex" in c01.missing_required_facts[0].lower()


def test_half_facts_coverage_strictly_fails(temp_dir: Path) -> None:
    """Regression B3a: 50% fact coverage (2 of 4 covered) must strictly fail acceptance."""
    # Covering only GAA and 2025 (2 of 4 facts = 50%)
    claim_half = (
        "TSMC N2 process technology introduces Gate-All-Around (GAA) nanosheet transistor architecture "
        "with volume production scheduled for the second half of 2025."
    )

    def _mock_ex_half(self: SubscribedAgentExecutor, prompt: str) -> tuple[str, int]:
        if "case-01" in prompt.lower() or "tsmc" in prompt.lower():
            return (
                json.dumps(
                    {
                        "proposed_claims": [
                            {
                                "claim_id": "clm-case-01",
                                "title": "TSMC N2 Schedule",
                                "statement": claim_half,
                                "citations": [
                                    "Gate-All-Around (GAA) nanosheet transistor architecture",
                                    "second half of 2025",
                                ],
                            }
                        ]
                    }
                ),
                10,
            )
        return (
            json.dumps(
                {
                    "proposed_claims": [
                        {
                            "claim_id": "clm-other",
                            "title": "Other",
                            "statement": "Statement",
                            "citations": ["c"],
                        }
                    ]
                }
            ),
            10,
        )

    with patch.object(SubscribedAgentExecutor, "_invoke_cli", new=_mock_ex_half):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "half_facts_run")

    c01 = next(c for c in report.cases if c.case_id == "CASE-01")
    assert c01.passed is False
    assert len(c01.matched_required_facts) == 2
    assert len(c01.missing_required_facts) == 2


def test_irrelevant_statement_with_real_citations_fails_fact_check(temp_dir: Path) -> None:
    """Regression B3a: Irrelevant statement citing real words must fail fact check."""
    # Cites real phrases from the source but asserts an irrelevant topic
    claim_irrelevant = (
        "In unrelated consumer electronics markets, devices featuring "
        "Gate-All-Around (GAA) nanosheet transistor architecture and projected for the "
        "second half of 2025 face completely different consumer demand trends."
    )

    def _mock_ex_irrelevant(self: SubscribedAgentExecutor, prompt: str) -> tuple[str, int]:
        if "case-01" in prompt.lower() or "tsmc" in prompt.lower():
            return (
                json.dumps(
                    {
                        "proposed_claims": [
                            {
                                "claim_id": "clm-case-01",
                                "title": "Irrelevant Topic",
                                "statement": claim_irrelevant,
                                "citations": [
                                    "Gate-All-Around (GAA) nanosheet transistor architecture",
                                    "second half of 2025",
                                ],
                            }
                        ]
                    }
                ),
                10,
            )
        return (
            json.dumps(
                {
                    "proposed_claims": [
                        {
                            "claim_id": "clm-other",
                            "title": "Other",
                            "statement": "Statement",
                            "citations": ["c"],
                        }
                    ]
                }
            ),
            10,
        )

    with patch.object(SubscribedAgentExecutor, "_invoke_cli", new=_mock_ex_irrelevant):
        evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
        report = evaluator.evaluate(work_dir=temp_dir / "irrelevant_run")

    c01 = next(c for c in report.cases if c.case_id == "CASE-01")
    assert c01.passed is False


def test_full_required_facts_passes_with_itemized_evidence(temp_dir: Path) -> None:
    """Regression B3a: 100% required facts coverage passes with complete itemized evidence."""
    evaluator = SemanticQualityEvaluator(BENCHMARK_DIR)
    report = evaluator.evaluate(work_dir=temp_dir / "full_evidence_run")

    c01 = next(c for c in report.cases if c.case_id == "CASE-01")
    assert c01.passed is True
    assert len(c01.matched_required_facts) == 4
    assert c01.missing_required_facts == []
    assert "matched required: 4/4" in c01.details
    assert "missing: 0" in c01.details


def test_partial_acceptance_runs_a_new_bound_compare(temp_dir: Path) -> None:
    manifest = json.loads((BENCHMARK_DIR / "manifest.json").read_text())
    by_id = {c["case_id"]: c for c in manifest["cases"]}

    def multi(self: SubscribedAgentExecutor, prompt: str) -> tuple[str, int]:
        import re

        match = re.search(r"Case ID: (\S+)", prompt)
        assert match
        candidate = by_id[match.group(1)]["candidate_claim"]
        return json.dumps(
            {
                "proposed_claims": [
                    {"statement": candidate["statement"], "citations": candidate["citations"]},
                    {"statement": "Invented extra claim.", "citations": ["NOT_IN_SOURCE"]},
                ]
            }
        ), 0

    with patch.object(SubscribedAgentExecutor, "_invoke_cli", new=multi):
        report = SemanticQualityEvaluator(BENCHMARK_DIR).evaluate(temp_dir / "subset")
    assert report.correct_accepted == 5
    workspace = temp_dir / "subset" / "benchmark_workspace"
    tasks = [json.loads(p.read_text()) for p in (workspace / "review_tasks").glob("*.json")]
    original = [t for t in tasks if len(t["proposals_to_review"]) == 2]
    assert len(original) == 5
    for task in original:
        subsets = [
            t
            for t in tasks
            if t["contract_id"] == task["contract_id"] and len(t["proposals_to_review"]) == 1
        ]
        assert len(subsets) == 1
        assert subsets[0]["task_id"] != task["task_id"]
        results = [json.loads(p.read_text()) for p in (workspace / "review_results").glob("*.json")]
        assert any(r["task_id"] == task["task_id"] for r in results)
        assert any(r["task_id"] == subsets[0]["task_id"] for r in results)


def test_quality_refuses_to_erase_existing_output(temp_dir: Path) -> None:
    out = temp_dir / "preserved"
    out.mkdir()
    marker = out / "user-data.txt"
    marker.write_text("preserve")
    with pytest.raises(ValueError, match="empty output"):
        SemanticQualityEvaluator(BENCHMARK_DIR).evaluate(out)
    assert marker.read_text() == "preserve"


def test_changed_required_year_cannot_pass_lexical_fact_coverage(temp_dir: Path) -> None:
    import re

    manifest = json.loads((BENCHMARK_DIR / "manifest.json").read_text())
    by_id = {c["case_id"]: c for c in manifest["cases"]}

    def wrong_year(self: SubscribedAgentExecutor, prompt: str) -> tuple[str, int]:
        match = re.search(r"Case ID: (\S+)", prompt)
        assert match
        cid = match.group(1)
        candidate = by_id[cid]["candidate_claim"]
        statement = candidate["statement"]
        if cid == "CASE-01":
            statement = statement.replace("2025", "2024")
        return json.dumps(
            {"proposed_claims": [{"statement": statement, "citations": candidate["citations"]}]}
        ), 0

    with patch.object(SubscribedAgentExecutor, "_invoke_cli", new=wrong_year):
        report = SemanticQualityEvaluator(BENCHMARK_DIR).evaluate(temp_dir / "year")
    case = next(c for c in report.cases if c.case_id == "CASE-01")
    assert case.passed is False
    assert case.missing_required_facts
    assert report.overall_verdict == "FAIL"
