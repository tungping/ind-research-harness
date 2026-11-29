"""Canonical research state contracts and domain models."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from irh.contracts.forecast import ForecastLedgerData, ForecastScoreability
from irh.domain.common import NumericFact, TemporalValue


class ObjectKind(StrEnum):
    """Types of canonical knowledge objects."""

    SOURCE = "source"
    SOURCE_SNAPSHOT = "source_snapshot"
    OBSERVATION = "observation"
    EVIDENCE = "evidence"
    CLAIM = "claim"
    THESIS = "thesis"
    QUESTION = "question"


class ValidityStatus(StrEnum):
    """Validity state of a canonical revision."""

    ACTIVE = "active"
    NEEDS_REVIEW = "needs_review"
    RETRACTED = "retracted"
    SUPERSEDED = "superseded"


class ConfidenceLevel(StrEnum):
    """Discrete ordered confidence level."""

    UNKNOWN = "unknown"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ClaimType(StrEnum):
    """Claim categories distinguishing fact from interpretation/forecast."""

    FACT = "fact"
    SOURCE_STATEMENT = "source_statement"
    INTERPRETATION = "interpretation"
    CAUSAL = "causal"
    SCENARIO = "scenario"
    FORECAST = "forecast"


class LinkRelation(StrEnum):
    """Semantic relation from owner (dependent) to target (dependency)."""

    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    QUALIFIES = "qualifies"
    DEPENDS_ON = "depends_on"


# --- Typed Payloads for each ObjectKind ---


class SourcePayload(BaseModel):
    """Payload for Source object."""

    model_config = ConfigDict(extra="forbid")

    canonical_locator: str
    publisher: str
    source_type: str
    identity_key: str


class SnapshotPayload(BaseModel):
    """Payload for SourceSnapshot object."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    raw_artifact_hash: str
    normalized_artifact_hash: str
    published_at: TemporalValue
    event_time: TemporalValue | None = None
    data_period: str | None = None
    provenance: str
    synthetic: bool = False


class ObservationPayload(BaseModel):
    """Payload for Observation object."""

    model_config = ConfigDict(extra="forbid")

    snapshot_id: str
    locator: str
    text_hash: str
    raw_text: str
    candidate_event_key: str | None = None


class EvidencePayload(BaseModel):
    """Payload for Evidence object."""

    model_config = ConfigDict(extra="forbid")

    snapshot_id: str
    locator: str
    extracted_text: str
    numeric_facts: list[NumericFact] = Field(default_factory=list)
    temporal_facts: list[TemporalValue] = Field(default_factory=list)


class ClaimPayload(BaseModel):
    """Payload for Claim object."""

    model_config = ConfigDict(extra="forbid")

    claim_type: ClaimType
    subject: str
    statement: str
    time_scope: TemporalValue | None = None
    applicable_scope: str = "general"


class ThesisPayload(BaseModel):
    """Payload for Thesis object."""

    model_config = ConfigDict(extra="forbid")

    statement: str
    hypothesis: str
    competing_hypotheses: list[str] = Field(default_factory=list)
    falsifiers: list[str] = Field(default_factory=list)


class QuestionPayload(BaseModel):
    """Payload for Question object."""

    model_config = ConfigDict(extra="forbid")

    question_text: str
    required_evidence: str
    resolution_criteria: str
    trigger_condition: str


PAYLOAD_TYPE_MAP: dict[ObjectKind, type[BaseModel]] = {
    ObjectKind.SOURCE: SourcePayload,
    ObjectKind.SOURCE_SNAPSHOT: SnapshotPayload,
    ObjectKind.OBSERVATION: ObservationPayload,
    ObjectKind.EVIDENCE: EvidencePayload,
    ObjectKind.CLAIM: ClaimPayload,
    ObjectKind.THESIS: ThesisPayload,
    ObjectKind.QUESTION: QuestionPayload,
}


class CanonicalRevision(BaseModel):
    """A versioned snapshot of a canonical knowledge object."""

    model_config = ConfigDict(extra="forbid")

    object_id: str
    revision: int = Field(ge=1)
    kind: ObjectKind
    topic_id: str
    validity: ValidityStatus = ValidityStatus.ACTIVE
    confidence: ConfidenceLevel = ConfidenceLevel.UNKNOWN
    superseded_by: str | None = None
    retraction_reason: str | None = None
    payload: dict[str, Any]
    search_text: str = ""

    @model_validator(mode="after")
    def validate_payload_matches_kind(self) -> CanonicalRevision:
        payload_cls = PAYLOAD_TYPE_MAP.get(self.kind)
        if payload_cls is not None:
            if self.kind == ObjectKind.CLAIM and "forecast_ledger" in self.payload:
                raw_payload = dict(self.payload)
                raw_ledger = raw_payload.pop("forecast_ledger")
                validated_claim = ClaimPayload.model_validate(raw_payload)
                if validated_claim.claim_type != ClaimType.FORECAST:
                    raise ValueError("forecast_ledger is only valid on a forecast Claim")
                validated_ledger = ForecastLedgerData.model_validate(raw_ledger)
                self.payload = {
                    **validated_claim.model_dump(),
                    "forecast_ledger": validated_ledger.model_dump(mode="json"),
                }
                return self
            # Validate payload using the dedicated typed model
            validated = payload_cls.model_validate(self.payload)
            # Store normalized dict
            self.payload = validated.model_dump()
        return self

    @property
    def forecast_scoreability(self) -> ForecastScoreability | None:
        """Classify legacy forecasts without frozen ledger criteria as unscored."""

        if (
            self.kind != ObjectKind.CLAIM
            or self.payload.get("claim_type") != ClaimType.FORECAST.value
        ):
            return None
        if isinstance(self.payload.get("forecast_ledger"), dict):
            return ForecastScoreability.SCOREABLE
        return ForecastScoreability.LEGACY_UNSCORED


class CanonicalLink(BaseModel):
    """Directed link from owner (dependent) to target (dependency)."""

    model_config = ConfigDict(extra="forbid")

    owner_id: str
    owner_revision: int = Field(ge=1)
    target_id: str
    target_revision: int = Field(ge=1)
    relation: LinkRelation
    rationale: str
    qa_record_id: str | None = None

    @model_validator(mode="after")
    def forbid_self_link(self) -> CanonicalLink:
        if self.owner_id == self.target_id:
            raise ValueError(f"Self-referential link forbidden on object '{self.owner_id}'")
        return self
