"""Evaluation and cohort-manifest contracts for MVP v0.4 WP0."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator


class V04ContractStatus(StrEnum):
    BLOCKED_CONTRACT = "BLOCKED_CONTRACT"
    READY = "READY"


class V04MetricUse(StrEnum):
    GUARDRAIL = "GUARDRAIL"
    REPORT_ONLY = "REPORT_ONLY"


class V04TargetOperator(StrEnum):
    MINIMUM = "MINIMUM"
    MAXIMUM = "MAXIMUM"
    EXACT = "EXACT"
    NONE = "NONE"


class V04MatureSampleGateStatus(StrEnum):
    BLOCKED = "BLOCKED"
    FROZEN = "FROZEN"


class V04Split(StrEnum):
    DEVELOPMENT = "DEVELOPMENT"
    CALIBRATION = "CALIBRATION"
    HOLDOUT = "HOLDOUT"


class V04ManifestPopulationStatus(StrEnum):
    EMPTY_PENDING_SAMPLE_IDENTITIES = "EMPTY_PENDING_SAMPLE_IDENTITIES"
    POPULATED = "POPULATED"


class V04InclusionStatus(StrEnum):
    INCLUDED = "INCLUDED"
    EXCLUDED = "EXCLUDED"


class V04ContinuityQuestionGate(BaseModel):
    """Minimum preregistered critical-question set and its all-pass rule."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    minimum_preregistered_critical_questions: int = Field(ge=5)
    require_all_critical_questions_verified: Literal[True]


class V04MatureForecastThresholdEvidence(BaseModel):
    """Declared threshold evidence; its timestamp is not independent preregistration proof."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_id: str = Field(min_length=1)
    contract_schema_version: str = Field(pattern=r"^v0\.4\.wp0\.v[1-9][0-9]*$")
    minimum_mature_resolved_forecasts: int = Field(gt=0)
    applicable_event_group_ids: list[str] = Field(min_length=1)
    preregistered_at: datetime
    basis_reference: str = Field(min_length=1)
    basis_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    rationale: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_preregistration(self) -> V04MatureForecastThresholdEvidence:
        if self.preregistered_at.tzinfo is None or self.preregistered_at.utcoffset() is None:
            raise ValueError("threshold preregistration timestamp must include a timezone")
        if len(self.applicable_event_group_ids) != len(set(self.applicable_event_group_ids)):
            raise ValueError("threshold applicable event group IDs must be unique")
        if not self.basis_reference.startswith("docs/verification/"):
            raise ValueError("threshold basis must reference a verification artifact")
        return self


class V04PreregistrationAttestation(BaseModel):
    """Independent pre-outcome review binding the contract, cohort, threshold, and groups."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attestation_id: str = Field(min_length=1)
    contract_schema_version: str = Field(pattern=r"^v0\.4\.wp0\.v[1-9][0-9]*$")
    contract_basis_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    threshold_evidence_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    cohort_manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    applicable_event_group_ids: list[str] = Field(min_length=1)
    preregistered_at: datetime
    attested_at: datetime
    outcomes_unblinded_at: datetime | None = None
    decision: Literal["PRE_OUTCOME_SCOPE_CONFIRMED"]
    independent_reviewer_reference: str = Field(min_length=1)
    independent_reviewer_record_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_pre_outcome_binding(self) -> V04PreregistrationAttestation:
        for field_name in ("preregistered_at", "attested_at", "outcomes_unblinded_at"):
            timestamp = getattr(self, field_name)
            if timestamp is not None and (
                timestamp.tzinfo is None or timestamp.utcoffset() is None
            ):
                raise ValueError(f"{field_name} must include a timezone")
        if self.attested_at < self.preregistered_at:
            raise ValueError("independent attestation cannot predate the declared preregistration")
        if (
            self.outcomes_unblinded_at is not None
            and self.attested_at >= self.outcomes_unblinded_at
        ):
            raise ValueError("independent attestation must precede outcome unblinding")
        if len(self.applicable_event_group_ids) != len(set(self.applicable_event_group_ids)):
            raise ValueError("attested applicable event group IDs must be unique")
        if not (
            self.independent_reviewer_reference.startswith("docs/verification/")
            or self.independent_reviewer_reference.startswith("https://")
        ):
            raise ValueError("independent reviewer reference must identify a verification record")
        return self


class V04MetricDefinition(BaseModel):
    """An explicit metric definition with a named population and denominator."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_id: str = Field(min_length=1)
    definition: str = Field(min_length=1)
    numerator: str = Field(min_length=1)
    denominator: str = Field(min_length=1)
    exclusion_reasons: list[str] = Field(min_length=1)
    unit: str = Field(min_length=1)
    target: float | None
    target_operator: V04TargetOperator
    target_source: str | None
    use: V04MetricUse

    @model_validator(mode="after")
    def validate_target_provenance(self) -> V04MetricDefinition:
        if self.use == V04MetricUse.GUARDRAIL and self.target is None:
            raise ValueError("guardrail metrics require a frozen target")
        if self.use == V04MetricUse.GUARDRAIL and self.target_operator == V04TargetOperator.NONE:
            raise ValueError("guardrail metrics require a target operator")
        if self.target is not None and not self.target_source:
            raise ValueError("a metric target requires its source")
        if self.use == V04MetricUse.REPORT_ONLY and (
            self.target is not None or self.target_operator != V04TargetOperator.NONE
        ):
            raise ValueError("report-only metrics must not imply an acceptance target")
        return self


class V04SampleGate(BaseModel):
    """Separate scenario-set minimums from mature-forecast calibration minimums."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra={
            "allOf": [
                {
                    "if": {
                        "properties": {"mature_forecast_gate_status": {"const": "FROZEN"}},
                        "required": ["mature_forecast_gate_status"],
                    },
                    "then": {
                        "required": [
                            "minimum_mature_resolved_forecasts",
                            "mature_forecast_threshold_evidence_reference",
                            "mature_forecast_threshold_evidence_sha256",
                            "mature_forecast_applicable_event_group_ids",
                        ],
                        "properties": {
                            "minimum_mature_resolved_forecasts": {
                                "type": "integer",
                                "exclusiveMinimum": 0,
                            },
                            "mature_forecast_threshold_evidence_reference": {
                                "type": "string",
                                "minLength": 1,
                            },
                            "mature_forecast_applicable_event_group_ids": {
                                "type": "array",
                                "minItems": 1,
                            },
                        },
                    },
                }
            ]
        },
    )

    minimum_frozen_accept_cases: int = Field(ge=10)
    minimum_frozen_reject_cases: int = Field(ge=10)
    minimum_mature_resolved_forecasts: int | None = Field(default=None, gt=0)
    mature_forecast_gate_status: V04MatureSampleGateStatus
    mature_forecast_gate_reason: str | None
    mature_forecast_threshold_evidence_reference: str | None = None
    mature_forecast_threshold_evidence_sha256: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$"
    )
    mature_forecast_applicable_event_group_ids: list[str] = Field(default_factory=list)
    preregistration_attestation_reference: str | None = None
    preregistration_attestation_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_mature_sample_gate(self) -> V04SampleGate:
        if self.mature_forecast_gate_status == V04MatureSampleGateStatus.BLOCKED:
            if self.minimum_mature_resolved_forecasts is not None:
                raise ValueError("a blocked mature-forecast gate must not claim a minimum")
            if not self.mature_forecast_gate_reason:
                raise ValueError("a blocked mature-forecast gate requires a reason")
            if (
                self.mature_forecast_threshold_evidence_reference is not None
                or self.mature_forecast_threshold_evidence_sha256 is not None
                or self.mature_forecast_applicable_event_group_ids
                or self.preregistration_attestation_reference is not None
                or self.preregistration_attestation_sha256 is not None
            ):
                raise ValueError("a blocked mature-forecast gate must not claim threshold evidence")
        else:
            if self.minimum_mature_resolved_forecasts is None:
                raise ValueError("a frozen mature-forecast gate requires a numeric minimum")
            if self.mature_forecast_gate_reason is not None:
                raise ValueError("a frozen mature-forecast gate must not retain a blocker reason")
            if not self.mature_forecast_threshold_evidence_reference:
                raise ValueError("a frozen mature-forecast gate requires threshold evidence")
            if not self.mature_forecast_threshold_evidence_sha256:
                raise ValueError("threshold evidence must be bound by SHA-256")
            if not self.mature_forecast_applicable_event_group_ids:
                raise ValueError("threshold evidence must identify applicable event groups")
            if len(self.mature_forecast_applicable_event_group_ids) != len(
                set(self.mature_forecast_applicable_event_group_ids)
            ):
                raise ValueError("threshold applicable event group IDs must be unique")
            if (self.preregistration_attestation_reference is None) != (
                self.preregistration_attestation_sha256 is None
            ):
                raise ValueError("preregistration attestation reference and SHA-256 must be paired")
        return self


class V04CostCeiling(BaseModel):
    """Hard external-call and provider-cost ceiling for the authorized scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    maximum_external_attempts: int = Field(ge=0)
    maximum_provider_cost_usd: Decimal | None = Field(default=Decimal("0"), ge=Decimal("0"))
    provider_cost_status: Literal["KNOWN_LIMIT", "UNKNOWN_ACCEPTED"] = "KNOWN_LIMIT"

    @model_validator(mode="after")
    def validate_provider_cost_disclosure(self) -> V04CostCeiling:
        if self.provider_cost_status == "KNOWN_LIMIT" and self.maximum_provider_cost_usd is None:
            raise ValueError("a known provider-cost limit requires a numeric ceiling")
        if (
            self.provider_cost_status == "UNKNOWN_ACCEPTED"
            and self.maximum_provider_cost_usd is not None
        ):
            raise ValueError("unknown accepted provider cost must not be represented as a number")
        return self


class V04ApprovalBoundary(BaseModel):
    """Explicit authorization boundary; implementation does not grant authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    real_provider_calls_authorized: bool
    real_provider_approval_reference: str | None = None
    production_policy_change_authorized: bool
    production_policy_promotion_requires_human_approval: bool

    @model_validator(mode="after")
    def require_authorization_reference(self) -> V04ApprovalBoundary:
        if self.real_provider_calls_authorized and not self.real_provider_approval_reference:
            raise ValueError("authorized real provider calls require an approval reference")
        if self.production_policy_change_authorized:
            raise ValueError("WP0 cannot authorize a production Policy change")
        if not self.production_policy_promotion_requires_human_approval:
            raise ValueError("production Policy promotion must remain human-approved")
        return self


class V04F8Reconciliation(BaseModel):
    """Preserve the report and the independent decision as distinct evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    latest_report_reference: str = Field(min_length=1)
    reported_machine_status: str = Field(min_length=1)
    independent_acceptance_reference: str | None
    independent_acceptance_kind: str | None
    independent_acceptance_sha256: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    bounded_real_status: str = Field(min_length=1)
    reconciliation_status: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_independent_acceptance_reference(self) -> V04F8Reconciliation:
        reference_parts = (
            self.independent_acceptance_reference,
            self.independent_acceptance_kind,
            self.independent_acceptance_sha256,
        )
        if any(part is not None for part in reference_parts) and not all(
            part is not None for part in reference_parts
        ):
            raise ValueError(
                "F8 independent acceptance reference, type, and SHA-256 are bound together"
            )
        if self.independent_acceptance_reference is not None:
            if self.independent_acceptance_kind != "INDEPENDENT_ACCEPTANCE":
                raise ValueError("F8 reference must identify an independent acceptance artifact")
            if not (
                self.independent_acceptance_reference.startswith("docs/verification/")
                or self.independent_acceptance_reference.startswith("https://")
            ):
                raise ValueError("F8 acceptance reference must be a verification path or HTTPS URL")
        return self


class V04DataDictionaryEntry(BaseModel):
    """One defined field in the WP0 sample and evaluation data dictionary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    field_id: str = Field(min_length=1)
    definition: str = Field(min_length=1)
    null_or_unknown_semantics: str = Field(min_length=1)


class V04EvaluationContract(BaseModel):
    """Versioned WP0 contract for metrics, sample gates, budget, and authority."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra={
            "allOf": [
                {
                    "if": {
                        "properties": {"schema_version": {"const": "v0.4.wp0.v2"}},
                        "required": ["schema_version"],
                    },
                    "then": {"required": ["continuity_gate"]},
                },
                {
                    "if": {
                        "properties": {"schema_version": {"const": "v0.4.wp0.v3"}},
                        "required": ["schema_version"],
                    },
                    "then": {
                        "required": ["continuity_gate"],
                        "properties": {
                            "sample_gate": {
                                "allOf": [
                                    {
                                        "if": {
                                            "properties": {
                                                "mature_forecast_gate_status": {"const": "FROZEN"}
                                            },
                                            "required": ["mature_forecast_gate_status"],
                                        },
                                        "then": {
                                            "required": [
                                                "preregistration_attestation_reference",
                                                "preregistration_attestation_sha256",
                                            ]
                                        },
                                    }
                                ]
                            }
                        },
                    },
                },
            ]
        },
    )

    contract_id: str = Field(min_length=1)
    schema_version: str = Field(pattern=r"^v0\.4\.wp0\.v[1-9][0-9]*$")
    status: V04ContractStatus
    cutoff_rule: str = Field(min_length=1)
    label_version: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)
    cohort_manifest_reference: str = Field(min_length=1)
    cohort_manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    data_dictionary: list[V04DataDictionaryEntry] = Field(min_length=1)
    metrics: list[V04MetricDefinition] = Field(min_length=1)
    inclusion_rule: str = Field(min_length=1)
    exclusion_reasons: list[str] = Field(min_length=1)
    maturity_rule: str = Field(min_length=1)
    sample_gate: V04SampleGate
    split_rule: str = Field(min_length=1)
    quality_guardrails: list[str] = Field(min_length=1)
    cost_ceiling: V04CostCeiling
    human_cost_dimensions: list[str] = Field(min_length=1)
    m6_timezone: str = Field(min_length=1)
    approval_boundary: V04ApprovalBoundary
    f8_reconciliation: V04F8Reconciliation
    continuity_gate: V04ContinuityQuestionGate | None = None
    blockers: list[str]

    @model_validator(mode="after")
    def validate_readiness(self) -> V04EvaluationContract:
        metric_ids = [metric.metric_id for metric in self.metrics]
        if len(metric_ids) != len(set(metric_ids)):
            raise ValueError("metric_id values must be unique")
        dictionary_ids = [entry.field_id for entry in self.data_dictionary]
        if len(dictionary_ids) != len(set(dictionary_ids)):
            raise ValueError("data dictionary field_id values must be unique")

        if self.schema_version in {"v0.4.wp0.v2", "v0.4.wp0.v3"} and self.continuity_gate is None:
            raise ValueError("v2+ contract requires an explicit continuity question gate")
        if (
            self.schema_version == "v0.4.wp0.v3"
            and self.sample_gate.mature_forecast_gate_status == V04MatureSampleGateStatus.FROZEN
            and not self.sample_gate.preregistration_attestation_reference
        ):
            raise ValueError("v3 frozen sample gate requires a pre-outcome attestation reference")
        if self.continuity_gate is not None:
            continuity_metrics = [
                metric
                for metric in self.metrics
                if metric.metric_id == "fixed_continuity_questions_verified"
            ]
            if len(continuity_metrics) != 1:
                raise ValueError("continuity gate requires exactly one continuity guardrail metric")
            metric = continuity_metrics[0]
            if (
                metric.target != 1.0
                or metric.target_operator != V04TargetOperator.MINIMUM
                or metric.use != V04MetricUse.GUARDRAIL
            ):
                raise ValueError("continuity guardrail must require all critical questions to pass")

        try:
            ZoneInfo(self.m6_timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("m6_timezone must be a recognized IANA timezone") from exc

        if not self.approval_boundary.real_provider_calls_authorized and (
            self.cost_ceiling.maximum_external_attempts != 0
            or self.cost_ceiling.provider_cost_status != "KNOWN_LIMIT"
            or self.cost_ceiling.maximum_provider_cost_usd != Decimal("0")
        ):
            raise ValueError(
                "unauthorized real provider execution requires a zero call/cost ceiling"
            )

        if self.status == V04ContractStatus.BLOCKED_CONTRACT:
            if not self.blockers:
                raise ValueError("BLOCKED_CONTRACT requires at least one explicit blocker")
        else:
            if self.blockers:
                raise ValueError("READY contract must not retain blockers")
            if self.continuity_gate is None:
                raise ValueError("READY contract requires an explicit continuity question gate")
            if self.sample_gate.mature_forecast_gate_status != V04MatureSampleGateStatus.FROZEN:
                raise ValueError("READY contract requires a frozen mature-forecast sample gate")
            if not (
                self.f8_reconciliation.independent_acceptance_reference
                and self.f8_reconciliation.independent_acceptance_kind == "INDEPENDENT_ACCEPTANCE"
                and self.f8_reconciliation.independent_acceptance_sha256
            ):
                raise ValueError("READY contract requires an independent F8 acceptance reference")
            if self.f8_reconciliation.reconciliation_status != "RECONCILED":
                raise ValueError("READY contract requires reconciled F8 status")
        return self

    def canonical_json(self) -> str:
        return json.dumps(
            self.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    def compute_digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def compute_preregistration_basis_digest(self) -> str:
        payload = self.model_dump(mode="json")
        sample_gate = payload["sample_gate"]
        assert isinstance(sample_gate, dict)
        sample_gate.pop("preregistration_attestation_reference", None)
        sample_gate.pop("preregistration_attestation_sha256", None)
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class V04CohortAssignment(BaseModel):
    """One included or excluded sample identity in a frozen cohort manifest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sample_id: str = Field(min_length=1)
    event_group_id: str = Field(min_length=1)
    inclusion_status: V04InclusionStatus
    split: V04Split | None
    cutoff_at: datetime | None
    label_version: str | None
    policy_version: str | None
    exclusion_reason: str | None

    @model_validator(mode="after")
    def validate_inclusion_binding(self) -> V04CohortAssignment:
        if self.inclusion_status == V04InclusionStatus.INCLUDED:
            if self.split is None or self.cutoff_at is None:
                raise ValueError("included samples require a split and cutoff_at")
            if self.cutoff_at.tzinfo is None or self.cutoff_at.utcoffset() is None:
                raise ValueError("cutoff_at must include a timezone")
            if not self.label_version or not self.policy_version:
                raise ValueError("included samples require label_version and policy_version")
            if self.exclusion_reason is not None:
                raise ValueError("included samples must not have an exclusion_reason")
        else:
            if self.split is not None:
                raise ValueError("excluded samples must not be assigned to a split")
            if not self.exclusion_reason:
                raise ValueError("excluded samples require an exclusion_reason")
        return self


class V04CohortManifest(BaseModel):
    """Deterministic development/calibration/holdout assignments by event group."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    manifest_id: str = Field(min_length=1)
    contract_schema_version: str = Field(pattern=r"^v0\.4\.wp0\.v[1-9][0-9]*$")
    population_status: V04ManifestPopulationStatus
    assignment_method: str = Field(min_length=1)
    assignments: list[V04CohortAssignment]

    @model_validator(mode="after")
    def prevent_cross_split_leakage(self) -> V04CohortManifest:
        if (
            self.population_status == V04ManifestPopulationStatus.EMPTY_PENDING_SAMPLE_IDENTITIES
            and self.assignments
        ):
            raise ValueError("empty-pending manifest must not contain assignments")
        if self.population_status == V04ManifestPopulationStatus.POPULATED and not self.assignments:
            raise ValueError("POPULATED manifest requires assignments")

        sample_ids = [entry.sample_id for entry in self.assignments]
        if len(sample_ids) != len(set(sample_ids)):
            raise ValueError("sample_id values must be unique")

        group_splits: dict[str, set[V04Split]] = {}
        for entry in self.assignments:
            if entry.inclusion_status == V04InclusionStatus.INCLUDED:
                assert entry.split is not None
                group_splits.setdefault(entry.event_group_id, set()).add(entry.split)
        leaked_groups = [group_id for group_id, splits in group_splits.items() if len(splits) > 1]
        if leaked_groups:
            raise ValueError(
                f"event group assigned to multiple splits: {', '.join(sorted(leaked_groups))}"
            )
        return self

    def canonical_json(self) -> str:
        payload = self.model_dump(mode="json")
        payload["assignments"] = sorted(
            payload["assignments"], key=lambda row: (row["event_group_id"], row["sample_id"])
        )
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def compute_digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()
