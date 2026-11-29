"""Typed Forecast Ledger data stored in canonical Claim revisions."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)


class ForecastDirection(StrEnum):
    """A resolvable directional or binary event outcome."""

    UP = "up"
    DOWN = "down"
    FLAT = "flat"
    EVENT_OCCURS = "event_occurs"
    EVENT_DOES_NOT_OCCUR = "event_does_not_occur"


class ForecastStatus(StrEnum):
    """Canonical forecast lifecycle, separate from versioned WP2 outcome labels."""

    OPEN = "open"
    DUE = "due"
    UNRESOLVED = "unresolved"
    VOIDED = "voided"


class ForecastScoreability(StrEnum):
    """Whether a forecast Claim has the frozen criteria needed for scoring."""

    SCOREABLE = "scoreable"
    LEGACY_UNSCORED = "legacy_unscored"


class ForecastEventKind(StrEnum):
    """Append-only event recorded in each canonical forecast revision."""

    RECORDED = "recorded"
    REVISED = "revised"
    MARKED_DUE = "marked_due"
    MARKED_UNRESOLVED = "marked_unresolved"
    VOIDED = "voided"


class ForecastOutcomeLabel(StrEnum):
    """Versioned outcome classifications; non-resolved states are not scored."""

    HIT = "hit"
    MISS = "miss"
    MIXED = "mixed"
    NOT_DUE = "not_due"
    UNRESOLVED = "unresolved"


class ForecastEvidenceAvailability(StrEnum):
    """Adjudicator's recorded availability assessment for retained evidence."""

    AVAILABLE = "available"
    WITHDRAWN = "withdrawn"
    UNKNOWN = "unknown"


class ForecastDisagreementStatus(StrEnum):
    """Whether human label disagreement is absent, open, or resolved."""

    NONE = "none"
    UNRESOLVED = "unresolved"
    RESOLVED = "resolved"


class ForecastResolutionEvidenceRef(BaseModel):
    """Request reference to an already retained source snapshot and observation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    observation_id: str = Field(min_length=1)
    availability: ForecastEvidenceAvailability = ForecastEvidenceAvailability.AVAILABLE
    availability_reason: str | None = None

    @field_validator("source_id", "snapshot_id", "observation_id")
    @classmethod
    def require_nonblank_evidence_ids(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("evidence identifiers must not be blank")
        return normalized

    @field_validator("availability_reason")
    @classmethod
    def normalize_availability_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("availability_reason must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_availability_reason(self) -> ForecastResolutionEvidenceRef:
        if self.availability == ForecastEvidenceAvailability.AVAILABLE:
            if self.availability_reason is not None:
                raise ValueError("available evidence must not have an availability_reason")
        elif self.availability_reason is None:
            raise ValueError("withdrawn or unknown evidence requires an availability_reason")
        return self


class ForecastResolutionEvidence(BaseModel):
    """Resolved, database-backed provenance copied into an adjudication record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    snapshot_id: str
    observation_id: str
    locator: str = Field(min_length=1)
    observation_text_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    raw_artifact_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    raw_artifact_byte_size: int = Field(ge=0)
    normalized_artifact_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    normalized_artifact_byte_size: int = Field(ge=0)
    published_at: datetime
    retrieved_at: datetime
    availability: ForecastEvidenceAvailability
    availability_reason: str | None = None
    synthetic: bool

    @field_validator("source_id", "snapshot_id", "observation_id", "locator")
    @classmethod
    def require_nonblank_evidence_provenance(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("evidence provenance fields must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_evidence_timestamps(self) -> ForecastResolutionEvidence:
        for name, value in (
            ("published_at", self.published_at),
            ("retrieved_at", self.retrieved_at),
        ):
            if value.utcoffset() is None:
                raise ValueError(f"{name} must be timezone-aware")
        if self.retrieved_at < self.published_at:
            raise ValueError("retrieved_at must not precede published_at")
        if self.availability == ForecastEvidenceAvailability.AVAILABLE:
            if self.availability_reason is not None:
                raise ValueError("available evidence must not have an availability_reason")
        elif not self.availability_reason or not self.availability_reason.strip():
            raise ValueError("withdrawn or unknown evidence requires an availability_reason")
        return self


class ForecastDisagreement(BaseModel):
    """A preserved independent human assessment that differed from the label."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    adjudicator_id: str = Field(min_length=1)
    proposed_label: ForecastOutcomeLabel
    rationale: str = Field(min_length=1)

    @field_validator("adjudicator_id", "rationale")
    @classmethod
    def require_nonblank_disagreement_fields(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("disagreement fields must not be blank")
        return normalized


class ForecastAdjudicationRequest(BaseModel):
    """Input for one append-only forecast label version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    forecast_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    label: ForecastOutcomeLabel
    adjudicator_id: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    unresolved_reason: str | None = None
    evidence_refs: list[ForecastResolutionEvidenceRef] = Field(default_factory=list)
    disagreement_status: ForecastDisagreementStatus = ForecastDisagreementStatus.NONE
    disagreements: list[ForecastDisagreement] = Field(default_factory=list)
    expected_previous_version: int | None = Field(default=None, ge=1)
    relabel_reason: str | None = None
    affected_comparison_ids: list[str] = Field(default_factory=list)

    @field_validator("forecast_id", "idempotency_key", "adjudicator_id", "rationale")
    @classmethod
    def require_nonblank_adjudication_fields(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("adjudication fields must not be blank")
        return normalized

    @field_validator("unresolved_reason", "relabel_reason")
    @classmethod
    def normalize_optional_adjudication_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("adjudication reasons must not be blank")
        return normalized

    @field_validator("affected_comparison_ids")
    @classmethod
    def validate_affected_comparison_ids(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() for value in values]
        if any(not value for value in normalized):
            raise ValueError("affected comparison identifiers must not be blank")
        if len(normalized) != len(set(normalized)):
            raise ValueError("affected comparison identifiers must be unique")
        return normalized

    @model_validator(mode="after")
    def validate_adjudication_state(self) -> ForecastAdjudicationRequest:
        evidence_keys = [
            (ref.source_id, ref.snapshot_id, ref.observation_id) for ref in self.evidence_refs
        ]
        if len(evidence_keys) != len(set(evidence_keys)):
            raise ValueError("evidence references must be unique")
        if self.label == ForecastOutcomeLabel.UNRESOLVED:
            if not self.unresolved_reason:
                raise ValueError("unresolved_reason is required for an unresolved label")
        elif self.unresolved_reason is not None:
            raise ValueError("unresolved_reason is only valid for an unresolved label")
        if self.label == ForecastOutcomeLabel.NOT_DUE and self.evidence_refs:
            raise ValueError("not-due labels must not include outcome evidence")
        if self.disagreement_status == ForecastDisagreementStatus.NONE and self.disagreements:
            raise ValueError("disagreements require an explicit disagreement_status")
        if self.disagreement_status == ForecastDisagreementStatus.UNRESOLVED:
            if not self.disagreements:
                raise ValueError("unresolved disagreement status requires disagreement details")
            if self.label != ForecastOutcomeLabel.UNRESOLVED:
                raise ValueError("unresolved disagreement requires an unresolved label")
        if self.disagreement_status == ForecastDisagreementStatus.RESOLVED:
            if not self.disagreements:
                raise ValueError("resolved disagreement status requires disagreement details")
            if self.label not in {
                ForecastOutcomeLabel.HIT,
                ForecastOutcomeLabel.MISS,
                ForecastOutcomeLabel.MIXED,
            }:
                raise ValueError("resolved disagreement requires a resolved outcome label")
        if (self.expected_previous_version is None) != (self.relabel_reason is None):
            raise ValueError("relabels require both expected_previous_version and relabel_reason")
        return self


class ForecastAdjudication(BaseModel):
    """Immutable persisted label version and its time-bounded evidence provenance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label_id: str
    forecast_id: str
    forecast_revision: int = Field(ge=1)
    label_version: int = Field(ge=1)
    label: ForecastOutcomeLabel
    resolution_rule_version: str = Field(min_length=1)
    resolution_rule_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    adjudicator_id: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    unresolved_reason: str | None = None
    evidence: list[ForecastResolutionEvidence] = Field(default_factory=list)
    adjudicated_at: datetime
    disagreement_status: ForecastDisagreementStatus = ForecastDisagreementStatus.NONE
    disagreements: list[ForecastDisagreement] = Field(default_factory=list)
    supersedes_label_version: int | None = Field(default=None, ge=1)
    relabel_reason: str | None = None
    affected_comparison_ids: list[str] = Field(default_factory=list)
    idempotency_key: str = Field(min_length=1)
    request_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_record_timestamps(self) -> ForecastAdjudication:
        if self.adjudicated_at.utcoffset() is None:
            raise ValueError("adjudicated_at must be timezone-aware")
        if self.resolution_rule_version != f"sha256:{self.resolution_rule_sha256}":
            raise ValueError("resolution_rule_version must identify the frozen rule hash")
        if any(item.retrieved_at > self.adjudicated_at for item in self.evidence):
            raise ValueError("evidence cannot be retrieved after adjudication")
        resolved_labels = {
            ForecastOutcomeLabel.HIT,
            ForecastOutcomeLabel.MISS,
            ForecastOutcomeLabel.MIXED,
        }
        if self.label in resolved_labels and not self.evidence:
            raise ValueError("resolved outcome labels require evidence")
        if self.label == ForecastOutcomeLabel.UNRESOLVED:
            if not self.unresolved_reason:
                raise ValueError("unresolved labels require an unresolved_reason")
        elif self.unresolved_reason is not None:
            raise ValueError("unresolved_reason is only valid for unresolved labels")
        if self.label == ForecastOutcomeLabel.NOT_DUE and self.evidence:
            raise ValueError("not-due labels must not include outcome evidence")
        if self.disagreement_status == ForecastDisagreementStatus.NONE and self.disagreements:
            raise ValueError("disagreements require an explicit disagreement_status")
        if self.disagreement_status == ForecastDisagreementStatus.UNRESOLVED:
            if not self.disagreements or self.label != ForecastOutcomeLabel.UNRESOLVED:
                raise ValueError("unresolved disagreement requires an unresolved label and details")
        if self.disagreement_status == ForecastDisagreementStatus.RESOLVED:
            if not self.disagreements or self.label not in resolved_labels:
                raise ValueError("resolved disagreement requires a resolved label and details")
        if self.supersedes_label_version is None:
            if self.label_version != 1:
                raise ValueError("the first label version must be version 1")
            if self.relabel_reason is not None:
                raise ValueError("initial labels must not have a relabel_reason")
        elif self.relabel_reason is None:
            raise ValueError("superseding labels require a relabel_reason")
        elif self.supersedes_label_version != self.label_version - 1:
            raise ValueError("label versions must supersede their immediate predecessor")
        return self


class ForecastBasisReference(BaseModel):
    """An existing canonical claim or evidence revision supporting a forecast."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    object_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    rationale: str = Field(min_length=1)

    @field_validator("object_id", "rationale")
    @classmethod
    def require_nonblank_basis_fields(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("basis reference fields must not be blank")
        return normalized


class ForecastTerms(BaseModel):
    """Frozen, outcome-resolvable terms for a scoreable forecast."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    variable: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    direction: ForecastDirection | None = None
    lower_bound: Decimal | None = None
    upper_bound: Decimal | None = None
    probability: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("1"))
    horizon_start: datetime
    horizon_end: datetime
    resolution_source: str = Field(min_length=1)
    resolution_source_ids: list[str] = Field(default_factory=list)
    resolution_rule: str = Field(min_length=1)
    invalidation_conditions: list[str] = Field(min_length=1)
    as_of_cutoff: datetime

    @field_validator("variable", "unit", "resolution_source", "resolution_rule")
    @classmethod
    def require_nonblank_text(cls, value: str, info: ValidationInfo) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError(f"{info.field_name} must not be blank")
        return normalized

    @field_validator("invalidation_conditions")
    @classmethod
    def require_nonblank_invalidation_conditions(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() for value in values]
        if not normalized or not all(normalized):
            raise ValueError("invalidation conditions must not be blank")
        return normalized

    @field_validator("resolution_source_ids")
    @classmethod
    def validate_resolution_source_ids(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() for value in values]
        if any(not value for value in normalized):
            raise ValueError("resolution source IDs must not be blank")
        if len(normalized) != len(set(normalized)):
            raise ValueError("resolution source IDs must be unique")
        return normalized

    @model_validator(mode="after")
    def validate_scoreable_terms(self) -> ForecastTerms:
        has_lower = self.lower_bound is not None
        has_upper = self.upper_bound is not None
        if has_lower != has_upper:
            raise ValueError("numeric forecasts require both numeric bounds")
        has_range = has_lower and has_upper
        if (self.direction is None) == (not has_range):
            raise ValueError("scoreable forecasts require direction or both numeric bounds")
        if has_range and self.lower_bound is not None and self.upper_bound is not None:
            if self.lower_bound > self.upper_bound:
                raise ValueError("lower_bound must not exceed upper_bound")

        timestamps = {
            "horizon_start": self.horizon_start,
            "horizon_end": self.horizon_end,
            "as_of_cutoff": self.as_of_cutoff,
        }
        for field_name, value in timestamps.items():
            if value.utcoffset() is None:
                raise ValueError(f"{field_name} must be timezone-aware")
        if self.horizon_end <= self.horizon_start:
            raise ValueError("horizon_end must be after horizon_start")
        if self.as_of_cutoff >= self.horizon_end:
            raise ValueError("as_of_cutoff must precede horizon_end")
        return self


class ForecastLedgerData(BaseModel):
    """Forecast lifecycle metadata persisted alongside a canonical Claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    terms: ForecastTerms
    research_run_id: str = Field(min_length=1)
    policy_id: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)
    status: ForecastStatus
    event_kind: ForecastEventKind
    event_at: datetime
    event_reason: str | None = None
    supersedes_forecast_id: str | None = None
    idempotency_key: str = Field(min_length=1)
    request_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @field_validator("research_run_id", "policy_id", "policy_version", "idempotency_key")
    @classmethod
    def require_nonblank_reference(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("reference must not be blank")
        return normalized

    @field_validator("event_reason")
    @classmethod
    def normalize_event_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("event_reason must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_event_state(self) -> ForecastLedgerData:
        if self.event_at.utcoffset() is None:
            raise ValueError("event_at must be timezone-aware")
        if self.terms.as_of_cutoff > self.event_at:
            raise ValueError("as_of_cutoff must not be after the ledger event")
        expected = {
            ForecastEventKind.RECORDED: ForecastStatus.OPEN,
            ForecastEventKind.REVISED: ForecastStatus.OPEN,
            ForecastEventKind.MARKED_DUE: ForecastStatus.DUE,
            ForecastEventKind.MARKED_UNRESOLVED: ForecastStatus.UNRESOLVED,
            ForecastEventKind.VOIDED: ForecastStatus.VOIDED,
        }[self.event_kind]
        if self.status != expected:
            raise ValueError("event kind and status must agree")
        if self.event_kind == ForecastEventKind.REVISED:
            if not self.supersedes_forecast_id:
                raise ValueError("a revised forecast requires supersedes_forecast_id")
            if not self.event_reason:
                raise ValueError("a revised forecast requires event_reason")
        elif self.supersedes_forecast_id is not None:
            raise ValueError("only a revised forecast may set supersedes_forecast_id")
        if (
            self.event_kind
            in {
                ForecastEventKind.MARKED_DUE,
                ForecastEventKind.MARKED_UNRESOLVED,
                ForecastEventKind.VOIDED,
            }
            and not self.event_reason
        ):
            raise ValueError("status changes require event_reason")
        return self


class ForecastRecordRequest(BaseModel):
    """User-supplied content for recording or superseding a forecast Claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    idempotency_key: str = Field(min_length=1)
    forecast_id: str | None = None
    research_run_id: str = Field(min_length=1)
    policy_id: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    statement: str = Field(min_length=1)
    applicable_scope: str = Field(default="general", min_length=1)
    terms: ForecastTerms
    basis: list[ForecastBasisReference] = Field(min_length=1)

    @field_validator(
        "idempotency_key",
        "research_run_id",
        "policy_id",
        "policy_version",
        "subject",
        "statement",
        "applicable_scope",
    )
    @classmethod
    def require_nonblank_record_fields(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("record fields must not be blank")
        return normalized

    @field_validator("forecast_id")
    @classmethod
    def normalize_forecast_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("forecast_id must not be blank")
        return normalized
