"""Contracts for bounded research branch proposals."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import ObjectKind
from irh.contracts.watch import WatchResearchMode


class BranchProposalDiagnosticCode(StrEnum):
    """Explain why proposal generation is empty, blocked, or conflicting."""

    EMPTY_WORK_PLAN = "empty_work_plan"
    INSUFFICIENT_ANOMALY_INPUT = "insufficient_anomaly_input"
    UNRESOLVED_GRAPH_INPUT = "unresolved_graph_input"
    MISSING_SOURCE_BINDING = "missing_source_binding"
    UNBOUND_ANOMALY = "unbound_anomaly"
    STATE_VERSION_CONFLICT = "state_version_conflict"
    TOPIC_CONFLICT = "topic_conflict"
    DOMAIN_INPUT_BLOCKED = "domain_input_blocked"


class BranchGraphBinding(BaseModel):
    """Revision-qualified graph evidence retained by a proposal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_object_id: str = Field(min_length=1)
    source_revision: int = Field(ge=1)
    source_kind: ObjectKind
    observed_path_ids: list[str] = Field(default_factory=list)
    unresolved_path_ids: list[str] = Field(default_factory=list)


class BranchProposal(BaseModel):
    """One bounded, non-executable research branch proposal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_id: str = Field(pattern=r"^branch-proposal-[0-9a-f]{24}$")
    work_item_id: str = Field(pattern=r"^watch-item-[0-9a-f]{24}$")
    query: str = Field(min_length=1)
    research_mode: WatchResearchMode
    source_object_type: ObjectKind
    source_object_id: str = Field(min_length=1)
    source_revision: int = Field(ge=1)
    anomaly_candidate_ids: list[str] = Field(default_factory=list)
    graph_binding: BranchGraphBinding
    objective: str = Field(min_length=1)
    budget_limit: int = Field(ge=1, le=99)
    depth_limit: int = Field(ge=1, le=19)
    stop_condition: str = Field(min_length=1)
    expected_evidence: list[str] = Field(min_length=1)
    domain_playbook_id: str = Field(min_length=1)
    domain_playbook_version: str = Field(min_length=1)
    state_version: int = Field(ge=0)


class BranchProposalDiagnostic(BaseModel):
    """A deterministic input issue retained instead of silently dropping work."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: BranchProposalDiagnosticCode
    component: str = Field(min_length=1)
    object_id: str | None = None
    explanation: str = Field(min_length=1)


class BranchProposalResult(BaseModel):
    """Stable result envelope for the branch-proposal CLI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: str = Field(pattern="^(ok|empty|blocked|conflict)$")
    topic_id: str = Field(min_length=1)
    state_version: int = Field(ge=0)
    proposals: list[BranchProposal] = Field(default_factory=list)
    diagnostics: list[BranchProposalDiagnostic] = Field(default_factory=list)
    explanation: str = Field(min_length=1)
