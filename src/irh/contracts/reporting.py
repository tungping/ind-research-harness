"""Contracts for Daily Pulse reporting, view models and report artifacts."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import ConfidenceLevel, ObjectKind, ValidityStatus
from irh.domain.common import WorkspaceMode


class CoverageStatusCategory(StrEnum):
    """Classification of research coverage and materials within a report window."""

    NO_NEW_MATERIALS = "NO_NEW_MATERIALS"
    UNVERIFIED_MATERIALS = "UNVERIFIED_MATERIALS"
    RESEARCHED_NO_CHANGE = "RESEARCHED_NO_CHANGE"
    CHANGES_CONFIRMED = "CHANGES_CONFIRMED"


class PulseReportHeader(BaseModel):
    """Header information for Daily Pulse report."""

    model_config = ConfigDict(extra="forbid")

    mode: WorkspaceMode
    topic_id: str
    topic_name: str
    window: str
    timezone: str
    knowledge_cutoff: str
    state_version: int
    build_time: str
    incremental: bool = False
    window_start: str | None = None
    window_end: str | None = None


class PulseCoverageSummary(BaseModel):
    """Summary of data collection and run execution coverage."""

    model_config = ConfigDict(extra="forbid")

    category: CoverageStatusCategory
    scanned_sources_count: int = 0
    ingested_count: int = 0
    failed_count: int = 0
    total_runs_count: int = 0
    pending_relay_runs: list[str] = Field(default_factory=list)
    summary_text: str = ""


class PulseCognitionChange(BaseModel):
    """A single confirmed change in canonical state during the reporting window."""

    model_config = ConfigDict(extra="forbid")

    object_id: str
    revision: int
    kind: ObjectKind
    change_kind: str
    statement: str
    old_confidence: ConfidenceLevel | None = None
    new_confidence: ConfidenceLevel = ConfidenceLevel.UNKNOWN
    old_validity: ValidityStatus | None = None
    new_validity: ValidityStatus = ValidityStatus.ACTIVE
    supporting_evidence_locators: list[str] = Field(default_factory=list)
    rationale: str = ""


class PulseActiveThesis(BaseModel):
    """An active thesis held by the harness."""

    model_config = ConfigDict(extra="forbid")

    thesis_id: str
    revision: int
    statement: str
    hypothesis: str
    competing_hypotheses: list[str] = Field(default_factory=list)
    falsifiers: list[str] = Field(default_factory=list)
    confidence: ConfidenceLevel
    validity: ValidityStatus
    supporting_claims: list[str] = Field(default_factory=list)
    counter_claims: list[str] = Field(default_factory=list)


class PulseCounterEvidence(BaseModel):
    """Counter-evidence or falsifier link relevant to current cognition."""

    model_config = ConfigDict(extra="forbid")

    owner_id: str
    target_id: str
    statement: str
    locator: str
    rationale: str


class PulseActiveQuestion(BaseModel):
    """An open research question monitored by the harness."""

    model_config = ConfigDict(extra="forbid")

    question_id: str
    question_text: str
    required_evidence: str
    trigger_condition: str


class InvestmentBoundary(BaseModel):
    """Explicit investment research boundary and unresolved reason."""

    model_config = ConfigDict(extra="forbid")

    has_investment_basis: bool = False
    unresolved_reason: str = (
        "缺少经过验证的估值与投资假设，暂不形成评级或目标价，避免由行业事实直接推导投资结论。"
    )
    observations: list[str] = Field(default_factory=list)


class ReportCorrectionNotice(BaseModel):
    """Post-publication correction notice for historical reports."""

    model_config = ConfigDict(extra="forbid")

    build_id: str
    build_state_version: int
    current_state_version: int
    retracted_objects: list[dict[str, Any]] = Field(default_factory=list)
    needs_review_objects: list[dict[str, Any]] = Field(default_factory=list)
    superseded_objects: list[dict[str, Any]] = Field(default_factory=list)


class PulseReportViewModel(BaseModel):
    """Complete structured view model for Daily Pulse report rendering."""

    model_config = ConfigDict(extra="forbid")

    header: PulseReportHeader
    coverage: PulseCoverageSummary
    confirmed_changes: list[PulseCognitionChange] = Field(default_factory=list)
    investment_boundary: InvestmentBoundary = Field(default_factory=InvestmentBoundary)
    active_theses: list[PulseActiveThesis] = Field(default_factory=list)
    counter_evidence: list[PulseCounterEvidence] = Field(default_factory=list)
    open_questions: list[PulseActiveQuestion] = Field(default_factory=list)
    synthetic_sample_disclaimer: bool = False
    offline_boundary_disclaimer: bool = True
    materials: list[dict[str, Any]] = Field(default_factory=list)
    unknown_time_materials: list[dict[str, Any]] = Field(default_factory=list)
    research_todos: list[dict[str, Any]] = Field(default_factory=list)
    collection_results: list[dict[str, Any]] = Field(default_factory=list)
    collection_summary: dict[str, int] = Field(default_factory=dict)
    window_limits: list[str] = Field(default_factory=list)


class ReportBuildResult(BaseModel):
    """Outcome of a report build invocation."""

    model_config = ConfigDict(extra="forbid")

    build_id: str
    run_id: str | None = None
    topic_id: str
    window: str
    state_version: int
    input_hash: str
    template_version: str
    artifact_hash: str
    artifact_path: str
    status: str
    reused_existing: bool = False
    window_summary: dict[str, Any] | None = None
