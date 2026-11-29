"""Contracts for deterministic anomaly research candidates."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import ObjectKind


class AnomalyDiagnosticCode(StrEnum):
    """Explain why one tracked object did or could not produce a candidate."""

    NO_CHANGE = "no_change"
    BELOW_THRESHOLD = "below_threshold"
    MISSING_HISTORY = "missing_history"
    MISSING_MEASUREMENT = "missing_measurement"
    AMBIGUOUS_MEASUREMENT = "ambiguous_measurement"
    INVALID_MEASUREMENT = "invalid_measurement"
    ZERO_BASELINE = "zero_baseline"


class AnomalyThreshold(BaseModel):
    """Versioned, visible threshold used by the detector."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    threshold_id: str = Field(pattern=r"^[a-z0-9]+-[a-z0-9-]+$")
    threshold_version: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*-v[0-9]+\.[0-9]+\.[0-9]+$")
    comparison: str = Field(min_length=1)
    minimum_relative_change: str = Field(pattern=r"^0\.[0-9]+$")


class AnomalyMeasurement(BaseModel):
    """A numeric fact copied from canonical Evidence without interpretation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    measurement_key: str = Field(min_length=1)
    raw_text: str = Field(min_length=1)
    value: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    currency: str | None = None
    period: str | None = None
    basis: str | None = None
    scale: str | None = None
    source_locator: str | None = None


class AnomalyPriorComparison(BaseModel):
    """The exact prior canonical revision used as the comparison baseline."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    object_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    kind: ObjectKind
    measurement: AnomalyMeasurement


class AnomalyDetectedChange(BaseModel):
    """Deterministic arithmetic describing a material measurement change."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    measurement_key: str = Field(min_length=1)
    prior_value: str = Field(min_length=1)
    current_value: str = Field(min_length=1)
    absolute_delta: str = Field(min_length=1)
    relative_change: str = Field(min_length=1)
    direction: str = Field(pattern="^(increase|decrease)$")


class AnomalyCandidate(BaseModel):
    """One bounded research candidate emitted by the detector."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str = Field(pattern=r"^anomaly-candidate-[0-9a-f]{24}$")
    trigger_object_id: str = Field(min_length=1)
    trigger_revision: int = Field(ge=1)
    trigger_kind: ObjectKind
    current_measurement: AnomalyMeasurement
    prior_comparison: AnomalyPriorComparison
    detected_change: AnomalyDetectedChange
    threshold: AnomalyThreshold
    rationale: str = Field(min_length=1)
    required_evidence: list[str] = Field(min_length=1)


class AnomalyDiagnostic(BaseModel):
    """An explicit empty or insufficient evaluation outcome for one measurement."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    object_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    kind: ObjectKind
    code: AnomalyDiagnosticCode
    measurement_key: str | None = None
    explanation: str = Field(min_length=1)


class AnomalyCandidateResult(BaseModel):
    """Stable result envelope for the anomaly-candidate CLI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = Field(pattern="^(ok|empty|insufficient)$")
    topic_id: str = Field(min_length=1)
    state_version: int = Field(ge=0)
    threshold: AnomalyThreshold
    candidates: list[AnomalyCandidate] = Field(default_factory=list)
    diagnostics: list[AnomalyDiagnostic] = Field(default_factory=list)
    explanation: str = Field(min_length=1)
