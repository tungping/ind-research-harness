"""Offline calibration bundle and report contracts for MVP v0.4 WP4."""

from __future__ import annotations

import hashlib
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from irh.contracts.canonical import CanonicalRevision, ObjectKind
from irh.contracts.forecast import (
    ForecastAdjudication,
    ForecastLedgerData,
    ForecastScoreability,
)
from irh.contracts.review import ReviewPhase, ReviewResult, ReviewTask
from irh.contracts.v04_evaluation import V04Split, V04TargetOperator


class V04CalibrationEvidenceKind(StrEnum):
    FORECAST_LABEL = "forecast_label"
    EXECUTOR_RESULT = "executor_result"
    REVIEW_RESULT = "review_result"
    COST_LEDGER = "cost_ledger"


class V04CalibrationMetricStatus(StrEnum):
    BLOCKED_SAMPLE_GATE = "BLOCKED_SAMPLE_GATE"
    BLOCKED_RUN_LINEAGE = "BLOCKED_RUN_LINEAGE"
    INSUFFICIENT_SAMPLE = "INSUFFICIENT_SAMPLE"
    COMPUTED_REPORT_ONLY = "COMPUTED_REPORT_ONLY"


class V04CalibrationLineageStatus(StrEnum):
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNVERIFIED = "UNVERIFIED"
    VERIFIED = "VERIFIED"
    MISMATCH = "MISMATCH"


class V04CalibrationCostSummaryStatus(StrEnum):
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNVERIFIED_PERSISTENCE = "UNVERIFIED_PERSISTENCE"
    MISMATCHED_PERSISTENCE = "MISMATCHED_PERSISTENCE"
    REPORTED_SUPPLIED_RECORDS = "REPORTED_SUPPLIED_RECORDS"


class V04CalibrationGuardrailSetStatus(StrEnum):
    NOT_SUPPLIED = "NOT_SUPPLIED"
    NOT_FROZEN = "NOT_FROZEN"
    SYNTHETIC_TEST_ONLY = "SYNTHETIC_TEST_ONLY"
    ATTESTATION_UNVERIFIED = "ATTESTATION_UNVERIFIED"
    INSUFFICIENT_SAMPLE = "INSUFFICIENT_SAMPLE"
    FROZEN_AND_ATTESTED = "FROZEN_AND_ATTESTED"
    RESULTS_NOT_SUPPLIED = "RESULTS_NOT_SUPPLIED"
    RESULTS_INCOMPLETE = "RESULTS_INCOMPLETE"


class V04CalibrationGuardrailMetricStatus(StrEnum):
    BLOCKED_NO_EVALUATION_SET = "BLOCKED_NO_EVALUATION_SET"
    BLOCKED_NO_EVALUATION_RESULTS = "BLOCKED_NO_EVALUATION_RESULTS"
    BLOCKED_INCOMPLETE_EVALUATION_RESULTS = "BLOCKED_INCOMPLETE_EVALUATION_RESULTS"
    BLOCKED_NOT_FROZEN = "BLOCKED_NOT_FROZEN"
    BLOCKED_ATTESTATION = "BLOCKED_ATTESTATION"
    SYNTHETIC_TEST_ONLY = "SYNTHETIC_TEST_ONLY"
    INSUFFICIENT_SAMPLE = "INSUFFICIENT_SAMPLE"
    COMPUTED_GUARDRAIL = "COMPUTED_GUARDRAIL"


class V04CalibrationEvaluationSetState(StrEnum):
    DRAFT = "DRAFT"
    FROZEN = "FROZEN"


class V04CalibrationDecision(StrEnum):
    ACCEPT = "ACCEPT"
    REJECT = "REJECT"
    UNRESOLVED = "UNRESOLVED"


class V04CalibrationCitationJudgment(StrEnum):
    SUPPORTS = "SUPPORTS"
    DOES_NOT_SUPPORT = "DOES_NOT_SUPPORT"
    UNRESOLVED = "UNRESOLVED"


class V04CalibrationContinuityJudgment(StrEnum):
    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    UNRESOLVED = "UNRESOLVED"


V04CalibrationGuardrailMetricId = Literal[
    "major_conclusion_traceability_rate",
    "major_error_acceptance",
    "correct_sample_acceptance_rate",
    "citation_relationship_accuracy",
    "fixed_continuity_questions_verified",
]


def _require_verification_reference(value: str) -> str:
    normalized = value.strip()
    parts = normalized.split("/")
    if (
        not normalized
        or normalized.startswith("/")
        or ".." in parts
        or parts[:2] != ["docs", "verification"]
    ):
        raise ValueError("artifact reference must be repository-local under docs/verification")
    return normalized


class V04CalibrationEvidenceArtifact(BaseModel):
    """A hash-bound source artifact included in an offline WP4 input bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str = Field(min_length=1)
    kind: V04CalibrationEvidenceKind
    reference: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("artifact_id")
    @classmethod
    def require_nonblank_artifact_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("artifact_id must not be blank")
        return normalized

    @field_validator("reference")
    @classmethod
    def validate_reference(cls, value: str) -> str:
        return _require_verification_reference(value)


class V04CalibrationInputBundle(BaseModel):
    """Offline manifest of frozen WP0 inputs and existing WP4 evidence artifacts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["v0.4.wp4.bundle.v1", "v0.4.wp4.bundle.v2"]
    bundle_id: str = Field(min_length=1)
    contract_reference: str = Field(min_length=1)
    contract_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    workspace_database_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    guardrail_evaluation_set_reference: str | None = None
    guardrail_evaluation_set_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    guardrail_attestation_reference: str | None = None
    guardrail_attestation_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    guardrail_evaluation_results_reference: str | None = None
    guardrail_evaluation_results_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    evidence_artifacts: list[V04CalibrationEvidenceArtifact] = Field(default_factory=list)

    @field_validator("bundle_id")
    @classmethod
    def require_nonblank_bundle_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("bundle_id must not be blank")
        return normalized

    @field_validator("contract_reference")
    @classmethod
    def validate_contract_reference(cls, value: str) -> str:
        return _require_verification_reference(value)

    @model_validator(mode="after")
    def validate_unique_evidence_artifacts(self) -> V04CalibrationInputBundle:
        artifact_ids = [artifact.artifact_id for artifact in self.evidence_artifacts]
        if len(artifact_ids) != len(set(artifact_ids)):
            raise ValueError("evidence artifact IDs must be unique")
        set_reference_fields = (
            self.guardrail_evaluation_set_reference,
            self.guardrail_evaluation_set_sha256,
        )
        attestation_reference_fields = (
            self.guardrail_attestation_reference,
            self.guardrail_attestation_sha256,
        )
        result_reference_fields = (
            self.guardrail_evaluation_results_reference,
            self.guardrail_evaluation_results_sha256,
        )
        if any(value is not None for value in set_reference_fields) != all(
            value is not None for value in set_reference_fields
        ):
            raise ValueError("guardrail evaluation-set reference and SHA-256 must be paired")
        if any(value is not None for value in attestation_reference_fields) != all(
            value is not None for value in attestation_reference_fields
        ):
            raise ValueError("guardrail attestation reference and SHA-256 must be paired")
        if any(value is not None for value in set_reference_fields) != any(
            value is not None for value in attestation_reference_fields
        ):
            raise ValueError("guardrail evaluation set and independent attestation must be paired")
        if any(value is not None for value in result_reference_fields) != all(
            value is not None for value in result_reference_fields
        ):
            raise ValueError("guardrail evaluation-results reference and SHA-256 must be paired")
        if any(value is not None for value in result_reference_fields) and not all(
            value is not None for value in (*set_reference_fields, *attestation_reference_fields)
        ):
            raise ValueError("guardrail evaluation results require a frozen set and attestation")
        if self.guardrail_evaluation_set_reference is not None:
            _require_verification_reference(self.guardrail_evaluation_set_reference)
            assert self.guardrail_attestation_reference is not None
            _require_verification_reference(self.guardrail_attestation_reference)
        if self.guardrail_evaluation_results_reference is not None:
            _require_verification_reference(self.guardrail_evaluation_results_reference)
        return self


class V04CalibrationEvaluationCase(BaseModel):
    """One preregistered case with an independently labeled expected decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1)
    expected_decision: V04CalibrationDecision
    major_error: bool | None = None

    @model_validator(mode="after")
    def validate_major_error_label(self) -> V04CalibrationEvaluationCase:
        if self.major_error is True and self.expected_decision != V04CalibrationDecision.REJECT:
            raise ValueError("an independently labeled major-error case must be a reject case")
        return self


class V04CalibrationMajorConclusion(BaseModel):
    """An observed major conclusion and the provenance fields required by the guardrail."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    conclusion_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    independently_labeled_major: bool
    accepted: bool
    object_version: str | None = None
    source_locator: str | None = None
    run_id: str | None = None
    qa_record_id: str | None = None
    commit_id: str | None = None

    @model_validator(mode="after")
    def validate_provenance_fields(self) -> V04CalibrationMajorConclusion:
        for name in ("object_version", "source_locator", "run_id", "qa_record_id", "commit_id"):
            value = getattr(self, name)
            if value is not None and not value.strip():
                raise ValueError(f"{name} must be omitted or non-blank")
        return self


class V04CalibrationCitationLink(BaseModel):
    """One accepted Evidence Link and its independent support judgment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_link_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    accepted: bool
    judgment: V04CalibrationCitationJudgment


class V04CalibrationContinuityResult(BaseModel):
    """Observed independent verification for a preregistered critical question."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    question_id: str = Field(min_length=1)
    judgment: V04CalibrationContinuityJudgment


class V04CalibrationObservedCaseDecision(BaseModel):
    """One case-level system decision recorded after the frozen labels are attested."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1)
    observed_decision: V04CalibrationDecision


class V04CalibrationEvaluationSet(BaseModel):
    """Pre-outcome frozen labels and continuity-question IDs for the five WP0 guardrails."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["v0.4.wp4.evaluation-set.v1"]
    evaluation_set_id: str = Field(min_length=1)
    contract_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    state: V04CalibrationEvaluationSetState
    synthetic: bool
    independent_labeler_id: str = Field(min_length=1)
    preregistered_at: datetime
    cases: list[V04CalibrationEvaluationCase] = Field(default_factory=list)
    preregistered_critical_question_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_evaluation_set(self) -> V04CalibrationEvaluationSet:
        if self.preregistered_at.tzinfo is None or self.preregistered_at.utcoffset() is None:
            raise ValueError("preregistered_at must include a timezone")
        case_ids = [item.case_id for item in self.cases]
        question_ids = self.preregistered_critical_question_ids
        for values, label in (
            (case_ids, "case IDs"),
            (question_ids, "preregistered critical question IDs"),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"{label} must be unique")
        if any(not value.strip() for value in question_ids):
            raise ValueError("preregistered critical question IDs must not be blank")
        return self


class V04CalibrationEvaluationResults(BaseModel):
    """Post-attestation observations and independent judgments for a frozen WP4 set."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["v0.4.wp4.evaluation-results.v1"]
    evaluation_results_id: str = Field(min_length=1)
    evaluation_set_id: str = Field(min_length=1)
    evaluation_set_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    independent_scorer_id: str = Field(min_length=1)
    outcomes_unblinded_at: datetime
    case_decisions: list[V04CalibrationObservedCaseDecision] = Field(default_factory=list)
    major_conclusions: list[V04CalibrationMajorConclusion] = Field(default_factory=list)
    citation_links: list[V04CalibrationCitationLink] = Field(default_factory=list)
    continuity_results: list[V04CalibrationContinuityResult] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_evaluation_results(self) -> V04CalibrationEvaluationResults:
        if (
            self.outcomes_unblinded_at.tzinfo is None
            or self.outcomes_unblinded_at.utcoffset() is None
        ):
            raise ValueError("outcomes_unblinded_at must include a timezone")
        for values, label in (
            ([item.case_id for item in self.case_decisions], "observed case IDs"),
            ([item.conclusion_id for item in self.major_conclusions], "major conclusion IDs"),
            ([item.evidence_link_id for item in self.citation_links], "Evidence Link IDs"),
            ([item.question_id for item in self.continuity_results], "continuity result IDs"),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"{label} must be unique")
        return self


class V04CalibrationEvaluationSetAttestation(BaseModel):
    """Independent pre-outcome attestation bound to the exact evaluation-set bytes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["v0.4.wp4.evaluation-set-attestation.v1"]
    evaluation_set_id: str = Field(min_length=1)
    evaluation_set_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    contract_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    independent_reviewer_id: str = Field(min_length=1)
    attested_at: datetime
    decision: Literal["PRE_OUTCOME_SCOPE_CONFIRMED"]
    independent_reviewer_reference: str = Field(min_length=1)
    independent_reviewer_record_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("independent_reviewer_reference")
    @classmethod
    def validate_reviewer_reference(cls, value: str) -> str:
        return _require_verification_reference(value)

    @model_validator(mode="after")
    def validate_attestation_time(self) -> V04CalibrationEvaluationSetAttestation:
        if self.attested_at.tzinfo is None or self.attested_at.utcoffset() is None:
            raise ValueError("attested_at must include a timezone")
        return self


class V04CalibrationForecastLabelEvidence(BaseModel):
    """Cohort-bound forecast revision and its existing WP2 adjudication record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["v0.4.wp4.forecast-label.v1"]
    sample_id: str = Field(min_length=1)
    event_group_id: str = Field(min_length=1)
    forecast: CanonicalRevision
    adjudication: ForecastAdjudication

    @model_validator(mode="after")
    def validate_forecast_label_binding(self) -> V04CalibrationForecastLabelEvidence:
        if self.forecast.kind != ObjectKind.CLAIM:
            raise ValueError("forecast label evidence must reference a canonical Claim revision")
        if self.forecast.forecast_scoreability != ForecastScoreability.SCOREABLE:
            raise ValueError(
                "forecast label evidence requires a scoreable Forecast Ledger revision"
            )
        raw_ledger = self.forecast.payload.get("forecast_ledger")
        if not isinstance(raw_ledger, dict):
            raise ValueError("forecast label evidence is missing Forecast Ledger data")
        ledger = ForecastLedgerData.model_validate(raw_ledger)
        if self.adjudication.forecast_id != self.forecast.object_id:
            raise ValueError("forecast label ID does not match the canonical Claim ID")
        if self.adjudication.forecast_revision != self.forecast.revision:
            raise ValueError("forecast label revision does not match the canonical Claim revision")
        expected_rule_hash = hashlib.sha256(
            ledger.terms.resolution_rule.encode("utf-8")
        ).hexdigest()
        if self.adjudication.resolution_rule_sha256 != expected_rule_hash:
            raise ValueError("forecast label resolution-rule hash does not match its forecast")
        return self


class V04CalibrationReviewEvidence(BaseModel):
    """A review result paired with the persisted task that establishes its Run binding."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["v0.4.wp4.review-evidence.v1"]
    task: ReviewTask
    result: ReviewResult

    @model_validator(mode="after")
    def validate_review_task_binding(self) -> V04CalibrationReviewEvidence:
        if self.result.task_id != self.task.task_id:
            raise ValueError("review result task_id does not match its task")
        if self.result.task_hash != self.task.compute_hash():
            raise ValueError("review result task_hash does not match its task")
        if self.result.phase != self.task.phase:
            raise ValueError("review result phase does not match its task")
        return self


class V04CalibrationCostLedgerEvidence(BaseModel):
    """One existing budget_ledger row, preserving its original amount strings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reservation_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    attempt_key: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    reserved: str = Field(min_length=1)
    actual: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    status: str = Field(min_length=1)

    @field_validator(
        "reservation_id", "run_id", "attempt_key", "kind", "reserved", "actual", "unit", "status"
    )
    @classmethod
    def require_nonblank_ledger_values(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("budget ledger values must not be blank")
        return normalized


class V04CalibrationCostGroup(BaseModel):
    """Exact amounts for supplied, persistence-verified rows sharing one ledger grain."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    ledger_status: str = Field(min_length=1)
    record_count: int = Field(ge=1)
    reserved_total: Decimal | None
    actual_total: Decimal | None
    reserved_unparsed_count: int = Field(ge=0)
    actual_unparsed_count: int = Field(ge=0)

    @field_validator("run_id", "kind", "unit", "ledger_status")
    @classmethod
    def require_nonblank_group_keys(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("cost group keys must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_amount_totals(self) -> V04CalibrationCostGroup:
        for name, total, unparsed_count in (
            ("reserved", self.reserved_total, self.reserved_unparsed_count),
            ("actual", self.actual_total, self.actual_unparsed_count),
        ):
            if (total is None) != (unparsed_count > 0):
                raise ValueError(
                    f"{name} total must be withheld exactly when an amount is unparseable"
                )
            if total is not None and not total.is_finite():
                raise ValueError(f"{name} total must be finite")
            if unparsed_count > self.record_count:
                raise ValueError(f"{name} unparsed count must not exceed record_count")
        return self


class V04CalibrationCostSummary(BaseModel):
    """Cost-ledger subtotal with explicit persistence and completeness limits."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: V04CalibrationCostSummaryStatus
    record_count: int = Field(ge=0)
    persistence_verified_count: int = Field(ge=0)
    persistence_unverified_count: int = Field(ge=0)
    persistence_mismatched_count: int = Field(ge=0)
    groups: list[V04CalibrationCostGroup] = Field(default_factory=list)
    completeness_claim: Literal[False] = False

    @model_validator(mode="after")
    def validate_summary(self) -> V04CalibrationCostSummary:
        persistence_count = (
            self.persistence_verified_count
            + self.persistence_unverified_count
            + self.persistence_mismatched_count
        )
        if persistence_count != self.record_count:
            raise ValueError("persistence counts must sum to record_count")
        if self.status == V04CalibrationCostSummaryStatus.NOT_APPLICABLE:
            if self.record_count or self.groups:
                raise ValueError("NOT_APPLICABLE cost summary must not contain records")
        elif self.status == V04CalibrationCostSummaryStatus.UNVERIFIED_PERSISTENCE:
            if not self.record_count or not self.persistence_unverified_count or self.groups:
                raise ValueError(
                    "UNVERIFIED_PERSISTENCE requires unverified records and no amount groups"
                )
            if self.persistence_mismatched_count:
                raise ValueError("mismatched persistence must use MISMATCHED_PERSISTENCE")
        elif self.status == V04CalibrationCostSummaryStatus.MISMATCHED_PERSISTENCE:
            if not self.record_count or not self.persistence_mismatched_count or self.groups:
                raise ValueError(
                    "MISMATCHED_PERSISTENCE requires mismatched records and no amount groups"
                )
        else:
            if (
                not self.record_count
                or self.persistence_verified_count != self.record_count
                or not self.groups
                or sum(group.record_count for group in self.groups) != self.record_count
            ):
                raise ValueError(
                    "reported cost groups require every supplied record to be persistence-verified"
                )
            keys = [
                (group.run_id, group.kind, group.unit, group.ledger_status) for group in self.groups
            ]
            if len(keys) != len(set(keys)):
                raise ValueError("cost summary group keys must be unique")
        return self


class V04CalibrationArtifactCheck(BaseModel):
    """Integrity result for one referenced offline evidence artifact."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str
    kind: V04CalibrationEvidenceKind
    reference: str
    expected_sha256: str
    actual_sha256: str
    verified: bool
    record_id: str | None = None
    run_id: str | None = None
    executor_id: str | None = None
    reviewer_id: str | None = None
    review_phase: ReviewPhase | None = None
    review_task_id: str | None = None
    sample_id: str | None = None
    event_group_id: str | None = None
    label_version: int | None = Field(default=None, ge=1)
    policy_id: str | None = None
    policy_version: str | None = None
    attempt_key: str | None = None
    record_status: str | None = None
    simulated: bool | None = None
    tokens_used: int | None = None
    reserved_cost: str | None = None
    reported_cost: str | None = None
    cost_unit: str | None = None
    external_calls: int | None = None


class V04CalibrationMetricResult(BaseModel):
    """One split-scoped, report-only forecast Brier result and its denominator."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_id: Literal["forecast_brier_score"]
    status: V04CalibrationMetricStatus
    split: V04Split
    event_group_ids: list[str]
    cohort_assignment_count: int = Field(ge=0)
    forecast_evidence_count: int = Field(ge=0)
    persistence_verified_count: int = Field(default=0, ge=0)
    eligible_count: int = Field(ge=0)
    matured_count: int = Field(ge=0)
    resolved_count: int = Field(ge=0)
    unresolved_count: int = Field(ge=0)
    not_due_count: int = Field(ge=0)
    excluded_count: int = Field(ge=0)
    exclusion_counts: dict[str, int]
    numerator: Decimal | None = Field(default=None, ge=Decimal("0"))
    denominator: int = Field(ge=0)
    value: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("1"))
    scored_sample_ids: list[str] = Field(default_factory=list)
    statistical_quality_claim: Literal[False] = False

    @model_validator(mode="after")
    def validate_metric_result(self) -> V04CalibrationMetricResult:
        if self.matured_count > self.eligible_count:
            raise ValueError("matured_count must not exceed eligible_count")
        if self.persistence_verified_count > self.forecast_evidence_count:
            raise ValueError("persistence_verified_count must not exceed forecast_evidence_count")
        if self.resolved_count > self.matured_count:
            raise ValueError("resolved_count must not exceed matured_count")
        if self.denominator != self.resolved_count:
            raise ValueError("Brier denominator must equal resolved_count")
        if self.excluded_count != sum(self.exclusion_counts.values()):
            raise ValueError("excluded_count must equal the sum of exclusive exclusion counts")
        if any(count < 0 for count in self.exclusion_counts.values()):
            raise ValueError("exclusion counts must not be negative")
        if len(self.event_group_ids) != len(set(self.event_group_ids)):
            raise ValueError("metric event group IDs must be unique")
        if len(self.scored_sample_ids) != len(set(self.scored_sample_ids)):
            raise ValueError("scored sample IDs must be unique")
        if (self.numerator is None) != (self.value is None):
            raise ValueError("Brier numerator and value must be present or absent together")
        if self.status == V04CalibrationMetricStatus.COMPUTED_REPORT_ONLY:
            if self.denominator <= 0 or self.numerator is None or self.value is None:
                raise ValueError("a computed Brier result requires a non-zero denominator")
            if self.value != self.numerator / Decimal(self.denominator):
                raise ValueError("Brier value must equal numerator divided by denominator")
        elif self.numerator is not None or self.value is not None:
            raise ValueError("a blocked or insufficient Brier result must not contain a score")
        return self


class V04CalibrationGuardrailMetricResult(BaseModel):
    """One independently labeled result for a frozen WP0 quality guardrail."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_id: V04CalibrationGuardrailMetricId
    status: V04CalibrationGuardrailMetricStatus
    numerator: Decimal | None = Field(default=None, ge=Decimal("0"))
    denominator: int = Field(ge=0)
    value: Decimal | None = Field(default=None, ge=Decimal("0"))
    target: Decimal
    target_operator: V04TargetOperator
    target_met: bool | None = None
    unresolved_count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_guardrail_metric(self) -> V04CalibrationGuardrailMetricResult:
        if self.target_operator == V04TargetOperator.NONE:
            raise ValueError("a WP4 guardrail metric requires its frozen target operator")
        if not self.target.is_finite():
            raise ValueError("a WP4 guardrail target must be finite")
        if self.status == V04CalibrationGuardrailMetricStatus.COMPUTED_GUARDRAIL:
            if self.numerator is None or self.value is None or self.denominator <= 0:
                raise ValueError("a computed guardrail requires a numerator and denominator")
            if self.target_met is None:
                raise ValueError("a computed guardrail must report its frozen target comparison")
            if self.numerator > self.denominator:
                raise ValueError("guardrail numerator must not exceed its denominator")
            expected_value = (
                self.numerator
                if self.metric_id == "major_error_acceptance"
                else self.numerator / Decimal(self.denominator)
            )
            if self.value != expected_value:
                raise ValueError("guardrail value must match its frozen numerator and denominator")
            expected_target_met = {
                V04TargetOperator.MINIMUM: self.value >= self.target,
                V04TargetOperator.MAXIMUM: self.value <= self.target,
                V04TargetOperator.EXACT: self.value == self.target,
            }[self.target_operator]
            if self.target_met != expected_target_met:
                raise ValueError("guardrail target_met must match the frozen target comparison")
        elif self.numerator is not None or self.value is not None or self.target_met is not None:
            raise ValueError("blocked and insufficient guardrails must not expose a metric value")
        return self


class V04CalibrationGuardrailEvaluationSetCheck(BaseModel):
    """Integrity and floor summary for the frozen inputs and bound observations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: V04CalibrationGuardrailSetStatus
    evaluation_set_id: str | None = None
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    case_count: int = Field(ge=0)
    expected_accept_count: int = Field(ge=0)
    expected_reject_count: int = Field(ge=0)
    critical_question_count: int = Field(ge=0)
    independent_reviewer_id: str | None = None
    evaluation_results_id: str | None = None
    evaluation_results_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    independent_scorer_id: str | None = None
    observed_case_count: int = Field(default=0, ge=0)
    missing_case_ids: list[str] = Field(default_factory=list)
    outcomes_unblinded_at: datetime | None = None
    reason: str

    @model_validator(mode="after")
    def validate_set_check(self) -> V04CalibrationGuardrailEvaluationSetCheck:
        if self.expected_accept_count + self.expected_reject_count > self.case_count:
            raise ValueError("expected accept/reject counts must not exceed case_count")
        if self.status == V04CalibrationGuardrailSetStatus.NOT_SUPPLIED:
            if (
                any(
                    value is not None
                    for value in (
                        self.evaluation_set_id,
                        self.sha256,
                        self.independent_reviewer_id,
                        self.evaluation_results_id,
                        self.evaluation_results_sha256,
                        self.independent_scorer_id,
                        self.outcomes_unblinded_at,
                    )
                )
                or any(
                    (
                        self.case_count,
                        self.expected_accept_count,
                        self.expected_reject_count,
                        self.critical_question_count,
                        self.observed_case_count,
                    )
                )
                or self.missing_case_ids
            ):
                raise ValueError("NOT_SUPPLIED evaluation-set check must be empty")
        elif not self.evaluation_set_id or not self.sha256:
            raise ValueError("a supplied evaluation set requires its identity and SHA-256")
        if (self.evaluation_results_id is None) != (self.evaluation_results_sha256 is None):
            raise ValueError("evaluation results ID and SHA-256 must be paired")
        if self.evaluation_results_id is None and (
            self.independent_scorer_id is not None
            or self.observed_case_count
            or self.outcomes_unblinded_at
        ):
            raise ValueError("evaluation result details require a verified results artifact")
        if self.evaluation_results_id is not None and (
            self.independent_scorer_id is None or self.outcomes_unblinded_at is None
        ):
            raise ValueError("verified evaluation results require scorer and unblinding metadata")
        if self.status == V04CalibrationGuardrailSetStatus.RESULTS_INCOMPLETE and (
            not self.evaluation_results_id or not self.missing_case_ids
        ):
            raise ValueError("RESULTS_INCOMPLETE requires a result artifact and missing case IDs")
        return self


class V04CalibrationPersistenceCheck(BaseModel):
    """Read-only check tying one declared artifact to its persisted workspace record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str
    kind: V04CalibrationEvidenceKind
    record_id: str | None = None
    run_id: str | None = None
    status: Literal["VERIFIED", "UNVERIFIED", "MISMATCH"]
    reason: str


class V04CalibrationWorkspaceLineage(BaseModel):
    """Snapshot-bound results of read-only Run and evidence persistence checks."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: V04CalibrationLineageStatus
    expected_database_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    actual_database_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    checks: list[V04CalibrationPersistenceCheck] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_lineage_status(self) -> V04CalibrationWorkspaceLineage:
        if self.status == V04CalibrationLineageStatus.NOT_APPLICABLE and self.checks:
            raise ValueError("NOT_APPLICABLE workspace lineage must not contain checks")
        if self.status == V04CalibrationLineageStatus.VERIFIED and any(
            check.status != "VERIFIED" for check in self.checks
        ):
            raise ValueError("VERIFIED workspace lineage requires every artifact check to pass")
        if self.expected_database_sha256 is not None and self.actual_database_sha256 is not None:
            if self.status == V04CalibrationLineageStatus.VERIFIED and (
                self.expected_database_sha256 != self.actual_database_sha256
            ):
                raise ValueError("VERIFIED workspace lineage requires matching database hashes")
        return self


class V04CalibrationReport(BaseModel):
    """WP4 flow-wiring result, explicitly separate from a calibration conclusion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["v0.4.wp4.report.v1", "v0.4.wp4.report.v2"]
    bundle_id: str
    bundle_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    flow_verdict: Literal["PASS_OFFLINE", "BLOCKED_CONTRACT"]
    calibration_verdict: Literal[
        "BLOCKED_WAITING_FOR_MATURE_LABELS",
        "BLOCKED_WP0_CONTRACT",
        "BLOCKED_RUN_LINEAGE",
        "BLOCKED_WP4_METRICS_NOT_IMPLEMENTED",
    ]
    contract_reference: str
    contract_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    contract_schema_version: str
    contract_status: str
    contract_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    cohort_manifest_reference: str
    cohort_manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    cohort_manifest_id: str
    cohort_population_status: str
    cohort_assignment_count: int = Field(ge=0)
    cohort_included_count: int = Field(ge=0)
    cohort_split_counts: dict[str, int]
    sample_readiness: dict[str, object]
    workspace_lineage: V04CalibrationWorkspaceLineage
    cost_summary: V04CalibrationCostSummary
    guardrail_evaluation_set: V04CalibrationGuardrailEvaluationSetCheck = Field(
        default_factory=lambda: V04CalibrationGuardrailEvaluationSetCheck(
            status=V04CalibrationGuardrailSetStatus.NOT_SUPPLIED,
            case_count=0,
            expected_accept_count=0,
            expected_reject_count=0,
            critical_question_count=0,
            reason="No separately frozen WP4 quality evaluation set was supplied.",
        )
    )
    verified_artifacts: list[V04CalibrationArtifactCheck]
    uncomputed_wp0_metric_ids: list[str]
    scope_limitations: list[str]
    metrics: list[V04CalibrationMetricResult] = Field(default_factory=list)
    quality_guardrails: list[V04CalibrationGuardrailMetricResult] = Field(default_factory=list)

    def to_markdown(self) -> str:
        lines = [
            "# MVP v0.4 WP4 Calibration Report (offline flow)",
            "",
            f"- Bundle: `{self.bundle_id}`",
            f"- Flow wiring: **{self.flow_verdict}**",
            f"- Calibration: **{self.calibration_verdict}**",
            f"- WP0 contract: `{self.contract_schema_version}` / `{self.contract_status}`",
            f"- Cohort: `{self.cohort_manifest_id}` / `{self.cohort_population_status}`",
            f"- Assignments: {self.cohort_assignment_count}; included: {self.cohort_included_count}",
            f"- Sample readiness: `{self.sample_readiness['sample_status']}`",
            f"- Hash-verified evidence artifacts: {len(self.verified_artifacts)}",
            f"- Persisted workspace lineage: `{self.workspace_lineage.status.value}`",
            "",
            "## Evidence artifact traceability",
            "",
        ]
        if self.verified_artifacts:
            persistence_by_artifact = {
                check.artifact_id: check for check in self.workspace_lineage.checks
            }
            lines.extend(
                [
                    "| Artifact | Kind | Record | Run | Expected SHA-256 | Actual SHA-256 | Content hash check | Executor / reviewer | Phase | Label / policy version | Review task / attempt | Persisted linkage |",
                    "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
                ]
            )
            for artifact in self.verified_artifacts:
                lineage_check = persistence_by_artifact.get(artifact.artifact_id)
                actor_id = artifact.executor_id or artifact.reviewer_id or "—"
                phase = "—" if artifact.review_phase is None else artifact.review_phase.value
                versions = []
                if artifact.label_version is not None:
                    versions.append(f"label={artifact.label_version}")
                if artifact.policy_id is not None:
                    versions.append(f"policy={artifact.policy_id}")
                if artifact.policy_version is not None:
                    versions.append(f"policy-version={artifact.policy_version}")
                related_record = artifact.review_task_id or artifact.attempt_key or "—"
                persistence_status = (
                    "NOT_CHECKED" if lineage_check is None else lineage_check.status
                )
                lines.append(
                    f"| `{artifact.artifact_id}` | `{artifact.kind.value}` | "
                    f"`{artifact.record_id or '—'}` | `{artifact.run_id or '—'}` | "
                    f"`{artifact.expected_sha256}` | `{artifact.actual_sha256}` | "
                    f"`{'VERIFIED' if artifact.verified else 'UNVERIFIED'}` | "
                    f"`{actor_id}` | `{phase}` | `{', '.join(versions) or '—'}` | "
                    f"`{related_record}` | `{persistence_status}` |"
                )
            lines.append("")
        else:
            lines.extend(["No evidence artifacts were supplied.", ""])
        lines.extend(
            [
                "## Independent quality evaluation set",
                "",
                f"- Status: `{self.guardrail_evaluation_set.status.value}`",
                f"- Evaluation set: `{self.guardrail_evaluation_set.evaluation_set_id or '—'}`",
                f"- Cases: {self.guardrail_evaluation_set.case_count}; expected ACCEPT: "
                f"{self.guardrail_evaluation_set.expected_accept_count}; expected REJECT: "
                f"{self.guardrail_evaluation_set.expected_reject_count}; preregistered critical "
                f"questions: {self.guardrail_evaluation_set.critical_question_count}",
                f"- Independent reviewer: `{self.guardrail_evaluation_set.independent_reviewer_id or '—'}`",
                f"- Observation artifact: `{self.guardrail_evaluation_set.evaluation_results_id or '—'}` / SHA-256 `{self.guardrail_evaluation_set.evaluation_results_sha256 or '—'}`; observed cases: {self.guardrail_evaluation_set.observed_case_count}",
                f"- Missing observed case IDs: {', '.join(self.guardrail_evaluation_set.missing_case_ids) or 'none'}",
                f"- Independent scorer: `{self.guardrail_evaluation_set.independent_scorer_id or '—'}`; outcomes unblinded at: `{self.guardrail_evaluation_set.outcomes_unblinded_at or '—'}`",
                "",
                "## Frozen quality guardrails",
                "",
            ]
        )
        if self.quality_guardrails:
            lines.extend(
                [
                    "| Metric | Status | Value | Numerator / denominator | Frozen target | Target met | Unresolved |",
                    "| --- | --- | ---: | ---: | ---: | --- | ---: |",
                ]
            )
            for guardrail_metric in self.quality_guardrails:
                value = "—" if guardrail_metric.value is None else str(guardrail_metric.value)
                numerator = (
                    "—" if guardrail_metric.numerator is None else str(guardrail_metric.numerator)
                )
                target_met = (
                    "—"
                    if guardrail_metric.target_met is None
                    else str(guardrail_metric.target_met).lower()
                )
                lines.append(
                    f"| `{guardrail_metric.metric_id}` | `{guardrail_metric.status.value}` | "
                    f"{value} | {numerator} / {guardrail_metric.denominator} | "
                    f"{guardrail_metric.target} ({guardrail_metric.target_operator.value}) | "
                    f"{target_met} | {guardrail_metric.unresolved_count} |"
                )
            lines.append("")
        else:
            lines.extend(["No frozen quality-guardrail definitions were evaluated.", ""])
        lines.extend(
            [
                "## Supplied cost records (not total run spend)",
                "",
                f"- Summary status: `{self.cost_summary.status.value}`",
                f"- Supplied ledger rows: {self.cost_summary.record_count}; persistence verified: "
                f"{self.cost_summary.persistence_verified_count}; unverified: "
                f"{self.cost_summary.persistence_unverified_count}; mismatched: "
                f"{self.cost_summary.persistence_mismatched_count}",
                "- Subtotals cover only supplied rows; completeness is not claimed and units are not converted.",
                "",
            ]
        )
        if self.cost_summary.groups:
            lines.extend(
                [
                    "| Run | Kind | Unit | Ledger status | Rows | Reserved subtotal | Actual subtotal | Unparsed reserved / actual |",
                    "| --- | --- | --- | --- | ---: | ---: | ---: | ---: |",
                ]
            )
            for group in self.cost_summary.groups:
                reserved = "—" if group.reserved_total is None else str(group.reserved_total)
                actual = "—" if group.actual_total is None else str(group.actual_total)
                lines.append(
                    f"| `{group.run_id}` | `{group.kind}` | `{group.unit}` | "
                    f"`{group.ledger_status}` | {group.record_count} | {reserved} | {actual} | "
                    f"{group.reserved_unparsed_count} / {group.actual_unparsed_count} |"
                )
            lines.append("")
        elif self.cost_summary.record_count:
            lines.extend(
                [
                    "No amount subtotals are emitted until every supplied ledger row has verified persistence.",
                    "",
                ]
            )
        else:
            lines.extend(["No cost-ledger rows were supplied.", ""])
        lines.extend(
            [
                "## Metrics",
                "",
            ]
        )
        if self.metrics:
            lines.extend(
                [
                    "| Metric | Split | Status | Score | Numerator / denominator | Persisted / forecast evidence | Eligible / matured / resolved | Unresolved / not due / excluded |",
                    "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for metric in self.metrics:
                score = "—" if metric.value is None else str(metric.value)
                lines.append(
                    f"| `{metric.metric_id}` | `{metric.split.value}` | `{metric.status.value}` | "
                    f"{score} | {metric.numerator if metric.numerator is not None else '—'} / "
                    f"{metric.denominator} | {metric.persistence_verified_count} / "
                    f"{metric.forecast_evidence_count} | {metric.eligible_count} / {metric.matured_count} / "
                    f"{metric.resolved_count} | {metric.unresolved_count} / "
                    f"{metric.not_due_count} / {metric.excluded_count} |"
                )
            lines.extend(
                [
                    "",
                    "A computed value is report-only and does not establish statistical calibration quality.",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "No calibration metric was computed; absence is not a zero score or a pass.",
                    "",
                ]
            )
        if self.uncomputed_wp0_metric_ids:
            lines.extend(["Registered WP0 metrics not computed:", ""])
            lines.extend(f"- `{metric_id}`" for metric_id in self.uncomputed_wp0_metric_ids)
            lines.append("")
        lines.extend(["## Scope limitations", ""])
        lines.extend(f"- {item}" for item in self.scope_limitations)
        return "\n".join(lines) + "\n"
