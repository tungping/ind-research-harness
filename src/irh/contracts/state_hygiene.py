"""Contracts for deterministic, read-only State hygiene findings."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import LinkRelation, ObjectKind


class StateHygieneFindingType(StrEnum):
    """The bounded class of State issue identified by the hygiene report."""

    UNSUPPORTED_HIGH_CONFIDENCE = "unsupported_high_confidence"
    INVALID_DEPENDENCY = "invalid_dependency"
    ORPHAN_OBJECT = "orphan_object"
    STALE_OPEN_QUESTION = "stale_open_question"
    RELATION_REVISION_INCONSISTENCY = "relation_revision_inconsistency"


class StateHygieneResolution(StrEnum):
    """Whether the finding is confirmed from State or remains unresolved."""

    CONFIRMED_ABSENCE = "confirmed_absence"
    UNRESOLVED = "unresolved"


class StateHygieneSourceBinding(BaseModel):
    """A revision-qualified State object used to ground a repair proposal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    object_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    kind: ObjectKind | None = None
    relation: LinkRelation | None = None
    path_id: str | None = None


class StateHygieneFinding(BaseModel):
    """One explainable State hygiene issue."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: str = Field(pattern=r"^state-hygiene-finding-[0-9a-f]{24}$")
    finding_type: StateHygieneFindingType
    resolution: StateHygieneResolution
    object_id: str = Field(min_length=1)
    object_revision: int = Field(ge=1)
    object_kind: ObjectKind
    related_object_id: str | None = None
    related_revision: int | None = Field(default=None, ge=1)
    related_kind: ObjectKind | None = None
    path_ids: list[str] = Field(default_factory=list)
    observed_facts: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)
    proposed_diff_scope: list[str] = Field(min_length=1)
    required_qa_gate: list[str] = Field(min_length=1)


class StateHygieneRepairProposal(BaseModel):
    """A bounded, non-executable proposal for a human-reviewed State diff."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repair_proposal_id: str = Field(pattern=r"^state-hygiene-repair-[0-9a-f]{24}$")
    finding_id: str = Field(pattern=r"^state-hygiene-finding-[0-9a-f]{24}$")
    finding_type: StateHygieneFindingType
    resolution: StateHygieneResolution
    target_object_id: str = Field(min_length=1)
    target_revision: int = Field(ge=1)
    source_bindings: list[StateHygieneSourceBinding] = Field(min_length=1)
    observed_facts: list[str] = Field(min_length=1)
    reason: str = Field(min_length=1)
    proposed_diff_scope: list[str] = Field(min_length=1)
    required_qa_gate: list[str] = Field(min_length=1)


class StateHygieneSummary(BaseModel):
    """Stable counts that make the hygiene report auditable."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    active_object_count: int = Field(ge=0)
    finding_count: int = Field(ge=0)
    repair_proposal_count: int = Field(ge=0)
    confirmed_absence_count: int = Field(ge=0)
    unresolved_count: int = Field(ge=0)


class StateHygieneResult(BaseModel):
    """Stable JSON envelope for the read-only State hygiene CLI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = Field(pattern="^(ok|empty)$")
    topic_id: str = Field(min_length=1)
    state_version: int = Field(ge=0)
    findings: list[StateHygieneFinding] = Field(default_factory=list)
    repair_proposals: list[StateHygieneRepairProposal] = Field(default_factory=list)
    summary: StateHygieneSummary
    explanation: str = Field(min_length=1)
