"""Contracts for the read-only v0.3 F1-F7 integration snapshot."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import LinkRelation, ObjectKind


class V03IntegrationStatus(StrEnum):
    """Version-level result status for the offline integration gate."""

    PASS_OFFLINE_PENDING_INDEPENDENT_AUDIT = "PASS_OFFLINE_PENDING_INDEPENDENT_AUDIT"
    EMPTY = "EMPTY"
    BLOCKED = "BLOCKED"
    CONFLICT = "CONFLICT"


class V03IntegrationStageStatus(StrEnum):
    """Normalized status for one integrated F1-F7 stage."""

    OK = "ok"
    EMPTY = "empty"
    BLOCKED = "blocked"
    CONFLICT = "conflict"


class V03IntegrationBindingType(StrEnum):
    """The exact boundary represented by an integration binding."""

    WATCH_QUERY_SOURCE = "watch_query_source"
    DOMAIN_WORK_ITEM = "domain_work_item"
    GRAPH_EDGE = "graph_edge"
    GRAPH_PATH = "graph_path"
    ANOMALY_COMPARISON = "anomaly_comparison"
    BRANCH_PROPOSAL_SOURCE = "branch_proposal_source"
    HYGIENE_TARGET = "hygiene_target"
    HYGIENE_SOURCE = "hygiene_source"


class V03IntegrationStage(BaseModel):
    """One auditable F1-F7 stage outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    stage: str = Field(pattern=r"^F[1-7]_[a-z0-9_]+$")
    status: V03IntegrationStageStatus
    item_count: int = Field(ge=0)
    explanation: str = Field(min_length=1)


class V03IntegrationBinding(BaseModel):
    """Revision-qualified source/link/path binding retained by the bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    binding_type: V03IntegrationBindingType
    artifact_id: str = Field(min_length=1)
    object_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    kind: ObjectKind
    related_object_id: str | None = None
    related_revision: int | None = Field(default=None, ge=1)
    related_kind: ObjectKind | None = None
    relation: LinkRelation | None = None
    path_id: str | None = None
    rationale: str | None = None
    qa_record_id: str | None = None
    target_status: str | None = None
    path_status: str | None = None
    unresolved_reason: str | None = None
    path_edge_index: int | None = Field(default=None, ge=0)
    work_item_id: str | None = None
    anomaly_candidate_id: str | None = None


class V03IntegrationSummary(BaseModel):
    """Stable IDs and counts that make the integrated snapshot auditable."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    current_object_count: int = Field(ge=0)
    graph_node_count: int = Field(ge=0)
    graph_edge_count: int = Field(ge=0)
    graph_observed_path_count: int = Field(ge=0)
    graph_unresolved_path_count: int = Field(ge=0)
    history_revision_keys: list[str] = Field(default_factory=list)
    watch_query_keys: list[str] = Field(default_factory=list)
    work_item_ids: list[str] = Field(default_factory=list)
    domain_work_item_ids: list[str] = Field(default_factory=list)
    graph_edge_ids: list[str] = Field(default_factory=list)
    graph_path_ids: list[str] = Field(default_factory=list)
    anomaly_candidate_ids: list[str] = Field(default_factory=list)
    branch_proposal_ids: list[str] = Field(default_factory=list)
    hygiene_finding_ids: list[str] = Field(default_factory=list)
    repair_proposal_ids: list[str] = Field(default_factory=list)
    binding_count: int = Field(ge=0)


class V03IntegrationSideEffects(BaseModel):
    """Read-only side-effect counters captured around one integration build."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state_version_before: int = Field(ge=0)
    state_version_after: int = Field(ge=0)
    state_commit_count_before: int = Field(ge=0)
    state_commit_count_after: int = Field(ge=0)
    report_build_count_before: int = Field(ge=0)
    report_build_count_after: int = Field(ge=0)
    state_write_count: int = Field(ge=0)
    external_call_count_before: int = Field(ge=0)
    external_call_count_after: int = Field(ge=0)
    external_call_count: int = Field(ge=0)
    counter_regressed: bool
    counter_scope: str = Field(min_length=1)


class V03IntegrationResult(BaseModel):
    """Stable JSON envelope for the v0.3 F1-F7 offline integration gate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: V03IntegrationStatus
    fixture_id: str = Field(min_length=1)
    topic_id: str = Field(min_length=1)
    state_version: int = Field(ge=0)
    frozen_state_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    stages: list[V03IntegrationStage] = Field(min_length=7, max_length=7)
    summary: V03IntegrationSummary
    bindings: list[V03IntegrationBinding] = Field(default_factory=list)
    side_effects: V03IntegrationSideEffects
    explanation: str = Field(min_length=1)
    acceptance_note: str = Field(min_length=1)
