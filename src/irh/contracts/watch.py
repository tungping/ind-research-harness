"""Contracts for deterministic state-driven watch query generation."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import ObjectKind


class WatchQueryReason(StrEnum):
    """Why a canonical State object produced a watch query."""

    UNRESOLVED_QUESTION = "unresolved_question"
    EVIDENCE_GAP = "evidence_gap"
    THESIS_FALSIFIER = "thesis_falsifier"
    KEY_DEPENDENCY = "key_dependency"


class WatchResearchMode(StrEnum):
    """Bounded research playbook selected for a watch query."""

    FACT_VERIFICATION = "fact_verification"
    EVIDENCE_COMPLETION = "evidence_completion"
    FALSIFIER_SEARCH = "falsifier_search"
    DEPENDENCY_REVIEW = "dependency_review"


class WatchQuery(BaseModel):
    """One deterministic query derived from an actionable State object."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    query: str = Field(min_length=1)
    reason: WatchQueryReason
    source_object_type: ObjectKind
    source_object_id: str = Field(min_length=1)
    priority: int = Field(ge=1)
    sort_key: str = Field(min_length=1)


class WatchQueryResult(BaseModel):
    """Stable result envelope for the state-driven watch query CLI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = Field(pattern="^(ok|empty)$")
    topic_id: str = Field(min_length=1)
    state_version: int = Field(ge=0)
    queries: list[WatchQuery] = Field(default_factory=list)
    explanation: str = Field(min_length=1)


class WatchWorkItem(BaseModel):
    """One bounded, explainable research item compiled from a watch query."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    work_item_id: str = Field(pattern=r"^watch-item-[0-9a-f]{24}$")
    query: str = Field(min_length=1)
    reason: WatchQueryReason
    source_object_type: ObjectKind
    source_object_id: str = Field(min_length=1)
    priority: int = Field(ge=1)
    sort_key: str = Field(min_length=1)
    research_mode: WatchResearchMode
    verification_steps: list[str] = Field(min_length=1)
    completion_evidence: list[str] = Field(min_length=1)


class WatchPlanResult(BaseModel):
    """Stable result envelope for the state-driven research work plan CLI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = Field(pattern="^(ok|empty)$")
    topic_id: str = Field(min_length=1)
    state_version: int = Field(ge=0)
    work_items: list[WatchWorkItem] = Field(default_factory=list)
    explanation: str = Field(min_length=1)
