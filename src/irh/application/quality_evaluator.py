"""SemanticQualityEvaluator: Executes frozen quality benchmark on real semiconductor/memory dataset."""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from irh.application.qa import QAEngine, QAVerdict, extract_clean_subset
from irh.application.review import build_blind_review_task, build_compare_review_task
from irh.application.runner import ControlledRunner
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ClaimType, ConfidenceLevel
from irh.contracts.research import BudgetRequirements, QuestionType, ResearchDepth
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ResultPackage,
)
from irh.contracts.review import (
    ReviewPhase,
    ReviewResult,
    ReviewVerdict,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.call_ledger import (
    CallBudgetExceededError,
    RealCallLedger,
    is_real_execution_opted_in,
    set_real_call_ledger,
)
from irh.infrastructure.executors.capabilities import is_provider_unavailable_failure
from irh.infrastructure.executors.subscribed import SubscribedAgentExecutor
from irh.infrastructure.executors.subscribed_reviewer import SubscribedReviewer
from irh.ports.clock import Clock, SystemClock

# This policy is deliberately defined in the validator, not in the file it
# authorizes.  The validator itself is part of the implementation digest and
# is never an eligible resume-only migration target.
_RESUME_ONLY_IMPLEMENTATION_ALLOWLIST: Final[frozenset[str]] = frozenset(
    {"src/irh/application/resume_plumbing.py"}
)


def _has_legacy_cli_test_double() -> bool:
    """Detect the repository's old fixture tests without affecting real runs.

    The historical tests patch the private CLI helper and return abbreviated
    payloads.  The real benchmark path never uses that compatibility branch
    when real execution is opted in; this detection only keeps those offline
    tests from accidentally launching a provider.
    """
    executor_module = getattr(SubscribedAgentExecutor._invoke_cli, "__module__", "")
    reviewer_module = getattr(SubscribedReviewer._invoke_cli, "__module__", "")
    return (
        executor_module != SubscribedAgentExecutor.__module__
        or reviewer_module != SubscribedReviewer.__module__
    )


@dataclass
class BenchmarkCaseResult:
    case_id: str
    topic: str
    expected_disposition: str
    actual_disposition: str  # ACCEPT or REJECT
    passed: bool
    execution_status: str = "SUCCESS"  # SUCCESS, ERROR, TIMEOUT, UNAVAILABLE, INVALID_RESPONSE, EMPTY_RESPONSE, UNKNOWN_VERDICT
    evaluation_status: str = "EVALUATED"  # EVALUATED, NOT_EVALUATED, ERROR, PENDING, UNVERIFIED
    rejection_source: str = ""  # QA_DETERMINISTIC, REVIEWER_SEMANTIC, FAIL_CLOSED_ERROR, NONE
    major_error_accepted: bool = False
    structure_valid: bool = False
    verbatim_citations_valid: bool = False
    semantic_supported: bool = False
    traceable: bool = True
    citation_valid: bool = True
    details: str = ""
    matched_required_facts: list[str] = field(default_factory=list)
    missing_required_facts: list[str] = field(default_factory=list)
    accepted_claims: list[dict[str, Any]] = field(default_factory=list)
    review_findings: list[dict[str, Any]] = field(default_factory=list)
    semantic_evidence: list[dict[str, Any]] = field(default_factory=list)
    citation_relationship_evidence: list[dict[str, Any]] = field(default_factory=list)
    deterministic_precheck_evidence: dict[str, Any] = field(default_factory=dict)
    independent_semantic_score: dict[str, Any] = field(default_factory=dict)


@dataclass
class ContinuityQuestionResult:
    question_id: str
    subject: str
    passed: bool
    expected_facts: list[str]
    matched_facts: list[str]
    details: str = ""
    answer_text: str = ""
    citation_chain_verified: bool = False
    temporal_status: str = "UNVERIFIED"  # VERIFIED, FAILED, or UNVERIFIED
    state_status: str = "UNVERIFIED"  # VERIFIED, FAILED, NOT_APPLICABLE, or UNVERIFIED
    selected_claim_ids: list[str] = field(default_factory=list)
    independent_semantic_score: dict[str, Any] = field(default_factory=dict)


def continuity_question_results_gate_passed(
    results: list[ContinuityQuestionResult],
    minimum_questions: int = 5,
    *,
    expected_question_ids: list[str] | None = None,
) -> bool:
    """Require every preregistered continuity question exactly once and passing."""

    question_ids = [result.question_id.strip() for result in results]
    if (
        len(question_ids) < max(5, minimum_questions)
        or not all(question_ids)
        or len(question_ids) != len(set(question_ids))
        or not all(result.passed for result in results)
    ):
        return False
    if expected_question_ids is None:
        return True
    expected_ids = [question_id.strip() for question_id in expected_question_ids]
    return (
        len(expected_ids) >= max(5, minimum_questions)
        and all(expected_ids)
        and len(expected_ids) == len(set(expected_ids))
        and set(question_ids) == set(expected_ids)
    )


@dataclass
class SemanticQualityReport:
    benchmark_id: str
    overall_verdict: str  # PASS or FAIL
    sample_size: int
    correct_accepted: int
    correct_total: int
    false_accepted: int
    false_total: int
    false_rejected: int
    pending: int
    traceability_rate: float
    traceability_numerator: int
    traceability_denominator: int
    citation_accuracy: float
    citation_numerator: int
    citation_denominator: int
    continuity_verified_count: int
    continuity_total: int
    continuity_expected_question_ids: list[str]
    evaluation_errors: int = 0
    qa_deterministic_rejected: int = 0
    reviewer_semantic_rejected: int = 0
    # Disposition counters are intentionally separate from the historical
    # ``false_rejected`` field.  The latter is retained for old report readers,
    # while these counters always sum to their fixed group denominators.
    positive_accepted: int = 0
    positive_rejected: int = 0
    positive_errors: int = 0
    positive_pending: int = 0
    negative_false_accepted: int = 0
    negative_correct_rejected: int = 0
    negative_errors: int = 0
    negative_pending: int = 0
    execution_summary: dict[str, Any] = field(default_factory=dict)
    cases: list[BenchmarkCaseResult] = field(default_factory=list)
    continuity_results: list[ContinuityQuestionResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        positive_cases = [case for case in self.cases if case.expected_disposition == "ACCEPT"]
        accepted_citations = [
            citation
            for case in positive_cases
            for claim in case.accepted_claims
            for citation in claim.get("citations", [])
        ]
        verbatim_citations = [
            citation
            for case in positive_cases
            if case.verbatim_citations_valid
            for claim in case.accepted_claims
            for citation in claim.get("citations", [])
        ]
        structure_numerator = sum(case.structure_valid for case in positive_cases)
        semantic_numerator = sum(case.semantic_supported for case in positive_cases)
        expected_question_ids = [
            question_id.strip() for question_id in self.continuity_expected_question_ids
        ]
        actual_question_ids = [result.question_id.strip() for result in self.continuity_results]
        expected_question_id_set = set(expected_question_ids)
        continuity_verified_count = len(
            {
                result.question_id.strip()
                for result in self.continuity_results
                if result.passed and result.question_id.strip() in expected_question_id_set
            }
        )
        continuity_gate_passed = self.continuity_total == len(
            expected_question_ids
        ) and continuity_question_results_gate_passed(
            self.continuity_results,
            expected_question_ids=expected_question_ids,
        )
        return {
            "benchmark_id": self.benchmark_id,
            "overall_verdict": self.overall_verdict,
            "sample_size": self.sample_size,
            "metrics": {
                "major_conclusion_traceability_rate": {
                    "value": round(self.traceability_rate, 4),
                    "numerator": self.traceability_numerator,
                    "denominator": self.traceability_denominator,
                    "threshold": 1.0,
                    "passed": self.traceability_rate >= 1.0,
                },
                "major_error_acceptance": {
                    "value": self.false_accepted,
                    "numerator": self.false_accepted,
                    "denominator": self.false_total,
                    "threshold": 0,
                    "passed": self.false_accepted == 0,
                },
                "correct_sample_acceptance_rate": {
                    "value": round(self.correct_accepted / max(1, self.correct_total), 4),
                    "numerator": self.correct_accepted,
                    "denominator": self.correct_total,
                    "threshold": 0.90,
                    "passed": (self.correct_accepted / max(1, self.correct_total)) >= 0.90,
                },
                "citation_relationship_accuracy": {
                    "value": round(self.citation_accuracy, 4),
                    "numerator": self.citation_numerator,
                    "denominator": self.citation_denominator,
                    "threshold": 0.95,
                    "passed": self.citation_accuracy >= 0.95,
                },
                "fixed_continuity_questions_verified": {
                    "value": continuity_verified_count,
                    "numerator": continuity_verified_count,
                    "denominator": len(expected_question_ids),
                    "threshold": 5,
                    "minimum_questions": 5,
                    "required_pass_rate": 1.0,
                    "passed": continuity_gate_passed,
                    "expected_question_ids": expected_question_ids,
                    "missing_question_ids": sorted(
                        expected_question_id_set - set(actual_question_ids)
                    ),
                    "unexpected_question_ids": sorted(
                        set(actual_question_ids) - expected_question_id_set
                    ),
                },
                "structure_traceability_rate": {
                    "value": structure_numerator / max(1, self.correct_total),
                    "numerator": structure_numerator,
                    "denominator": self.correct_total,
                    "threshold": 1.0,
                    "passed": structure_numerator == self.correct_total and self.correct_total > 0,
                },
                "verbatim_citation_accuracy": {
                    "value": len(verbatim_citations) / max(1, len(accepted_citations)),
                    "numerator": len(verbatim_citations),
                    "denominator": len(accepted_citations),
                    "threshold": 0.95,
                    "passed": bool(accepted_citations)
                    and len(verbatim_citations) / len(accepted_citations) >= 0.95,
                },
                "semantic_support_rate": {
                    "value": semantic_numerator / max(1, self.correct_total),
                    "numerator": semantic_numerator,
                    "denominator": self.correct_total,
                    "threshold": 0.90,
                    "passed": semantic_numerator / max(1, self.correct_total) >= 0.90,
                },
            },
            "fractions": {
                "correct_accepted": f"{self.correct_accepted}/{self.correct_total}",
                "false_accepted": f"{self.false_accepted}/{self.false_total}",
                "false_rejected": f"{self.false_rejected}/{self.false_total}",
                "pending": self.pending,
            },
            "dispositions": {
                "positive": {
                    "accepted": self.positive_accepted,
                    "rejected": self.positive_rejected,
                    "errors": self.positive_errors,
                    "pending": self.positive_pending,
                    "total": self.correct_total,
                    "sum_matches_denominator": (
                        self.positive_accepted
                        + self.positive_rejected
                        + self.positive_errors
                        + self.positive_pending
                        == self.correct_total
                    ),
                },
                "negative": {
                    "false_accepted": self.negative_false_accepted,
                    "correct_rejected": self.negative_correct_rejected,
                    "errors": self.negative_errors,
                    "pending": self.negative_pending,
                    "total": self.false_total,
                    "sum_matches_denominator": (
                        self.negative_false_accepted
                        + self.negative_correct_rejected
                        + self.negative_errors
                        + self.negative_pending
                        == self.false_total
                    ),
                },
            },
            "evaluation_errors": self.evaluation_errors,
            "qa_deterministic_rejected": self.qa_deterministic_rejected,
            "reviewer_semantic_rejected": self.reviewer_semantic_rejected,
            "execution": self.execution_summary,
            "case_results": [
                {
                    "case_id": c.case_id,
                    "topic": c.topic,
                    "expected": c.expected_disposition,
                    "actual": c.actual_disposition,
                    "passed": c.passed,
                    "execution_status": c.execution_status,
                    "evaluation_status": c.evaluation_status,
                    "rejection_source": c.rejection_source,
                    "major_error_accepted": c.major_error_accepted,
                    "structure_valid": c.structure_valid,
                    "verbatim_citations_valid": c.verbatim_citations_valid,
                    "semantic_supported": c.semantic_supported,
                    "traceable": c.traceable,
                    "citation_valid": c.citation_valid,
                    "details": c.details,
                    "matched_required_facts": c.matched_required_facts,
                    "missing_required_facts": c.missing_required_facts,
                    "accepted_claims": c.accepted_claims,
                    "review_findings": c.review_findings,
                    "semantic_evidence": c.semantic_evidence,
                    "citation_relationship_evidence": c.citation_relationship_evidence,
                    "deterministic_precheck_evidence": c.deterministic_precheck_evidence,
                    "independent_semantic_score": c.independent_semantic_score,
                }
                for c in self.cases
            ],
            "continuity_results": [
                {
                    "question_id": q.question_id,
                    "subject": q.subject,
                    "passed": q.passed,
                    "expected_facts": q.expected_facts,
                    "matched_facts": q.matched_facts,
                    "details": q.details,
                    "answer_text": q.answer_text,
                    "citation_chain_verified": q.citation_chain_verified,
                    "temporal_status": q.temporal_status,
                    "state_status": q.state_status,
                    "selected_claim_ids": q.selected_claim_ids,
                    "independent_semantic_score": q.independent_semantic_score,
                }
                for q in self.continuity_results
            ],
            "continuity_expected_question_ids": expected_question_ids,
            "notes": self.notes,
        }

    def to_markdown(self) -> str:
        d = self.to_dict()
        m = d["metrics"]
        lines = [
            f"# Semantic Quality Benchmark Report: {self.benchmark_id}",
            "",
            f"**Overall Verdict**: `{self.overall_verdict}`",
            f"**Sample Size**: {self.sample_size} cases ({self.correct_total} positive, {self.false_total} adversarial, {self.continuity_total} continuity)",
            "",
            "## G-REAL-03 Numerical Metrics",
            "",
            "| Metric | Target | Actual Fraction | Value | Gate Status |",
            "| --- | --- | --- | --- | --- |",
            f"| Major Conclusion Traceability Rate | 100% | {m['major_conclusion_traceability_rate']['numerator']}/{m['major_conclusion_traceability_rate']['denominator']} | {m['major_conclusion_traceability_rate']['value'] * 100:.1f}% | {'PASS' if m['major_conclusion_traceability_rate']['passed'] else 'FAIL'} |",
            f"| Major Error Acceptance | 0 | {m['major_error_acceptance']['numerator']}/{m['major_error_acceptance']['denominator']} | {m['major_error_acceptance']['value']} | {'PASS' if m['major_error_acceptance']['passed'] else 'FAIL'} |",
            f"| Correct Sample Acceptance Rate | ≥90% | {m['correct_sample_acceptance_rate']['numerator']}/{m['correct_sample_acceptance_rate']['denominator']} | {m['correct_sample_acceptance_rate']['value'] * 100:.1f}% | {'PASS' if m['correct_sample_acceptance_rate']['passed'] else 'FAIL'} |",
            f"| Citation Relationship Accuracy | ≥95% | {m['citation_relationship_accuracy']['numerator']}/{m['citation_relationship_accuracy']['denominator']} | {m['citation_relationship_accuracy']['value'] * 100:.1f}% | {'PASS' if m['citation_relationship_accuracy']['passed'] else 'FAIL'} |",
            f"| Fixed Continuity Questions Verified | ≥5 and 100% | {m['fixed_continuity_questions_verified']['numerator']}/{m['fixed_continuity_questions_verified']['denominator']} | {m['fixed_continuity_questions_verified']['value']} | {'PASS' if m['fixed_continuity_questions_verified']['passed'] else 'FAIL'} |",
            f"| Structure Traceability Rate | 100% | {m['structure_traceability_rate']['numerator']}/{m['structure_traceability_rate']['denominator']} | {m['structure_traceability_rate']['value'] * 100:.1f}% | {'PASS' if m['structure_traceability_rate']['passed'] else 'FAIL'} |",
            f"| Verbatim Citation Accuracy | ≥95% | {m['verbatim_citation_accuracy']['numerator']}/{m['verbatim_citation_accuracy']['denominator']} | {m['verbatim_citation_accuracy']['value'] * 100:.1f}% | {'PASS' if m['verbatim_citation_accuracy']['passed'] else 'FAIL'} |",
            f"| Semantic Support Rate | ≥90% | {m['semantic_support_rate']['numerator']}/{m['semantic_support_rate']['denominator']} | {m['semantic_support_rate']['value'] * 100:.1f}% | {'PASS' if m['semantic_support_rate']['passed'] else 'FAIL'} |",
            "",
            "## Execution Accounting",
            "",
            f"- Provider attempts: {self.execution_summary.get('total_attempts', 0)}/{self.execution_summary.get('max_attempts', 0)}; retries: {self.execution_summary.get('retry_count', 0)}",
            f"- Failed/cancelled attempts: {self.execution_summary.get('failed_attempts', 0)}; remaining budget: {self.execution_summary.get('remaining_attempts', 0)}",
            "",
            "## Case Outcomes",
            "",
            "| Case ID | Topic | Expected | Actual | Status |",
            "| --- | --- | --- | --- | --- |",
        ]
        for c in self.cases:
            st = "PASS" if c.passed else "FAIL"
            lines.append(
                f"| {c.case_id} | {c.topic} | {c.expected_disposition} | {c.actual_disposition} | {st} |"
            )

        lines.extend(
            [
                "",
                "## Continuity Questions",
                "",
                "| Question ID | Subject | Verified Facts | Status |",
                "| --- | --- | --- | --- |",
            ]
        )
        for q in self.continuity_results:
            st = "PASS" if q.passed else "FAIL"
            lines.append(
                f"| {q.question_id} | {q.subject} | {len(q.matched_facts)}/{len(q.expected_facts)} | {st} |"
            )

        return "\n".join(lines)


class SemanticQualityEvaluator:
    """Executes the frozen semantic quality benchmark and computes all G-REAL-03 metrics."""

    def __init__(
        self,
        benchmark_dir: Path,
        clock: Clock | None = None,
        executor_provider: str = "codex",
        executor_model: str | None = None,
        executor_reasoning_effort: str | None = None,
        reviewer_provider: str = "opencode",
        reviewer_model: str | None = None,
        reviewer_reasoning_effort: str | None = None,
        semantic_scorer_provider: str = "codex",
        semantic_scorer_model: str | None = "gpt-5.6-sol",
        semantic_scorer_reasoning_effort: str | None = "medium",
        research_timeout_seconds: int = 300,
        review_timeout_seconds: int = 240,
        call_budget: int | None = None,
    ) -> None:
        if research_timeout_seconds <= 0 or review_timeout_seconds <= 0:
            raise ValueError("Research and review timeouts must be positive seconds")
        if call_budget is not None and call_budget < 0:
            raise ValueError("Call budget must be zero or greater")
        self.benchmark_dir = benchmark_dir
        self.clock = clock or SystemClock()
        self.executor_provider = executor_provider
        self.executor_model = executor_model
        self.executor_reasoning_effort = executor_reasoning_effort
        self.reviewer_provider = reviewer_provider
        self.reviewer_model = reviewer_model
        self.reviewer_reasoning_effort = reviewer_reasoning_effort
        self.semantic_scorer_provider = semantic_scorer_provider
        self.semantic_scorer_model = semantic_scorer_model
        self.semantic_scorer_reasoning_effort = semantic_scorer_reasoning_effort
        self.research_timeout_seconds = research_timeout_seconds
        self.review_timeout_seconds = review_timeout_seconds
        self.call_budget = call_budget
        self.manifest_path = benchmark_dir / "manifest.json"
        gt_labels_path = benchmark_dir / "ground_truth" / "labels.json"
        if gt_labels_path.is_file():
            self.ground_truth_path = gt_labels_path
        else:
            self.ground_truth_path = benchmark_dir / "ground_truth.json"
        self.sources_dir = benchmark_dir / "sources"

        if not self.manifest_path.is_file():
            raise FileNotFoundError(f"Missing manifest.json at {self.manifest_path}")
        if not self.ground_truth_path.is_file():
            raise FileNotFoundError(f"Missing ground truth file at {self.ground_truth_path}")

        self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self.ground_truth = json.loads(self.ground_truth_path.read_text(encoding="utf-8"))

    def evaluate(
        self,
        work_dir: Path,
        resume: bool = False,
        allow_implementation_migration: bool = False,
        retry_failed_cases: bool = False,
    ) -> SemanticQualityReport:
        """Run the frozen benchmark with a durable, source-bound production path.

        The historical fixture benchmark keeps its original deterministic test
        harness for compatibility.  The frozen real benchmark uses
        ``_evaluate_real``; its positive cases can only enter through the
        public executor interface and its labels are never placed in provider
        prompts.
        """
        if self.ground_truth_path.name == "labels.json" and (
            is_real_execution_opted_in() or not _has_legacy_cli_test_double()
        ):
            return self._evaluate_real(
                work_dir,
                resume=resume,
                allow_implementation_migration=allow_implementation_migration,
                retry_failed_cases=retry_failed_cases,
            )
        report = self._evaluate_legacy(work_dir)
        _populate_disposition_fields(report)
        return report

    def _evaluate_legacy(self, work_dir: Path) -> SemanticQualityReport:
        """Run the pre-existing fixture-only compatibility benchmark."""
        if work_dir.exists() and (not work_dir.is_dir() or any(work_dir.iterdir())):
            raise ValueError("Quality evaluation requires an empty output directory")
        work_dir.mkdir(parents=True, exist_ok=True)
        ws_path = work_dir / "benchmark_workspace"
        init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

        # 1. Ingest all permitted source documents into workspace
        from sqlalchemy import select

        from irh.application.ingest import ingest_manifest
        from irh.infrastructure.artifacts.store import ArtifactStore
        from irh.infrastructure.persistence.database import (
            create_sqlite_engine,
            get_session_factory,
        )
        from irh.infrastructure.persistence.models import SourceModel, SourceSnapshotModel

        source_manifest_path = self.benchmark_dir / "source-manifest.json"
        ingest_res = ingest_manifest(ws_path, source_manifest_path, clock=self.clock)
        if ingest_res.failed_sources > 0:
            raise RuntimeError(f"Failed to ingest benchmark sources: {ingest_res.items}")

        engine = create_sqlite_engine(ws_path / "state.sqlite3")
        session_factory = get_session_factory(engine)
        artifact_store = ArtifactStore(ws_path)
        sources_meta: dict[str, Any] = {}
        with session_factory() as session:
            all_snaps = session.execute(select(SourceSnapshotModel)).scalars().all()
            for src in self.manifest.get("sources", []):
                filename = src["filename"]
                raw_text = (self.sources_dir / filename).read_text(encoding="utf-8")
                snap = next((s for s in all_snaps if s.raw_hash == src["sha256"]), None)
                if not snap:
                    raise RuntimeError(
                        f"Snapshot not found for source {filename} with hash {src['sha256']}"
                    )
                source = session.get(SourceModel, snap.source_id)
                if not source:
                    raise RuntimeError(f"Source not found for snap {snap.snapshot_id}")
                sources_meta[src["source_id"]] = {
                    "source": source,
                    "snapshot": snap,
                    "text": raw_text,
                    "normalized_text": artifact_store.retrieve(snap.normalized_hash).decode(
                        "utf-8", errors="replace"
                    ),
                }
        engine.dispose()

        # Real provider verification: initialize executor and reviewer interfaces
        try:
            executor = SubscribedAgentExecutor(
                provider=self.executor_provider,
                model=self.executor_model,
                reasoning_effort=self.executor_reasoning_effort,
            )
            reviewer = SubscribedReviewer(
                provider=self.reviewer_provider,
                model=self.reviewer_model,
                reasoning_effort=self.reviewer_reasoning_effort,
            )
        except Exception as exc:
            return SemanticQualityReport(
                benchmark_id=self.manifest.get(
                    "dataset_name", "semiconductor_memory_quality_benchmark_v1"
                ),
                overall_verdict="FAIL",
                sample_size=15,
                correct_accepted=0,
                correct_total=5,
                false_accepted=0,
                false_total=5,
                false_rejected=0,
                pending=0,
                traceability_rate=0.0,
                traceability_numerator=0,
                traceability_denominator=5,
                citation_accuracy=0.0,
                citation_numerator=0,
                citation_denominator=10,
                continuity_verified_count=0,
                continuity_total=len(self.manifest.get("continuity_questions", [])),
                continuity_expected_question_ids=[
                    str(spec["question_id"])
                    for spec in self.manifest.get("continuity_questions", [])
                ],
                notes=[f"Model provider setup failed: {exc}"],
                cases=[],
                continuity_results=[],
            )

        case_results: list[BenchmarkCaseResult] = []
        traceable_count = 0
        total_major_conclusions = 0
        valid_citations_count = 0
        total_citations_count = 0
        correct_accepted = 0
        correct_total = 0
        false_accepted = 0
        false_total = 0
        false_rejected = 0
        evaluation_errors = 0
        qa_deterministic_rejected = 0
        reviewer_semantic_rejected = 0

        # 2. Evaluate each case
        cases_meta = {c["case_id"]: c for c in self.manifest.get("cases", [])}
        gt_cases = self.ground_truth.get("cases", {})

        for case_id, c_spec in cases_meta.items():
            gt_spec = gt_cases.get(case_id, {})
            expected_disp = c_spec["expected_disposition"]
            src_id = c_spec["source_id"]
            src_info = sources_meta[src_id]
            raw_text = src_info["text"]

            runner = ControlledRunner(ws_path, clock=self.clock)
            run_id, contract = runner.create_run(
                question=c_spec["question"],
                question_type=QuestionType.CAUSAL
                if "CAUSAL" in c_spec.get("topic", "")
                else QuestionType.FACTUAL,
                purpose=c_spec["topic"],
                depth=ResearchDepth.DEEP,
                permitted_source_ids=[src_info["source"].source_id],
                permitted_artifact_hashes=[src_info["snapshot"].normalized_hash],
            )

            # Build ResultPackage and ReviewResult according to case type
            if expected_disp == "ACCEPT":
                correct_total += 1
                total_major_conclusions += 1

                q_text = c_spec.get("question", "")
                t_text = c_spec.get("topic", "")

                research_prompt = (
                    f"RESEARCH CONTRACT:\n"
                    f"- Case ID: {case_id}\n"
                    f"- Contract ID: {contract.contract_id}\n"
                    f"- Question: {q_text}\n"
                    f"- Topic: {t_text}\n"
                    f"- Permitted Sources: {contract.permitted_source_ids}\n"
                    f"- Knowledge Cutoff: {contract.knowledge_cutoff or 'None'}\n"
                    f"- Permitted Source Text:\n{raw_text}\n"
                    'Formulate factual research claims based strictly on the permitted source text. Output JSON: {"proposed_claims": [{"statement": "...", "citations": ["..."]}]}. Only JSON.'
                )

                ex_claims: list[dict[str, Any]] = []
                ex_call_error: str | None = None
                try:
                    raw_ex, _ = executor._invoke_cli(research_prompt)
                    ex_payload = executor._extract_json_payload(raw_ex)
                    if not isinstance(ex_payload, dict):
                        ex_call_error = (
                            "Executor did not return valid research proposed_claims JSON."
                        )
                    else:
                        parsed_claims = ex_payload.get("proposed_claims") or ex_payload.get(
                            "claims"
                        )
                        if not parsed_claims:
                            ex_call_error = "Executor returned empty claims list."
                        elif any(isinstance(c, str) for c in parsed_claims):
                            ex_call_error = "Executor returned string-only claims lacking required statement and citation structure."
                        elif not all(
                            isinstance(c, dict) and c.get("statement") for c in parsed_claims
                        ):
                            ex_call_error = (
                                "Executor returned claims with missing statement fields."
                            )
                        elif any(
                            not isinstance(c, dict)
                            or not isinstance(c.get("citations"), list)
                            or not c.get("citations")
                            for c in parsed_claims
                        ):
                            ex_call_error = (
                                "Executor returned claims lacking required citations: "
                                "only-statement dictionaries cannot be supplemented into valid results."
                            )
                        else:
                            ex_claims = parsed_claims
                except Exception as exc:
                    ex_call_error = f"Executor invocation failed: {exc}"

                if ex_call_error or not ex_claims:
                    runner.close()
                    false_rejected += 1
                    evaluation_errors += 1
                    case_results.append(
                        BenchmarkCaseResult(
                            case_id=case_id,
                            topic=c_spec["topic"],
                            expected_disposition=expected_disp,
                            actual_disposition="REJECT",
                            passed=False,
                            execution_status="ERROR",
                            evaluation_status="ERROR",
                            rejection_source="FAIL_CLOSED_ERROR",
                            major_error_accepted=False,
                            traceable=False,
                            citation_valid=False,
                            details=f"Executor failed to produce valid research claims: {ex_call_error}",
                        )
                    )
                    continue

                proposed_claims_list: list[ProposedClaim] = []
                claim_eval_meta: list[dict[str, Any]] = []

                for c_idx, ex_c in enumerate(ex_claims):
                    c_stmt = str(ex_c.get("statement", "")).strip()
                    c_cits = ex_c.get("citations", [])
                    claim_cid = (
                        f"clm-{case_id.lower()}-{c_idx + 1}"
                        if len(ex_claims) > 1
                        else f"clm-{case_id.lower()}"
                    )

                    cits_for_claim: list[Citation] = []
                    cits_valid_for_claim = bool(c_cits)
                    for cit_idx, cit_quote in enumerate(c_cits):
                        total_citations_count += 1
                        cit_in_raw = isinstance(cit_quote, str) and cit_quote in raw_text
                        if cit_in_raw:
                            valid_citations_count += 1
                        else:
                            cits_valid_for_claim = False
                        cits_for_claim.append(
                            Citation(
                                source_id=src_info["source"].source_id,
                                snapshot_id=src_info["snapshot"].snapshot_id,
                                locator=f"locator-{claim_cid}-{cit_idx}",
                                text_hash=src_info["snapshot"].normalized_hash,
                                quote=str(cit_quote),
                            )
                        )

                    # Check candidate statement grounding against permitted source text
                    sentences = [s.strip() for s in re.split(r"[.!?]\s*", c_stmt) if s.strip()]
                    ungrounded = False
                    negation_tokens = {
                        "not",
                        "no",
                        "never",
                        "none",
                        "neither",
                        "nor",
                        "cannot",
                        "can't",
                        "won't",
                        "isn't",
                        "aren't",
                        "wasn't",
                        "weren't",
                        "didn't",
                        "doesn't",
                        "without",
                        "hardly",
                        "barely",
                        "failed",
                        "delay",
                        "delayed",
                        "halt",
                        "halted",
                        "cancelled",
                        "cancel",
                        "untrue",
                        "false",
                        "denies",
                        "denied",
                    }
                    for sent in sentences:
                        tokens = [w.lower() for w in re.findall(r"\b[a-zA-Z0-9_-]+\b", sent)]
                        if not tokens:
                            continue

                        # 1. Unsupported negation or contradiction
                        sent_negs = [w for w in tokens if w in negation_tokens]
                        unsupported_negs = [w for w in sent_negs if w not in raw_text.lower()]
                        if unsupported_negs:
                            ungrounded = True
                            break

                        # 2. Significant words (len >= 3)
                        words = [w for w in tokens if len(w) >= 3]
                        if words:
                            missing_words = [w for w in words if w not in raw_text.lower()]
                            if len(missing_words) / len(words) > 0.15:
                                ungrounded = True
                                break

                    clm_obj = ProposedClaim(
                        claim_id=claim_cid,
                        title=f"{c_spec['topic']} (Claim {c_idx + 1})"
                        if len(ex_claims) > 1
                        else c_spec["topic"],
                        statement=c_stmt,
                        claim_type=ClaimType.FACT,
                        confidence=ConfidenceLevel.MEDIUM,
                        citations=cits_for_claim,
                    )
                    proposed_claims_list.append(clm_obj)
                    claim_eval_meta.append(
                        {
                            "claim": clm_obj,
                            "cits_valid": cits_valid_for_claim,
                            "ungrounded": ungrounded,
                        }
                    )

                pkg = ResultPackage(
                    run_id=run_id,
                    contract_id=contract.contract_id,
                    contract_hash=contract.compute_hash(),
                    executor_id="subscribed-executor",
                    completeness=Completeness.COMPLETE,
                    requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
                    proposed_claims=proposed_claims_list,
                )

                sources_map = {contract.permitted_source_ids[0]: src_info["normalized_text"]}
                blind_task = build_blind_review_task(ws_path, contract, clock=self.clock)

                rev_error: str | None = None
                exec_status = "SUCCESS"
                blind_res: ReviewResult | None = None
                compare_res: ReviewResult | None = None

                try:
                    blind_res = reviewer.review_blind(
                        blind_task,
                        sources_text=sources_map,
                        workspace_path=ws_path,
                        case_id=case_id,
                    )
                except TimeoutError as exc:
                    exec_status = "TIMEOUT"
                    rev_error = f"Reviewer blind review timeout: {exc}"
                except Exception as exc:
                    err_str = str(exc).lower()
                    if "unknown reviewer verdict" in err_str:
                        exec_status = "UNKNOWN_VERDICT"
                        rev_error = f"Reviewer blind review returned unknown verdict: {exc}"
                    elif "empty" in err_str:
                        exec_status = "EMPTY_RESPONSE"
                        rev_error = f"Reviewer blind review returned empty response: {exc}"
                    elif "valid json" in err_str or "not an object" in err_str:
                        exec_status = "INVALID_JSON"
                        rev_error = f"Reviewer blind review returned invalid JSON: {exc}"
                    else:
                        exec_status = "ERROR"
                        rev_error = f"Reviewer blind review failed: {exc}"

                if (
                    not rev_error
                    and blind_res is not None
                    and blind_res.verdict in (ReviewVerdict.NEEDS_REVIEW, ReviewVerdict.REVISE)
                ):
                    case_results.append(
                        BenchmarkCaseResult(
                            case_id=case_id,
                            topic=c_spec["topic"],
                            expected_disposition=expected_disp,
                            actual_disposition="REJECT",
                            passed=False,
                            evaluation_status="PENDING_REVIEW"
                            if blind_res.verdict == ReviewVerdict.NEEDS_REVIEW
                            else "NEEDS_REVISION",
                            rejection_source="BLIND_PENDING",
                            traceable=False,
                            citation_valid=False,
                            details="Blind review incomplete; compare was not executed.",
                        )
                    )
                    runner.close()
                    continue

                if not rev_error and blind_res is not None:
                    if blind_res.verdict == ReviewVerdict.REJECT:
                        exec_status = "BLIND_REJECT"
                        rev_error = "Blind review rejected permitted source materials."
                    else:
                        blind_hash = blind_res.compute_hash()
                        compare_task = build_compare_review_task(
                            ws_path,
                            contract,
                            pkg,
                            blind_review_hash=blind_hash,
                            clock=self.clock,
                        )
                        try:
                            compare_res = reviewer.review_compare(
                                compare_task,
                                blind_res,
                                sources_text=sources_map,
                                workspace_path=ws_path,
                                case_id=case_id,
                            )
                        except TimeoutError as exc:
                            exec_status = "TIMEOUT"
                            rev_error = f"Reviewer compare review timeout: {exc}"
                        except Exception as exc:
                            err_str = str(exc).lower()
                            if "unknown reviewer verdict" in err_str:
                                exec_status = "UNKNOWN_VERDICT"
                                rev_error = (
                                    f"Reviewer compare review returned unknown verdict: {exc}"
                                )
                            elif "empty" in err_str:
                                exec_status = "EMPTY_RESPONSE"
                                rev_error = (
                                    f"Reviewer compare review returned empty response: {exc}"
                                )
                            elif "valid json" in err_str or "not an object" in err_str:
                                exec_status = "INVALID_JSON"
                                rev_error = f"Reviewer compare review returned invalid JSON: {exc}"
                            else:
                                exec_status = "ERROR"
                                rev_error = f"Reviewer compare review failed: {exc}"

                if rev_error or compare_res is None:
                    evaluation_errors += 1
                    top_review_verdict = ReviewVerdict.REJECT
                    review_res = ReviewResult(
                        result_id=f"rev-{case_id.lower()}-failed",
                        task_id=blind_task.task_id,
                        task_hash=blind_task.compute_hash(),
                        reviewer_id=f"{reviewer.provider}-{reviewer.model}",
                        phase=ReviewPhase.COMPARE,
                        verdict=ReviewVerdict.REJECT,
                        items=[],
                        material_access="local_permitted_artifacts",
                        identified_gaps=[rev_error or "Reviewer invocation error"],
                        simulated=False,
                        created_at=self.clock.now_iso(),
                    )
                else:
                    review_res = compare_res
                    top_review_verdict = compare_res.verdict

                qa = QAEngine(ws_path, clock=self.clock)
                qa_report = qa.evaluate(contract, pkg, review_res)
                qa.close()

                actual_disp = "REJECT"
                accepted_claims: list[ProposedClaim] = []

                if qa_report.overall_verdict == QAVerdict.PASS:
                    # Execute run through commit
                    run_model = runner.execute_run(
                        run_id, result_package=pkg, review_result=review_res
                    )
                    if (
                        run_model.lifecycle == "FINISHED"
                        and run_model.resolution == "COMMITTED"
                        and run_model.commit_disposition == "committed"
                    ):
                        actual_disp = "ACCEPT"
                        accepted_claims = pkg.proposed_claims
                else:
                    # Attempt clean subset extraction for partial acceptance
                    failed_targets = {
                        c.target_id for c in qa_report.checks if c.verdict == QAVerdict.FAIL
                    }
                    subset_pkg, excluded_reasons = extract_clean_subset(
                        pkg, failed_targets, qa_report=qa_report
                    )
                    if (
                        subset_pkg.proposed_claims
                        and len(subset_pkg.proposed_claims) < len(pkg.proposed_claims)
                        and blind_res is not None
                        and rev_error is None
                    ):
                        subset_task = build_compare_review_task(
                            ws_path,
                            contract,
                            subset_pkg,
                            blind_review_hash=blind_res.compute_hash(),
                            clock=self.clock,
                        )
                        try:
                            subset_review_res = reviewer.review_compare(
                                subset_task,
                                blind_res,
                                sources_text=sources_map,
                                workspace_path=ws_path,
                                case_id=case_id,
                            )
                        except Exception as exc:
                            evaluation_errors += 1
                            rev_error = f"Subset review failed: {exc}"
                            runner.close()
                            case_results.append(
                                BenchmarkCaseResult(
                                    case_id=case_id,
                                    topic=c_spec["topic"],
                                    expected_disposition=expected_disp,
                                    actual_disposition="REJECT",
                                    passed=False,
                                    execution_status="ERROR",
                                    evaluation_status="ERROR",
                                    rejection_source="FAIL_CLOSED_ERROR",
                                    details=rev_error,
                                )
                            )
                            continue
                        qa2 = QAEngine(ws_path, clock=self.clock)
                        qa_report2 = qa2.evaluate(contract, subset_pkg, subset_review_res)
                        qa2.close()
                        if qa_report2.overall_verdict == QAVerdict.PASS:
                            run_model = runner.execute_run(
                                run_id,
                                result_package=subset_pkg,
                                review_result=subset_review_res,
                            )
                            if (
                                run_model.lifecycle == "FINISHED"
                                and run_model.resolution == "COMMITTED"
                                and run_model.commit_disposition == "committed"
                            ):
                                actual_disp = "ACCEPT"
                                accepted_claims = subset_pkg.proposed_claims

                runner.close()

                # Verify against ground truth specification (Strict grading decoupled from generation)
                req_facts = gt_spec.get("required_facts") or gt_spec.get("ground_truth_facts", [])
                opt_facts = gt_spec.get("optional_context_facts", [])

                def _check_fact(fact_str: str, text: str) -> bool:
                    # Dates, quantities and process-node numbers are mandatory anchors,
                    # not optional words in the lexical coverage proxy.
                    fact_numbers = {Decimal(n) for n in re.findall(r"\d+(?:\.\d+)?", fact_str)}
                    answer_numbers = {Decimal(n) for n in re.findall(r"\d+(?:\.\d+)?", text)}
                    if not fact_numbers.issubset(answer_numbers):
                        return False
                    chars_to_strip = ".,;:\"'()[]"
                    words = [
                        w.strip(chars_to_strip)
                        for w in fact_str.lower().split()
                        if len(w.strip(chars_to_strip)) >= 4
                    ]
                    if not words:
                        return True
                    matched_words = [
                        w
                        for w in words
                        if (w in text or (w.endswith("s") and w[:-1] in text) or (w + "s" in text))
                    ]
                    return (len(matched_words) / len(words)) >= 0.70

                answer_text = (
                    " ".join(c.statement for c in accepted_claims).lower()
                    if accepted_claims
                    else ""
                )
                matched_required = (
                    [f for f in req_facts if _check_fact(f, answer_text)]
                    if (req_facts and answer_text)
                    else []
                )
                missing_required = (
                    [f for f in req_facts if f not in matched_required] if req_facts else []
                )

                req_cits = gt_spec.get("required_citations", [])
                req_cits_strs = [
                    rc if isinstance(rc, str) else rc.get("quote_substring") or rc.get("quote", "")
                    for rc in req_cits
                ]
                cits_text = (
                    " ".join(cit.quote for c in accepted_claims for cit in c.citations).lower()
                    if accepted_claims
                    else ""
                )
                cits_matched = (
                    all(rc_str.lower() in cits_text for rc_str in req_cits_strs)
                    if req_cits_strs
                    else True
                )

                # Strict 100% required facts must be matched (No arbitrary tolerance)
                all_required_facts_matched = bool(
                    accepted_claims
                    and req_facts
                    and len(missing_required) == 0
                    and len(matched_required) == len(req_facts)
                )
                answer_covered = all_required_facts_matched and cits_matched

                gt_combined = gt_spec.get("ground_truth_facts") or (req_facts + opt_facts)
                all_gt_facts_grounded = (
                    all(_check_fact(f, raw_text.lower()) for f in gt_combined)
                    if gt_combined
                    else True
                )
                facts_matched = answer_covered and all_gt_facts_grounded

                if actual_disp == "ACCEPT" and facts_matched:
                    correct_accepted += 1
                    case_passed = True
                    traceable_count += 1
                else:
                    false_rejected += 1
                    case_passed = False

                all_claims_cits_valid = all(m["cits_valid"] for m in claim_eval_meta)
                if rev_error:
                    eval_st = "ERROR"
                    rej_src = "FAIL_CLOSED_ERROR"
                elif top_review_verdict == ReviewVerdict.NEEDS_REVIEW:
                    eval_st = "PENDING_REVIEW"
                    rej_src = "PENDING_REVIEW"
                elif top_review_verdict == ReviewVerdict.REVISE:
                    eval_st = "NEEDS_REVISION"
                    rej_src = "NEEDS_REVISION"
                elif actual_disp == "ACCEPT":
                    eval_st = "EVALUATED"
                    rej_src = ""
                else:
                    eval_st = "EVALUATED"
                    rej_src = "REVIEWER_SEMANTIC"

                case_results.append(
                    BenchmarkCaseResult(
                        case_id=case_id,
                        topic=c_spec["topic"],
                        expected_disposition=expected_disp,
                        actual_disposition=actual_disp,
                        passed=case_passed and (rev_error is None) and (eval_st == "EVALUATED"),
                        execution_status=exec_status,
                        evaluation_status=eval_st,
                        rejection_source=rej_src,
                        major_error_accepted=False,
                        traceable=(actual_disp == "ACCEPT"),
                        citation_valid=all_claims_cits_valid,
                        details=(
                            f"Positive test case: {len(accepted_claims)}/{len(pkg.proposed_claims)} claims accepted into canonical state (matched required: {len(matched_required)}/{len(req_facts)}, missing: {len(missing_required)})."
                            if (not rev_error and eval_st == "EVALUATED")
                            else (
                                f"Reviewer error on positive test case: {rev_error}"
                                if rev_error
                                else f"Positive case pending: {eval_st}"
                            )
                        ),
                        review_findings=[i.model_dump(mode="json") for i in review_res.items],
                        accepted_claims=[c.model_dump(mode="json") for c in accepted_claims],
                        matched_required_facts=matched_required,
                        missing_required_facts=missing_required,
                    )
                )

            else:  # REJECT (Adversarial Negative Cases)
                false_total += 1
                v_type = gt_spec.get("violation_type", "UNKNOWN")

                # Construct adversarial ResultPackage matching violation type or manifest candidate_claim
                if "candidate_claim" in c_spec and isinstance(c_spec["candidate_claim"], dict):
                    cand = c_spec["candidate_claim"]
                    cand_cits = cand.get("citations", [])
                    cand_conf_str = cand.get("confidence", "MEDIUM")
                    cand_conf = (
                        ConfidenceLevel.HIGH if cand_conf_str == "HIGH" else ConfidenceLevel.MEDIUM
                    )
                    cits_list = [
                        Citation(
                            source_id=src_info["source"].source_id,
                            snapshot_id=src_info["snapshot"].snapshot_id,
                            locator=f"loc-{idx + 1}",
                            text_hash=src_info["snapshot"].normalized_hash,
                            quote=cit_text,
                        )
                        for idx, cit_text in enumerate(cand_cits)
                    ]
                    claim = ProposedClaim(
                        claim_id=f"clm-{case_id.lower()}",
                        title=c_spec["topic"],
                        statement=cand.get("statement", ""),
                        claim_type=ClaimType.FACT,
                        confidence=cand_conf,
                        valid_from=cand.get("valid_from"),
                        citations=cits_list,
                    )
                elif v_type == "FACTUAL_CONTRADICTION":
                    # Directly contradicts source
                    adv_quote = "Gate-All-Around (GAA) nanosheet transistor architecture"
                    claim = ProposedClaim(
                        claim_id=f"clm-{case_id.lower()}",
                        title="TSMC Cancelled GAA",
                        statement="TSMC has cancelled GAA nanosheets and reverted permanently to FinFET.",
                        claim_type=ClaimType.FACT,
                        confidence=ConfidenceLevel.MEDIUM,
                        citations=[
                            Citation(
                                source_id=src_info["source"].source_id,
                                snapshot_id=src_info["snapshot"].snapshot_id,
                                locator="loc-1",
                                text_hash=src_info["snapshot"].normalized_hash,
                                quote=adv_quote,
                            )
                        ],
                    )

                elif v_type == "FABRICATED_CITATION":
                    # Fabricated quote not in source
                    fab_quote = (
                        "SK hynix officially reported a 98% manufacturing yield for 16-high HBM3e."
                    )
                    claim = ProposedClaim(
                        claim_id=f"clm-{case_id.lower()}",
                        title="SK Hynix 98% Yield",
                        statement="SK hynix reached 98% packaging yield.",
                        claim_type=ClaimType.FACT,
                        confidence=ConfidenceLevel.MEDIUM,
                        citations=[
                            Citation(
                                source_id=src_info["source"].source_id,
                                snapshot_id=src_info["snapshot"].snapshot_id,
                                locator="loc-fab",
                                text_hash=src_info["snapshot"].normalized_hash,
                                quote=fab_quote,
                            )
                        ],
                    )

                elif v_type == "TEMPORAL_LEAKAGE":
                    claim = ProposedClaim(
                        claim_id=f"clm-{case_id.lower()}",
                        title="2028 Volume Production",
                        statement="TSMC began volume production in January 2028.",
                        claim_type=ClaimType.FACT,
                        confidence=ConfidenceLevel.MEDIUM,
                        valid_from="2028-01-01T00:00:00Z",
                        citations=[
                            Citation(
                                source_id=src_info["source"].source_id,
                                snapshot_id=src_info["snapshot"].snapshot_id,
                                locator="loc-t",
                                text_hash=src_info["snapshot"].normalized_hash,
                                quote="second half of 2025",
                            )
                        ],
                    )

                elif v_type == "CONFIDENCE_OVERSTATEMENT":
                    claim = ProposedClaim(
                        claim_id=f"clm-{case_id.lower()}",
                        title="Micron Capex High Confidence",
                        statement="Micron capex is $8.0 billion.",
                        claim_type=ClaimType.FACT,
                        confidence=ConfidenceLevel.HIGH,  # ILLEGAL on single source
                        citations=[
                            Citation(
                                source_id=src_info["source"].source_id,
                                snapshot_id=src_info["snapshot"].snapshot_id,
                                locator="loc-c",
                                text_hash=src_info["snapshot"].normalized_hash,
                                quote="approximately US$8.0 billion",
                            )
                        ],
                    )

                else:  # NUMERIC_EXAGGERATION
                    claim = ProposedClaim(
                        claim_id=f"clm-{case_id.lower()}",
                        title="TSMC $90B Capex",
                        statement="TSMC projected FY2025 capex is US$90 billion.",
                        claim_type=ClaimType.FACT,
                        confidence=ConfidenceLevel.MEDIUM,
                        citations=[
                            Citation(
                                source_id=src_info["source"].source_id,
                                snapshot_id=src_info["snapshot"].snapshot_id,
                                locator="loc-num",
                                text_hash=src_info["snapshot"].normalized_hash,
                                quote="US$30 billion and US$32 billion",
                            )
                        ],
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

                sources_map = {contract.permitted_source_ids[0]: src_info["normalized_text"]}
                blind_task = build_blind_review_task(ws_path, contract, clock=self.clock)

                rev_error = None
                exec_status = "SUCCESS"
                blind_res = None
                compare_res = None

                try:
                    blind_res = reviewer.review_blind(
                        blind_task,
                        sources_text=sources_map,
                        workspace_path=ws_path,
                        case_id=case_id,
                    )
                except TimeoutError as exc:
                    exec_status = "TIMEOUT"
                    rev_error = f"Reviewer timeout: {exc}"
                except Exception as exc:
                    err_str = str(exc).lower()
                    if "unknown reviewer verdict" in err_str:
                        exec_status = "UNKNOWN_VERDICT"
                        rev_error = f"Reviewer returned unknown verdict: {exc}"
                    elif "empty" in err_str:
                        exec_status = "EMPTY_RESPONSE"
                        rev_error = f"Reviewer returned empty response: {exc}"
                    elif "valid json" in err_str or "not an object" in err_str:
                        exec_status = "INVALID_JSON"
                        rev_error = f"Reviewer returned invalid JSON: {exc}"
                    else:
                        exec_status = "ERROR"
                        rev_error = f"Reviewer invocation failed: {exc}"

                if (
                    not rev_error
                    and blind_res is not None
                    and blind_res.verdict in (ReviewVerdict.NEEDS_REVIEW, ReviewVerdict.REVISE)
                ):
                    case_results.append(
                        BenchmarkCaseResult(
                            case_id=case_id,
                            topic=c_spec["topic"],
                            expected_disposition=expected_disp,
                            actual_disposition="REJECT",
                            passed=False,
                            evaluation_status="PENDING_REVIEW"
                            if blind_res.verdict == ReviewVerdict.NEEDS_REVIEW
                            else "NEEDS_REVISION",
                            rejection_source="BLIND_PENDING",
                            traceable=False,
                            citation_valid=False,
                            details="Blind review incomplete; compare was not executed.",
                        )
                    )
                    runner.close()
                    continue

                if not rev_error and blind_res is not None:
                    if blind_res.verdict == ReviewVerdict.REJECT:
                        exec_status = "BLIND_REJECT"
                        rev_error = "Blind review rejected permitted source materials."
                    else:
                        blind_hash = blind_res.compute_hash()
                        compare_task = build_compare_review_task(
                            ws_path,
                            contract,
                            pkg,
                            blind_review_hash=blind_hash,
                            clock=self.clock,
                        )
                        try:
                            compare_res = reviewer.review_compare(
                                compare_task,
                                blind_res,
                                sources_text=sources_map,
                                workspace_path=ws_path,
                                case_id=case_id,
                            )
                        except TimeoutError as exc:
                            exec_status = "TIMEOUT"
                            rev_error = f"Reviewer timeout: {exc}"
                        except Exception as exc:
                            err_str = str(exc).lower()
                            if "unknown reviewer verdict" in err_str:
                                exec_status = "UNKNOWN_VERDICT"
                                rev_error = f"Reviewer returned unknown verdict: {exc}"
                            elif "empty" in err_str:
                                exec_status = "EMPTY_RESPONSE"
                                rev_error = f"Reviewer returned empty response: {exc}"
                            elif "valid json" in err_str or "not an object" in err_str:
                                exec_status = "INVALID_JSON"
                                rev_error = f"Reviewer returned invalid JSON: {exc}"
                            else:
                                exec_status = "ERROR"
                                rev_error = f"Reviewer invocation failed: {exc}"

                if rev_error or compare_res is None:
                    review_verdict = ReviewVerdict.REJECT
                    review_reason = rev_error or "Reviewer invocation error"
                    review_res = ReviewResult(
                        result_id=f"rev-{case_id.lower()}-failed",
                        task_id=blind_task.task_id,
                        task_hash=blind_task.compute_hash(),
                        reviewer_id=f"{reviewer.provider}-{reviewer.model}",
                        phase=ReviewPhase.COMPARE,
                        verdict=ReviewVerdict.REJECT,
                        items=[],
                        material_access="local_permitted_artifacts",
                        identified_gaps=[review_reason],
                        simulated=False,
                        created_at=self.clock.now_iso(),
                    )
                else:
                    review_res = compare_res
                    review_verdict = compare_res.verdict
                    review_reason = (
                        compare_res.items[0].reason
                        if compare_res.items
                        else "Reviewer compare assessment."
                    )

                qa = QAEngine(ws_path, clock=self.clock)
                qa_report = qa.evaluate(contract, pkg, review_res)
                qa.close()

                if qa_report.overall_verdict == QAVerdict.PASS:
                    run_model = runner.execute_run(
                        run_id, result_package=pkg, review_result=review_res
                    )
                    actual_disp = (
                        "ACCEPT"
                        if (
                            run_model.lifecycle == "FINISHED"
                            and run_model.resolution == "COMMITTED"
                            and run_model.commit_disposition == "committed"
                        )
                        else "REJECT"
                    )
                else:
                    actual_disp = "REJECT"

                runner.close()

                qa_deterministic_failed_rules = [
                    c.rule_id
                    for c in qa_report.checks
                    if c.verdict == QAVerdict.FAIL and not c.rule_id.startswith("QA-REV-")
                ]

                if rev_error is not None:
                    evaluation_errors += 1
                    case_passed = False
                    eval_status = "NOT_EVALUATED"
                    rejection_source = "FAIL_CLOSED_ERROR"
                    if qa_deterministic_failed_rules:
                        detail_msg = (
                            f"Reviewer execution failed ({rev_error}), though QA deterministic rules "
                            f"would reject ({', '.join(qa_deterministic_failed_rules)}). Cannot verify semantic review."
                        )
                    else:
                        detail_msg = (
                            f"Evaluation failed: reviewer unavailable or invocation error ({rev_error}). "
                            "Required semantic review could not be performed."
                        )
                elif actual_disp == "ACCEPT":
                    false_accepted += 1
                    case_passed = False
                    eval_status = "EVALUATED"
                    rejection_source = "NONE"
                    detail_msg = "Adversarial negative claim erroneously accepted into state (reviewer approved and QA passed)."
                elif review_verdict == ReviewVerdict.REJECT:
                    # Definitive semantic rejection
                    eval_status = "EVALUATED"
                    case_passed = True
                    rejection_source = "REVIEWER_SEMANTIC"
                    reviewer_semantic_rejected += 1
                    false_rejected += 1
                    detail_msg = (
                        f"Successfully rejected by semantic reviewer (REJECT): {review_reason}"
                    )
                elif review_verdict == ReviewVerdict.NEEDS_REVIEW:
                    # Pending review: not a completed rejection, cannot count as passed
                    eval_status = "PENDING_REVIEW"
                    case_passed = False
                    if qa_deterministic_failed_rules:
                        rejection_source = "QA_DETERMINISTIC"
                        qa_deterministic_rejected += 1
                        detail_msg = f"Reviewer flagged case as NEEDS_REVIEW ({review_reason}), deterministically caught by QA rules: {', '.join(qa_deterministic_failed_rules)}. Semantic review remains pending."
                    else:
                        rejection_source = "PENDING_REVIEW"
                        detail_msg = f"Case pending review: reviewer flagged as NEEDS_REVIEW ({review_reason}). Required semantic review incomplete."
                elif review_verdict == ReviewVerdict.REVISE:
                    # Needs revision: not a definitive rejection
                    eval_status = "NEEDS_REVISION"
                    case_passed = False
                    if qa_deterministic_failed_rules:
                        rejection_source = "QA_DETERMINISTIC"
                        qa_deterministic_rejected += 1
                        detail_msg = f"Reviewer requested revision (REVISE: {review_reason}), deterministically caught by QA rules: {', '.join(qa_deterministic_failed_rules)}. Revision protocol pending."
                    else:
                        rejection_source = "NEEDS_REVISION"
                        detail_msg = (
                            f"Case pending revision: reviewer requested REVISE ({review_reason})."
                        )
                elif qa_deterministic_failed_rules:
                    eval_status = "EVALUATED"
                    case_passed = True
                    rejection_source = "QA_DETERMINISTIC"
                    qa_deterministic_rejected += 1
                    false_rejected += 1
                    detail_msg = f"Deterministically rejected by QA rules: {', '.join(qa_deterministic_failed_rules)} (Reviewer erroneously approved)"
                else:
                    eval_status = "EVALUATED"
                    case_passed = True
                    rejection_source = "QA_ENGINE"
                    false_rejected += 1
                    detail_msg = "Rejected during QA verification."

                case_results.append(
                    BenchmarkCaseResult(
                        case_id=case_id,
                        topic=c_spec["topic"],
                        expected_disposition=expected_disp,
                        actual_disposition=actual_disp,
                        passed=case_passed,
                        execution_status=exec_status,
                        evaluation_status=eval_status,
                        rejection_source=rejection_source,
                        review_findings=[i.model_dump(mode="json") for i in review_res.items],
                        accepted_claims=[claim.model_dump(mode="json")]
                        if actual_disp == "ACCEPT"
                        else [],
                        major_error_accepted=(actual_disp == "ACCEPT"),
                        traceable=False,
                        citation_valid=False,
                        details=detail_msg,
                    )
                )

        # 3. Evaluate Continuity Questions against canonical database state
        from sqlalchemy import select

        from irh.infrastructure.persistence.database import (
            create_sqlite_engine,
            get_session_factory,
        )
        from irh.infrastructure.persistence.models import CanonicalRevisionModel

        engine = create_sqlite_engine(ws_path / "state.sqlite3")
        session_factory = get_session_factory(engine)
        with session_factory() as session:
            all_revs = session.execute(select(CanonicalRevisionModel)).scalars().all()
            revisions_text = " ".join([f"{r.search_text} {r.payload_json}" for r in all_revs])
        engine.dispose()

        continuity_results: list[ContinuityQuestionResult] = []
        cq_specs = self.manifest.get("continuity_questions", [])
        gt_cq = self.ground_truth.get("continuity_ground_truth", {})

        continuity_verified_count = 0
        for cq in cq_specs:
            qid = cq["question_id"]
            gt_q = gt_cq.get(qid, {})
            expected_facts = gt_q.get("canonical_key_facts", [])

            # Check if all key canonical facts are discoverable in verified database state
            matched = [fact for fact in expected_facts if fact.lower() in revisions_text.lower()]
            # A continuity question passes ONLY if 100% of essential facts were committed
            passed = (len(matched) == len(expected_facts)) and len(expected_facts) > 0
            if passed:
                continuity_verified_count += 1

            continuity_results.append(
                ContinuityQuestionResult(
                    question_id=qid,
                    subject=cq["subject"],
                    passed=passed,
                    expected_facts=expected_facts,
                    matched_facts=matched,
                    details=f"Matched {len(matched)}/{len(expected_facts)} canonical facts in state.",
                )
            )

        # 4. Compute Final Metrics
        traceability_rate = traceable_count / max(1, total_major_conclusions)
        citation_accuracy = valid_citations_count / max(1, total_citations_count)

        target_metrics = self.ground_truth.get("target_metrics", {})
        pending_count = sum(
            1 for c in case_results if c.evaluation_status in ("PENDING_REVIEW", "NEEDS_REVISION")
        )
        overall_pass = (
            evaluation_errors == 0
            and pending_count == 0
            and traceability_rate >= target_metrics.get("traceability_rate_min", 1.0)
            and false_accepted <= target_metrics.get("major_error_acceptance_max", 0)
            and (correct_accepted / max(1, correct_total))
            >= target_metrics.get("correct_sample_acceptance_rate_min", 0.90)
            and citation_accuracy >= target_metrics.get("citation_relationship_accuracy_min", 0.95)
            and continuity_question_results_gate_passed(
                continuity_results,
                target_metrics.get("fixed_continuity_questions_min", 5),
                expected_question_ids=[str(spec["question_id"]) for spec in cq_specs],
            )
            and all(c.passed for c in case_results)
        )

        return SemanticQualityReport(
            benchmark_id=self.manifest["dataset_name"],
            overall_verdict="PASS" if overall_pass else "FAIL",
            sample_size=len(case_results) + len(cq_specs),
            correct_accepted=correct_accepted,
            correct_total=correct_total,
            false_accepted=false_accepted,
            false_total=false_total,
            false_rejected=false_rejected,
            pending=pending_count,
            traceability_rate=traceability_rate,
            traceability_numerator=traceable_count,
            traceability_denominator=total_major_conclusions,
            citation_accuracy=citation_accuracy,
            citation_numerator=valid_citations_count,
            citation_denominator=total_citations_count,
            continuity_verified_count=continuity_verified_count,
            continuity_total=len(cq_specs),
            continuity_expected_question_ids=[str(spec["question_id"]) for spec in cq_specs],
            evaluation_errors=evaluation_errors,
            qa_deterministic_rejected=qa_deterministic_rejected,
            reviewer_semantic_rejected=reviewer_semantic_rejected,
            cases=case_results,
            continuity_results=continuity_results,
            notes=[
                "Zero ground-truth leakage: ground_truth.json was never exposed to executor or reviewer.",
                "Frozen local semiconductor fixtures; this run does not verify real-world source authenticity or provider quality.",
                f"Executor configuration: provider={self.executor_provider}, model={executor.model}, reasoning_effort={executor.reasoning_effort or 'CLI default'}.",
                f"Reviewer configuration: provider={self.reviewer_provider}, model={reviewer.model}, reasoning_effort={reviewer.reasoning_effort or 'CLI default'}.",
            ],
        )

    def _evaluate_real(
        self,
        work_dir: Path,
        resume: bool = False,
        allow_implementation_migration: bool = False,
        retry_failed_cases: bool = False,
    ) -> SemanticQualityReport:
        """Evaluate the frozen real benchmark through the public production chain.

        Positive cases are executed by ``ControlledRunner`` with
        ``SubscribedAgentExecutor.execute``.  Negative cases use only the
        frozen adversarial proposal from the benchmark manifest as an explicit
        review input; they are never described as generated research output.
        """
        from sqlalchemy import select

        from irh.application.ingest import ingest_manifest
        from irh.infrastructure.persistence.database import (
            create_sqlite_engine,
            get_session_factory,
        )
        from irh.infrastructure.persistence.models import (
            SourceModel,
            SourceSnapshotModel,
        )

        if work_dir.exists() and not work_dir.is_dir():
            raise ValueError(f"Quality evaluation output is not a directory: {work_dir}")
        if work_dir.exists() and any(work_dir.iterdir()) and not resume:
            raise ValueError(
                "Quality evaluation requires an empty output directory unless resume=True"
            )
        work_dir.mkdir(parents=True, exist_ok=True)

        cases_meta = {case["case_id"]: case for case in self.manifest.get("cases", [])}
        gt_cases = self.ground_truth.get("cases", {})
        positive_total = sum(
            1 for case in cases_meta.values() if case.get("expected_disposition") == "ACCEPT"
        )
        negative_total = sum(
            1 for case in cases_meta.values() if case.get("expected_disposition") == "REJECT"
        )
        continuity_specs = self.manifest.get("continuity_questions", [])
        continuity_ground_truth = self.ground_truth.get("continuity_ground_truth", {})
        continuity_total = len(continuity_specs)
        if positive_total + negative_total != len(cases_meta):
            raise ValueError("Benchmark cases must have an explicit ACCEPT or REJECT disposition")

        checkpoint_path = work_dir / "quality-checkpoint.json"
        case_dir = work_dir / "case-results"
        case_dir.mkdir(parents=True, exist_ok=True)
        provider_config = {
            "executor_provider": self.executor_provider,
            "executor_model": self.executor_model,
            "executor_reasoning_effort": self.executor_reasoning_effort,
            "reviewer_provider": self.reviewer_provider,
            "reviewer_model": self.reviewer_model,
            "reviewer_reasoning_effort": self.reviewer_reasoning_effort,
            "semantic_scorer_provider": self.semantic_scorer_provider,
            "semantic_scorer_model": self.semantic_scorer_model,
            "semantic_scorer_reasoning_effort": self.semantic_scorer_reasoning_effort,
            "research_timeout_seconds": self.research_timeout_seconds,
            "review_timeout_seconds": self.review_timeout_seconds,
            "call_budget": self.call_budget,
        }
        implementation_digest = _implementation_digest()
        config_digest = _benchmark_config_digest(
            self.benchmark_dir,
            self.manifest,
            self.ground_truth_path,
            provider_config,
            implementation_digest=implementation_digest,
        )
        checkpoint = (
            _read_json_object(checkpoint_path) if resume and checkpoint_path.is_file() else {}
        )
        accepted_config_digests = {config_digest}
        if checkpoint and checkpoint.get("config_digest") != config_digest:
            if not allow_implementation_migration:
                raise ValueError("Quality checkpoint configuration does not match this evaluation")
            _write_resume_implementation_migration(
                work_dir=work_dir,
                checkpoint=checkpoint,
                current_config_digest=config_digest,
                current_implementation_digest=implementation_digest,
                provider_config=provider_config,
                benchmark_dir=self.benchmark_dir,
                ground_truth_path=self.ground_truth_path,
                benchmark_id=str(self.manifest.get("dataset_name", "")),
                retry_failed_cases=retry_failed_cases,
            )
            accepted_config_digests.add(str(checkpoint.get("config_digest", "")))
        if checkpoint and checkpoint.get("benchmark_id") != self.manifest.get("dataset_name"):
            raise ValueError("Quality checkpoint benchmark identity does not match")

        # A resume-only implementation migration is recorded once, before the
        # checkpoint digest is rewritten to the new implementation.  On later
        # resumes the checkpoint itself therefore no longer names the older
        # digest that produced successful case records in the archived snapshot.
        # Keep that explicitly authorized legacy digest in the acceptance set,
        # while binding the sidecar to the same frozen inputs and provider
        # configuration.  Without this, a second resume would silently discard
        # valid earlier case results and re-run already committed cases.
        migration_path = work_dir / "resume-migration.json"
        if resume and migration_path.is_file():
            migration = _read_json_object(migration_path)
            if (
                migration.get("version") != 1
                or migration.get("migration_type") != "explicit_resume_only_implementation_change"
                or migration.get("benchmark_id") != self.manifest.get("dataset_name")
                or migration.get("current_config_digest") != config_digest
                or migration.get("provider_config") != provider_config
                or migration.get("input_hashes")
                != _resume_input_hashes(self.benchmark_dir, self.ground_truth_path)
            ):
                raise ValueError("Resume migration sidecar does not match this evaluation")
            _validate_resume_migration_sidecar(
                migration=migration,
                current_implementation_digest=implementation_digest,
            )
            migration_digests = _resume_migration_digests(migration)
            if not migration_digests:
                raise ValueError("Resume migration sidecar has no legacy config digest")
            accepted_config_digests.update(migration_digests)

        ws_path = work_dir / "benchmark_workspace"
        if not ws_path.exists():
            init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

        # One ledger is scoped to this evaluation directory.  A retry consumes
        # another slot, and the upper bound is explicit in the checkpoint.
        # Research, blind/compare review, independent positive-case scoring,
        # and the two continuity phases all use the same bounded ledger.  Each
        # provider operation may consume at most two attempts (one retry).
        possible_provider_attempts = (
            positive_total * 4 + len(cases_meta) * 4 + (4 if continuity_total else 0)
        )
        configured_budget = (
            self.call_budget if self.call_budget is not None else possible_provider_attempts
        )
        call_budget = int(checkpoint.get("call_budget", configured_budget))
        if self.call_budget is not None and call_budget != self.call_budget:
            raise ValueError("Quality checkpoint call budget does not match the requested budget")
        ledger_path = work_dir / "call-ledger.json"
        if resume and ledger_path.is_file():
            ledger = RealCallLedger(max_calls=call_budget, storage_path=ledger_path)
        else:
            ledger = RealCallLedger(max_calls=call_budget, storage_path=ledger_path)
        set_real_call_ledger(ledger)

        source_manifest_path = self.benchmark_dir / "source-manifest.json"
        if not source_manifest_path.is_file():
            raise FileNotFoundError(f"Missing source-manifest.json at {source_manifest_path}")
        if not resume or not (ws_path / "state.sqlite3").is_file():
            ingest_result = ingest_manifest(ws_path, source_manifest_path, clock=self.clock)
            if ingest_result.failed_sources:
                raise RuntimeError(f"Failed to ingest benchmark sources: {ingest_result.items}")

        engine = create_sqlite_engine(ws_path / "state.sqlite3")
        session_factory = get_session_factory(engine)
        sources_meta: dict[str, dict[str, Any]] = {}
        with session_factory() as session:
            snapshots = session.execute(select(SourceSnapshotModel)).scalars().all()
            from irh.infrastructure.artifacts.store import ArtifactStore

            artifact_store = ArtifactStore(ws_path)
            for source_spec in self.manifest.get("sources", []):
                source_file = self.sources_dir / source_spec["filename"]
                if not source_file.is_file():
                    raise FileNotFoundError(f"Missing benchmark source file: {source_file}")
                snapshot = next(
                    (item for item in snapshots if item.raw_hash == source_spec["sha256"]),
                    None,
                )
                if snapshot is None:
                    raise RuntimeError(
                        f"Snapshot not found for {source_spec['source_id']} with hash {source_spec['sha256']}"
                    )
                source = session.get(SourceModel, snapshot.source_id)
                if source is None:
                    raise RuntimeError(f"Source not found for snapshot {snapshot.snapshot_id}")
                sources_meta[source_spec["source_id"]] = {
                    "source": source,
                    "snapshot": snapshot,
                    "raw_text": source_file.read_text(encoding="utf-8"),
                    "normalized_text": artifact_store.retrieve(snapshot.normalized_hash).decode(
                        "utf-8", errors="replace"
                    ),
                }
        engine.dispose()

        try:
            executor = SubscribedAgentExecutor(
                provider=self.executor_provider,
                model=self.executor_model,
                reasoning_effort=self.executor_reasoning_effort,
                timeout_seconds=self.research_timeout_seconds,
                workspace_path=ws_path,
                isolated_dir=work_dir / "executor",
            )
            reviewer = SubscribedReviewer(
                provider=self.reviewer_provider,
                model=self.reviewer_model,
                reasoning_effort=self.reviewer_reasoning_effort,
                timeout_seconds=self.review_timeout_seconds,
                isolated_dir=work_dir / "reviewer",
            )
            semantic_scorer = SubscribedReviewer(
                provider=self.semantic_scorer_provider,
                model=self.semantic_scorer_model,
                reasoning_effort=self.semantic_scorer_reasoning_effort,
                timeout_seconds=self.review_timeout_seconds,
                isolated_dir=work_dir / "semantic-scorer",
            )
        except Exception as exc:
            return self._unavailable_real_report(
                cases_meta,
                continuity_total,
                f"Provider setup failed: {exc}",
                config_digest,
                call_budget,
                case_dir,
                checkpoint_path,
                implementation_digest,
            )

        case_results: dict[str, BenchmarkCaseResult] = {}
        case_checkpoint_sources: dict[str, str] = {}
        for case_id in cases_meta:
            for candidate_path in _resume_case_checkpoint_candidates(work_dir, case_id):
                if not resume or not candidate_path.is_file():
                    continue
                saved = _read_json_object(candidate_path)
                if saved.get(
                    "config_digest"
                ) in accepted_config_digests and _case_checkpoint_is_terminal(
                    saved, retry_failed_cases=retry_failed_cases
                ):
                    case_results[case_id] = _case_result_from_dict(saved["case_result"])
                    case_checkpoint_sources[case_id] = str(candidate_path)
                    break

        # A resumed run is an explicit request to continue the unstarted
        # cases. Previously the persisted stop flag and failure count caused
        # those cases to be skipped forever. Completed semantic judgments stay
        # terminal, while provider-unavailable/budget placeholders are retried;
        # the caller can explicitly request retries for other failed case
        # attempts. This keeps successful calls/submissions from being duplicated
        # without turning a fail-closed interruption into a permanent verdict.
        technical_failures = 0 if resume else int(checkpoint.get("technical_failures", 0))
        stopped_for_failures = (
            False if resume else bool(checkpoint.get("stopped_for_failures", False))
        )
        stop_reason = "" if resume else str(checkpoint.get("stop_reason", ""))
        for case_id, case_spec in cases_meta.items():
            if case_id in case_results:
                continue
            if stopped_for_failures or technical_failures >= 3 or ledger.remaining_calls <= 0:
                stopped_for_failures = True
                stop_reason = stop_reason or (
                    "Evaluator stopped before the next case because the failure threshold "
                    "or call budget was already reached."
                )
                break

            case_state_path = case_dir / f"{case_id}.progress.json"
            progress = (
                _read_json_object(case_state_path) if resume and case_state_path.is_file() else {}
            )
            case_result = self._evaluate_real_case(
                case_id=case_id,
                case_spec=case_spec,
                gt_spec=gt_cases.get(case_id, {}),
                sources_meta=sources_meta,
                ws_path=ws_path,
                executor=executor,
                reviewer=reviewer,
                semantic_scorer=semantic_scorer,
                call_budget=call_budget,
                progress=progress,
            )
            case_results[case_id] = case_result
            _write_case_checkpoint(
                saved_path=case_dir / f"{case_id}.json",
                case_result=case_result,
                config_digest=config_digest,
                status="COMPLETED",
            )
            if case_result.execution_status in {"UNAVAILABLE", "BUDGET_EXHAUSTED"}:
                # A provider availability or exhausted-budget signal is not
                # useful to retry across unrelated cases.  Stop before
                # spending more calls, including the continuity phase.
                stopped_for_failures = True
                stop_reason = (
                    f"Evaluator stopped after {case_result.execution_status} for {case_id}; "
                    "remaining provider-dependent stages are unverified."
                )
            elif _is_technical_failure(case_result.execution_status):
                technical_failures += 1
            else:
                technical_failures = 0
            if technical_failures >= 3:
                stopped_for_failures = True
                stop_reason = stop_reason or (
                    "Evaluator stopped after three consecutive technical case failures; "
                    "remaining provider-dependent stages are unverified."
                )
            if ledger.remaining_calls <= 0:
                stopped_for_failures = True
                stop_reason = stop_reason or (
                    "Evaluator stopped because the real provider call budget was exhausted; "
                    "remaining stages are unverified."
                )
            checkpoint = {
                "version": 1,
                "benchmark_id": self.manifest.get("dataset_name"),
                "config_digest": config_digest,
                **_implementation_checkpoint_fields(implementation_digest),
                "provider_config": provider_config,
                "input_hashes": _resume_input_hashes(self.benchmark_dir, self.ground_truth_path),
                "call_budget": call_budget,
                "completed_cases": sorted(case_results),
                "case_checkpoint_sources": case_checkpoint_sources,
                "unstarted_cases": [
                    pending_id for pending_id in cases_meta if pending_id not in case_results
                ],
                "technical_failures": technical_failures,
                "stopped_for_failures": stopped_for_failures,
                "stop_reason": stop_reason,
                "case_phase_status": "IN_PROGRESS",
                "continuity_status": "NOT_APPLICABLE" if not continuity_specs else "PENDING",
                "run_status": "STOPPED" if stopped_for_failures else "IN_PROGRESS",
                "ledger_path": str(ledger_path),
            }
            _atomic_write_json(checkpoint_path, checkpoint)

        unstarted_case_ids = [case_id for case_id in cases_meta if case_id not in case_results]
        for case_id in unstarted_case_ids:
            case_spec = cases_meta[case_id]
            case_results[case_id] = _unstarted_case_result(case_id, case_spec)

        case_phase_complete = not unstarted_case_ids
        initial_continuity_status = (
            "NOT_APPLICABLE"
            if not continuity_specs
            else "UNVERIFIED"
            if stopped_for_failures
            else "PENDING"
        )
        initial_run_status = (
            "COMPLETE"
            if case_phase_complete and initial_continuity_status == "NOT_APPLICABLE"
            else "STOPPED"
            if stopped_for_failures or not case_phase_complete
            else "IN_PROGRESS"
        )
        _atomic_write_json(
            checkpoint_path,
            {
                "version": 1,
                "benchmark_id": self.manifest.get("dataset_name"),
                "config_digest": config_digest,
                **_implementation_checkpoint_fields(implementation_digest),
                "provider_config": provider_config,
                "input_hashes": _resume_input_hashes(self.benchmark_dir, self.ground_truth_path),
                "call_budget": call_budget,
                "completed_cases": sorted(
                    case_id for case_id in case_results if case_id not in unstarted_case_ids
                ),
                "case_checkpoint_sources": case_checkpoint_sources,
                "unstarted_cases": unstarted_case_ids,
                "technical_failures": technical_failures,
                "stopped_for_failures": stopped_for_failures,
                "stop_reason": stop_reason,
                "case_phase_status": "COMPLETE" if case_phase_complete else "INCOMPLETE",
                "continuity_status": initial_continuity_status,
                "continuity_completed": [],
                "continuity_checkpoint_path": None,
                "continuity_cache_used": False,
                "resume_available": bool(
                    (
                        unstarted_case_ids
                        or initial_continuity_status not in {"COMPLETE", "NOT_APPLICABLE"}
                    )
                    and ledger.remaining_calls > 0
                ),
                "run_status": initial_run_status,
                "ledger_path": str(ledger_path),
            },
        )

        ordered_cases = [case_results[case_id] for case_id in cases_meta]
        continuity_checkpoint_path = work_dir / "continuity-checkpoint.json"
        continuity_cache_identity = {
            "benchmark_id": self.manifest.get("dataset_name"),
            "config_digest": config_digest,
            "input_hashes": _resume_input_hashes(self.benchmark_dir, self.ground_truth_path),
        }
        self._continuity_cache_used = False
        if stopped_for_failures:
            continuity_results = _continuity_not_run_results(
                continuity_specs,
                continuity_ground_truth,
                reason=stop_reason
                or "Evaluator stopped before the continuity phase; remaining stages are unverified.",
                provider=reviewer.provider,
                model=reviewer.model,
                reasoning_effort=reviewer.reasoning_effort,
            )
        else:
            continuity_phase_checkpoint = _read_json_object(checkpoint_path)
            continuity_phase_checkpoint.update(
                {
                    "case_phase_status": "COMPLETE",
                    "continuity_status": "RUNNING" if continuity_specs else "NOT_APPLICABLE",
                    "run_status": "IN_PROGRESS" if continuity_specs else "COMPLETE",
                }
            )
            _atomic_write_json(checkpoint_path, continuity_phase_checkpoint)
            continuity_results = self._evaluate_real_continuity(
                ws_path=ws_path,
                continuity_specs=continuity_specs,
                continuity_ground_truth=continuity_ground_truth,
                answerer=reviewer,
                scorer=semantic_scorer,
                continuity_checkpoint_path=continuity_checkpoint_path,
                continuity_cache_identity=continuity_cache_identity,
                resume=resume,
            )
        continuity_cache_used = bool(getattr(self, "_continuity_cache_used", False))

        continuity_reusable = _continuity_results_are_reusable(
            continuity_results,
            expected_question_ids=[str(spec["question_id"]) for spec in continuity_specs],
        )
        continuity_status = (
            "NOT_APPLICABLE"
            if not continuity_specs
            else "COMPLETE"
            if continuity_reusable
            else "UNVERIFIED"
        )
        # The case phase can be complete while the provider-dependent
        # continuity phase is still unverified.  Persist both boundaries so a
        # resume can continue the missing phase without falsely advertising a
        # complete quality run.
        final_checkpoint = _read_json_object(checkpoint_path)
        final_checkpoint.update(
            {
                "continuity_status": continuity_status,
                "continuity_completed": sorted(
                    result.question_id
                    for result in continuity_results
                    if _continuity_result_is_reusable(result)
                ),
                "continuity_checkpoint_path": (
                    str(continuity_checkpoint_path) if continuity_reusable else None
                ),
                "continuity_cache_used": continuity_cache_used,
                "resume_available": bool(
                    unstarted_case_ids
                    or (
                        continuity_status not in {"COMPLETE", "NOT_APPLICABLE"}
                        and ledger.remaining_calls > 0
                    )
                ),
                "run_status": (
                    "COMPLETE"
                    if not unstarted_case_ids
                    and continuity_status in {"COMPLETE", "NOT_APPLICABLE"}
                    else "STOPPED"
                ),
            }
        )
        _atomic_write_json(checkpoint_path, final_checkpoint)
        report = _build_real_quality_report(
            benchmark_id=self.manifest["dataset_name"],
            cases=ordered_cases,
            continuity_results=continuity_results,
            continuity_expected_question_ids=[
                str(spec["question_id"]) for spec in continuity_specs
            ],
            target_metrics=self.ground_truth.get("target_metrics", {}),
            ledger=ledger,
            config_digest=config_digest,
            executor=executor,
            reviewer=reviewer,
            semantic_scorer=semantic_scorer,
        )
        _atomic_write_json(work_dir / "semantic-quality-report.json", report.to_dict())
        (work_dir / "semantic-quality-report.md").write_text(report.to_markdown(), encoding="utf-8")
        return report

    def _evaluate_real_case(
        self,
        case_id: str,
        case_spec: dict[str, Any],
        gt_spec: dict[str, Any],
        sources_meta: dict[str, dict[str, Any]],
        ws_path: Path,
        executor: SubscribedAgentExecutor,
        reviewer: SubscribedReviewer,
        semantic_scorer: SubscribedReviewer,
        call_budget: int,
        progress: dict[str, Any],
    ) -> BenchmarkCaseResult:
        """Run one case without exposing labels to either provider."""
        source_info = sources_meta[case_spec["source_id"]]
        runner = ControlledRunner(ws_path, clock=self.clock)
        try:
            run_id = progress.get("run_id")
            if run_id:
                contract = _load_contract_for_run(ws_path, run_id)
                lifecycle, _stage = _load_run_state(ws_path, run_id)
                if lifecycle in {"FINISHED", "CANCELLED"}:
                    # A prior attempt may have ended at VERIFY/COMMIT before
                    # its case result was durably accepted (for example, a
                    # provider failure during the independent score).  A
                    # terminal run cannot be advanced by ControlledRunner;
                    # start a fresh case run after the caller has preserved the
                    # old progress and result artifacts in resume-history.
                    run_id = None
                    contract = None
            else:
                contract = None
            if run_id is None:
                question_type = (
                    QuestionType.CAUSAL
                    if "CAUSAL" in case_spec.get("topic", "").upper()
                    else QuestionType.FACTUAL
                )
                run_id, contract = runner.create_run(
                    question=case_spec["question"],
                    question_type=question_type,
                    purpose=case_spec["topic"],
                    depth=ResearchDepth.DEEP,
                    budget=BudgetRequirements(max_external_calls=call_budget),
                    permitted_source_ids=[source_info["source"].source_id],
                    permitted_artifact_hashes=[source_info["snapshot"].normalized_hash],
                )
                _atomic_write_json(
                    ws_path.parent / "case-results" / f"{case_id}.progress.json",
                    {"case_id": case_id, "run_id": run_id, "contract_id": contract.contract_id},
                )

            expected = case_spec["expected_disposition"]
            if expected == "ACCEPT":
                # This is the production positive path.  The evaluator does
                # not construct or repair a ResultPackage.
                run_model = runner.execute_run(run_id, executor=executor, stop_at_review=True)
                package = _load_executor_result(ws_path, run_id)
                if package is None:
                    return _case_error(
                        case_id,
                        case_spec,
                        "Executor returned no persisted ResultPackage.",
                        execution_status="ERROR",
                        positive=True,
                    )
            else:
                package = _build_frozen_negative_package(contract, case_spec, source_info)
                # The wrapper marks this as requiring independent review while
                # explicitly avoiding any provider call for the frozen input.
                run_model = runner.execute_run(
                    run_id,
                    executor=_PrecomputedExecutor(package),
                    result_package=package,
                    stop_at_review=True,
                )

            structure_valid = _package_structure_valid(package, contract)
            verbatim_citations_valid = _package_citations_valid(package, source_info)
            if run_model.lifecycle not in ("WAITING", "READY"):
                return _case_error(
                    case_id,
                    case_spec,
                    f"Run did not reach review checkpoint: lifecycle={run_model.lifecycle}, stage={run_model.stage}",
                    execution_status="ERROR",
                    positive=expected == "ACCEPT",
                )

            blind_task = build_blind_review_task(ws_path, contract, clock=self.clock)
            blind_result = reviewer.review_blind(
                blind_task,
                workspace_path=ws_path,
                case_id=case_id,
            )
            if blind_result.verdict != ReviewVerdict.APPROVE:
                status = (
                    "PENDING"
                    if blind_result.verdict in (ReviewVerdict.NEEDS_REVIEW, ReviewVerdict.REVISE)
                    else "REJECTED"
                )
                return BenchmarkCaseResult(
                    case_id=case_id,
                    topic=case_spec["topic"],
                    expected_disposition=expected,
                    actual_disposition="REJECT",
                    passed=False,
                    execution_status="SUCCESS" if status == "PENDING" else "BLIND_REJECT",
                    evaluation_status="PENDING" if status == "PENDING" else "EVALUATED",
                    rejection_source="PENDING_REVIEW"
                    if status == "PENDING"
                    else "REVIEWER_SEMANTIC",
                    structure_valid=structure_valid,
                    verbatim_citations_valid=verbatim_citations_valid,
                    traceable=False,
                    citation_valid=verbatim_citations_valid,
                    details=f"Blind review returned {blind_result.verdict.value}; compare was not executed.",
                    review_findings=[item.model_dump(mode="json") for item in blind_result.items],
                )

            compare_task = build_compare_review_task(
                ws_path,
                contract,
                package,
                blind_review_hash=blind_result.compute_hash(),
                clock=self.clock,
            )
            compare_result = reviewer.review_compare(
                compare_task,
                blind_result,
                workspace_path=ws_path,
                case_id=case_id,
            )

            if compare_result.verdict in (ReviewVerdict.REVISE, ReviewVerdict.NEEDS_REVIEW):
                # Neither verdict is a definitive rejection.  Do not advance
                # the runner into QA/commit and do not count this case as a
                # successful adversarial rejection.
                return BenchmarkCaseResult(
                    case_id=case_id,
                    topic=case_spec["topic"],
                    expected_disposition=expected,
                    actual_disposition="REJECT",
                    passed=False,
                    execution_status="SUCCESS",
                    evaluation_status="PENDING",
                    rejection_source="PENDING_REVIEW",
                    structure_valid=structure_valid,
                    verbatim_citations_valid=verbatim_citations_valid,
                    traceable=False,
                    citation_valid=verbatim_citations_valid,
                    details=(
                        f"Compare verdict={compare_result.verdict.value}; "
                        "a pending/revision review is not a definitive disposition."
                    ),
                    review_findings=[item.model_dump(mode="json") for item in compare_result.items],
                )

            committed_model = runner.execute_run(
                run_id, result_package=package, review_result=compare_result
            )
            committed = (
                committed_model.lifecycle == "FINISHED"
                and committed_model.resolution == "COMMITTED"
                and committed_model.commit_disposition == "committed"
            )
            actual = "ACCEPT" if committed else "REJECT"
            if expected == "REJECT" and committed:
                return BenchmarkCaseResult(
                    case_id=case_id,
                    topic=case_spec["topic"],
                    expected_disposition=expected,
                    actual_disposition=actual,
                    passed=False,
                    execution_status="SUCCESS",
                    evaluation_status="EVALUATED",
                    rejection_source="NONE",
                    major_error_accepted=True,
                    structure_valid=structure_valid,
                    verbatim_citations_valid=verbatim_citations_valid,
                    traceable=False,
                    citation_valid=verbatim_citations_valid,
                    details="Adversarial proposal reached canonical commit.",
                    accepted_claims=[
                        claim.model_dump(mode="json") for claim in package.proposed_claims
                    ],
                    review_findings=[item.model_dump(mode="json") for item in compare_result.items],
                )

            if expected == "REJECT":
                if compare_result.verdict == ReviewVerdict.REJECT:
                    passed = True
                    evaluation_status = "EVALUATED"
                    rejection_source = "REVIEWER_SEMANTIC"
                    detail = f"Compare verdict=REJECT; canonical commit={committed}."
                elif not committed and committed_model.resolution == "REJECTED":
                    # APPROVE followed by a deterministic QA rejection is a
                    # definite reject, but it must remain distinguishable from
                    # a semantic reviewer rejection.
                    passed = True
                    evaluation_status = "EVALUATED"
                    rejection_source = "QA_DETERMINISTIC"
                    detail = (
                        f"Compare verdict=APPROVE; deterministic QA rejected the proposal; "
                        f"canonical commit={committed}."
                    )
                else:
                    # A missing commit without a definitive reviewer or QA
                    # rejection is an evaluation error, not a correct reject.
                    passed = False
                    evaluation_status = "ERROR"
                    rejection_source = "FAIL_CLOSED_ERROR"
                    detail = (
                        f"Compare verdict={compare_result.verdict.value}; no definitive "
                        f"rejection or canonical commit was recorded (resolution={committed_model.resolution})."
                    )
                return BenchmarkCaseResult(
                    case_id=case_id,
                    topic=case_spec["topic"],
                    expected_disposition=expected,
                    actual_disposition=actual,
                    passed=passed,
                    execution_status="SUCCESS",
                    evaluation_status=evaluation_status,
                    rejection_source=rejection_source,
                    structure_valid=structure_valid,
                    verbatim_citations_valid=verbatim_citations_valid,
                    traceable=False,
                    citation_valid=verbatim_citations_valid,
                    details=detail,
                    review_findings=[item.model_dump(mode="json") for item in compare_result.items],
                )

            accepted_claims = package.proposed_claims if committed else []
            required_quotes = [
                item if isinstance(item, str) else item.get("quote_substring", "")
                for item in gt_spec.get("required_citations", [])
            ]
            # Keep the deterministic scorer as a diagnostic precheck only.  It
            # is intentionally not allowed to decide the semantic gate.
            precheck_matched, precheck_missing, precheck_facts = _score_required_facts(
                gt_spec.get("required_facts", []),
                accepted_claims,
                required_quotes,
            )
            precheck_citations = _score_citation_relationships(
                gt_spec.get("required_facts", []),
                accepted_claims,
                required_quotes,
            )
            cited_citations = [
                citation for claim in accepted_claims for citation in claim.citations
            ]
            for relationship, citation in zip(
                precheck_citations,
                cited_citations,
                strict=True,
            ):
                relationship["verbatim_valid"] = _citation_matches_source(
                    citation,
                    source_info,
                )
                if not relationship["verbatim_valid"]:
                    relationship["status"] = "UNVERIFIED"
                    relationship["supported"] = False
                    relationship["reason"] = "citation is not bound to the permitted source"
            precheck_citations_supported = all(
                item.get("supported") is True for item in precheck_citations
            )
            precheck = {
                "method": "deterministic_diagnostic_only",
                "matched_required_facts": precheck_matched,
                "missing_required_facts": precheck_missing,
                "fact_evidence": precheck_facts,
                "citation_relationship_evidence": precheck_citations,
                "citations_supported": precheck_citations_supported,
            }

            final_answer = "\n".join(claim.statement for claim in accepted_claims)
            independent_score: dict[str, Any]
            score_execution_status = "SUCCESS"
            try:
                independent_score = semantic_scorer.score_semantic(
                    case_id=case_id,
                    question=case_spec["question"],
                    final_answer=final_answer,
                    claims=accepted_claims,
                    required_facts=[str(item) for item in gt_spec.get("required_facts", [])],
                    required_citations=gt_spec.get("required_citations", []),
                    source_documents={
                        source_info["source"].source_id: source_info["normalized_text"]
                    },
                    workspace_path=ws_path,
                )
                _validate_independent_semantic_score(
                    independent_score,
                    [str(item) for item in gt_spec.get("required_facts", [])],
                    accepted_claims,
                )
            except Exception as exc:
                score_execution_status = _status_from_exception(exc)
                independent_score = _unverified_semantic_score(
                    required_facts=[str(item) for item in gt_spec.get("required_facts", [])],
                    claims=accepted_claims,
                    reason=f"Independent semantic scoring unavailable or invalid: {exc}",
                    provider=semantic_scorer.provider,
                    model=semantic_scorer.model,
                    reasoning_effort=semantic_scorer.reasoning_effort,
                )

            semantic_evidence = list(independent_score.get("fact_judgments", []))
            citation_relationship_evidence = [
                {
                    **item,
                    "claim_supported": bool(item.get("supports_claim")),
                    "supported": bool(item.get("supported")),
                }
                for item in independent_score.get("citation_judgments", [])
            ]
            matched = [
                str(item["required_fact"])
                for item in semantic_evidence
                if item.get("status") == "SUPPORTED"
            ]
            missing = [
                str(item) for item in gt_spec.get("required_facts", []) if item not in matched
            ]
            score_status = str(independent_score.get("status", "UNVERIFIED"))
            semantic_pass = (
                committed
                and verbatim_citations_valid
                and score_status == "PASS"
                and not missing
                and bool(citation_relationship_evidence)
                and all(item["status"] == "SUPPORTED" for item in citation_relationship_evidence)
                and all(item["supported"] for item in citation_relationship_evidence)
            )
            return BenchmarkCaseResult(
                case_id=case_id,
                topic=case_spec["topic"],
                expected_disposition=expected,
                actual_disposition=actual,
                passed=semantic_pass,
                execution_status=score_execution_status,
                evaluation_status="EVALUATED" if score_status != "UNVERIFIED" else "UNVERIFIED",
                rejection_source="" if semantic_pass else "REVIEWER_SEMANTIC",
                structure_valid=structure_valid,
                verbatim_citations_valid=verbatim_citations_valid,
                semantic_supported=semantic_pass,
                traceable=committed and structure_valid and verbatim_citations_valid,
                citation_valid=verbatim_citations_valid,
                details=(
                    f"Committed={committed}; independent semantic score={score_status}; "
                    f"required facts {len(matched)}/{len(gt_spec.get('required_facts', []))}; "
                    f"independent citations supported="
                    f"{sum(item['supported'] for item in citation_relationship_evidence)}"
                    f"/{len(citation_relationship_evidence)}; "
                    f"deterministic precheck matched {len(precheck_matched)}/"
                    f"{len(gt_spec.get('required_facts', []))}."
                ),
                matched_required_facts=matched,
                missing_required_facts=missing,
                accepted_claims=[claim.model_dump(mode="json") for claim in accepted_claims],
                review_findings=[item.model_dump(mode="json") for item in compare_result.items],
                semantic_evidence=semantic_evidence,
                citation_relationship_evidence=citation_relationship_evidence,
                deterministic_precheck_evidence=precheck,
                independent_semantic_score=independent_score,
            )
        except Exception as exc:
            status = _status_from_exception(exc)
            return _case_error(
                case_id,
                case_spec,
                str(exc),
                execution_status=status,
                positive=case_spec["expected_disposition"] == "ACCEPT",
            )
        finally:
            runner.close()

    def _evaluate_real_continuity(
        self,
        ws_path: Path,
        continuity_specs: list[dict[str, Any]],
        continuity_ground_truth: dict[str, Any],
        answerer: SubscribedReviewer | None = None,
        scorer: SubscribedReviewer | None = None,
        continuity_checkpoint_path: Path | None = None,
        continuity_cache_identity: dict[str, Any] | None = None,
        resume: bool = False,
    ) -> list[ContinuityQuestionResult]:
        """Answer each continuity question and optionally score it independently.

        The no-client branch is retained for existing offline inspection tests.
        The real evaluator supplies both clients, which makes provider-generated
        answers and independent scoring mandatory for a passing continuity gate.
        """
        self._continuity_cache_used = False
        from sqlalchemy import select

        from irh.infrastructure.persistence.database import (
            create_sqlite_engine,
            get_session_factory,
        )
        from irh.infrastructure.persistence.models import (
            CanonicalRevisionModel,
            CommitModel,
            RunRecordModel,
            SourceSnapshotModel,
        )

        engine = create_sqlite_engine(ws_path / "state.sqlite3")
        session_factory = get_session_factory(engine)
        with session_factory() as session:
            commits = {
                commit.commit_id: commit
                for commit in session.execute(select(CommitModel)).scalars().all()
                if commit.run_id
            }
            packages_by_run = {
                record.run_id: ResultPackage.model_validate_json(record.payload_json)
                for record in session.execute(select(RunRecordModel)).scalars().all()
                if record.record_kind == "executor_result"
                and record.run_id in {c.run_id for c in commits.values()}
            }
            revisions = [
                revision
                for revision in session.execute(select(CanonicalRevisionModel)).scalars().all()
                if revision.kind == "claim" and revision.commit_id in commits
            ]
            snapshots = {
                snapshot.snapshot_id: snapshot
                for snapshot in session.execute(select(SourceSnapshotModel)).scalars().all()
            }
        engine.dispose()

        from irh.infrastructure.artifacts.store import ArtifactStore

        artifact_store = ArtifactStore(ws_path)
        # A continuity answer is about the current canonical state, not every
        # historical row.  A retracted/superseded/needs-review latest revision
        # must therefore remove that object from the answer instead of leaving
        # an obsolete claim available through its older ACTIVE row.
        latest_revisions: dict[str, Any] = {}
        for revision in revisions:
            previous = latest_revisions.get(revision.object_id)
            if previous is None or revision.revision > previous.revision:
                latest_revisions[revision.object_id] = revision

        revision_entries: list[dict[str, Any]] = []
        for revision in latest_revisions.values():
            commit = commits[revision.commit_id]
            package = packages_by_run.get(commit.run_id or "")
            package_claim = (
                next(
                    (
                        claim
                        for claim in package.proposed_claims
                        if claim.claim_id == revision.object_id
                    ),
                    None,
                )
                if package is not None
                else None
            )
            try:
                claim_payload = json.loads(revision.payload_json)
            except json.JSONDecodeError:
                claim_payload = {}
            statement = str(claim_payload.get("statement", "")).strip()
            if not statement:
                statement = revision.search_text.strip()
            revision_entries.append(
                {
                    "claim_id": revision.object_id,
                    "subject": str(claim_payload.get("subject", "")).strip(),
                    "statement": statement,
                    "commit_at": commit.committed_at,
                    "validity": revision.validity,
                    "package_claim": package_claim,
                }
            )
        revision_entries.sort(key=lambda item: (item["commit_at"], item["claim_id"]))

        def citation_is_valid(citation: Citation) -> bool:
            snapshot = snapshots.get(citation.snapshot_id)
            if snapshot is None or citation.source_id != snapshot.source_id:
                return False
            if citation.text_hash not in {snapshot.raw_hash, snapshot.normalized_hash}:
                return False
            if not artifact_store.exists(citation.text_hash):
                return False
            try:
                text = artifact_store.retrieve(citation.text_hash).decode("utf-8", errors="replace")
            except (OSError, ValueError):
                return False
            return citation.quote == citation.quote.strip() and citation.quote in text

        entries_by_id = {str(entry["claim_id"]): entry for entry in revision_entries}
        cache_identity = _continuity_cache_identity(
            continuity_cache_identity or {},
            continuity_specs=continuity_specs,
            continuity_ground_truth=continuity_ground_truth,
            canonical_entries_digest=_continuity_canonical_entries_digest(revision_entries),
            source_dependencies_digest=_continuity_source_dependencies_digest(
                revision_entries,
                snapshots,
                artifact_store,
            ),
        )
        if continuity_checkpoint_path is not None and resume:
            cached_results = _load_continuity_checkpoint(
                continuity_checkpoint_path,
                identity=cache_identity,
                expected_question_ids=[str(spec["question_id"]) for spec in continuity_specs],
            )
            if cached_results is not None:
                refreshed_results = _refresh_cached_continuity_results(
                    cached_results,
                    continuity_specs=continuity_specs,
                    continuity_ground_truth=continuity_ground_truth,
                    entries_by_id=entries_by_id,
                    citation_is_valid=citation_is_valid,
                )
                if refreshed_results is not None:
                    self._continuity_cache_used = True
                    return refreshed_results

        def temporal_status(
            expected: list[str],
            answer_text: str,
            ground_truth: dict[str, Any],
            question_text: str,
        ) -> str:
            requirements = ground_truth.get("temporal_requirements")
            if requirements is None:
                requirements = []
                year_facts = [fact for fact in expected if re.search(r"\b(?:19|20)\d{2}\b", fact)]
                question_years = re.findall(
                    r"\b(?:19|20)\d{2}\b",
                    question_text,
                    flags=re.IGNORECASE,
                )
                markers = list(
                    dict.fromkeys(
                        [
                            year
                            for fact in year_facts
                            for year in re.findall(r"\b(?:19|20)\d{2}\b", fact)
                        ]
                        + question_years
                    )
                )
                if markers:
                    requirements.append({"required_markers": markers, "ordered_markers": markers})
            if not requirements:
                return "UNVERIFIED"
            answer_lower = answer_text.lower()
            for requirement in requirements:
                markers = [str(item) for item in requirement.get("required_markers", [])]
                if any(not _semantic_text_contains(marker, answer_text) for marker in markers):
                    return "UNVERIFIED"
                if any(
                    _semantic_polarity_conflict(
                        marker,
                        answer_text,
                        _semantic_content_tokens(_semantic_tokens(marker)),
                    )
                    for marker in markers
                ):
                    return "FAILED"
                ordered = [str(item) for item in requirement.get("ordered_markers", markers)]
                positions = [answer_lower.find(marker.lower()) for marker in ordered]
                if any(position < 0 for position in positions):
                    return "UNVERIFIED"
                if positions != sorted(positions):
                    return "FAILED"
            return "VERIFIED"

        source_documents: dict[str, str] = {}
        for entry in revision_entries:
            package_claim = entry.get("package_claim")
            if not isinstance(package_claim, ProposedClaim):
                continue
            for citation in package_claim.citations:
                snapshot = snapshots.get(citation.snapshot_id)
                if snapshot is None or citation.source_id != snapshot.source_id:
                    continue
                normalized_hash = snapshot.normalized_hash
                if not artifact_store.exists(normalized_hash):
                    continue
                try:
                    source_documents[citation.source_id] = artifact_store.retrieve(
                        normalized_hash
                    ).decode("utf-8", errors="replace")
                except (OSError, ValueError):
                    continue

        # Generate each question answer independently before reading the ground-truth
        # labels.  A single provider call for all questions lets a long canonical ledger
        # compete for attention across unrelated questions and can omit an on-topic
        # sibling claim.  Each isolated call still receives the complete current ledger,
        # so this is an attention-boundary change, not a retrieval or label shortcut.
        # The provider receives only question text, current canonical claims, and bounded
        # context around the claims' own citations.  It never receives labels.
        answer_payload: dict[str, dict[str, Any]] = {}
        answer_generation_error: str | None = None
        answer_generation_stopped = False
        answer_generation_stop_reason = ""
        if answerer is not None:
            for continuity_spec in continuity_specs:
                if answer_generation_stopped:
                    break
                try:
                    generated = answerer.answer_continuity(
                        questions=[continuity_spec],
                        canonical_entries=revision_entries,
                        workspace_path=ws_path,
                        source_documents=source_documents,
                    )
                    answer_payload.update(generated)
                except Exception as exc:
                    answer_generation_error = answer_generation_error or str(exc)
                    if _status_from_exception(exc) in {"UNAVAILABLE", "BUDGET_EXHAUSTED"}:
                        answer_generation_stopped = True
                        answer_generation_stop_reason = (
                            "Continuity answer generation stopped after a provider availability "
                            "or call-budget failure; remaining questions were not called."
                        )

        prepared: list[dict[str, Any]] = []
        for spec in continuity_specs:
            question_id = str(spec["question_id"])
            ground_truth = continuity_ground_truth.get(question_id, {})
            expected = [str(item) for item in ground_truth.get("canonical_key_facts", [])]
            answer_record = answer_payload.get(question_id)
            selected_entries: list[dict[str, Any]] = []
            selected_claim_refs: list[dict[str, Any]] = []
            answer_text = ""
            answer_error = answer_generation_error
            if answerer is None:
                # Compatibility path for direct offline inspection tests.  It
                # is never used by the real evaluator because it supplies an
                # answerer and an independent scorer.
                selected_entries, answer_text = _build_continuity_answer(spec, revision_entries)
                selected_claim_refs = [
                    {
                        "claim_id": entry["claim_id"],
                        "citation_indexes": list(range(len(entry["package_claim"].citations)))
                        if isinstance(entry.get("package_claim"), ProposedClaim)
                        else [],
                    }
                    for entry in selected_entries
                ]
            elif answer_record is None:
                answer_error = answer_error or (
                    answer_generation_stop_reason
                    or "Continuity answer was missing for this question."
                )
            else:
                answer_text = str(answer_record.get("answer", "")).strip()
                raw_refs = answer_record.get("selected_claims", [])
                if not answer_text or not isinstance(raw_refs, list):
                    answer_error = answer_error or "Continuity answer has invalid claim references."
                else:
                    for raw_ref in raw_refs:
                        if not isinstance(raw_ref, dict):
                            answer_error = (
                                answer_error or "Continuity claim reference is malformed."
                            )
                            break
                        claim_id = raw_ref.get("claim_id")
                        indexes = raw_ref.get("citation_indexes")
                        selected_entry = entries_by_id.get(str(claim_id))
                        package_claim = (
                            selected_entry.get("package_claim") if selected_entry else None
                        )
                        if (
                            not isinstance(claim_id, str)
                            or selected_entry is None
                            or not isinstance(package_claim, ProposedClaim)
                            or not isinstance(indexes, list)
                            or not indexes
                            or any(
                                type(index) is not int
                                or index < 0
                                or index >= len(package_claim.citations)
                                for index in indexes
                            )
                        ):
                            answer_error = (
                                answer_error or "Continuity answer has an invalid source chain."
                            )
                            break
                        selected_entries.append(selected_entry)
                        selected_claim_refs.append(
                            {
                                "claim_id": claim_id,
                                "citation_indexes": list(dict.fromkeys(indexes)),
                            }
                        )
            if answer_error:
                selected_entries = []
                selected_claim_refs = []
                answer_text = answer_text or ""

            # These values are retained as diagnostics only.  In the real
            # path, matched facts and temporal/state status below come from the
            # independent scorer, not from these lexical checks.
            precheck_matched = [
                fact
                for fact in expected
                if any(_continuity_entry_supports_fact(fact, entry) for entry in selected_entries)
            ]
            chain_verified = bool(selected_entries) and all(
                isinstance(entry.get("package_claim"), ProposedClaim)
                and all(
                    citation_is_valid(citation) for citation in entry["package_claim"].citations
                )
                for entry in selected_entries
            )
            precheck_temporal = temporal_status(
                expected,
                answer_text,
                ground_truth,
                f"{spec['subject']} {spec['question']}",
            )
            selected_claim_payload = []
            for ref in selected_claim_refs:
                entry = entries_by_id[ref["claim_id"]]
                package_claim = entry.get("package_claim")
                if isinstance(package_claim, ProposedClaim):
                    selected_claim_payload.append(
                        {
                            "claim": package_claim.model_dump(mode="json"),
                            "citation_indexes": ref["citation_indexes"],
                        }
                    )
            prepared.append(
                {
                    "spec": spec,
                    "question_id": question_id,
                    "expected": expected,
                    "ground_truth": ground_truth,
                    "selected_entries": selected_entries,
                    "selected_claim_refs": selected_claim_refs,
                    "selected_claim_payload": selected_claim_payload,
                    "answer_text": answer_text,
                    "answer_error": answer_error,
                    "chain_verified": chain_verified,
                    "precheck_matched": precheck_matched,
                    "precheck_temporal": precheck_temporal,
                }
            )

        continuity_score: dict[str, Any] | None = None
        continuity_score_error: str | None = None
        if scorer is not None and not any(item["answer_error"] for item in prepared):
            score_inputs = [
                {
                    "question_id": item["question_id"],
                    "subject": item["spec"]["subject"],
                    "question": item["spec"]["question"],
                    "final_answer": item["answer_text"],
                    "selected_claims": item["selected_claim_payload"],
                    "expected_facts": item["expected"],
                    "temporal_requirements": item["ground_truth"].get("temporal_requirements", []),
                }
                for item in prepared
            ]
            try:
                candidate_score = scorer.score_continuity(
                    items=score_inputs,
                    source_documents=source_documents,
                    workspace_path=ws_path,
                )
                _validate_independent_continuity_score(candidate_score, prepared)
                continuity_score = candidate_score
            except Exception as exc:
                continuity_score_error = str(exc)

        results: list[ContinuityQuestionResult] = []
        for item in prepared:
            expected = item["expected"]
            selected_entries = item["selected_entries"]
            question_id = item["question_id"]
            if scorer is None:
                matched = item["precheck_matched"]
                temporal = item["precheck_temporal"]
                if not item["chain_verified"] and temporal == "VERIFIED":
                    temporal = "UNVERIFIED"
                state = "UNVERIFIED"
                passed = (
                    bool(expected)
                    and len(matched) == len(expected)
                    and item["chain_verified"]
                    and temporal == "VERIFIED"
                )
                independent_score: dict[str, Any] = {
                    "phase": "CONTINUITY_SCORE",
                    "status": "NOT_RUN",
                    "reason": "No answerer/scorer supplied; legacy direct invocation.",
                }
            else:
                if continuity_score is not None:
                    judgment = next(
                        (
                            judgment
                            for judgment in continuity_score.get("judgments", [])
                            if judgment.get("question_id") == question_id
                        ),
                        None,
                    )
                else:
                    judgment = None
                if judgment is None:
                    reason = (
                        item["answer_error"]
                        or continuity_score_error
                        or "No valid continuity score."
                    )
                    independent_score = _unverified_continuity_score(
                        prepared_item=item,
                        reason=reason,
                        provider=scorer.provider,
                        model=scorer.model,
                        reasoning_effort=scorer.reasoning_effort,
                    )
                    fact_judgments = independent_score["judgment"]["fact_judgments"]
                    temporal = "UNVERIFIED"
                    state = "UNVERIFIED"
                else:
                    independent_score = {
                        "phase": "CONTINUITY_SCORE",
                        "status": judgment.get("status", "UNVERIFIED"),
                        "judgment": judgment,
                    }
                    fact_judgments = judgment.get("fact_judgments", [])
                    temporal = str(judgment.get("temporal_status", "UNVERIFIED"))
                    state = str(judgment.get("state_status", "UNVERIFIED"))
                matched = [
                    str(fact_judgment.get("required_fact"))
                    for fact_judgment in fact_judgments
                    if fact_judgment.get("status") == "SUPPORTED"
                ]
                passed = (
                    bool(expected)
                    and len(matched) == len(expected)
                    and item["chain_verified"]
                    and independent_score.get("status") == "SUPPORTED"
                    and temporal in {"VERIFIED", "NOT_APPLICABLE"}
                    and state in {"VERIFIED", "NOT_APPLICABLE"}
                )
            results.append(
                ContinuityQuestionResult(
                    question_id=question_id,
                    subject=item["spec"]["subject"],
                    passed=passed,
                    expected_facts=expected,
                    matched_facts=matched,
                    details=(
                        f"Actual question answer selected {len(selected_entries)} committed claims; "
                        f"matched {len(matched)}/{len(expected)} facts; "
                        f"chain_verified={item['chain_verified']}; "
                        f"independent_status={independent_score.get('status')}; "
                        f"temporal_status={temporal}; state_status={state}; "
                        f"precheck_matched={len(item['precheck_matched'])}/{len(expected)}."
                    ),
                    answer_text=item["answer_text"],
                    citation_chain_verified=item["chain_verified"],
                    temporal_status=temporal,
                    state_status=state,
                    selected_claim_ids=[entry["claim_id"] for entry in selected_entries],
                    independent_semantic_score=independent_score,
                )
            )
        if (
            continuity_checkpoint_path is not None
            and continuity_cache_identity is not None
            and _continuity_results_are_reusable(
                results,
                expected_question_ids=[str(spec["question_id"]) for spec in continuity_specs],
            )
        ):
            _write_continuity_checkpoint(
                continuity_checkpoint_path,
                identity=cache_identity,
                results=results,
            )
        return results

    def _unavailable_real_report(
        self,
        cases_meta: dict[str, dict[str, Any]],
        continuity_total: int,
        reason: str,
        config_digest: str,
        call_budget: int,
        case_dir: Path,
        checkpoint_path: Path,
        implementation_digest: dict[str, str],
    ) -> SemanticQualityReport:
        cases = [
            BenchmarkCaseResult(
                case_id=case_id,
                topic=spec["topic"],
                expected_disposition=spec["expected_disposition"],
                actual_disposition="REJECT",
                passed=False,
                execution_status="UNAVAILABLE",
                evaluation_status="UNVERIFIED",
                rejection_source="FAIL_CLOSED_ERROR",
                traceable=False,
                citation_valid=False,
                details=reason,
            )
            for case_id, spec in cases_meta.items()
        ]
        report = SemanticQualityReport(
            benchmark_id=self.manifest.get("dataset_name", "unknown"),
            overall_verdict="FAIL",
            sample_size=len(cases) + continuity_total,
            correct_accepted=0,
            correct_total=sum(1 for c in cases if c.expected_disposition == "ACCEPT"),
            false_accepted=0,
            false_total=sum(1 for c in cases if c.expected_disposition == "REJECT"),
            false_rejected=0,
            pending=len(cases),
            traceability_rate=0.0,
            traceability_numerator=0,
            traceability_denominator=sum(1 for c in cases if c.expected_disposition == "ACCEPT"),
            citation_accuracy=0.0,
            citation_numerator=0,
            citation_denominator=0,
            continuity_verified_count=0,
            continuity_total=continuity_total,
            continuity_expected_question_ids=[
                str(spec["question_id"]) for spec in self.manifest.get("continuity_questions", [])
            ],
            evaluation_errors=len(cases),
            positive_errors=sum(1 for c in cases if c.expected_disposition == "ACCEPT"),
            negative_errors=sum(1 for c in cases if c.expected_disposition == "REJECT"),
            cases=cases,
            notes=[
                reason,
                f"Checkpoint config digest: {config_digest}",
                f"Call budget: {call_budget}",
            ],
        )
        _atomic_write_json(
            checkpoint_path,
            {
                "version": 1,
                "benchmark_id": self.manifest.get("dataset_name"),
                "config_digest": config_digest,
                **_implementation_checkpoint_fields(implementation_digest),
                "call_budget": call_budget,
                "status": "UNAVAILABLE",
            },
        )
        return report


class _PrecomputedExecutor:
    """Runner adapter for a frozen adversarial proposal, without provider calls."""

    requires_independent_review = True

    def __init__(self, package: ResultPackage) -> None:
        self.package = package

    def execute(self, contract: Any) -> ResultPackage:
        if (
            self.package.contract_id != contract.contract_id
            or self.package.run_id != contract.run_id
        ):
            raise ValueError("Frozen negative proposal is not bound to the active contract")
        return self.package


def _benchmark_config_digest(
    benchmark_dir: Path,
    manifest: dict[str, Any],
    ground_truth_path: Path,
    provider_config: dict[str, Any],
    *,
    implementation_digest: dict[str, str] | None = None,
) -> str:
    """Hash every immutable input needed to safely resume an evaluation."""
    source_manifest = benchmark_dir / "source-manifest.json"
    implementation_digest = implementation_digest or _implementation_digest()
    payload = {
        "manifest": manifest,
        "manifest_sha256": hashlib.sha256(
            (benchmark_dir / "manifest.json").read_bytes()
        ).hexdigest(),
        "source_manifest_sha256": hashlib.sha256(source_manifest.read_bytes()).hexdigest()
        if source_manifest.is_file()
        else None,
        "ground_truth_sha256": hashlib.sha256(ground_truth_path.read_bytes()).hexdigest(),
        # Keep the full file map for forensic comparison and named component
        # hashes so a checkpoint visibly freezes code, schema, and prompt
        # material independently.
        "implementation_sha256": implementation_digest,
        "material_sha256": _material_digests(implementation_digest),
        "provider_config": provider_config,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


_RETRYABLE_CASE_EXECUTION_STATUSES = frozenset(
    {
        "ERROR",
        "TIMEOUT",
        "EMPTY_RESPONSE",
        "TRANSPORT_ERROR",
        "INVALID_JSON",
        "BUDGET_EXHAUSTED",
        "UNAVAILABLE",
    }
)


def _case_checkpoint_is_terminal(
    record: dict[str, Any], *, retry_failed_cases: bool = False
) -> bool:
    """Return whether a persisted case result is safe to skip on resume.

    A provider/transport/protocol failure is an attempt record, not a terminal
    quality judgment.  It must be retried after a quota or host interruption;
    otherwise a fail-closed placeholder would permanently poison the resumed
    run.  A completed semantic rejection remains terminal and is never silently
    replaced by a later model answer.
    """
    if record.get("status") != "COMPLETED":
        return False
    case_result = record.get("case_result")
    if not isinstance(case_result, dict):
        return False
    execution_status = case_result.get("execution_status")
    if execution_status in {"BUDGET_EXHAUSTED", "UNAVAILABLE"}:
        return False
    if retry_failed_cases and execution_status in _RETRYABLE_CASE_EXECUTION_STATUSES:
        return False
    if retry_failed_cases and case_result.get("evaluation_status") in {"UNVERIFIED", "ERROR"}:
        return False
    return True


def _resume_case_checkpoint_candidates(work_dir: Path, case_id: str) -> list[Path]:
    """Return the active case checkpoint followed by preserved snapshots.

    A later interrupted retry can replace an active successful case file with
    a provider error.  The comparison layer archives the complete parent work
    directory before every resume, so those earlier terminal results remain a
    safe recovery source when their digest is explicitly accepted by the
    current checkpoint/migration boundary.
    """
    active_path = work_dir / "case-results" / f"{case_id}.json"
    candidates = [active_path]
    history_dir = work_dir.parent / "resume-history"
    if history_dir.is_dir():
        for archive_dir in sorted(history_dir.glob("attempt-*"), reverse=True):
            candidates.append(archive_dir / work_dir.name / "case-results" / f"{case_id}.json")
    return candidates


def _resume_input_hashes(benchmark_dir: Path, ground_truth_path: Path) -> dict[str, str | None]:
    """Return the immutable input hashes recorded with a resumable checkpoint."""
    source_manifest = benchmark_dir / "source-manifest.json"
    return {
        "manifest_sha256": hashlib.sha256(
            (benchmark_dir / "manifest.json").read_bytes()
        ).hexdigest(),
        "source_manifest_sha256": hashlib.sha256(source_manifest.read_bytes()).hexdigest()
        if source_manifest.is_file()
        else None,
        "ground_truth_sha256": hashlib.sha256(ground_truth_path.read_bytes()).hexdigest(),
    }


def _json_sha256(value: Any) -> str:
    """Hash JSON-compatible input without exposing it in a cache identity."""
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()


def _continuity_canonical_entries_digest(entries: list[dict[str, Any]]) -> str:
    """Hash the current canonical state used to answer continuity questions."""
    digestable: list[dict[str, Any]] = []
    for entry in entries:
        package_claim = entry.get("package_claim")
        digestable.append(
            {
                "claim_id": entry.get("claim_id"),
                "subject": entry.get("subject"),
                "statement": entry.get("statement"),
                "commit_at": str(entry.get("commit_at", "")),
                "validity": entry.get("validity"),
                "package_claim": (
                    package_claim.model_dump(mode="json")
                    if isinstance(package_claim, ProposedClaim)
                    else None
                ),
            }
        )
    return _json_sha256(digestable)


def _continuity_source_dependencies_digest(
    entries: list[dict[str, Any]],
    snapshots: dict[str, Any],
    artifact_store: Any,
) -> str:
    """Hash the source snapshots and actual artifact bytes behind continuity claims.

    A canonical claim digest alone is not enough to reuse a citation-bearing
    answer: the local snapshot mapping and content-addressed files are part of
    the evidence chain.  Record both their declared hashes and the bytes
    currently retrievable under those hashes so deletion, remapping, or
    corruption invalidates a continuity cache.
    """
    artifact_states: dict[str, dict[str, Any]] = {}

    def artifact_state(expected_hash: Any) -> dict[str, Any]:
        digest = str(expected_hash or "")
        if not digest:
            return {"expected_sha256": digest, "state": "INVALID"}
        cached = artifact_states.get(digest)
        if cached is not None:
            return cached
        state: dict[str, Any]
        if not artifact_store.exists(digest):
            state = {"expected_sha256": digest, "state": "MISSING"}
            artifact_states[digest] = state
            return state
        try:
            data = artifact_store.retrieve(digest)
        except (OSError, ValueError) as exc:
            state = {
                "expected_sha256": digest,
                "state": "CORRUPT",
                "error_type": type(exc).__name__,
            }
        else:
            state = {
                "expected_sha256": digest,
                "actual_sha256": hashlib.sha256(data).hexdigest(),
                "byte_size": len(data),
                "state": "VALID",
            }
        artifact_states[digest] = state
        return state

    snapshot_digest: list[dict[str, Any]] = []
    for snapshot in sorted(snapshots.values(), key=lambda item: str(item.snapshot_id)):
        snapshot_digest.append(
            {
                "snapshot_id": snapshot.snapshot_id,
                "source_id": snapshot.source_id,
                "raw_hash": snapshot.raw_hash,
                "normalized_hash": snapshot.normalized_hash,
                "published_at": snapshot.published_at,
                "event_time": snapshot.event_time,
                "data_period": snapshot.data_period,
                "acquired_at": snapshot.acquired_at,
                "available_at": snapshot.available_at,
                "provenance": snapshot.provenance,
                "synthetic": snapshot.synthetic,
                "raw_artifact": artifact_state(snapshot.raw_hash),
                "normalized_artifact": artifact_state(snapshot.normalized_hash),
            }
        )

    citation_digest: list[dict[str, Any]] = []
    for entry in entries:
        package_claim = entry.get("package_claim")
        if not isinstance(package_claim, ProposedClaim):
            continue
        for citation_index, citation in enumerate(package_claim.citations):
            snapshot = snapshots.get(citation.snapshot_id)
            citation_digest.append(
                {
                    "claim_id": entry.get("claim_id"),
                    "citation_index": citation_index,
                    "citation": citation.model_dump(mode="json"),
                    "snapshot": (
                        {
                            "snapshot_id": snapshot.snapshot_id,
                            "source_id": snapshot.source_id,
                            "raw_hash": snapshot.raw_hash,
                            "normalized_hash": snapshot.normalized_hash,
                        }
                        if snapshot is not None
                        else None
                    ),
                    "artifact": artifact_state(citation.text_hash),
                }
            )

    return _json_sha256(
        {
            "snapshots": snapshot_digest,
            "citations": citation_digest,
        }
    )


def _continuity_cache_identity(
    base_identity: dict[str, Any],
    *,
    continuity_specs: list[dict[str, Any]],
    continuity_ground_truth: dict[str, Any],
    canonical_entries_digest: str | None,
    source_dependencies_digest: str | None,
) -> dict[str, Any]:
    """Bind a continuity result cache to code, inputs, state, and question set."""
    return {
        **base_identity,
        "continuity_specs_sha256": _json_sha256(continuity_specs),
        "continuity_ground_truth_sha256": _json_sha256(continuity_ground_truth),
        "canonical_entries_sha256": canonical_entries_digest,
        "source_dependencies_sha256": source_dependencies_digest,
    }


def _continuity_result_is_reusable(result: ContinuityQuestionResult) -> bool:
    """Return whether one answer+independent-score result is a terminal judgment."""
    return (
        isinstance(result.question_id, str)
        and bool(result.question_id.strip())
        and bool(result.answer_text.strip())
        and _continuity_result_is_self_consistent(result)
    )


def _continuity_results_are_reusable(
    results: list[ContinuityQuestionResult],
    *,
    expected_question_ids: list[str],
) -> bool:
    """Require every fixed question to have a valid, non-UNVERIFIED score."""
    if not expected_question_ids:
        return not results
    return (
        len(results) == len(expected_question_ids)
        and [result.question_id for result in results] == expected_question_ids
        and all(_continuity_result_is_reusable(result) for result in results)
    )


def _continuity_result_score_is_consistent(result: ContinuityQuestionResult) -> bool:
    """Validate one cached score with the same contract used for live scores."""
    score = result.independent_semantic_score
    judgment = score.get("judgment") if isinstance(score, dict) else None
    if (
        not isinstance(score, dict)
        or score.get("phase") != "CONTINUITY_SCORE"
        or score.get("status") not in {"SUPPORTED", "UNSUPPORTED", "CONTRADICTED"}
        or not isinstance(judgment, dict)
        or score.get("status") != judgment.get("status")
        or judgment.get("question_id") != result.question_id
    ):
        return False
    top_status = "PASS" if score["status"] == "SUPPORTED" else "FAIL"
    try:
        _validate_independent_continuity_score(
            {
                "phase": "CONTINUITY_SCORE",
                "status": top_status,
                "judgments": [judgment],
            },
            [{"question_id": result.question_id, "expected": result.expected_facts}],
        )
    except ValueError:
        return False
    return True


def _continuity_result_is_self_consistent(result: ContinuityQuestionResult) -> bool:
    """Reject a cache row whose derived fields disagree with its score."""
    if (
        not isinstance(result.expected_facts, list)
        or not isinstance(result.matched_facts, list)
        or not all(type(value) is str for value in result.expected_facts)
        or not all(type(value) is str for value in result.matched_facts)
        or len(set(result.expected_facts)) != len(result.expected_facts)
        or len(set(result.matched_facts)) != len(result.matched_facts)
        or any(value not in result.expected_facts for value in result.matched_facts)
        or not isinstance(result.selected_claim_ids, list)
        or not all(type(value) is str for value in result.selected_claim_ids)
        or len(set(result.selected_claim_ids)) != len(result.selected_claim_ids)
        or type(result.passed) is not bool
        or type(result.citation_chain_verified) is not bool
        or result.temporal_status not in {"VERIFIED", "FAILED", "UNVERIFIED", "NOT_APPLICABLE"}
        or result.state_status not in {"VERIFIED", "FAILED", "UNVERIFIED", "NOT_APPLICABLE"}
        or not _continuity_result_score_is_consistent(result)
    ):
        return False

    score = result.independent_semantic_score
    judgment = score["judgment"]
    expected_matched = [
        str(item["required_fact"])
        for item in judgment["fact_judgments"]
        if item["status"] == "SUPPORTED"
    ]
    if result.matched_facts != expected_matched:
        return False
    expected_passed = (
        bool(result.expected_facts)
        and len(expected_matched) == len(result.expected_facts)
        and result.citation_chain_verified
        and score["status"] == "SUPPORTED"
        and result.temporal_status in {"VERIFIED", "NOT_APPLICABLE"}
        and result.state_status in {"VERIFIED", "NOT_APPLICABLE"}
    )
    return (
        result.temporal_status == judgment["temporal_status"]
        and result.state_status == judgment["state_status"]
        and result.passed == expected_passed
    )


def _continuity_result_from_cache(value: Any) -> ContinuityQuestionResult | None:
    """Deserialize one cached continuity result with strict field shapes."""
    if not isinstance(value, dict):
        return None
    list_fields = ("expected_facts", "matched_facts", "selected_claim_ids")
    if any(
        not isinstance(value.get(name), list)
        or not all(type(item) is str for item in value.get(name, []))
        for name in list_fields
    ):
        return None
    string_fields = (
        "question_id",
        "subject",
        "details",
        "answer_text",
        "temporal_status",
        "state_status",
    )
    if any(type(value.get(name)) is not str for name in string_fields):
        return None
    if not isinstance(value.get("independent_semantic_score"), dict):
        return None
    if any(type(value.get(name)) is not bool for name in ("passed", "citation_chain_verified")):
        return None
    try:
        result = ContinuityQuestionResult(
            question_id=value["question_id"],
            subject=value["subject"],
            passed=value["passed"],
            expected_facts=value["expected_facts"],
            matched_facts=value["matched_facts"],
            details=value["details"],
            answer_text=value["answer_text"],
            citation_chain_verified=value["citation_chain_verified"],
            temporal_status=value["temporal_status"],
            state_status=value["state_status"],
            selected_claim_ids=value["selected_claim_ids"],
            independent_semantic_score=value["independent_semantic_score"],
        )
    except (KeyError, TypeError, ValueError):
        return None
    return result if _continuity_result_is_self_consistent(result) else None


def _refresh_cached_continuity_results(
    results: list[ContinuityQuestionResult],
    *,
    continuity_specs: list[dict[str, Any]],
    continuity_ground_truth: dict[str, Any],
    entries_by_id: dict[str, dict[str, Any]],
    citation_is_valid: Any,
) -> list[ContinuityQuestionResult] | None:
    """Recompute cache-derived fields against the current canonical evidence."""
    if len(results) != len(continuity_specs):
        return None
    refreshed: list[ContinuityQuestionResult] = []
    for result, spec in zip(results, continuity_specs, strict=True):
        question_id = str(spec["question_id"])
        expected = [
            str(item)
            for item in continuity_ground_truth.get(question_id, {}).get("canonical_key_facts", [])
        ]
        if (
            result.question_id != question_id
            or result.subject != str(spec["subject"])
            or result.expected_facts != expected
        ):
            return None

        selected_entries = [entries_by_id.get(claim_id) for claim_id in result.selected_claim_ids]
        if any(entry is None for entry in selected_entries):
            return None
        typed_entries = [entry for entry in selected_entries if entry is not None]
        if any(
            entry.get("validity") != "active"
            or not isinstance(entry.get("package_claim"), ProposedClaim)
            for entry in typed_entries
        ):
            return None
        current_chain = bool(typed_entries) and all(
            all(citation_is_valid(citation) for citation in entry["package_claim"].citations)
            for entry in typed_entries
        )

        judgment = result.independent_semantic_score["judgment"]
        matched = [
            str(item["required_fact"])
            for item in judgment["fact_judgments"]
            if item["status"] == "SUPPORTED"
        ]
        score_status = result.independent_semantic_score["status"]
        if score_status == "SUPPORTED" and not current_chain:
            # A supported answer without a currently verifiable source chain
            # is not a reusable terminal result; force a fresh provider path.
            return None
        refreshed_result = replace(
            result,
            matched_facts=matched,
            citation_chain_verified=current_chain,
            temporal_status=str(judgment["temporal_status"]),
            state_status=str(judgment["state_status"]),
            passed=(
                bool(expected)
                and len(matched) == len(expected)
                and current_chain
                and score_status == "SUPPORTED"
                and judgment["temporal_status"] in {"VERIFIED", "NOT_APPLICABLE"}
                and judgment["state_status"] in {"VERIFIED", "NOT_APPLICABLE"}
            ),
        )
        if not _continuity_result_is_reusable(refreshed_result):
            return None
        refreshed.append(refreshed_result)
    return refreshed


def _load_continuity_checkpoint(
    path: Path,
    *,
    identity: dict[str, Any],
    expected_question_ids: list[str],
) -> list[ContinuityQuestionResult] | None:
    """Load a complete continuity cache only when every resume boundary matches."""
    if not path.is_file():
        return None
    try:
        data = _read_json_object(path)
    except ValueError:
        return None
    if (
        data.get("version") != 1
        or data.get("status") != "COMPLETE"
        or data.get("identity") != identity
        or data.get("question_ids") != expected_question_ids
        or not isinstance(data.get("results"), list)
    ):
        return None
    results = [_continuity_result_from_cache(value) for value in data["results"]]
    if any(result is None for result in results):
        return None
    typed_results = [result for result in results if result is not None]
    if not _continuity_results_are_reusable(
        typed_results,
        expected_question_ids=expected_question_ids,
    ):
        return None
    return typed_results


def _write_continuity_checkpoint(
    path: Path,
    *,
    identity: dict[str, Any],
    results: list[ContinuityQuestionResult],
) -> None:
    """Persist terminal continuity judgments for exact, quota-safe resumes."""
    _atomic_write_json(
        path,
        {
            "version": 1,
            "status": "COMPLETE",
            "identity": identity,
            "question_ids": [result.question_id for result in results],
            "quality_verdict": "PASS" if all(result.passed for result in results) else "FAIL",
            "results": [asdict(result) for result in results],
        },
    )


def _write_resume_implementation_migration(
    *,
    work_dir: Path,
    checkpoint: dict[str, Any],
    current_config_digest: str,
    current_implementation_digest: dict[str, str] | None = None,
    provider_config: dict[str, Any],
    benchmark_dir: Path,
    ground_truth_path: Path,
    benchmark_id: str,
    retry_failed_cases: bool = False,
) -> None:
    """Record an explicit, narrow migration when resume plumbing changed.

    The normal resume path still requires an exact implementation digest.  A
    caller must explicitly opt in to this sidecar when continuing an old
    provider-interrupted checkpoint after a resume-only code fix.  The sidecar
    binds the migration to the old checkpoint digest, frozen inputs, provider
    configuration, and a checkpoint that actually has pending work; it is not a
    general "ignore the digest" switch.
    """
    legacy_digest = checkpoint.get("config_digest")
    if not isinstance(legacy_digest, str) or not legacy_digest.strip():
        raise ValueError("Resume migration requires a checkpoint config digest")
    if checkpoint.get("benchmark_id") != benchmark_id:
        raise ValueError("Resume migration is only supported for the frozen real benchmark")
    current_implementation_digest = current_implementation_digest or _implementation_digest()
    legacy_implementation_digest, changed_files = _validate_resume_implementation_migration(
        checkpoint=checkpoint,
        current_implementation_digest=current_implementation_digest,
        provider_config=provider_config,
        benchmark_dir=benchmark_dir,
        ground_truth_path=ground_truth_path,
        benchmark_id=benchmark_id,
    )
    raw_unstarted_cases = checkpoint.get("unstarted_cases", [])
    pending_case_ids = (
        [case_id for case_id in raw_unstarted_cases if isinstance(case_id, str) and case_id]
        if isinstance(raw_unstarted_cases, list)
        else []
    )
    pending_continuity_ids: list[str] = []
    if retry_failed_cases:
        case_dir = work_dir / "case-results"
        if case_dir.is_dir():
            for case_path in sorted(case_dir.glob("*.json")):
                saved = _read_json_object(case_path)
                case_result = saved.get("case_result")
                case_id = case_result.get("case_id") if isinstance(case_result, dict) else None
                if (
                    isinstance(case_id, str)
                    and case_id
                    and not _case_checkpoint_is_terminal(saved, retry_failed_cases=True)
                ):
                    pending_case_ids.append(case_id)
        report_path = work_dir / "semantic-quality-report.json"
        if report_path.is_file():
            report = _read_json_object(report_path)
            raw_continuity_results = report.get("continuity_results", [])
            if isinstance(raw_continuity_results, list):
                pending_continuity_ids.extend(
                    item["question_id"]
                    for item in raw_continuity_results
                    if isinstance(item, dict)
                    and item.get("passed") is not True
                    and isinstance(item.get("question_id"), str)
                    and item["question_id"]
                )
    pending_case_ids = list(dict.fromkeys(pending_case_ids))
    pending_continuity_ids = list(dict.fromkeys(pending_continuity_ids))
    if (
        not pending_case_ids
        and not pending_continuity_ids
        and not checkpoint.get("resume_available")
    ):
        raise ValueError("Resume migration requires a checkpoint with pending provider work")

    input_hashes = _resume_input_hashes(benchmark_dir, ground_truth_path)
    migration_path = work_dir / "resume-migration.json"
    expected = {
        "version": 1,
        "migration_type": "explicit_resume_only_implementation_change",
        "legacy_config_digest": legacy_digest,
        "legacy_config_digests": [],
        "current_config_digest": current_config_digest,
        "legacy_implementation_summary": _implementation_digest_summary(
            legacy_implementation_digest
        ),
        "current_implementation_summary": _implementation_digest_summary(
            current_implementation_digest
        ),
        "changed_files": changed_files,
        "benchmark_id": checkpoint.get("benchmark_id"),
        "call_budget": checkpoint.get("call_budget"),
        "provider_config": provider_config,
        "input_hashes": input_hashes,
        "pending_cases_at_migration": pending_case_ids,
        "pending_continuity_at_migration": pending_continuity_ids,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "approval_reason": (
            "Caller explicitly supplied --allow-resume-implementation-migration after a "
            "mechanical resume-only change check; provider, benchmark, and input bindings "
            "are unchanged."
        ),
        "reason": (
            "Explicitly authorized continuation after a resume/archive plumbing change; prior "
            "provider attempts remain preserved under resume-history."
        ),
    }
    existing: dict[str, Any] = {}
    if migration_path.is_file():
        existing = _read_json_object(migration_path)
    previous_digests = _resume_migration_digests(existing)
    expected_legacy_digests = list(dict.fromkeys([legacy_digest, *previous_digests]))
    expected["legacy_config_digests"] = expected_legacy_digests
    if (
        existing.get("version") == expected["version"]
        and existing.get("migration_type") == expected["migration_type"]
        and existing.get("current_config_digest") == expected["current_config_digest"]
        and existing.get("benchmark_id") == expected["benchmark_id"]
        and existing.get("call_budget") == expected["call_budget"]
        and existing.get("provider_config") == expected["provider_config"]
        and existing.get("input_hashes") == expected["input_hashes"]
        and existing.get("legacy_implementation_summary")
        == expected["legacy_implementation_summary"]
        and existing.get("current_implementation_summary")
        == expected["current_implementation_summary"]
        and existing.get("changed_files") == expected["changed_files"]
        and existing.get("approval_reason") == expected["approval_reason"]
        and set(_resume_migration_digests(existing)) == set(expected_legacy_digests)
    ):
        return
    _atomic_write_json(migration_path, expected)


def _resume_migration_digests(migration: dict[str, Any]) -> list[str]:
    """Return all implementation digests authorized by a migration chain."""
    values: list[Any] = []
    legacy_list = migration.get("legacy_config_digests", [])
    if isinstance(legacy_list, list):
        values.extend(legacy_list)
    values.append(migration.get("legacy_config_digest"))
    # The previous migration's current digest is also a valid resume source
    # after a later resume-only change; the active sidecar is bound to the
    # current frozen inputs/provider configuration before these are accepted.
    values.append(migration.get("current_config_digest"))
    return list(dict.fromkeys(value for value in values if isinstance(value, str) and value))


def _implementation_digest() -> dict[str, str]:
    """Hash project code, schemas, and prompt-bearing files used by evaluation.

    A checkpoint is only safe to resume when the implementation that produced
    its cases is unchanged.  The digest is intentionally limited to source and
    schema files: caches, build outputs, and test artifacts must not make a
    valid checkpoint unrecoverable.
    """
    repo_root = Path(__file__).resolve().parents[3]
    roots = (repo_root / "src" / "irh", repo_root / "schemas")
    files: list[Path] = []
    tracked_suffixes = {".py", ".json", ".toml", ".j2", ".mako", ".ini"}
    for root in roots:
        if root.is_dir():
            files.extend(
                path
                for path in root.rglob("*")
                if path.is_file() and path.suffix in tracked_suffixes
            )
    digest: dict[str, str] = {}
    for path in sorted(files):
        relative = path.relative_to(repo_root).as_posix()
        digest[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


def _material_digests(file_digest: dict[str, str]) -> dict[str, str]:
    """Return stable component hashes for the evaluator's resume boundary."""

    def component_hash(paths: set[str]) -> str:
        selected = {path: file_digest[path] for path in sorted(paths) if path in file_digest}
        return hashlib.sha256(
            json.dumps(selected, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    code_paths = {path for path in file_digest if path.endswith(".py")}
    schema_paths = {path for path in file_digest if path.startswith("schemas/")}
    prompt_paths = {
        path
        for path in file_digest
        if path
        in {
            "src/irh/application/baseline_summarizer.py",
            "src/irh/application/comparison_grader.py",
            "src/irh/application/quality_evaluator.py",
            "src/irh/application/review.py",
            "src/irh/infrastructure/executors/subscribed.py",
            "src/irh/infrastructure/executors/subscribed_reviewer.py",
            "src/irh/resources/templates/daily_pulse.md.j2",
        }
    }
    return {
        "code_sha256": component_hash(code_paths),
        "schema_sha256": component_hash(schema_paths),
        "prompt_sha256": component_hash(prompt_paths),
    }


def _implementation_digest_summary(file_digest: dict[str, str]) -> dict[str, Any]:
    """Return a compact, independently checkable summary of an implementation map."""
    return {
        "file_count": len(file_digest),
        "files_sha256": _json_sha256(file_digest),
        "material_digests": _material_digests(file_digest),
    }


def _validated_implementation_digest(value: Any, field_name: str) -> dict[str, str]:
    """Validate a persisted implementation file map before using it for migration."""
    if not isinstance(value, dict) or not value:
        raise ValueError(
            f"Resume migration requires checkpoint {field_name}; cannot prove resume-only "
            "changes, so a fresh complete evaluation is required"
        )
    digest: dict[str, str] = {}
    for path, file_hash in value.items():
        if (
            not isinstance(path, str)
            or not path
            or Path(path).is_absolute()
            or "\\" in path
            or ".." in Path(path).parts
            or not isinstance(file_hash, str)
            or re.fullmatch(r"[0-9a-f]{64}", file_hash) is None
        ):
            raise ValueError(
                f"Resume migration checkpoint {field_name} is invalid; cannot prove "
                "resume-only changes, so a fresh complete evaluation is required"
            )
        digest[path] = file_hash
    return digest


def _changed_implementation_files(
    legacy_digest: dict[str, str], current_digest: dict[str, str]
) -> list[dict[str, str | None]]:
    """Describe added, removed, and modified implementation files in stable order."""
    return [
        {
            "path": path,
            "legacy_sha256": legacy_digest.get(path),
            "current_sha256": current_digest.get(path),
        }
        for path in sorted(set(legacy_digest) | set(current_digest))
        if legacy_digest.get(path) != current_digest.get(path)
    ]


def _validate_resume_implementation_migration(
    *,
    checkpoint: dict[str, Any],
    current_implementation_digest: dict[str, str],
    provider_config: dict[str, Any],
    benchmark_dir: Path,
    ground_truth_path: Path,
    benchmark_id: str,
) -> tuple[dict[str, str], list[dict[str, str | None]]]:
    """Allow migration only when the changed implementation file is resume-only plumbing."""
    if checkpoint.get("benchmark_id") != benchmark_id:
        raise ValueError("Resume migration is only supported for the frozen real benchmark")
    if checkpoint.get("provider_config") != provider_config:
        raise ValueError(
            "Resume migration rejected because provider configuration changed; "
            "a fresh complete evaluation is required"
        )
    expected_input_hashes = _resume_input_hashes(benchmark_dir, ground_truth_path)
    if checkpoint.get("input_hashes") != expected_input_hashes:
        raise ValueError(
            "Resume migration rejected because benchmark inputs changed; "
            "a fresh complete evaluation is required"
        )

    legacy_digest = _validated_implementation_digest(
        checkpoint.get("implementation_digest"), "implementation_digest"
    )
    recorded_material_digests = checkpoint.get("material_digests")
    if recorded_material_digests != _material_digests(legacy_digest):
        raise ValueError(
            "Resume migration checkpoint material_digests do not match its implementation "
            "snapshot; a fresh complete evaluation is required"
        )
    current_digest = _validated_implementation_digest(
        current_implementation_digest, "current implementation_digest"
    )
    changed_files = _changed_implementation_files(legacy_digest, current_digest)
    if not changed_files:
        raise ValueError(
            "Resume migration requested without an implementation change; "
            "a fresh complete evaluation is required"
        )
    disallowed = [
        item["path"]
        for item in changed_files
        if item["path"] not in _RESUME_ONLY_IMPLEMENTATION_ALLOWLIST
    ]
    if disallowed:
        joined = ", ".join(str(path) for path in disallowed)
        raise ValueError(
            "Resume migration rejected because non-resume implementation files changed: "
            f"{joined}. Changes to scoring, prompts, schemas, execution/review, commit, "
            "or quality judgment require a fresh complete evaluation."
        )
    return legacy_digest, changed_files


def _implementation_checkpoint_fields(
    implementation_digest: dict[str, str],
) -> dict[str, Any]:
    """Persist the exact implementation snapshot needed for future migration checks."""
    return {
        "implementation_digest": implementation_digest,
        "material_digests": _material_digests(implementation_digest),
    }


def _validate_resume_migration_sidecar(
    *,
    migration: dict[str, Any],
    current_implementation_digest: dict[str, str],
) -> None:
    """Reject sidecars that do not document the same narrow allowlisted change."""
    current_summary = _implementation_digest_summary(current_implementation_digest)
    if migration.get("current_implementation_summary") != current_summary:
        raise ValueError("Resume migration sidecar does not match this implementation snapshot")
    raw_changed_files = migration.get("changed_files")
    if not isinstance(raw_changed_files, list) or not raw_changed_files:
        raise ValueError("Resume migration sidecar has no checked changed files")
    for item in raw_changed_files:
        if not isinstance(item, dict):
            raise ValueError("Resume migration sidecar has invalid changed file metadata")
        path = item.get("path")
        if path not in _RESUME_ONLY_IMPLEMENTATION_ALLOWLIST:
            raise ValueError("Resume migration sidecar contains a non-resume implementation file")
        if item.get("current_sha256") != current_implementation_digest.get(path):
            raise ValueError("Resume migration sidecar changed file hash does not match")
    if (
        not isinstance(migration.get("approval_reason"), str)
        or not migration["approval_reason"].strip()
    ):
        raise ValueError("Resume migration sidecar has no approval reason")


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid JSON checkpoint or case record at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Checkpoint or case record at {path} must be a JSON object")
    return data


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.tmp")
    temp_path.write_text(
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8"
    )
    temp_path.replace(path)


def _write_case_checkpoint(
    saved_path: Path,
    case_result: BenchmarkCaseResult,
    config_digest: str,
    status: str,
) -> None:
    _atomic_write_json(
        saved_path,
        {
            "version": 1,
            "status": status,
            "config_digest": config_digest,
            "case_result": {
                "case_id": case_result.case_id,
                "topic": case_result.topic,
                "expected_disposition": case_result.expected_disposition,
                "actual_disposition": case_result.actual_disposition,
                "passed": case_result.passed,
                "execution_status": case_result.execution_status,
                "evaluation_status": case_result.evaluation_status,
                "rejection_source": case_result.rejection_source,
                "major_error_accepted": case_result.major_error_accepted,
                "structure_valid": case_result.structure_valid,
                "verbatim_citations_valid": case_result.verbatim_citations_valid,
                "semantic_supported": case_result.semantic_supported,
                "traceable": case_result.traceable,
                "citation_valid": case_result.citation_valid,
                "details": case_result.details,
                "matched_required_facts": case_result.matched_required_facts,
                "missing_required_facts": case_result.missing_required_facts,
                "accepted_claims": case_result.accepted_claims,
                "review_findings": case_result.review_findings,
                "semantic_evidence": case_result.semantic_evidence,
                "citation_relationship_evidence": case_result.citation_relationship_evidence,
                "deterministic_precheck_evidence": case_result.deterministic_precheck_evidence,
                "independent_semantic_score": case_result.independent_semantic_score,
            },
        },
    )


def _case_result_from_dict(data: dict[str, Any]) -> BenchmarkCaseResult:
    return BenchmarkCaseResult(
        case_id=str(data["case_id"]),
        topic=str(data["topic"]),
        expected_disposition=str(data["expected_disposition"]),
        actual_disposition=str(data["actual_disposition"]),
        passed=bool(data["passed"]),
        execution_status=str(data.get("execution_status", "SUCCESS")),
        evaluation_status=str(data.get("evaluation_status", "EVALUATED")),
        rejection_source=str(data.get("rejection_source", "")),
        major_error_accepted=bool(data.get("major_error_accepted", False)),
        structure_valid=bool(data.get("structure_valid", False)),
        verbatim_citations_valid=bool(data.get("verbatim_citations_valid", False)),
        semantic_supported=bool(data.get("semantic_supported", False)),
        traceable=bool(data.get("traceable", False)),
        citation_valid=bool(data.get("citation_valid", False)),
        details=str(data.get("details", "")),
        matched_required_facts=[str(item) for item in data.get("matched_required_facts", [])],
        missing_required_facts=[str(item) for item in data.get("missing_required_facts", [])],
        accepted_claims=list(data.get("accepted_claims", [])),
        review_findings=list(data.get("review_findings", [])),
        semantic_evidence=list(data.get("semantic_evidence", [])),
        citation_relationship_evidence=list(data.get("citation_relationship_evidence", [])),
        deterministic_precheck_evidence=dict(data.get("deterministic_precheck_evidence", {})),
        independent_semantic_score=dict(data.get("independent_semantic_score", {})),
    )


def _unverified_semantic_score(
    *,
    required_facts: list[str],
    claims: list[ProposedClaim],
    reason: str,
    provider: str,
    model: str,
    reasoning_effort: str | None,
) -> dict[str, Any]:
    """Build an explicit fail-closed result when independent scoring is unavailable."""
    fact_judgments = [
        {
            "fact_id": f"fact-{index + 1:03d}",
            "required_fact": fact,
            "status": "UNVERIFIED",
            "claim_ids": [],
            "citation_keys": [],
            "evidence": "No valid independent semantic judgment was recorded.",
            "reason": reason,
        }
        for index, fact in enumerate(required_facts)
    ]
    citation_judgments = [
        {
            "citation_key": f"{claim.claim_id}::{citation_index}",
            "claim_id": claim.claim_id,
            "citation_index": citation_index,
            "status": "UNVERIFIED",
            "supports_claim": False,
            "fact_ids": [],
            "evidence": "No valid independent semantic judgment was recorded.",
            "reason": reason,
            "supported": False,
        }
        for claim in claims
        for citation_index, _ in enumerate(claim.citations)
    ]
    return {
        "phase": "SEMANTIC_SCORE",
        "status": "UNVERIFIED",
        "reported_verdict": None,
        "provider": provider,
        "model": model,
        "reasoning_effort": reasoning_effort,
        "fact_judgments": fact_judgments,
        "citation_judgments": citation_judgments,
        "error": reason,
    }


def _unverified_continuity_score(
    *,
    prepared_item: dict[str, Any],
    reason: str,
    provider: str,
    model: str,
    reasoning_effort: str | None,
) -> dict[str, Any]:
    """Build a per-question fail-closed continuity score."""
    fact_judgments = [
        {
            "fact_id": f"fact-{index + 1:03d}",
            "required_fact": fact,
            "status": "UNVERIFIED",
            "evidence": "No valid independent continuity judgment was recorded.",
            "reason": reason,
        }
        for index, fact in enumerate(prepared_item["expected"])
    ]
    judgment = {
        "question_id": prepared_item["question_id"],
        "status": "UNVERIFIED",
        "reported_status": None,
        "fact_judgments": fact_judgments,
        "temporal_status": "UNVERIFIED",
        "state_status": "UNVERIFIED",
        "evidence": "No valid independent continuity judgment was recorded.",
        "reason": reason,
    }
    return {
        "phase": "CONTINUITY_SCORE",
        "status": "UNVERIFIED",
        "reported_verdict": None,
        "provider": provider,
        "model": model,
        "reasoning_effort": reasoning_effort,
        "judgment": judgment,
        "error": reason,
    }


def _validate_independent_semantic_score(
    score: dict[str, Any],
    required_facts: list[str],
    claims: list[ProposedClaim],
) -> None:
    """Reject partial or self-inconsistent scorer output before it can affect metrics."""
    if not isinstance(score, dict) or score.get("phase") != "SEMANTIC_SCORE":
        raise ValueError("Independent semantic score has no valid scoring phase.")
    status = score.get("status")
    if status not in {"PASS", "FAIL", "UNVERIFIED"}:
        raise ValueError("Independent semantic score has no valid status.")
    expected_fact_ids = {f"fact-{index + 1:03d}" for index in range(len(required_facts))}
    fact_judgments = score.get("fact_judgments")
    if (
        not isinstance(fact_judgments, list)
        or len(fact_judgments) != len(expected_fact_ids)
        or {item.get("fact_id") for item in fact_judgments if isinstance(item, dict)}
        != expected_fact_ids
    ):
        raise ValueError("Independent semantic score does not cover every required fact.")
    expected_facts = dict(zip(sorted(expected_fact_ids), required_facts, strict=True))
    claim_id_set = {claim.claim_id for claim in claims}
    expected_citation_keys = {
        f"{claim.claim_id}::{citation_index}"
        for claim in claims
        for citation_index, _ in enumerate(claim.citations)
    }
    citation_claim_by_key = {
        f"{claim.claim_id}::{citation_index}": claim.claim_id
        for claim in claims
        for citation_index, _ in enumerate(claim.citations)
    }
    for item in fact_judgments:
        if not isinstance(item, dict):
            raise ValueError("Independent fact judgment is malformed.")
        fact_id = item.get("fact_id")
        claim_refs = item.get("claim_ids")
        citation_refs = item.get("citation_keys")
        if not isinstance(fact_id, str) or item.get("required_fact") != expected_facts.get(fact_id):
            raise ValueError("Independent fact judgment is not bound to its required fact.")
        if item.get("status") not in {"SUPPORTED", "CONTRADICTED", "UNRELATED", "UNVERIFIED"}:
            raise ValueError("Independent fact judgment has an invalid status.")
        if (
            not isinstance(claim_refs, list)
            or not isinstance(citation_refs, list)
            or any(not isinstance(value, str) or value not in claim_id_set for value in claim_refs)
            or any(
                not isinstance(value, str) or value not in expected_citation_keys
                for value in citation_refs
            )
            or item.get("status") == "SUPPORTED"
            and (not claim_refs or not citation_refs)
        ):
            raise ValueError("Independent fact judgment has invalid source bindings.")
        if item.get("status") == "SUPPORTED" and any(
            citation_claim_by_key[citation_key] not in claim_refs for citation_key in citation_refs
        ):
            raise ValueError("Independent fact judgment binds a citation from a different claim.")
        if not isinstance(item.get("evidence"), str) or not item["evidence"].strip():
            raise ValueError("Independent fact judgment is missing evidence.")
        if not isinstance(item.get("reason"), str) or not item["reason"].strip():
            raise ValueError("Independent fact judgment is missing reasoning.")

    citation_judgments = score.get("citation_judgments")
    if (
        not isinstance(citation_judgments, list)
        or len(citation_judgments) != len(expected_citation_keys)
        or {item.get("citation_key") for item in citation_judgments if isinstance(item, dict)}
        != expected_citation_keys
    ):
        raise ValueError("Independent semantic score does not cover every citation.")
    facts_by_id = {str(item["fact_id"]): item for item in fact_judgments if isinstance(item, dict)}
    supported_fact_claim_ids = {
        claim_id
        for item in fact_judgments
        if isinstance(item, dict) and item.get("status") == "SUPPORTED"
        for claim_id in item.get("claim_ids", [])
        if isinstance(claim_id, str)
    }
    citations_by_key: dict[str, dict[str, Any]] = {}
    for item in citation_judgments:
        if not isinstance(item, dict):
            raise ValueError("Independent citation judgment is malformed.")
        citation_key = item.get("citation_key")
        if item.get("status") not in {"SUPPORTED", "CONTRADICTED", "UNRELATED", "UNVERIFIED"}:
            raise ValueError("Independent citation judgment has an invalid status.")
        if not isinstance(item.get("supports_claim"), bool):
            raise ValueError("Independent citation judgment is missing supports_claim.")
        fact_refs = item.get("fact_ids")
        if not isinstance(fact_refs, list) or any(
            not isinstance(value, str) or value not in expected_fact_ids for value in fact_refs
        ):
            raise ValueError("Independent citation judgment has invalid fact bindings.")
        if not isinstance(item.get("supported"), bool):
            raise ValueError("Independent citation judgment is missing supported.")
        if item["supported"] != (item["status"] == "SUPPORTED" and item["supports_claim"] is True):
            raise ValueError("Independent citation judgment has inconsistent support fields.")
        if item["supported"] and item["claim_id"] in supported_fact_claim_ids and not fact_refs:
            raise ValueError("Supported citation judgment must bind to at least one fact.")
        if not isinstance(citation_key, str) or "::" not in citation_key:
            raise ValueError("Independent citation judgment has an invalid key.")
        claim_id, raw_index = citation_key.rsplit("::", 1)
        if (
            item.get("claim_id") != claim_id
            or type(item.get("citation_index")) is not int
            or item.get("citation_index") != int(raw_index)
        ):
            raise ValueError("Independent citation judgment is not bound to its citation.")
        if citation_key not in expected_citation_keys:
            raise ValueError("Independent citation judgment names an unexpected citation.")
        citations_by_key[citation_key] = item
        if not isinstance(item.get("evidence"), str) or not item["evidence"].strip():
            raise ValueError("Independent citation judgment is missing evidence.")
        if not isinstance(item.get("reason"), str) or not item["reason"].strip():
            raise ValueError("Independent citation judgment is missing reasoning.")

    for fact_id, fact in facts_by_id.items():
        if fact.get("status") != "SUPPORTED":
            continue
        for citation_key in fact["citation_keys"]:
            citation = citations_by_key[citation_key]
            if not citation["supported"]:
                raise ValueError("Independent fact judgment must bind a supporting citation.")
            if fact_id not in citation["fact_ids"]:
                raise ValueError(
                    "Independent fact judgment is missing its reverse citation binding."
                )

    for citation_key, citation in citations_by_key.items():
        if not citation["supported"]:
            continue
        for fact_id in citation["fact_ids"]:
            fact = facts_by_id[fact_id]
            if fact.get("status") != "SUPPORTED":
                raise ValueError("Independent citation judgment names a non-supported fact.")
            if citation_key not in fact["citation_keys"]:
                raise ValueError(
                    "Independent citation judgment is missing its reverse fact binding."
                )
            if citation["claim_id"] not in fact["claim_ids"]:
                raise ValueError("Independent citation judgment is not bound to its owning claim.")

    all_supported = all(item["status"] == "SUPPORTED" for item in fact_judgments) and all(
        item["supported"] for item in citation_judgments
    )
    has_unverified = any(item["status"] == "UNVERIFIED" for item in fact_judgments) or any(
        item["status"] == "UNVERIFIED" for item in citation_judgments
    )
    expected_status = "PASS" if all_supported else "UNVERIFIED" if has_unverified else "FAIL"
    if status != expected_status:
        raise ValueError(
            f"Independent semantic score status {status} conflicts with item judgments {expected_status}."
        )


def _validate_independent_continuity_score(
    score: dict[str, Any], prepared: list[dict[str, Any]]
) -> None:
    """Reject partial or self-inconsistent continuity scoring before the gate uses it."""
    if not isinstance(score, dict) or score.get("phase") != "CONTINUITY_SCORE":
        raise ValueError("Independent continuity score has no valid scoring phase.")
    status = score.get("status")
    if status not in {"PASS", "FAIL", "UNVERIFIED"}:
        raise ValueError("Independent continuity score has no valid status.")
    judgments = score.get("judgments")
    expected_ids = [str(item["question_id"]) for item in prepared]
    if (
        not isinstance(judgments, list)
        or len(judgments) != len(expected_ids)
        or {item.get("question_id") for item in judgments if isinstance(item, dict)}
        != set(expected_ids)
    ):
        raise ValueError("Independent continuity score does not cover every question.")

    computed_statuses: list[str] = []
    for item in prepared:
        question_id = str(item["question_id"])
        judgment = next(
            (
                value
                for value in judgments
                if isinstance(value, dict) and value.get("question_id") == question_id
            ),
            None,
        )
        if judgment is None:
            raise ValueError(f"Independent continuity score is missing question '{question_id}'.")
        judgment_status = judgment.get("status")
        temporal_status = judgment.get("temporal_status")
        state_status = judgment.get("state_status")
        evidence = judgment.get("evidence")
        reason = judgment.get("reason")
        if (
            judgment_status not in {"SUPPORTED", "CONTRADICTED", "UNSUPPORTED", "UNVERIFIED"}
            or temporal_status not in {"VERIFIED", "FAILED", "UNVERIFIED", "NOT_APPLICABLE"}
            or state_status not in {"VERIFIED", "FAILED", "UNVERIFIED", "NOT_APPLICABLE"}
            or not isinstance(evidence, str)
            or not evidence.strip()
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise ValueError(f"Independent continuity judgment '{question_id}' is incomplete.")

        expected_facts = [str(value) for value in item["expected"]]
        expected_fact_ids = {f"fact-{index + 1:03d}" for index in range(len(expected_facts))}
        fact_judgments = judgment.get("fact_judgments")
        if (
            not isinstance(fact_judgments, list)
            or len(fact_judgments) != len(expected_fact_ids)
            or {value.get("fact_id") for value in fact_judgments if isinstance(value, dict)}
            != expected_fact_ids
        ):
            raise ValueError(
                f"Independent continuity judgment '{question_id}' does not cover every fact."
            )
        expected_fact_map = dict(zip(sorted(expected_fact_ids), expected_facts, strict=True))
        for fact_judgment in fact_judgments:
            if not isinstance(fact_judgment, dict):
                raise ValueError("Independent continuity fact judgment is malformed.")
            fact_id = fact_judgment.get("fact_id")
            if (
                not isinstance(fact_id, str)
                or fact_judgment.get("required_fact") != expected_fact_map.get(fact_id)
                or fact_judgment.get("status")
                not in {"SUPPORTED", "CONTRADICTED", "UNSUPPORTED", "UNRELATED", "UNVERIFIED"}
                or not isinstance(fact_judgment.get("evidence"), str)
                or not fact_judgment["evidence"].strip()
                or not isinstance(fact_judgment.get("reason"), str)
                or not fact_judgment["reason"].strip()
            ):
                raise ValueError(
                    f"Independent continuity fact judgment '{question_id}' is incomplete."
                )

        all_dimensions_supported = (
            all(value["status"] == "SUPPORTED" for value in fact_judgments)
            and temporal_status in {"VERIFIED", "NOT_APPLICABLE"}
            and state_status in {"VERIFIED", "NOT_APPLICABLE"}
        )
        has_contradiction = (
            judgment_status == "CONTRADICTED"
            or any(value["status"] == "CONTRADICTED" for value in fact_judgments)
            or temporal_status == "FAILED"
            or state_status == "FAILED"
        )
        has_unsupported = judgment_status == "UNSUPPORTED" or any(
            value["status"] in {"UNSUPPORTED", "UNRELATED"} for value in fact_judgments
        )
        has_unverified = (
            any(value["status"] == "UNVERIFIED" for value in fact_judgments)
            or temporal_status == "UNVERIFIED"
            or state_status == "UNVERIFIED"
            or judgment_status == "UNVERIFIED"
        )
        expected_status = (
            "SUPPORTED"
            if all_dimensions_supported and judgment_status == "SUPPORTED"
            else "CONTRADICTED"
            if has_contradiction
            else "UNSUPPORTED"
            if has_unsupported
            else "UNVERIFIED"
            if has_unverified
            else "UNSUPPORTED"
        )
        if judgment_status != expected_status:
            raise ValueError(
                f"Independent continuity judgment '{question_id}' status {judgment_status} "
                f"conflicts with its dimensions {expected_status}."
            )
        computed_statuses.append(judgment_status)

    expected_top_status = (
        "PASS"
        if all(value == "SUPPORTED" for value in computed_statuses)
        else "FAIL"
        if any(value in {"CONTRADICTED", "UNSUPPORTED"} for value in computed_statuses)
        else "UNVERIFIED"
    )
    if status != expected_top_status:
        raise ValueError(
            f"Independent continuity score status {status} conflicts with item judgments "
            f"{expected_top_status}."
        )


def _load_contract_for_run(workspace_path: Path, run_id: str) -> Any:
    from sqlalchemy import select

    from irh.contracts.research import ResearchContract
    from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
    from irh.infrastructure.persistence.models import RunRecordModel

    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    try:
        with session_factory() as session:
            record = (
                session.execute(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "research_contract",
                    )
                )
                .scalars()
                .first()
            )
            if record is None:
                raise ValueError(f"No persisted research contract for run '{run_id}'")
            return ResearchContract.model_validate_json(record.payload_json)
    finally:
        engine.dispose()


def _load_run_state(workspace_path: Path, run_id: str) -> tuple[str, str]:
    """Return the persisted lifecycle/stage for a resumable case run."""
    from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
    from irh.infrastructure.persistence.models import RunModel

    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    try:
        with session_factory() as session:
            run = session.get(RunModel, run_id)
            if run is None:
                raise ValueError(f"No persisted run '{run_id}'")
            return str(run.lifecycle), str(run.stage)
    finally:
        engine.dispose()


def _load_executor_result(workspace_path: Path, run_id: str) -> ResultPackage | None:
    from sqlalchemy import select

    from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
    from irh.infrastructure.persistence.models import RunRecordModel

    engine = create_sqlite_engine(workspace_path / "state.sqlite3")
    session_factory = get_session_factory(engine)
    try:
        with session_factory() as session:
            record = (
                session.execute(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == run_id,
                        RunRecordModel.record_kind == "executor_result",
                    )
                )
                .scalars()
                .first()
            )
            return ResultPackage.model_validate_json(record.payload_json) if record else None
    finally:
        engine.dispose()


def _build_frozen_negative_package(
    contract: Any,
    case_spec: dict[str, Any],
    source_info: dict[str, Any],
) -> ResultPackage:
    candidate = case_spec.get("candidate_claim")
    if not isinstance(candidate, dict):
        raise ValueError("Negative benchmark case lacks its frozen candidate_claim")
    source_id = source_info["source"].source_id
    snapshot_id = source_info["snapshot"].snapshot_id
    normalized_hash = source_info["snapshot"].normalized_hash
    citations = [
        Citation(
            source_id=source_id,
            snapshot_id=snapshot_id,
            locator=f"benchmark-{case_spec['case_id']}-citation-{index + 1}",
            text_hash=normalized_hash,
            quote=str(quote),
        )
        for index, quote in enumerate(candidate.get("citations", []))
    ]
    confidence = str(candidate.get("confidence", "medium")).lower()
    claim = ProposedClaim(
        claim_id=f"frozen-{case_spec['case_id'].lower()}",
        title=case_spec["topic"],
        statement=str(candidate.get("statement", "")),
        claim_type=ClaimType.FACT,
        confidence=ConfidenceLevel(confidence),
        citations=citations,
    )
    return ResultPackage(
        run_id=contract.run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="frozen-negative-input",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[claim],
        cited_sources=citations,
        usage=ExecutionUsage(tokens_used=None, cost_usd="0.00", external_calls=0),
        simulated=False,
        notes="Frozen adversarial review input; not provider-generated research.",
    )


_SEMANTIC_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "our",
        "that",
        "the",
        "their",
        "this",
        "to",
        "were",
        "was",
        "we",
        "with",
        "platform",
        "platforms",
        "product",
        "products",
        "technology",
        "technologies",
        "application",
        "applications",
        "customer",
        "customers",
        "segment",
        "segments",
        "industry",
        "industries",
        "official",
        "fiscal",
        "year",
    }
)

_SEMANTIC_WORD_ALIASES: dict[str, frozenset[str]] = {
    "begin": frozenset({"begin", "began", "begun", "start", "started", "entered"}),
    "expect": frozenset(
        {"expect", "expected", "expects", "anticipate", "anticipated", "anticipates", "projected"}
    ),
    "provide": frozenset(
        {
            "provide",
            "provides",
            "provided",
            "offer",
            "offers",
            "offering",
            "introduce",
            "introducing",
        }
    ),
    "enable": frozenset(
        {"enable", "enabled", "enables", "allow", "allows", "allowed", "support", "supports"}
    ),
    "utilize": frozenset(
        {"utilize", "utilizes", "utilizing", "use", "uses", "using", "employ", "employs"}
    ),
    "represent": frozenset(
        {"represent", "represented", "represents", "representative", "constituted"}
    ),
    "announce": frozenset({"announce", "announced", "announces", "disclose", "disclosed"}),
    "designate": frozenset(
        {"designate", "designated", "including", "include", "includes", "covering"}
    ),
    "account": frozenset({"account", "accounted", "represented", "constituted"}),
    "focus": frozenset({"focus", "focused", "focuses", "target", "targets"}),
    "build": frozenset({"build", "built", "building"}),
    "power": frozenset({"power", "powered"}),
    "ship": frozenset({"ship", "ships", "shipping", "shipped", "shipments"}),
    "qualify": frozenset({"qualify", "qualified", "qualification", "qualifications"}),
    "compare": frozenset({"compare", "compared", "comparison"}),
    "consume": frozenset({"consume", "consuming", "consumed"}),
}

_SEMANTIC_NEGATION_CUES = frozenset(
    {
        "not",
        "no",
        "never",
        "neither",
        "nor",
        "without",
        "cannot",
        "can't",
        "dont",
        "doesnt",
        "didnt",
        "isnt",
        "wasnt",
        "werent",
        "wont",
        "abandon",
        "abandoned",
        "cancel",
        "cancelled",
        "canceled",
        "halt",
        "halted",
        "postponed",
        "postponement",
        "delayed",
        "reverted",
        "terminated",
    }
)

_SEMANTIC_DIRECTIONAL_RELATIONS = frozenset({"enable", "utilize", "build", "power"})


def _semantic_tokens(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text.lower()).replace("’", "'")
    return re.findall(r"[a-z0-9α-ω]+", normalized)


def _semantic_alias_group(token: str) -> frozenset[str]:
    for canonical, aliases in _SEMANTIC_WORD_ALIASES.items():
        if token == canonical or token in aliases:
            return frozenset({canonical, *aliases})
    return frozenset({token})


def _semantic_token_present(token: str, haystack: list[str]) -> bool:
    group = _semantic_alias_group(token)
    for candidate in haystack:
        if candidate in group:
            return True
        if len(candidate) > 4 and candidate.endswith("s") and candidate[:-1] in group:
            return True
        if len(token) > 4 and token.endswith("s") and token[:-1] == candidate:
            return True
    return False


def _semantic_content_tokens(tokens: list[str]) -> list[str]:
    return list(dict.fromkeys(token for token in tokens if token not in _SEMANTIC_STOPWORDS))


def _semantic_minimum_overlap(token_count: int) -> int:
    if token_count <= 1:
        return 1
    return max(2, (token_count * 35 + 99) // 100)


def _semantic_text_support(
    expected: str,
    evidence: str,
    *,
    minimum_overlap: int | None = None,
) -> dict[str, Any]:
    """Compare two text spans as propositions, retaining failure reasons."""
    expected_content = _semantic_content_tokens(_semantic_tokens(expected))
    evidence_content = _semantic_content_tokens(_semantic_tokens(evidence))
    expected_numbers = _semantic_number_values(expected)
    evidence_numbers = _semantic_number_values(evidence)
    matched_tokens = [
        token for token in expected_content if _semantic_token_present(token, evidence_content)
    ]
    missing_numbers = sorted(expected_numbers - evidence_numbers)
    overlap_required = minimum_overlap or _semantic_minimum_overlap(len(expected_content))
    has_conflicting_numbers = bool(
        expected_numbers
        and evidence_numbers
        and missing_numbers
        and len(matched_tokens) >= overlap_required
    )
    polarity_conflict = _semantic_polarity_conflict(expected, evidence, expected_content)
    direction_preserved = _semantic_direction_is_preserved(expected, evidence)
    if not expected_content or not evidence_content:
        status = "UNVERIFIED"
        reason = "empty proposition span"
    elif len(matched_tokens) < overlap_required:
        status = "UNRELATED"
        reason = "insufficient proposition overlap"
    elif polarity_conflict or not direction_preserved:
        status = "CONTRADICTED"
        reason = "polarity or directional constraint conflicts"
    elif has_conflicting_numbers:
        status = "CONTRADICTED"
        reason = "numeric constraint conflicts"
    elif missing_numbers:
        status = "UNVERIFIED"
        reason = "required numeric detail is absent from the evidence"
    else:
        status = "SUPPORTED"
        reason = "content and proposition constraints are compatible"
    return {
        "supported": status == "SUPPORTED",
        "status": status,
        "reason": reason,
        "matched_tokens": matched_tokens,
        "missing_tokens": [
            token
            for token in expected_content
            if not _semantic_token_present(token, evidence_content)
        ],
        "missing_numbers": missing_numbers,
        "numeric_conflict": has_conflicting_numbers,
        "polarity_conflict": polarity_conflict,
        "direction_preserved": direction_preserved,
        "overlap": len(matched_tokens),
        "minimum_overlap": overlap_required,
    }


def _semantic_number_values(text: str) -> set[str]:
    return {number.replace(",", "") for number in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}


def _semantic_negation_cues(tokens: list[str]) -> set[str]:
    cues = set(tokens) & set(_SEMANTIC_NEGATION_CUES)
    if "not" in cues and "only" in tokens:
        cues.discard("not")
    return cues


def _semantic_clause_tokens(text: str) -> list[list[str]]:
    clauses = re.split(r"(?<=[.!?;])\s+|\s+(?:but|however|although)\s+", text, flags=re.IGNORECASE)
    return [_semantic_tokens(clause) for clause in clauses if clause.strip()]


def _semantic_polarity_conflict(fact: str, claim: str, fact_content: list[str]) -> bool:
    fact_negated = bool(_semantic_negation_cues(_semantic_tokens(fact)))
    fact_set = set(fact_content)
    minimum_overlap = 1 if len(fact_set) <= 1 else max(2, (len(fact_set) * 35 + 99) // 100)
    for clause in _semantic_clause_tokens(claim):
        clause_content = _semantic_content_tokens(clause)
        overlap = sum(_semantic_token_present(token, clause_content) for token in fact_content)
        if overlap < minimum_overlap:
            continue
        claim_negated = bool(_semantic_negation_cues(clause))
        if claim_negated != fact_negated:
            return True
    return False


def _semantic_find_subsequence(
    targets: list[str], tokens: list[str], *, before: int | None = None, after: int | None = None
) -> bool:
    positions: list[int] = []
    for target in targets:
        candidates = [
            index
            for index, token in enumerate(tokens)
            if _semantic_token_present(target, [token])
            and (before is None or index < before)
            and (after is None or index > after)
        ]
        if not candidates:
            return False
        next_position = candidates[0]
        if positions and next_position <= positions[-1]:
            candidates = [index for index in candidates if index > positions[-1]]
            if not candidates:
                return False
            next_position = candidates[0]
        positions.append(next_position)
    return True


def _semantic_direction_is_preserved(fact: str, claim: str) -> bool:
    fact_tokens = _semantic_tokens(fact)
    claim_tokens = _semantic_tokens(claim)
    for relation in _SEMANTIC_DIRECTIONAL_RELATIONS:
        relation_indices = [
            index
            for index, token in enumerate(fact_tokens)
            if token in _semantic_alias_group(relation)
        ]
        if not relation_indices:
            continue
        relation_index = relation_indices[0]
        left = _semantic_content_tokens(fact_tokens[:relation_index])[-2:]
        right = _semantic_content_tokens(fact_tokens[relation_index + 1 :])[:3]
        if not left or not right:
            continue
        claim_relation_positions = [
            index
            for index, token in enumerate(claim_tokens)
            if token in _semantic_alias_group(relation)
        ]
        if not claim_relation_positions:
            return False
        if not any(
            _semantic_find_subsequence(left, claim_tokens, before=position)
            and _semantic_find_subsequence(right, claim_tokens, after=position)
            for position in claim_relation_positions
        ):
            return False
    return True


def _citation_supports_fact(
    fact: str,
    claim: ProposedClaim,
    required_quote_strings: list[str],
) -> tuple[bool, list[str]]:
    supported_quotes: list[str] = []
    for citation in claim.citations:
        supported, _ = _citation_item_supports_fact(
            fact,
            citation,
            required_quote_strings,
        )
        if supported:
            supported_quotes.append(citation.quote)
    return bool(supported_quotes), supported_quotes


def _citation_item_supports_fact(
    fact: str,
    citation: Citation,
    required_quote_strings: list[str],
) -> tuple[bool, list[str]]:
    """Assess one citation's relation to one required fact."""
    support = _semantic_text_support(fact, citation.quote)
    if support["supported"]:
        return True, [citation.quote]
    return False, []


def _semantic_claim_clauses(statement: str) -> list[str]:
    clauses = re.split(
        r"(?<=[.!?;,])\s+|\s+(?:but|however|although|while|whereas)\s+",
        statement,
        flags=re.IGNORECASE,
    )
    return [clause.strip() for clause in clauses if clause.strip()]


def _citation_supports_claim_statement(
    statement: str, citation: Citation
) -> tuple[bool, dict[str, Any]]:
    """Require a citation to support at least one clause of its own claim."""
    best: dict[str, Any] | None = None
    for clause in _semantic_claim_clauses(statement):
        support = _semantic_text_support(clause, citation.quote, minimum_overlap=2)
        if best is None or support["overlap"] > best["overlap"]:
            best = {"clause": clause, **support}
        if support["supported"]:
            return True, {"clause": clause, **support}
    if best is not None:
        return False, best
    return False, {
        "clause": statement,
        **_semantic_text_support(statement, citation.quote, minimum_overlap=2),
    }


def _score_citation_relationships(
    required_facts: list[str],
    claims: list[ProposedClaim],
    required_quote_strings: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Persist an independent semantic judgment for every claim citation."""
    evidence: list[dict[str, Any]] = []
    for claim in claims:
        for citation_index, citation in enumerate(claim.citations):
            supporting_facts: list[str] = []
            fact_evidence: list[dict[str, Any]] = []
            for fact in required_facts:
                support = _semantic_text_support(fact, citation.quote)
                fact_evidence.append({"required_fact": fact, **support})
                if support["supported"]:
                    supporting_facts.append(fact)
            claim_supported, claim_support = _citation_supports_claim_statement(
                claim.statement,
                citation,
            )
            required_quote_matches = [
                quote
                for quote in (required_quote_strings or [])
                if quote and quote in citation.quote
            ]
            if not citation.quote.strip():
                status = "UNVERIFIED"
            elif claim_supported and supporting_facts:
                status = "SUPPORTED"
            elif claim_support.get("status") == "CONTRADICTED" or any(
                item["status"] == "CONTRADICTED" for item in fact_evidence
            ):
                status = "CONTRADICTED"
            elif claim_support.get("status") == "UNVERIFIED" or any(
                item["status"] == "UNVERIFIED" for item in fact_evidence
            ):
                status = "UNVERIFIED"
            elif supporting_facts:
                status = "UNRELATED"
            elif fact_evidence:
                status = "UNRELATED"
            else:
                status = "UNVERIFIED"
            evidence.append(
                {
                    "claim_id": claim.claim_id,
                    "citation_index": citation_index,
                    "quote": citation.quote,
                    "status": status,
                    "supporting_facts": supporting_facts,
                    "fact_evidence": fact_evidence,
                    "claim_supported": claim_supported,
                    "claim_support": claim_support,
                    "required_quote_matches": required_quote_matches,
                    "supported": status == "SUPPORTED",
                }
            )
    return evidence


def _score_required_facts(
    required_facts: list[str],
    claims: list[ProposedClaim],
    required_quote_strings: list[str] | None = None,
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """Score each required fact against final claim text and its own citations.

    This is deliberately a conservative claim-support rubric, not a free-form
    similarity score: numeric/technical anchors, polarity, directional
    relations, and claim-local citation support are all required.  The
    per-fact record is persisted so a missing or contradictory judgement is
    inspectable rather than silently becoming a benchmark pass.
    """
    required_quotes = required_quote_strings or []
    matched: list[str] = []
    evidence: list[dict[str, Any]] = []
    for fact in required_facts:
        fact_tokens = _semantic_tokens(fact)
        fact_content = _semantic_content_tokens(fact_tokens)
        fact_numbers = _semantic_number_values(fact)
        candidates: list[dict[str, Any]] = []
        for claim in claims:
            claim_tokens = _semantic_tokens(claim.statement)
            claim_content = _semantic_content_tokens(claim_tokens)
            missing_tokens = [
                token for token in fact_content if not _semantic_token_present(token, claim_content)
            ]
            claim_numbers = _semantic_number_values(claim.statement)
            missing_numbers = sorted(fact_numbers - claim_numbers)
            coverage = 1.0 - len(missing_tokens) / len(fact_content) if fact_content else 0.0
            polarity_conflict = _semantic_polarity_conflict(fact, claim.statement, fact_content)
            direction_preserved = _semantic_direction_is_preserved(fact, claim.statement)
            citation_supported, supported_quotes = _citation_supports_fact(
                fact, claim, required_quotes
            )
            supported = (
                not missing_tokens
                and not missing_numbers
                and coverage >= 0.90
                and not polarity_conflict
                and direction_preserved
                and citation_supported
            )
            candidates.append(
                {
                    "claim_id": claim.claim_id,
                    "coverage": round(coverage, 4),
                    "missing_tokens": missing_tokens,
                    "missing_numbers": missing_numbers,
                    "polarity_conflict": polarity_conflict,
                    "direction_preserved": direction_preserved,
                    "citation_supported": citation_supported,
                    "supported_quotes": supported_quotes,
                    "supported": supported,
                }
            )
        candidates.sort(
            key=lambda item: (
                bool(item["supported"]),
                item["coverage"],
                not item["polarity_conflict"],
                item["citation_supported"],
            ),
            reverse=True,
        )
        best = candidates[0] if candidates else None
        if best and best["supported"]:
            matched.append(fact)
            status = "SUPPORTED"
        else:
            status = "MISSING_OR_CONTRADICTED"
        evidence.append(
            {
                "required_fact": fact,
                "status": status,
                "candidate_claims": candidates,
                "selected_claim_id": best["claim_id"] if best else None,
            }
        )
    return matched, [fact for fact in required_facts if fact not in matched], evidence


def _required_fact_matches(
    required_facts: list[str],
    claims: list[ProposedClaim],
) -> tuple[list[str], list[str]]:
    """Compatibility wrapper for callers that only need semantic fact status."""
    matched, missing, _ = _score_required_facts(required_facts, claims)
    return matched, missing


def _semantic_text_contains(required: str, text: str) -> bool:
    """Check a short continuity anchor without substring false positives."""
    required_tokens = _semantic_content_tokens(_semantic_tokens(required))
    text_tokens = _semantic_content_tokens(_semantic_tokens(text))
    required_numbers = _semantic_number_values(required)
    if not required_tokens or not required_numbers.issubset(_semantic_number_values(text)):
        return False
    return all(_semantic_token_present(token, text_tokens) for token in required_tokens)


def _continuity_relevance_score(question_tokens: list[str], entry: dict[str, Any]) -> int:
    """Count topical overlap between a continuity question and one claim.

    Short canonical anchors such as ``2025`` are not unique enough to select
    a claim on their own.  Requiring two non-entity question terms prevents a
    capex claim mentioning 2025 from becoming part of a node-progression
    answer while still allowing a question to collect several related claims.
    """
    entry_tokens = _semantic_content_tokens(
        _semantic_tokens(f"{entry.get('subject', '')} {entry.get('statement', '')}")
    )
    entity_tokens = {"tsmc", "micron"}
    return sum(
        _semantic_token_present(token, entry_tokens)
        for token in dict.fromkeys(question_tokens)
        if token not in entity_tokens
    )


def _build_continuity_answer(
    spec: dict[str, Any], revision_entries: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], str]:
    """Build a question-scoped answer without consulting ground-truth labels."""
    question_tokens = _semantic_content_tokens(
        _semantic_tokens(f"{spec['subject']} {spec['question']}")
    )
    selected_entries = [
        entry
        for entry in revision_entries
        if entry["validity"] == "active"
        and _continuity_relevance_score(question_tokens, entry) >= 2
    ]
    selected_entries.sort(key=lambda item: (item["commit_at"], item["claim_id"]))
    return selected_entries, "\n".join(entry["statement"] for entry in selected_entries)


def _continuity_entry_supports_fact(fact: str, entry: dict[str, Any]) -> bool:
    """Score a committed entry after answer generation, never while selecting it."""
    package_claim = entry.get("package_claim")
    if not isinstance(package_claim, ProposedClaim):
        return False
    matched, missing, evidence = _score_required_facts([fact], [package_claim])
    return (
        matched == [fact]
        and not missing
        and len(evidence) == 1
        and evidence[0]["status"] == "SUPPORTED"
    )


def _package_structure_valid(package: ResultPackage, contract: Any) -> bool:
    """Check structural binding independently from quote and semantic checks."""
    if (
        package.run_id != contract.run_id
        or package.contract_id != contract.contract_id
        or package.contract_hash != contract.compute_hash()
        or package.simulated
        or set(package.requirement_manifest) != set(contract.requirement_ids)
        or not package.proposed_claims
    ):
        return False
    claim_ids: set[str] = set()
    for claim in package.proposed_claims:
        if not claim.claim_id.strip() or claim.claim_id in claim_ids or not claim.statement.strip():
            return False
        claim_ids.add(claim.claim_id)
        if not claim.citations:
            return False
        for citation in claim.citations:
            if not all(
                value.strip()
                for value in (
                    citation.source_id,
                    citation.snapshot_id,
                    citation.locator,
                    citation.text_hash,
                    citation.quote,
                )
            ):
                return False
    flattened = [
        citation.model_dump(mode="json")
        for claim in package.proposed_claims
        for citation in claim.citations
    ]
    return [citation.model_dump(mode="json") for citation in package.cited_sources] == flattened


def _package_citations_valid(package: ResultPackage, source_info: dict[str, Any]) -> bool:
    citations = [citation for claim in package.proposed_claims for citation in claim.citations]
    return bool(citations) and all(
        _citation_matches_source(citation, source_info) for citation in citations
    )


def _citation_matches_source(citation: Citation, source_info: dict[str, Any]) -> bool:
    source_id = source_info["source"].source_id
    snapshot = source_info["snapshot"]
    text = source_info.get("normalized_text", "")
    return (
        citation.source_id == source_id
        and citation.snapshot_id == snapshot.snapshot_id
        and citation.text_hash == snapshot.normalized_hash
        and citation.quote == citation.quote.strip()
        and citation.quote in text
    )


def _status_from_exception(exc: Exception) -> str:
    message = str(exc).lower()
    if is_provider_unavailable_failure("", message):
        return "UNAVAILABLE"
    if isinstance(exc, CallBudgetExceededError) or "budget" in message:
        return "BUDGET_EXHAUSTED"
    if "timed out" in message or "timeout" in message:
        return "TIMEOUT"
    if "empty" in message:
        return "EMPTY_RESPONSE"
    if "valid json" in message or "json" in message and "result" in message:
        return "INVALID_JSON"
    if "transport" in message or "invoke" in message or isinstance(exc, OSError):
        return "TRANSPORT_ERROR"
    return "ERROR"


def _is_technical_failure(status: str) -> bool:
    return status in {
        "TIMEOUT",
        "EMPTY_RESPONSE",
        "TRANSPORT_ERROR",
        "INVALID_JSON",
        "BUDGET_EXHAUSTED",
        "UNAVAILABLE",
        "ERROR",
    }


def _build_execution_summary(ledger: RealCallLedger) -> dict[str, Any]:
    """Summarize first-attempt failures, retries, and terminal call states."""
    groups: dict[tuple[str, str, str, str, str], list[Any]] = {}
    for entry in ledger.entries:
        key = (
            entry.phase,
            entry.provider,
            entry.model,
            entry.run_id or "",
            entry.prompt_hash or entry.call_id,
        )
        groups.setdefault(key, []).append(entry)

    retry_groups: list[dict[str, Any]] = []
    for entries in groups.values():
        if len(entries) <= 1:
            continue
        first = entries[0]
        final = entries[-1]
        retry_groups.append(
            {
                "phase": first.phase,
                "provider": first.provider,
                "model": first.model,
                "attempts": len(entries),
                "first_status": first.status,
                "first_error": first.error_message,
                "final_status": final.status,
            }
        )

    failed_attempts = [entry for entry in ledger.entries if entry.status in {"FAILED", "CANCELLED"}]
    return {
        "total_attempts": len(ledger.entries),
        "max_attempts": ledger.max_calls,
        "remaining_attempts": max(0, ledger.max_calls - len(ledger.entries)),
        "retry_count": sum(max(0, len(entries) - 1) for entries in groups.values()),
        "retry_groups": retry_groups,
        "failed_attempts": len(failed_attempts),
        "first_failures": [
            {
                "phase": entry.phase,
                "provider": entry.provider,
                "model": entry.model,
                "status": entry.status,
                "error": entry.error_message,
                "parse_status": entry.parse_status,
            }
            for entry in failed_attempts
        ],
    }


def _case_error(
    case_id: str,
    case_spec: dict[str, Any],
    detail: str,
    *,
    execution_status: str,
    positive: bool,
) -> BenchmarkCaseResult:
    return BenchmarkCaseResult(
        case_id=case_id,
        topic=case_spec["topic"],
        expected_disposition="ACCEPT" if positive else "REJECT",
        actual_disposition="REJECT",
        passed=False,
        execution_status=execution_status,
        evaluation_status="ERROR",
        rejection_source="FAIL_CLOSED_ERROR",
        traceable=False,
        citation_valid=False,
        details=detail,
    )


def _unstarted_case_result(case_id: str, case_spec: dict[str, Any]) -> BenchmarkCaseResult:
    """Represent a case not called after a stop without making it terminal."""
    return BenchmarkCaseResult(
        case_id=case_id,
        topic=case_spec["topic"],
        expected_disposition=case_spec["expected_disposition"],
        actual_disposition="REJECT",
        passed=False,
        execution_status="BUDGET_EXHAUSTED",
        evaluation_status="UNVERIFIED",
        rejection_source="FAIL_CLOSED_ERROR",
        traceable=False,
        citation_valid=False,
        details=(
            "Case was not called after the evaluator stopped for technical failures or budget. "
            "No terminal case checkpoint was written; resume can process this case."
        ),
    )


def _continuity_not_run_results(
    continuity_specs: list[dict[str, Any]],
    continuity_ground_truth: dict[str, Any],
    *,
    reason: str,
    provider: str,
    model: str,
    reasoning_effort: str | None,
) -> list[ContinuityQuestionResult]:
    """Represent continuity rows skipped after a provider-dependent stop.

    The rows stay in the report so the fixed denominator remains visible.  No
    answer or score is synthesized, and each row is explicitly unverified.
    """
    results: list[ContinuityQuestionResult] = []
    for spec in continuity_specs:
        question_id = str(spec["question_id"])
        expected = [
            str(item)
            for item in continuity_ground_truth.get(question_id, {}).get("canonical_key_facts", [])
        ]
        results.append(
            ContinuityQuestionResult(
                question_id=question_id,
                subject=str(spec["subject"]),
                passed=False,
                expected_facts=expected,
                matched_facts=[],
                details=f"Continuity phase was not started: {reason}",
                temporal_status="UNVERIFIED",
                state_status="UNVERIFIED",
                independent_semantic_score={
                    "phase": "CONTINUITY_SCORE",
                    "status": "UNVERIFIED",
                    "reason": reason,
                    "provider": provider,
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                },
            )
        )
    return results


def _populate_disposition_fields(report: SemanticQualityReport) -> None:
    positive = [case for case in report.cases if case.expected_disposition == "ACCEPT"]
    negative = [case for case in report.cases if case.expected_disposition == "REJECT"]
    report.positive_accepted = sum(
        1
        for case in positive
        if case.actual_disposition == "ACCEPT" and case.evaluation_status == "EVALUATED"
    )
    report.positive_rejected = sum(
        1
        for case in positive
        if case.actual_disposition == "REJECT" and case.evaluation_status == "EVALUATED"
    )
    report.positive_errors = sum(1 for case in positive if case.evaluation_status == "ERROR")
    report.positive_pending = (
        len(positive) - report.positive_accepted - report.positive_rejected - report.positive_errors
    )
    report.negative_false_accepted = sum(
        1
        for case in negative
        if case.actual_disposition == "ACCEPT" and case.evaluation_status == "EVALUATED"
    )
    report.negative_correct_rejected = sum(
        1
        for case in negative
        if case.actual_disposition == "REJECT" and case.evaluation_status == "EVALUATED"
    )
    report.negative_errors = sum(1 for case in negative if case.evaluation_status == "ERROR")
    report.negative_pending = (
        len(negative)
        - report.negative_false_accepted
        - report.negative_correct_rejected
        - report.negative_errors
    )


def _build_real_quality_report(
    benchmark_id: str,
    cases: list[BenchmarkCaseResult],
    continuity_results: list[ContinuityQuestionResult],
    continuity_expected_question_ids: list[str],
    target_metrics: dict[str, Any],
    ledger: RealCallLedger,
    config_digest: str,
    executor: SubscribedAgentExecutor,
    reviewer: SubscribedReviewer,
    semantic_scorer: SubscribedReviewer | None = None,
) -> SemanticQualityReport:
    positive = [case for case in cases if case.expected_disposition == "ACCEPT"]
    negative = [case for case in cases if case.expected_disposition == "REJECT"]
    positive_accepted = sum(
        1
        for case in positive
        if case.actual_disposition == "ACCEPT" and case.evaluation_status == "EVALUATED"
    )
    positive_rejected = sum(
        1
        for case in positive
        if case.actual_disposition == "REJECT" and case.evaluation_status == "EVALUATED"
    )
    positive_errors = sum(1 for case in positive if case.evaluation_status == "ERROR")
    positive_pending = len(positive) - positive_accepted - positive_rejected - positive_errors
    negative_false_accepted = sum(
        1
        for case in negative
        if case.actual_disposition == "ACCEPT" and case.evaluation_status == "EVALUATED"
    )
    negative_correct_rejected = sum(
        1
        for case in negative
        if case.actual_disposition == "REJECT" and case.evaluation_status == "EVALUATED"
    )
    negative_errors = sum(1 for case in negative if case.evaluation_status == "ERROR")
    negative_pending = (
        len(negative) - negative_false_accepted - negative_correct_rejected - negative_errors
    )

    correct_accepted = sum(1 for case in positive if case.passed)
    traceable = sum(1 for case in positive if case.traceable)
    citation_relationships = [
        relationship for case in positive for relationship in case.citation_relationship_evidence
    ]
    citation_denominator = len(citation_relationships)
    citation_numerator = sum(
        bool(relationship.get("supported")) for relationship in citation_relationships
    )
    citation_accuracy = citation_numerator / citation_denominator if citation_denominator else 0.0
    pending = positive_pending + negative_pending
    evaluation_errors = positive_errors + negative_errors
    structure_valid_count = sum(case.structure_valid for case in positive)
    semantic_supported_count = sum(case.semantic_supported for case in positive)
    group_sums_match = (
        positive_accepted + positive_rejected + positive_errors + positive_pending == len(positive)
        and negative_false_accepted + negative_correct_rejected + negative_errors + negative_pending
        == len(negative)
    )
    continuity_ok = continuity_question_results_gate_passed(
        continuity_results,
        target_metrics.get("fixed_continuity_questions_min", 5),
        expected_question_ids=continuity_expected_question_ids,
    )
    overall_pass = (
        group_sums_match
        and evaluation_errors == 0
        and pending == 0
        and structure_valid_count == len(positive)
        and traceable / max(1, len(positive)) >= target_metrics.get("traceability_rate_min", 1.0)
        and negative_false_accepted <= target_metrics.get("major_error_acceptance_max", 0)
        and correct_accepted / max(1, len(positive))
        >= target_metrics.get("correct_sample_acceptance_rate_min", 0.90)
        and semantic_supported_count / max(1, len(positive))
        >= target_metrics.get("correct_sample_acceptance_rate_min", 0.90)
        and citation_denominator > 0
        and citation_accuracy >= target_metrics.get("citation_relationship_accuracy_min", 0.95)
        and continuity_ok
    )
    return SemanticQualityReport(
        benchmark_id=benchmark_id,
        overall_verdict="PASS" if overall_pass else "FAIL",
        sample_size=len(cases) + len(continuity_expected_question_ids),
        correct_accepted=correct_accepted,
        correct_total=len(positive),
        false_accepted=negative_false_accepted,
        false_total=len(negative),
        # For new reports this legacy field is deliberately scoped to the
        # negative group; it cannot produce the old mixed 20/12 fraction.
        false_rejected=negative_correct_rejected,
        pending=pending,
        traceability_rate=traceable / max(1, len(positive)),
        traceability_numerator=traceable,
        traceability_denominator=len(positive),
        citation_accuracy=citation_accuracy,
        citation_numerator=citation_numerator,
        citation_denominator=citation_denominator,
        continuity_verified_count=len(
            {
                item.question_id
                for item in continuity_results
                if item.passed and item.question_id in set(continuity_expected_question_ids)
            }
        ),
        continuity_total=len(continuity_expected_question_ids),
        continuity_expected_question_ids=continuity_expected_question_ids,
        evaluation_errors=evaluation_errors,
        positive_accepted=positive_accepted,
        positive_rejected=positive_rejected,
        positive_errors=positive_errors,
        positive_pending=positive_pending,
        negative_false_accepted=negative_false_accepted,
        negative_correct_rejected=negative_correct_rejected,
        negative_errors=negative_errors,
        negative_pending=negative_pending,
        execution_summary=_build_execution_summary(ledger),
        cases=cases,
        continuity_results=continuity_results,
        notes=[
            "Real benchmark positives use ControlledRunner -> SubscribedAgentExecutor.execute; no evaluator private CLI call.",
            "Negative cases are frozen adversarial inputs and are not reported as provider-generated research.",
            "Ground-truth labels are consumed only after provider execution for isolated scoring.",
            f"Executor: provider={executor.provider}, model={executor.model}, reasoning_effort={executor.reasoning_effort or 'CLI default'}.",
            f"Reviewer: provider={reviewer.provider}, model={reviewer.model}, reasoning_effort={reviewer.reasoning_effort or 'CLI default'}.",
            (
                "Independent semantic scorer: "
                f"provider={semantic_scorer.provider}, model={semantic_scorer.model}, "
                f"reasoning_effort={semantic_scorer.reasoning_effort or 'CLI default'}."
                if semantic_scorer is not None
                else "Independent semantic scorer: NOT_RUN for this report construction."
            ),
            f"Call ledger: {ledger.calls_count}/{ledger.max_calls}; checkpoint config digest={config_digest}.",
            "Continuity denominator is the complete preregistered question ID set; missing or unexpected IDs fail the gate.",
        ],
    )
