"""Ports for durable MVP v0.2 automation state.

The port deliberately exposes contracts rather than SQLAlchemy rows.  Runtime
retrieval and scheduling work packages can depend on this boundary without
creating a second state authority.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from irh.contracts.automation import (
    AutomationDaemonRun,
    AutomationIncident,
    AutomationMetrics,
    AutomationSchedule,
    FetchAttempt,
    FetchTask,
    IngestionBatch,
    NotificationEvent,
    NotificationPayloadSummary,
    ScheduledWindow,
    SourceCursor,
    SourceDefinition,
    SourceRequestBudgetDecision,
    SourceRequestBudgetStatus,
)
from irh.contracts.retrieval import RobotsSnapshot
from irh.contracts.source_replacement import SourceReplacementResult
from irh.infrastructure.artifacts.store import ArtifactRecord


class AutomationRepositoryError(Exception):
    """Base error for durable automation repository operations."""


class AutomationRepositoryBusyError(AutomationRepositoryError):
    """Raised when SQLite cannot obtain the required writer lock."""


class AutomationNotFoundError(AutomationRepositoryError):
    """Raised when a required automation record does not exist."""


class AutomationConflictError(AutomationRepositoryError):
    """Raised for duplicate identities, CAS conflicts, or version mismatches."""


class AutomationSchemaError(AutomationRepositoryError):
    """Raised when a workspace has not been upgraded to the W1 schema."""


class AutomationRepository(Protocol):
    """Persistence port for v0.2 automation contracts."""

    def create_source(self, source: SourceDefinition) -> SourceDefinition:
        """Create a source definition, rejecting duplicate IDs."""

    def replace_source(
        self,
        old_id: str,
        new_source: SourceDefinition,
        *,
        expected_old_policy_hash: str | None = None,
    ) -> SourceReplacementResult:
        """Preview by default; a hash requests one guarded atomic replacement."""

    def get_source(self, source_id: str) -> SourceDefinition | None:
        """Return one source definition or ``None``."""

    def list_sources(self, *, enabled_only: bool = False) -> list[SourceDefinition]:
        """List source definitions in stable ID order."""

    def set_source_enabled(
        self, source_id: str, *, enabled: bool, expected_enabled: bool
    ) -> SourceDefinition:
        """Change source enabled state with a compare-and-swap guard."""

    def reserve_source_request(
        self,
        source_id: str,
        *,
        now: str,
        lease_seconds: int = 300,
        not_before: str | None = None,
    ) -> SourceRequestBudgetDecision:
        """Atomically reserve a request before any external action begins."""

    def release_source_request(
        self,
        reservation_id: str,
        *,
        now: str,
        next_eligible_at: str | None = None,
    ) -> SourceRequestBudgetStatus:
        """Release request occupancy while retaining consumed-budget accounting."""

    def set_source_request_next_eligible(
        self,
        source_id: str,
        *,
        now: str,
        next_eligible_at: str,
    ) -> SourceRequestBudgetStatus:
        """Persist a stricter interval learned from robots or global policy."""

    def get_source_request_budget(self, source_id: str, *, now: str) -> SourceRequestBudgetStatus:
        """Read one persisted source budget."""

    def list_source_request_budgets(self, *, now: str) -> list[SourceRequestBudgetStatus]:
        """Read all persisted source budgets in source-id order."""

    def register_artifact(self, record: ArtifactRecord) -> ArtifactRecord:
        """Register an immutable ArtifactStore record without storing its bytes in SQL."""

    def record_fetch_outcome(
        self,
        attempt: FetchAttempt,
        cursor: SourceCursor,
        artifact: ArtifactRecord | None,
    ) -> None:
        """Persist artifact metadata, attempt, and cursor in one transaction."""

    def record_recovery_outcome(
        self,
        attempt: FetchAttempt,
        cursor: SourceCursor,
        artifact: ArtifactRecord | None,
        incident: AutomationIncident | None = None,
        notification: NotificationEvent | None = None,
        *,
        disable_source: bool = False,
        pause_task: bool = False,
        silence_window_seconds: int = 300,
    ) -> None:
        """Persist a retrieval outcome and aggregate recovery records atomically."""

    def get_cursor(self, source_id: str) -> SourceCursor | None:
        """Return one source cursor or ``None``."""

    def claim_breaker_probe(
        self, source_id: str, *, now: str, probe_lease_seconds: int
    ) -> SourceCursor | None:
        """CAS an expired open breaker into one bounded half-open probe."""

    def recover_stale_breakers(self, *, now: str, reopen_seconds: int = 300) -> int:
        """Return stale half-open probes to an explicit open state."""

    def upsert_cursor(self, cursor: SourceCursor) -> SourceCursor:
        """Insert or replace one source cursor atomically."""

    def get_robots_snapshot(self, source_id: str) -> RobotsSnapshot | None:
        """Return the cached robots snapshot for one source, if present."""

    def upsert_robots_snapshot(self, snapshot: RobotsSnapshot) -> RobotsSnapshot:
        """Persist one bounded robots snapshot after its artifact is registered."""

    def create_schedule(self, schedule: AutomationSchedule) -> AutomationSchedule:
        """Create a schedule definition, rejecting duplicate IDs."""

    def get_schedule(self, schedule_id: str) -> AutomationSchedule | None:
        """Return one schedule or ``None``."""

    def list_schedules(self, *, active_only: bool = False) -> list[AutomationSchedule]:
        """List schedules in stable ID order."""

    def update_schedule(
        self,
        schedule: AutomationSchedule,
        *,
        expected_version: int,
    ) -> AutomationSchedule:
        """Update a schedule using an optimistic version/CAS check."""

    def create_window(self, window: ScheduledWindow) -> ScheduledWindow:
        """Create one idempotent scheduled window."""

    def get_window(self, window_id: str) -> ScheduledWindow | None:
        """Return one scheduled window or ``None``."""

    def create_fetch_task(self, task: FetchTask) -> FetchTask:
        """Create one retrieval queue task."""

    def get_fetch_task(self, task_id: str) -> FetchTask | None:
        """Return one retrieval task or ``None``."""

    def list_windows(self, *, schedule_id: str | None = None) -> list[ScheduledWindow]:
        """List durable windows in chronological, stable-ID order."""

    def list_fetch_tasks(
        self,
        *,
        window_id: str | None = None,
        states: set[str] | None = None,
    ) -> list[FetchTask]:
        """List durable queue tasks without exposing ORM rows."""

    def ensure_window_with_tasks(
        self, window: ScheduledWindow, tasks: Sequence[FetchTask]
    ) -> tuple[ScheduledWindow, list[FetchTask], bool]:
        """Atomically ensure one window and its initial queue tasks."""

    def start_window(
        self, window_id: str, *, started_at: str, expected_status: str = "planned"
    ) -> ScheduledWindow:
        """CAS a planned window into running."""

    def update_window_coverage(
        self,
        window_id: str,
        *,
        coverage: dict[str, int],
        expected_status: str = "running",
    ) -> ScheduledWindow:
        """Persist cumulative coverage while a window remains non-terminal."""

    def finish_window(
        self,
        window_id: str,
        *,
        status: str,
        ended_at: str,
        coverage: dict[str, int],
        expected_status: str = "running",
    ) -> ScheduledWindow:
        """CAS a running window into a terminal state."""

    def reclaim_expired_leases(self, *, now: str, max_attempts: int = 3) -> int:
        """Return expired leases or terminalize tasks at the hard retry bound."""

    def claim_fetch_tasks(
        self,
        *,
        owner: str,
        now: str,
        lease_seconds: int,
        limit: int,
        max_attempts: int = 3,
    ) -> list[FetchTask]:
        """Atomically claim queued tasks for one owner within a hard retry bound."""

    def renew_fetch_task(
        self,
        task_id: str,
        *,
        owner: str,
        lease_version: int,
        now: str,
        lease_until: str,
    ) -> FetchTask:
        """Extend a live lease only when owner, token, and expiry all match."""

    def complete_fetch_task(
        self,
        task_id: str,
        *,
        owner: str,
        lease_version: int,
        now: str,
        state: str = "completed",
    ) -> FetchTask:
        """Complete or explicitly fail a live leased task with owner/token CAS."""

    def release_fetch_tasks(self, *, owner: str) -> int:
        """Return all leases held by an owner to the queue."""

    def automation_status(self, *, now: str) -> dict[str, object]:
        """Return a read-only durable automation status snapshot."""

    def create_fetch_attempt(self, attempt: FetchAttempt) -> FetchAttempt:
        """Record one uniquely numbered retrieval attempt."""

    def get_fetch_attempt(self, attempt_id: str) -> FetchAttempt | None:
        """Return one retrieval attempt or ``None``."""

    def list_fetch_attempts(self, task_id: str) -> list[FetchAttempt]:
        """Return all durable attempts for one task in attempt order."""

    def create_ingestion_batch(self, batch: IngestionBatch) -> IngestionBatch:
        """Record one ingestion batch per scheduled window."""

    def get_ingestion_batch(self, batch_id: str) -> IngestionBatch | None:
        """Return one ingestion batch or ``None``."""

    def create_incident(
        self, incident: AutomationIncident, *, silence_window_seconds: int = 300
    ) -> AutomationIncident:
        """Create or aggregate one automation incident within its silence window."""

    def get_incident(self, incident_id: str) -> AutomationIncident | None:
        """Return one automation incident or ``None``."""

    def list_incidents(self, *, recovery_status: str | None = None) -> list[AutomationIncident]:
        """List incidents in stable opening-time/ID order."""

    def acknowledge_incident(
        self,
        incident_id: str,
        *,
        acknowledged_at: str,
        acknowledged_by: str | None = None,
    ) -> AutomationIncident:
        """Acknowledge an incident without changing its recovery status."""

    def create_notification(self, event: NotificationEvent) -> NotificationEvent:
        """Enqueue one notification event by idempotency key."""

    def get_notification(self, event_id: str) -> NotificationEvent | None:
        """Return one notification event or ``None``."""

    def list_notifications(
        self, *, delivery_states: set[str] | None = None
    ) -> list[NotificationEvent]:
        """List outbox events in stable attempt/id order."""

    def update_notification_delivery(
        self,
        event_id: str,
        *,
        expected_states: set[str],
        delivery_state: str,
        attempted_at: str,
        next_attempt_at: str | None = None,
        error_code: str | None = None,
        expected_payload_summary: NotificationPayloadSummary | None = None,
    ) -> NotificationEvent:
        """CAS an outbox delivery transition and increment its attempt count.

        When supplied, ``expected_payload_summary`` also protects the body
        used by a delivery from a concurrent notification aggregation update.
        """

    def create_metrics(self, metrics: AutomationMetrics) -> AutomationMetrics:
        """Persist one automation metrics snapshot."""

    def get_metrics(self, metric_id: str) -> AutomationMetrics | None:
        """Return one metrics snapshot or ``None``."""

    def list_metrics(self, *, window_or_range: str | None = None) -> list[AutomationMetrics]:
        """List metrics in stable range/ID order."""

    def create_daemon_run(self, run: AutomationDaemonRun) -> AutomationDaemonRun:
        """Create one daemon lifecycle record."""

    def get_daemon_run(self, daemon_id: str) -> AutomationDaemonRun | None:
        """Return one daemon lifecycle record or ``None``."""

    def list_daemon_runs(self, *, active_only: bool = False) -> list[AutomationDaemonRun]:
        """List daemon lifecycle records in stable start-time/ID order."""

    def mark_abnormal_daemon_runs(self, *, now: str, reason: str) -> list[AutomationDaemonRun]:
        """CAS active daemon runs to ABNORMAL during restart recovery."""

    def finish_daemon_run(
        self,
        daemon_id: str,
        *,
        state: str,
        stopped_at: str,
        stop_reason: str | None = None,
    ) -> AutomationDaemonRun:
        """CAS an active daemon run to a terminal lifecycle state."""
