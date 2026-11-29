"""Contracts for state explanation, epistemic provenance and counter-evidence audit."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import ConfidenceLevel, LinkRelation, ObjectKind, ValidityStatus
from irh.domain.common import NumericFact, TemporalValue


class ExplainLink(BaseModel):
    """Link relationship in the explanation graph."""

    model_config = ConfigDict(extra="forbid")

    target_id: str
    target_revision: int
    target_kind: ObjectKind
    relation: LinkRelation
    rationale: str
    target_summary: str = ""
    target_validity: ValidityStatus = ValidityStatus.ACTIVE
    target_confidence: ConfidenceLevel = ConfidenceLevel.UNKNOWN


class ExplainEvidence(BaseModel):
    """Detailed evidence and provenance record backing a claim."""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    revision: int
    snapshot_id: str
    locator: str
    extracted_text: str
    numeric_facts: list[NumericFact] = Field(default_factory=list)
    temporal_facts: list[TemporalValue] = Field(default_factory=list)
    raw_artifact_hash: str | None = None
    normalized_artifact_hash: str | None = None
    source_locator: str | None = None
    publisher: str | None = None
    published_at: str | None = None


class ExplainNode(BaseModel):
    """Hierarchical node explaining the epistemic basis, QA, and dependencies of an object."""

    model_config = ConfigDict(extra="forbid")

    object_id: str
    revision: int
    kind: ObjectKind
    topic_id: str
    validity: ValidityStatus
    confidence: ConfidenceLevel
    superseded_by: str | None = None
    retraction_reason: str | None = None
    summary: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    commit_id: str | None = None
    state_version: int | None = None
    committed_at: str | None = None
    run_id: str | None = None
    qa_digest: str | None = None
    supporting_links: list[ExplainLink] = Field(default_factory=list)
    counter_links: list[ExplainLink] = Field(default_factory=list)
    qualifying_links: list[ExplainLink] = Field(default_factory=list)
    evidence_chain: list[ExplainEvidence] = Field(default_factory=list)
    dependencies: list[ExplainNode] = Field(default_factory=list)
