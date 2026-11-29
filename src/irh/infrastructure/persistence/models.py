"""SQLAlchemy 2.0 ORM models for IRH persistence schema."""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Declarative base for all IRH persistence entities."""

    pass


class WorkspaceMetaModel(Base):
    __tablename__ = "workspace_meta"

    workspace_id: Mapped[str] = mapped_column(String, primary_key=True)
    mode: Mapped[str] = mapped_column(String, nullable=False)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_policy_id: Mapped[str] = mapped_column(String, nullable=False)


class PolicyVersionModel(Base):
    __tablename__ = "policy_versions"

    policy_id: Mapped[str] = mapped_column(String, primary_key=True)
    version: Mapped[str] = mapped_column(String, primary_key=True)
    canonical_hash: Mapped[str] = mapped_column(String, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)


class ArtifactModel(Base):
    __tablename__ = "artifacts"

    sha256: Mapped[str] = mapped_column(String, primary_key=True)
    relative_path: Mapped[str] = mapped_column(String, nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    media_type: Mapped[str] = mapped_column(String, nullable=False)
    synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[str] = mapped_column(String, nullable=False)


class SourceModel(Base):
    __tablename__ = "sources"

    source_id: Mapped[str] = mapped_column(String, primary_key=True)
    canonical_locator: Mapped[str] = mapped_column(String, nullable=False)
    publisher: Mapped[str] = mapped_column(String, nullable=False)
    source_type: Mapped[str] = mapped_column(String, nullable=False)
    identity_key: Mapped[str] = mapped_column(String, unique=True, nullable=False)


class SourceSnapshotModel(Base):
    __tablename__ = "source_snapshots"

    snapshot_id: Mapped[str] = mapped_column(String, primary_key=True)
    source_id: Mapped[str] = mapped_column(String, ForeignKey("sources.source_id"), nullable=False)
    raw_hash: Mapped[str] = mapped_column(String, ForeignKey("artifacts.sha256"), nullable=False)
    normalized_hash: Mapped[str] = mapped_column(
        String, ForeignKey("artifacts.sha256"), nullable=False
    )
    published_at: Mapped[str] = mapped_column(String, nullable=False)
    event_time: Mapped[str | None] = mapped_column(String, nullable=True)
    data_period: Mapped[str | None] = mapped_column(String, nullable=True)
    acquired_at: Mapped[str] = mapped_column(String, nullable=False)
    available_at: Mapped[str | None] = mapped_column(String, nullable=True)
    provenance: Mapped[str] = mapped_column(String, nullable=False)
    synthetic: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class ObservationModel(Base):
    __tablename__ = "observations"

    observation_id: Mapped[str] = mapped_column(String, primary_key=True)
    snapshot_id: Mapped[str] = mapped_column(
        String, ForeignKey("source_snapshots.snapshot_id"), nullable=False
    )
    locator: Mapped[str] = mapped_column(String, nullable=False)
    text_hash: Mapped[str] = mapped_column(String, nullable=False)
    candidate_event_key: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    identity_key: Mapped[str] = mapped_column(String, unique=True, nullable=False)


class RunModel(Base):
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    topic_id: Mapped[str] = mapped_column(String, nullable=False)
    lifecycle: Mapped[str] = mapped_column(String, nullable=False)
    stage: Mapped[str] = mapped_column(String, nullable=False)
    wait_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    completeness: Mapped[str | None] = mapped_column(String, nullable=True)
    resolution: Mapped[str | None] = mapped_column(String, nullable=True)
    commit_disposition: Mapped[str | None] = mapped_column(String, nullable=True)
    checkpoint_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class RunRecordModel(Base):
    __tablename__ = "run_records"

    record_id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str] = mapped_column(String, ForeignKey("runs.run_id"), nullable=False)
    record_kind: Mapped[str] = mapped_column(String, nullable=False)
    stage: Mapped[str] = mapped_column(String, nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    input_digest: Mapped[str] = mapped_column(String, nullable=False)
    artifact_hash: Mapped[str | None] = mapped_column(
        String, ForeignKey("artifacts.sha256"), nullable=True
    )
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(String, nullable=False)


class ContractModel(Base):
    __tablename__ = "contracts"

    contract_id: Mapped[str] = mapped_column(String, primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[str] = mapped_column(String, ForeignKey("runs.run_id"), nullable=False)
    base_state_version: Mapped[int] = mapped_column(Integer, nullable=False)
    policy_id: Mapped[str] = mapped_column(String, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String, nullable=False)
    schema_version: Mapped[str] = mapped_column(String, nullable=False)


class ProposalModel(Base):
    __tablename__ = "proposals"

    proposal_id: Mapped[str] = mapped_column(String, primary_key=True)
    contract_id: Mapped[str] = mapped_column(String, nullable=False)
    contract_version: Mapped[int] = mapped_column(Integer, nullable=False)
    base_state_version: Mapped[int] = mapped_column(Integer, nullable=False)
    diff_hash: Mapped[str] = mapped_column(String, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)


class CommitOutcomeModel(Base):
    __tablename__ = "commit_outcomes"

    idempotency_key: Mapped[str] = mapped_column(String, primary_key=True)
    diff_hash: Mapped[str] = mapped_column(String, nullable=False)
    disposition: Mapped[str] = mapped_column(String, nullable=False)
    commit_id: Mapped[str | None] = mapped_column(String, nullable=True)
    resulting_state_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class CommitModel(Base):
    __tablename__ = "commits"

    commit_id: Mapped[str] = mapped_column(String, primary_key=True)
    state_version: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    parent_version: Mapped[int] = mapped_column(Integer, nullable=False)
    proposal_id: Mapped[str | None] = mapped_column(String, nullable=True)
    run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    policy_id: Mapped[str] = mapped_column(String, nullable=False)
    committed_at: Mapped[str] = mapped_column(String, nullable=False)


class CanonicalRevisionModel(Base):
    __tablename__ = "canonical_revisions"

    object_id: Mapped[str] = mapped_column(String, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    topic_id: Mapped[str] = mapped_column(String, nullable=False)
    commit_id: Mapped[str] = mapped_column(String, ForeignKey("commits.commit_id"), nullable=False)
    validity: Mapped[str] = mapped_column(String, nullable=False)
    assessment_status: Mapped[str] = mapped_column(String, nullable=False, default="unassessed")
    confidence: Mapped[str] = mapped_column(String, nullable=False)
    superseded_by: Mapped[str | None] = mapped_column(String, nullable=True)
    retraction_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    search_text: Mapped[str] = mapped_column(Text, nullable=False, default="")


class CanonicalLinkModel(Base):
    __tablename__ = "canonical_links"

    owner_id: Mapped[str] = mapped_column(String, primary_key=True)
    owner_revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_id: Mapped[str] = mapped_column(String, primary_key=True)
    target_revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    relation: Mapped[str] = mapped_column(String, primary_key=True)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    qa_record_id: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["owner_id", "owner_revision"],
            ["canonical_revisions.object_id", "canonical_revisions.revision"],
        ),
        ForeignKeyConstraint(
            ["target_id", "target_revision"],
            ["canonical_revisions.object_id", "canonical_revisions.revision"],
        ),
    )


class BudgetLedgerModel(Base):
    __tablename__ = "budget_ledger"

    reservation_id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str] = mapped_column(String, ForeignKey("runs.run_id"), nullable=False)
    attempt_key: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    reserved: Mapped[str] = mapped_column(String, nullable=False)
    actual: Mapped[str] = mapped_column(String, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)


class ReportBuildModel(Base):
    __tablename__ = "report_builds"

    build_id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    topic_id: Mapped[str] = mapped_column(String, nullable=False)
    window: Mapped[str] = mapped_column(String, nullable=False)
    state_version: Mapped[int] = mapped_column(Integer, nullable=False)
    input_hash: Mapped[str] = mapped_column(String, nullable=False)
    template_version: Mapped[str] = mapped_column(String, nullable=False)
    artifact_hash: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)


class SourceDefinitionModel(Base):
    """Persisted public-source retrieval policy for MVP v0.2."""

    __tablename__ = "source_definitions"

    source_id: Mapped[str] = mapped_column(String, primary_key=True)
    source_type: Mapped[str] = mapped_column(String, nullable=False)
    seed_url: Mapped[str] = mapped_column(String, nullable=False)
    allowed_hosts: Mapped[str] = mapped_column(Text, nullable=False)
    timezone: Mapped[str] = mapped_column(String, nullable=False)
    schedule: Mapped[str] = mapped_column(String, nullable=False)
    robots_policy: Mapped[str] = mapped_column(String, nullable=False)
    max_response_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    redirect_policy: Mapped[str] = mapped_column(String, nullable=False)
    retention_policy: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="1")
    policy_version: Mapped[str] = mapped_column(String, nullable=False)
    allow_loopback_http_for_tests: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="0"
    )
    max_concurrent_requests: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    minimum_request_interval_seconds: Mapped[float] = mapped_column(
        Float, nullable=False, server_default="0"
    )
    daily_request_limit: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")

    __table_args__ = (
        CheckConstraint(
            "source_type IN ('rss', 'atom', 'html', 'sitemap')",
            name="ck_source_type_valid",
        ),
        CheckConstraint(
            "robots_policy IN ('fail_closed', 'require_allow')",
            name="ck_source_robots_policy_valid",
        ),
        CheckConstraint(
            "redirect_policy IN ('same_host', 'same_origin')",
            name="ck_source_redirect_policy_valid",
        ),
        CheckConstraint("max_response_bytes > 0", name="ck_source_max_response_bytes_positive"),
        CheckConstraint(
            "max_concurrent_requests > 0", name="ck_source_max_concurrent_requests_positive"
        ),
        CheckConstraint(
            "minimum_request_interval_seconds >= 0",
            name="ck_source_minimum_request_interval_nonnegative",
        ),
        CheckConstraint("daily_request_limit > 0", name="ck_source_daily_request_limit_positive"),
    )


class SourceRequestBudgetModel(Base):
    """Persistent per-source request count and concurrency occupancy."""

    __tablename__ = "source_request_budgets"

    source_id: Mapped[str] = mapped_column(
        String, ForeignKey("source_definitions.source_id"), primary_key=True
    )
    budget_day: Mapped[str] = mapped_column(String, nullable=False)
    request_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    active_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_eligible_at: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        CheckConstraint("request_count >= 0", name="ck_source_budget_request_nonnegative"),
        CheckConstraint("active_count >= 0", name="ck_source_budget_active_nonnegative"),
        Index("ix_source_request_budgets_day", "budget_day"),
    )


class SourceRequestLeaseModel(Base):
    """Recoverable reservation held across a source HTTP action."""

    __tablename__ = "source_request_leases"

    reservation_id: Mapped[str] = mapped_column(String, primary_key=True)
    source_id: Mapped[str] = mapped_column(
        String, ForeignKey("source_definitions.source_id"), nullable=False
    )
    budget_day: Mapped[str] = mapped_column(String, nullable=False)
    acquired_at: Mapped[str] = mapped_column(String, nullable=False)
    lease_until: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False, server_default="active")
    released_at: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "state IN ('active', 'released', 'expired')",
            name="ck_source_request_lease_state_valid",
        ),
        CheckConstraint(
            "julianday(lease_until) >= julianday(acquired_at)",
            name="ck_source_request_lease_time_order",
        ),
        Index("ix_source_request_leases_active", "source_id", "state", "lease_until"),
    )


class SourceCursorModel(Base):
    """Persisted HTTP cache and breaker state for one source."""

    __tablename__ = "source_cursors"

    source_id: Mapped[str] = mapped_column(
        String, ForeignKey("source_definitions.source_id"), primary_key=True
    )
    etag: Mapped[str | None] = mapped_column(String, nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String, nullable=True)
    last_success_at: Mapped[str | None] = mapped_column(String, nullable=True)
    last_attempt_at: Mapped[str | None] = mapped_column(String, nullable=True)
    last_content_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    next_eligible_at: Mapped[str | None] = mapped_column(String, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    breaker_state: Mapped[str] = mapped_column(String, nullable=False)
    breaker_open_until: Mapped[str | None] = mapped_column(String, nullable=True)
    breaker_probe_until: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "breaker_state IN ('closed', 'open', 'half_open')",
            name="ck_cursor_breaker_state_valid",
        ),
        CheckConstraint(
            "(breaker_state = 'open' AND breaker_open_until IS NOT NULL) OR "
            "(breaker_state <> 'open' AND breaker_open_until IS NULL)",
            name="ck_cursor_breaker_window_consistent",
        ),
        CheckConstraint(
            "last_success_at IS NULL OR (julianday(last_success_at) IS NOT NULL AND "
            "last_success_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_success_at))",
            name="ck_cursor_last_success_timestamp_valid",
        ),
        CheckConstraint(
            "last_attempt_at IS NULL OR (julianday(last_attempt_at) IS NOT NULL AND "
            "last_attempt_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_attempt_at))",
            name="ck_cursor_last_attempt_timestamp_valid",
        ),
        CheckConstraint(
            "next_eligible_at IS NULL OR (julianday(next_eligible_at) IS NOT NULL AND "
            "next_eligible_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', next_eligible_at))",
            name="ck_cursor_next_eligible_timestamp_valid",
        ),
        CheckConstraint(
            "breaker_open_until IS NULL OR (julianday(breaker_open_until) IS NOT NULL AND "
            "breaker_open_until = strftime('%Y-%m-%dT%H:%M:%S+00:00', breaker_open_until))",
            name="ck_cursor_breaker_timestamp_valid",
        ),
    )


class SourceRobotsModel(Base):
    """Cached bounded robots snapshot and effective rate directives."""

    __tablename__ = "source_robots"

    source_id: Mapped[str] = mapped_column(
        String, ForeignKey("source_definitions.source_id"), primary_key=True
    )
    artifact_hash: Mapped[str] = mapped_column(
        String, ForeignKey("artifacts.sha256"), nullable=False
    )
    fetched_at: Mapped[str] = mapped_column(String, nullable=False)
    etag: Mapped[str | None] = mapped_column(String, nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String, nullable=True)
    allowed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    crawl_delay_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    request_rate_requests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_rate_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    parser_version: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "crawl_delay_seconds IS NULL OR "
            "(crawl_delay_seconds >= 0 AND crawl_delay_seconds <= 86400)",
            name="ck_source_robots_crawl_delay_valid",
        ),
        CheckConstraint(
            "(request_rate_requests IS NULL AND request_rate_seconds IS NULL) OR "
            "(request_rate_requests > 0 AND request_rate_seconds > 0)",
            name="ck_source_robots_request_rate_consistent",
        ),
        CheckConstraint(
            "julianday(fetched_at) IS NOT NULL AND "
            "fetched_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', fetched_at)",
            name="ck_source_robots_fetched_at_utc",
        ),
    )


class AutomationScheduleModel(Base):
    """Versioned persisted schedule definition."""

    __tablename__ = "automation_schedules"

    schedule_id: Mapped[str] = mapped_column(String, primary_key=True)
    topic_id: Mapped[str] = mapped_column(String, nullable=False)
    trigger_rule: Mapped[str] = mapped_column(String, nullable=False)
    timezone: Mapped[str] = mapped_column(String, nullable=False)
    coalesce_policy: Mapped[str] = mapped_column(String, nullable=False)
    misfire_grace_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    mode: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "coalesce_policy IN ('latest', 'none')",
            name="ck_schedule_coalesce_policy_valid",
        ),
        CheckConstraint("mode IN ('shadow', 'automatic')", name="ck_schedule_mode_valid"),
        CheckConstraint("status IN ('active', 'paused')", name="ck_schedule_status_valid"),
        CheckConstraint("misfire_grace_seconds >= 0", name="ck_schedule_misfire_nonnegative"),
        CheckConstraint("version >= 1", name="ck_schedule_version_positive"),
    )


class ScheduledWindowModel(Base):
    """Idempotent scheduled processing window."""

    __tablename__ = "scheduled_windows"

    window_id: Mapped[str] = mapped_column(String, primary_key=True)
    schedule_id: Mapped[str] = mapped_column(
        String, ForeignKey("automation_schedules.schedule_id"), nullable=False
    )
    scheduled_for_utc: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[str | None] = mapped_column(String, nullable=True)
    ended_at: Mapped[str | None] = mapped_column(String, nullable=True)
    trigger_source: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    coverage: Mapped[str] = mapped_column(Text, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String, nullable=False)
    policy_version: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "schedule_id",
            "scheduled_for_utc",
            "policy_version",
            name="uq_scheduled_window_identity",
        ),
        UniqueConstraint("idempotency_key", name="uq_scheduled_window_idempotency"),
        CheckConstraint(
            "trigger_source IN ('schedule', 'manual', 'recovery', 'catch_up')",
            name="ck_window_trigger_source_valid",
        ),
        CheckConstraint(
            "status IN ('planned', 'running', 'completed', 'partial', 'failed', 'paused')",
            name="ck_window_status_valid",
        ),
        CheckConstraint(
            "julianday(scheduled_for_utc) IS NOT NULL AND scheduled_for_utc = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', scheduled_for_utc)",
            name="ck_window_scheduled_timestamp_valid",
        ),
        CheckConstraint(
            "started_at IS NULL OR (julianday(started_at) IS NOT NULL AND started_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', started_at))",
            name="ck_window_started_timestamp_valid",
        ),
        CheckConstraint(
            "ended_at IS NULL OR (julianday(ended_at) IS NOT NULL AND ended_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', ended_at))",
            name="ck_window_ended_timestamp_valid",
        ),
        CheckConstraint(
            "ended_at IS NULL OR started_at IS NOT NULL",
            name="ck_window_end_requires_start",
        ),
        CheckConstraint(
            "started_at IS NULL OR ended_at IS NULL OR "
            "julianday(ended_at) >= julianday(started_at)",
            name="ck_window_time_order",
        ),
        CheckConstraint(
            "status <> 'planned' OR (started_at IS NULL AND ended_at IS NULL)",
            name="ck_window_planned_timestamps",
        ),
        CheckConstraint(
            "status <> 'running' OR (started_at IS NOT NULL AND ended_at IS NULL)",
            name="ck_window_running_timestamps",
        ),
        CheckConstraint(
            "status NOT IN ('completed', 'partial', 'failed') OR "
            "(started_at IS NOT NULL AND ended_at IS NOT NULL)",
            name="ck_window_terminal_timestamps",
        ),
        CheckConstraint(
            "status <> 'paused' OR ended_at IS NULL",
            name="ck_window_paused_timestamps",
        ),
        Index("ix_scheduled_windows_schedule_time", "schedule_id", "scheduled_for_utc"),
    )


class FetchTaskModel(Base):
    """Durable retrieval queue task."""

    __tablename__ = "fetch_tasks"

    task_id: Mapped[str] = mapped_column(String, primary_key=True)
    source_id: Mapped[str] = mapped_column(
        String, ForeignKey("source_definitions.source_id"), nullable=False
    )
    window_id: Mapped[str] = mapped_column(
        String, ForeignKey("scheduled_windows.window_id"), nullable=False
    )
    url: Mapped[str] = mapped_column(String, nullable=False)
    canonical_url: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_until: Mapped[str | None] = mapped_column(String, nullable=True)
    lease_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    __table_args__ = (
        CheckConstraint(
            "state IN ('queued', 'leased', 'completed', 'deferred', 'failed', 'paused')",
            name="ck_fetch_task_state_valid",
        ),
        CheckConstraint(
            "(state = 'leased' AND lease_owner IS NOT NULL AND lease_until IS NOT NULL) OR "
            "(state <> 'leased' AND lease_owner IS NULL AND lease_until IS NULL)",
            name="ck_fetch_task_lease_consistent",
        ),
        CheckConstraint(
            "lease_until IS NULL OR (julianday(lease_until) IS NOT NULL AND lease_until = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', lease_until))",
            name="ck_fetch_task_lease_timestamp_valid",
        ),
        CheckConstraint("lease_version >= 0", name="ck_fetch_task_lease_version_nonnegative"),
        CheckConstraint("attempt_count >= 0", name="ck_fetch_task_attempt_nonnegative"),
        Index("ix_fetch_tasks_queue_state", "state", "priority"),
        Index("ix_fetch_tasks_window", "window_id"),
        Index("uq_fetch_task_window_source", "window_id", "source_id", unique=True),
    )


class FetchAttemptModel(Base):
    """Durable retrieval attempt and retry classification."""

    __tablename__ = "fetch_attempts"

    attempt_id: Mapped[str] = mapped_column(String, primary_key=True)
    task_id: Mapped[str] = mapped_column(String, ForeignKey("fetch_tasks.task_id"), nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[str] = mapped_column(String, nullable=False)
    finished_at: Mapped[str | None] = mapped_column(String, nullable=True)
    result_class: Mapped[str] = mapped_column(String, nullable=False)
    http_summary: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    retry_at: Mapped[str | None] = mapped_column(String, nullable=True)
    permission_or_cost_status: Mapped[str] = mapped_column(String, nullable=False)
    error_code: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "result_class IN ('success', 'no_change', 'retryable', 'failed', 'rejected', "
            "'unknown_acceptance')",
            name="ck_fetch_attempt_result_class_valid",
        ),
        CheckConstraint(
            "julianday(started_at) IS NOT NULL AND started_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', started_at)",
            name="ck_fetch_attempt_started_timestamp_valid",
        ),
        CheckConstraint(
            "finished_at IS NULL OR (julianday(finished_at) IS NOT NULL AND finished_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', finished_at))",
            name="ck_fetch_attempt_finished_timestamp_valid",
        ),
        CheckConstraint(
            "retry_at IS NULL OR (julianday(retry_at) IS NOT NULL AND retry_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', retry_at))",
            name="ck_fetch_attempt_retry_timestamp_valid",
        ),
        CheckConstraint(
            "finished_at IS NULL OR julianday(finished_at) >= julianday(started_at)",
            name="ck_fetch_attempt_time_order",
        ),
        CheckConstraint("attempt_no >= 1", name="ck_fetch_attempt_number_positive"),
        UniqueConstraint("task_id", "attempt_no", name="uq_fetch_attempt_number"),
        Index("ix_fetch_attempts_task", "task_id", "attempt_no"),
    )


class IngestionBatchModel(Base):
    """Window-level ingestion and deduplication counts."""

    __tablename__ = "ingestion_batches"

    batch_id: Mapped[str] = mapped_column(String, primary_key=True)
    window_id: Mapped[str] = mapped_column(
        String, ForeignKey("scheduled_windows.window_id"), nullable=False
    )
    candidate_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    exact_duplicate_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    near_duplicate_group_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    partial_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    downstream_state: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        CheckConstraint("candidate_count >= 0", name="ck_batch_candidate_nonnegative"),
        CheckConstraint("exact_duplicate_count >= 0", name="ck_batch_exact_duplicate_nonnegative"),
        CheckConstraint(
            "near_duplicate_group_count >= 0", name="ck_batch_near_duplicate_nonnegative"
        ),
        CheckConstraint("success_count >= 0", name="ck_batch_success_nonnegative"),
        CheckConstraint("partial_count >= 0", name="ck_batch_partial_nonnegative"),
        CheckConstraint("failed_count >= 0", name="ck_batch_failed_nonnegative"),
        CheckConstraint(
            "candidate_count = success_count + partial_count + failed_count + "
            "exact_duplicate_count",
            name="ck_batch_counts_partitioned",
        ),
        CheckConstraint(
            "near_duplicate_group_count <= candidate_count",
            name="ck_batch_near_duplicate_bounded",
        ),
        UniqueConstraint("window_id", name="uq_ingestion_batch_window"),
    )


class BatchRunModel(Base):
    """W4 batch control row with durable quotas, counters, and status."""

    __tablename__ = "batch_runs"

    batch_id: Mapped[str] = mapped_column(String, primary_key=True)
    window_id: Mapped[str] = mapped_column(
        String, ForeignKey("scheduled_windows.window_id"), nullable=False
    )
    status: Mapped[str] = mapped_column(String, nullable=False, server_default="empty")
    max_url_count: Mapped[int] = mapped_column(Integer, nullable=False)
    max_total_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    max_active_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    max_downstream_research_count: Mapped[int] = mapped_column(Integer, nullable=False)
    dedup_policy_version: Mapped[str] = mapped_column(String, nullable=False)
    dedup_algorithm_version: Mapped[str] = mapped_column(String, nullable=False)
    dedup_threshold: Mapped[float] = mapped_column(Float, nullable=False)
    dedup_ngram_size: Mapped[int] = mapped_column(Integer, nullable=False)
    dedup_score_composition: Mapped[str] = mapped_column(String, nullable=False)
    dedup_normalization_version: Mapped[str] = mapped_column(String, nullable=False)
    dedup_policy_digest: Mapped[str] = mapped_column(String, nullable=False)
    url_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    total_bytes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    active_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    downstream_research_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    candidate_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    exact_duplicate_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    near_duplicate_group_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    deferred_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    no_change_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    independent_source_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        UniqueConstraint("window_id", name="uq_w4_batch_window"),
        CheckConstraint(
            "status IN ('empty', 'no_change', 'completed', 'partial', 'failed')",
            name="ck_w4_batch_status_valid",
        ),
        CheckConstraint(
            "max_url_count > 0 AND max_total_bytes > 0 AND max_active_seconds > 0 "
            "AND max_downstream_research_count >= 0",
            name="ck_w4_batch_limits_valid",
        ),
        CheckConstraint(
            "dedup_threshold >= 0 AND dedup_threshold <= 1 AND dedup_ngram_size > 0",
            name="ck_w4_batch_dedup_policy_valid",
        ),
        CheckConstraint(
            "url_count >= 0 AND total_bytes >= 0 AND active_seconds >= 0 "
            "AND downstream_research_count >= 0",
            name="ck_w4_batch_usage_nonnegative",
        ),
        CheckConstraint(
            "url_count <= max_url_count AND total_bytes <= max_total_bytes "
            "AND active_seconds <= max_active_seconds "
            "AND downstream_research_count <= max_downstream_research_count",
            name="ck_w4_batch_usage_bounded",
        ),
        CheckConstraint(
            "candidate_count = success_count + failed_count + exact_duplicate_count "
            "+ deferred_count + no_change_count",
            name="ck_w4_batch_counts_partitioned",
        ),
        CheckConstraint(
            "candidate_count >= 0 AND exact_duplicate_count >= 0 "
            "AND near_duplicate_group_count >= 0 AND success_count >= 0 "
            "AND failed_count >= 0 AND deferred_count >= 0 AND no_change_count >= 0 "
            "AND independent_source_count >= 0",
            name="ck_w4_batch_counts_nonnegative",
        ),
    )


class BatchItemModel(Base):
    """One deterministic W4 pipeline item and its durable content references."""

    __tablename__ = "batch_items"

    item_id: Mapped[str] = mapped_column(String, primary_key=True)
    batch_id: Mapped[str] = mapped_column(String, ForeignKey("batch_runs.batch_id"), nullable=False)
    source_id: Mapped[str] = mapped_column(String, ForeignKey("sources.source_id"), nullable=False)
    url: Mapped[str] = mapped_column(String, nullable=False)
    canonical_url: Mapped[str] = mapped_column(String, nullable=False)
    http_cache_identity: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    locator: Mapped[str] = mapped_column(String, nullable=False)
    raw_sha256: Mapped[str | None] = mapped_column(String, nullable=True)
    extracted_sha256: Mapped[str | None] = mapped_column(String, nullable=True)
    raw_artifact_hash: Mapped[str | None] = mapped_column(
        String, ForeignKey("artifacts.sha256"), nullable=True
    )
    extracted_artifact_hash: Mapped[str | None] = mapped_column(
        String, ForeignKey("artifacts.sha256"), nullable=True
    )
    snapshot_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("source_snapshots.snapshot_id"), nullable=True
    )
    observation_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("observations.observation_id"), nullable=True
    )
    state: Mapped[str] = mapped_column(String, nullable=False)
    result_class: Mapped[str] = mapped_column(String, nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    active_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    dedup_representative: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    deferred_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "state IN ('queued', 'deferred', 'processed', 'exact_duplicate', "
            "'no_change', 'failed', 'partial')",
            name="ck_w4_batch_item_state_valid",
        ),
        CheckConstraint(
            "result_class IN ('success', 'no_change', 'retryable', 'failed', "
            "'rejected', 'unknown_acceptance')",
            name="ck_w4_batch_item_result_valid",
        ),
        CheckConstraint("byte_size >= 0", name="ck_w4_batch_item_bytes_nonnegative"),
        CheckConstraint("active_seconds >= 0", name="ck_w4_batch_item_active_nonnegative"),
        CheckConstraint(
            "dedup_representative IN (0, 1)", name="ck_w4_batch_item_representative_valid"
        ),
        Index("ix_w4_batch_items_batch", "batch_id", "item_id"),
        Index("ix_w4_batch_items_cache_identity", "http_cache_identity"),
        Index("ix_w4_batch_items_raw_sha", "raw_sha256"),
        Index("ix_w4_batch_items_extracted_sha", "extracted_sha256"),
    )


class DedupCandidateModel(Base):
    """Exact/near candidate relation; anti-assertion flags are database checked."""

    __tablename__ = "dedup_candidates"

    candidate_id: Mapped[str] = mapped_column(String, primary_key=True)
    batch_item_id: Mapped[str] = mapped_column(
        String, ForeignKey("batch_items.item_id"), nullable=False
    )
    matched_item_id: Mapped[str] = mapped_column(
        String, ForeignKey("batch_items.item_id"), nullable=False
    )
    relation: Mapped[str] = mapped_column(String, nullable=False)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    threshold: Mapped[float] = mapped_column(Float, nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String, nullable=False)
    candidate_group_id: Mapped[str] = mapped_column(String, nullable=False)
    same_fact_asserted: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    same_event_asserted: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="0")
    counts_as_independent_source: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="0"
    )
    created_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "batch_item_id",
            "matched_item_id",
            "relation",
            "algorithm_version",
            name="uq_w4_dedup_candidate_identity",
        ),
        CheckConstraint(
            "relation IN ('exact_duplicate', 'near_duplicate')",
            name="ck_w4_dedup_relation_valid",
        ),
        CheckConstraint("score >= 0 AND score <= 1", name="ck_w4_dedup_score_valid"),
        CheckConstraint("threshold >= 0 AND threshold <= 1", name="ck_w4_dedup_threshold_valid"),
        CheckConstraint(
            "same_fact_asserted = 0 AND same_event_asserted = 0 "
            "AND counts_as_independent_source = 0",
            name="ck_w4_dedup_no_semantic_assertions",
        ),
        Index("ix_w4_dedup_group", "candidate_group_id"),
    )


class ProvenanceGroupModel(Base):
    """Explicit provenance relation for one batch item."""

    __tablename__ = "provenance_groups"

    group_id: Mapped[str] = mapped_column(String, primary_key=True)
    batch_item_id: Mapped[str] = mapped_column(
        String, ForeignKey("batch_items.item_id"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(String, nullable=False)
    relation: Mapped[str] = mapped_column(String, nullable=False)
    related_source_id: Mapped[str | None] = mapped_column(String, nullable=True)
    canonical_url: Mapped[str] = mapped_column(String, nullable=False)
    canonical_link: Mapped[str | None] = mapped_column(String, nullable=True)
    attribution_source_id: Mapped[str | None] = mapped_column(String, nullable=True)
    rationale: Mapped[str] = mapped_column(String, nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        UniqueConstraint("batch_item_id", name="uq_w4_provenance_item"),
        CheckConstraint(
            "relation IN ('none', 'same_site_update', 'cross_site_repost', "
            "'explicit_attribution', 'possible_syndication')",
            name="ck_w4_provenance_relation_valid",
        ),
        Index("ix_w4_provenance_relation", "relation"),
    )


class TriageDecisionModel(Base):
    """Versioned triage decision with a unique downstream dispatch key."""

    __tablename__ = "triage_decisions"

    decision_id: Mapped[str] = mapped_column(String, primary_key=True)
    batch_item_id: Mapped[str] = mapped_column(
        String, ForeignKey("batch_items.item_id"), nullable=False
    )
    observation_id: Mapped[str] = mapped_column(
        String, ForeignKey("observations.observation_id"), nullable=False
    )
    action: Mapped[str] = mapped_column(String, nullable=False)
    rule_id: Mapped[str] = mapped_column(String, nullable=False)
    rule_version: Mapped[str] = mapped_column(String, nullable=False)
    input_digest: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(String, nullable=False)
    dispatch_state: Mapped[str] = mapped_column(String, nullable=False)
    dispatch_key: Mapped[str] = mapped_column(String, nullable=False)
    dispatch_claim_token: Mapped[str | None] = mapped_column(String, nullable=True)
    dispatch_claimed_at: Mapped[str | None] = mapped_column(String, nullable=True)
    dispatch_lease_expires_at: Mapped[str | None] = mapped_column(String, nullable=True)
    downstream_run_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        UniqueConstraint("batch_item_id", "rule_version", name="uq_w4_triage_item_rule_version"),
        UniqueConstraint("dispatch_key", name="uq_w4_triage_dispatch_key"),
        CheckConstraint(
            "action IN ('ignore', 'record', 'analyze', 'research', 'defer')",
            name="ck_w4_triage_action_valid",
        ),
        CheckConstraint(
            "dispatch_state IN ('auto_terminal', 'pending_downstream', 'dispatching', "
            "'pending_reconciliation', 'dispatched', 'rejected')",
            name="ck_w4_triage_dispatch_state_valid",
        ),
        CheckConstraint(
            "dispatch_claimed_at IS NULL OR (julianday(dispatch_claimed_at) IS NOT NULL AND "
            "dispatch_claimed_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', dispatch_claimed_at))",
            name="ck_w4_triage_claimed_at_utc",
        ),
        CheckConstraint(
            "dispatch_lease_expires_at IS NULL OR (julianday(dispatch_lease_expires_at) IS NOT NULL AND "
            "dispatch_lease_expires_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', dispatch_lease_expires_at))",
            name="ck_w4_triage_lease_expires_at_utc",
        ),
        CheckConstraint(
            "(dispatch_state = 'dispatching' AND dispatch_claim_token IS NOT NULL "
            "AND dispatch_claimed_at IS NOT NULL AND dispatch_lease_expires_at IS NOT NULL) OR "
            "(dispatch_state <> 'dispatching' AND dispatch_claim_token IS NULL "
            "AND dispatch_claimed_at IS NULL AND dispatch_lease_expires_at IS NULL)",
            name="ck_w4_triage_dispatch_claim_consistent",
        ),
    )


class AutomationIncidentModel(Base):
    """Actionable automation failure and recovery record."""

    __tablename__ = "automation_incidents"

    incident_id: Mapped[str] = mapped_column(String, primary_key=True)
    taxonomy: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str] = mapped_column(String, nullable=False)
    source_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("source_definitions.source_id"), nullable=True
    )
    window_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("scheduled_windows.window_id"), nullable=True
    )
    disposition: Mapped[str] = mapped_column(String, nullable=False)
    related_attempt_ids: Mapped[str] = mapped_column(Text, nullable=False)
    recovery_status: Mapped[str] = mapped_column(String, nullable=False)
    opened_at: Mapped[str] = mapped_column(String, nullable=False)
    resolved_at: Mapped[str | None] = mapped_column(String, nullable=True)
    acknowledged_at: Mapped[str | None] = mapped_column(String, nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String, nullable=True)
    occurrence_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    last_seen_at: Mapped[str | None] = mapped_column(String, nullable=True)
    aggregation_key: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "disposition IN ('RETRY', 'DEGRADE', 'PAUSE', 'ESCALATE')",
            name="ck_incident_disposition_valid",
        ),
        CheckConstraint(
            "recovery_status IN ('open', 'recovered', 'paused', 'unresolved')",
            name="ck_incident_recovery_status_valid",
        ),
        CheckConstraint(
            "(recovery_status IN ('open', 'unresolved') AND resolved_at IS NULL) OR "
            "(recovery_status IN ('recovered', 'paused') AND resolved_at IS NOT NULL)",
            name="ck_incident_resolution_consistent",
        ),
        CheckConstraint(
            "julianday(opened_at) IS NOT NULL AND opened_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', opened_at)",
            name="ck_incident_opened_timestamp_valid",
        ),
        CheckConstraint(
            "resolved_at IS NULL OR (julianday(resolved_at) IS NOT NULL AND resolved_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', resolved_at))",
            name="ck_incident_resolved_timestamp_valid",
        ),
        CheckConstraint(
            "resolved_at IS NULL OR julianday(resolved_at) >= julianday(opened_at)",
            name="ck_incident_time_order",
        ),
        CheckConstraint(
            "occurrence_count >= 1",
            name="ck_incident_occurrence_count_positive",
        ),
        CheckConstraint(
            "last_seen_at IS NULL OR (julianday(last_seen_at) IS NOT NULL AND "
            "last_seen_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_seen_at))",
            name="ck_incident_last_seen_timestamp_valid",
        ),
        CheckConstraint(
            "last_seen_at IS NULL OR julianday(last_seen_at) >= julianday(opened_at)",
            name="ck_incident_last_seen_order",
        ),
        CheckConstraint(
            "aggregation_key IS NULL OR length(aggregation_key) BETWEEN 1 AND 256",
            name="ck_incident_aggregation_key_valid",
        ),
        Index("ix_automation_incidents_status", "recovery_status"),
        Index("ix_automation_incidents_source", "source_id"),
    )


class NotificationEventModel(Base):
    """Durable notification outbox event."""

    __tablename__ = "notification_events"

    event_id: Mapped[str] = mapped_column(String, primary_key=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)
    severity: Mapped[str] = mapped_column(String, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    payload_summary: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(String, nullable=False)
    delivery_state: Mapped[str] = mapped_column(String, nullable=False)
    acknowledged_at: Mapped[str | None] = mapped_column(String, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    last_attempt_at: Mapped[str | None] = mapped_column(String, nullable=True)
    next_attempt_at: Mapped[str | None] = mapped_column(String, nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "severity IN ('info', 'warning', 'error', 'critical')",
            name="ck_notification_severity_valid",
        ),
        CheckConstraint(
            "delivery_state IN ('pending', 'sent', 'failed', 'acknowledged')",
            name="ck_notification_delivery_state_valid",
        ),
        CheckConstraint(
            "(delivery_state = 'acknowledged' AND acknowledged_at IS NOT NULL) OR "
            "(delivery_state <> 'acknowledged' AND acknowledged_at IS NULL)",
            name="ck_notification_ack_consistent",
        ),
        CheckConstraint(
            "acknowledged_at IS NULL OR (julianday(acknowledged_at) IS NOT NULL AND "
            "acknowledged_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', acknowledged_at))",
            name="ck_notification_ack_timestamp_valid",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_notification_attempt_nonnegative"),
        Index("ix_notification_events_delivery", "delivery_state"),
    )


class AutomationMetricsModel(Base):
    """Durable automation metrics with explicit range denominator."""

    __tablename__ = "automation_metrics"

    metric_id: Mapped[str] = mapped_column(String, primary_key=True)
    window_or_range: Mapped[str] = mapped_column(String, nullable=False)
    window_denominator: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    automatic_start_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    manual_start_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    source_coverage: Mapped[str] = mapped_column(Text, nullable=False)
    duplicate_suppression: Mapped[str] = mapped_column(Text, nullable=False)
    latency: Mapped[str] = mapped_column(Text, nullable=False)
    retry: Mapped[str] = mapped_column(Text, nullable=False)
    recovery: Mapped[str] = mapped_column(Text, nullable=False)
    omissions: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        CheckConstraint("window_denominator >= 0", name="ck_metrics_denominator_nonnegative"),
        CheckConstraint("automatic_start_count >= 0", name="ck_metrics_automatic_nonnegative"),
        CheckConstraint("manual_start_count >= 0", name="ck_metrics_manual_nonnegative"),
        CheckConstraint(
            "automatic_start_count + manual_start_count <= window_denominator",
            name="ck_metrics_start_counts_bounded",
        ),
    )


class AutomationDaemonRunModel(Base):
    """Durable lifecycle record for one foreground automation daemon."""

    __tablename__ = "automation_daemon_runs"

    daemon_id: Mapped[str] = mapped_column(String, primary_key=True)
    owner: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[str] = mapped_column(String, nullable=False)
    stopped_at: Mapped[str | None] = mapped_column(String, nullable=True)
    last_heartbeat_at: Mapped[str | None] = mapped_column(String, nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "state IN ('starting', 'running', 'stopping', 'stopped', 'abnormal')",
            name="ck_daemon_run_state_valid",
        ),
        CheckConstraint(
            "stopped_at IS NULL OR julianday(stopped_at) >= julianday(started_at)",
            name="ck_daemon_run_time_order",
        ),
        CheckConstraint(
            "last_heartbeat_at IS NULL OR julianday(last_heartbeat_at) >= julianday(started_at)",
            name="ck_daemon_run_heartbeat_order",
        ),
        CheckConstraint(
            "state IN ('starting', 'running') OR stopped_at IS NOT NULL",
            name="ck_daemon_run_terminal_time",
        ),
        CheckConstraint(
            "state <> 'abnormal' OR stop_reason IS NOT NULL",
            name="ck_daemon_run_abnormal_reason",
        ),
        Index("ix_daemon_runs_state", "state"),
        Index("ix_daemon_runs_owner", "owner"),
    )
