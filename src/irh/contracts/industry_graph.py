"""Contracts for the deterministic, read-only industry graph view."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import ConfidenceLevel, LinkRelation, ObjectKind, ValidityStatus


class IndustryGraphTargetStatus(StrEnum):
    """Whether an explicit edge target resolves to the current graph snapshot."""

    PRESENT = "present"
    UNRESOLVED = "unresolved"


class IndustryGraphUnresolvedReason(StrEnum):
    """Why an explicit graph edge or evidence path cannot be resolved."""

    MISSING_OBJECT = "missing_object"
    STALE_REVISION = "stale_revision"
    INACTIVE_OBJECT = "inactive_object"
    CROSS_TOPIC_OBJECT = "cross_topic_object"
    NO_PROVENANCE_TERMINAL = "no_provenance_terminal"
    CYCLE_DETECTED = "cycle_detected"


class IndustryGraphPathStatus(StrEnum):
    """Whether an evidence path reaches a real provenance object."""

    OBSERVED = "observed"
    UNRESOLVED = "unresolved"


class IndustryGraphNode(BaseModel):
    """A current active canonical object in the graph snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    object_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    kind: ObjectKind
    topic_id: str = Field(min_length=1)
    validity: ValidityStatus
    confidence: ConfidenceLevel
    display_text: str = Field(min_length=1)


class IndustryGraphNodeRef(BaseModel):
    """A compact revision-qualified node reference used in evidence paths."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    object_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    kind: ObjectKind


class IndustryGraphEdge(BaseModel):
    """An explicit CanonicalLink and its current target-resolution status."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: str = Field(min_length=1)
    owner_revision: int = Field(ge=1)
    target_id: str = Field(min_length=1)
    target_revision: int = Field(ge=1)
    relation: LinkRelation
    rationale: str
    qa_record_id: str | None = None
    target_status: IndustryGraphTargetStatus
    unresolved_reason: IndustryGraphUnresolvedReason | None = None


class IndustryGraphEvidencePath(BaseModel):
    """A deterministic owner-to-target trace from Claim/Thesis to provenance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path_id: str = Field(pattern=r"^graph-path-[0-9a-f]{24}$")
    start_object_id: str = Field(min_length=1)
    start_revision: int = Field(ge=1)
    start_kind: ObjectKind
    terminal_object_id: str | None = None
    terminal_revision: int | None = Field(default=None, ge=1)
    terminal_kind: ObjectKind | None = None
    status: IndustryGraphPathStatus
    unresolved_reason: IndustryGraphUnresolvedReason | None = None
    unresolved_target_id: str | None = None
    unresolved_target_revision: int | None = Field(default=None, ge=1)
    nodes: list[IndustryGraphNodeRef] = Field(min_length=1)
    edges: list[IndustryGraphEdge] = Field(default_factory=list)
    explanation: str = Field(min_length=1)


class IndustryGraphSummary(BaseModel):
    """Stable counts explaining what the graph snapshot contains and omits."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    node_count: int = Field(ge=0)
    edge_count: int = Field(ge=0)
    observed_path_count: int = Field(ge=0)
    unresolved_path_count: int = Field(ge=0)
    unresolved_edge_count: int = Field(ge=0)
    excluded_object_count: int = Field(ge=0)


class IndustryGraphResult(BaseModel):
    """Stable JSON envelope for the read-only industry graph CLI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = Field(pattern="^(ok|empty)$")
    topic_id: str = Field(min_length=1)
    state_version: int = Field(ge=0)
    nodes: list[IndustryGraphNode] = Field(default_factory=list)
    edges: list[IndustryGraphEdge] = Field(default_factory=list)
    evidence_paths: list[IndustryGraphEvidencePath] = Field(default_factory=list)
    summary: IndustryGraphSummary
    explanation: str = Field(min_length=1)
