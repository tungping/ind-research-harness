"""Versioned, evidence-linked research failure attribution records."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class FailureCategory(StrEnum):
    RETRIEVAL = "retrieval"
    CONTRACT = "contract"
    EXECUTOR = "executor"
    QA = "qa"
    STATE = "state"
    POLICY = "policy"
    UNATTRIBUTED = "unattributed"


class FailureCauseCategory(StrEnum):
    RETRIEVAL = "retrieval"
    CONTRACT = "contract"
    EXECUTOR = "executor"
    QA = "qa"
    STATE = "state"
    POLICY = "policy"


class FailureEventKind(StrEnum):
    FAILURE = "failure"
    PARTIAL_SUCCESS = "partial_success"
    FALSE_ACCEPTANCE = "false_acceptance"


class FailureAttributionContract(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class FailureCause(FailureAttributionContract):
    """One analyst-assigned cause with structured RunRecord evidence."""

    category: FailureCauseCategory
    rationale: str = Field(min_length=1, max_length=2000)
    evidence_record_ids: list[str] = Field(min_length=1)

    @field_validator("rationale")
    @classmethod
    def rationale_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("cause rationale must not be blank")
        return value.strip()

    @field_validator("evidence_record_ids")
    @classmethod
    def evidence_ids_are_unique(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("evidence record IDs must not be blank")
        if len(values) != len(set(values)):
            raise ValueError("evidence record IDs must be unique within a cause")
        return values


class FailureAttributionRequest(FailureAttributionContract):
    """Caller-authored failure assessment; it never changes Research State."""

    failure_id: str = Field(min_length=1, max_length=256)
    run_id: str = Field(min_length=1, max_length=256)
    event_kind: FailureEventKind
    occurred_at: datetime
    contract_id: str | None = Field(default=None, min_length=1, max_length=256)
    contract_version: int | None = Field(default=None, ge=1)
    policy_id: str | None = Field(default=None, min_length=1, max_length=256)
    policy_version: str | None = Field(default=None, min_length=1, max_length=128)
    attempt_count: int = Field(default=0, ge=0)
    cost_amount: Decimal | None = Field(default=None, ge=0)
    cost_currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    incident_ids: list[str] = Field(default_factory=list)
    primary_cause: FailureCause | None = None
    contributing_causes: list[FailureCause] = Field(default_factory=list)
    unattributed_reason: str | None = Field(default=None, min_length=1, max_length=2000)
    next_step: str = Field(min_length=1, max_length=2000)
    classification_change_reason: str | None = Field(default=None, min_length=1, max_length=2000)

    @field_validator("occurred_at")
    @classmethod
    def occurrence_time_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("occurred_at must include a timezone")
        return value

    @field_validator("next_step", "unattributed_reason", "classification_change_reason")
    @classmethod
    def optional_text_is_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("text values must not be blank")
        return value.strip() if value is not None else None

    @field_validator("incident_ids")
    @classmethod
    def incident_ids_are_unique(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("incident IDs must not be blank")
        if len(values) != len(set(values)):
            raise ValueError("incident IDs must be unique")
        return values

    @model_validator(mode="after")
    def validate_attribution_shape(self) -> Self:
        if (self.contract_id is None) != (self.contract_version is None):
            raise ValueError("contract_id and contract_version must be provided together")
        if (self.policy_id is None) != (self.policy_version is None):
            raise ValueError("policy_id and policy_version must be provided together")
        if (self.cost_amount is None) != (self.cost_currency is None):
            raise ValueError("cost_amount and cost_currency must be provided together")

        if self.primary_cause is None:
            if self.contributing_causes:
                raise ValueError("an unattributed record cannot have contributing causes")
            if self.unattributed_reason is None:
                raise ValueError("an unattributed record requires unattributed_reason")
        elif self.unattributed_reason is not None:
            raise ValueError("unattributed_reason is only valid when no primary cause is known")

        categories = [cause.category for cause in self.contributing_causes]
        if len(categories) != len(set(categories)):
            raise ValueError("contributing cause categories must be unique")
        if self.primary_cause is not None and self.primary_cause.category in categories:
            raise ValueError("primary and contributing cause categories must differ")
        return self


class FailureArtifactEvidence(FailureAttributionContract):
    """Retained ArtifactStore bytes reached through a supporting RunRecord."""

    evidence_record_id: str = Field(min_length=1)
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    relative_path: str = Field(min_length=1)
    byte_size: int = Field(ge=0)


class FailureAttributionRecord(FailureAttributionRequest):
    """Immutable persisted revision of a failure attribution."""

    record_id: str = Field(min_length=1)
    taxonomy_version: str = Field(pattern=r"^wp3-v[1-9][0-9]*$")
    revision: int = Field(ge=1)
    supersedes_record_id: str | None = None
    recorded_at: datetime
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_artifacts: list[FailureArtifactEvidence] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_revision_link(self) -> Self:
        if self.revision == 1 and self.supersedes_record_id is not None:
            raise ValueError("first attribution revision cannot supersede another record")
        if self.revision > 1 and not self.supersedes_record_id:
            raise ValueError("revised attribution requires supersedes_record_id")
        return self


class FailureAttributionSummary(FailureAttributionContract):
    denominator: int = Field(ge=0)
    classified_count: int = Field(ge=0)
    unattributed_count: int = Field(ge=0)
    primary_category_counts: dict[str, int]
    contributing_category_counts: dict[str, int]
    taxonomy_version_counts: dict[str, int]
    revision_count: int = Field(ge=0)


class FailureAttributionRunView(FailureAttributionContract):
    run_id: str = Field(min_length=1)
    run_lifecycle: str
    run_resolution: str | None = None
    records: list[FailureAttributionRecord]
    history: list[FailureAttributionRecord] = Field(default_factory=list)
    summary: FailureAttributionSummary
