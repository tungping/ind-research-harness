"""Application boundary for MVP v0.2 automation-state mutations."""

from __future__ import annotations

from irh.contracts.automation import (
    AutomationIncident,
    AutomationMetrics,
    AutomationSchedule,
    FetchAttempt,
    FetchTask,
    IngestionBatch,
    NotificationEvent,
    ScheduledWindow,
    SourceCursor,
    SourceDefinition,
)
from irh.contracts.retrieval import RobotsSnapshot
from irh.contracts.source_replacement import SourceReplacementResult
from irh.infrastructure.artifacts.store import ArtifactRecord
from irh.ports.automation import AutomationConflictError, AutomationRepository


class AutomationStateService:
    """Validate automation contracts before delegating one atomic mutation.

    The service is the application-owned entry point for W1 state changes.
    Repository methods remain responsible for the transaction, database
    constraints, idempotency race, and workspace ownership checks; this layer
    keeps callers from bypassing contract validation or schedule version rules.
    """

    def __init__(self, repository: AutomationRepository) -> None:
        self.repository = repository

    def register_source(self, source: SourceDefinition) -> SourceDefinition:
        return self.repository.create_source(SourceDefinition.model_validate(source))

    def replace_source(
        self,
        old_id: str,
        new_source: SourceDefinition,
        *,
        expected_old_policy_hash: str | None = None,
    ) -> SourceReplacementResult:
        return self.repository.replace_source(
            old_id,
            SourceDefinition.model_validate(new_source),
            expected_old_policy_hash=expected_old_policy_hash,
        )

    def set_source_enabled(
        self, source_id: str, *, enabled: bool, expected_enabled: bool
    ) -> SourceDefinition:
        return self.repository.set_source_enabled(
            source_id, enabled=enabled, expected_enabled=expected_enabled
        )

    def register_artifact(self, record: ArtifactRecord) -> ArtifactRecord:
        return self.repository.register_artifact(record)

    def record_fetch_outcome(
        self,
        attempt: FetchAttempt,
        cursor: SourceCursor,
        artifact: ArtifactRecord | None,
    ) -> None:
        self.repository.record_fetch_outcome(
            FetchAttempt.model_validate(attempt),
            SourceCursor.model_validate(cursor),
            ArtifactRecord.model_validate(artifact) if artifact is not None else None,
        )

    def update_cursor(self, cursor: SourceCursor) -> SourceCursor:
        return self.repository.upsert_cursor(SourceCursor.model_validate(cursor))

    def get_robots_snapshot(self, source_id: str) -> RobotsSnapshot | None:
        return self.repository.get_robots_snapshot(source_id)

    def update_robots_snapshot(self, snapshot: RobotsSnapshot) -> RobotsSnapshot:
        return self.repository.upsert_robots_snapshot(RobotsSnapshot.model_validate(snapshot))

    def register_schedule(self, schedule: AutomationSchedule) -> AutomationSchedule:
        return self.repository.create_schedule(AutomationSchedule.model_validate(schedule))

    def update_schedule(
        self,
        schedule: AutomationSchedule,
        *,
        expected_version: int,
    ) -> AutomationSchedule:
        candidate = AutomationSchedule.model_validate(schedule)
        if candidate.version != expected_version + 1:
            raise AutomationConflictError(
                "Updated schedule version must be exactly expected_version + 1"
            )
        return self.repository.update_schedule(candidate, expected_version=expected_version)

    def ensure_window(self, window: ScheduledWindow) -> ScheduledWindow:
        return self.repository.create_window(ScheduledWindow.model_validate(window))

    def enqueue_fetch_task(self, task: FetchTask) -> FetchTask:
        return self.repository.create_fetch_task(FetchTask.model_validate(task))

    def record_fetch_attempt(self, attempt: FetchAttempt) -> FetchAttempt:
        return self.repository.create_fetch_attempt(FetchAttempt.model_validate(attempt))

    def record_ingestion_batch(self, batch: IngestionBatch) -> IngestionBatch:
        return self.repository.create_ingestion_batch(IngestionBatch.model_validate(batch))

    def record_incident(self, incident: AutomationIncident) -> AutomationIncident:
        return self.repository.create_incident(AutomationIncident.model_validate(incident))

    def enqueue_notification(self, event: NotificationEvent) -> NotificationEvent:
        return self.repository.create_notification(NotificationEvent.model_validate(event))

    def record_metrics(self, metrics: AutomationMetrics) -> AutomationMetrics:
        return self.repository.create_metrics(AutomationMetrics.model_validate(metrics))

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
        """Persist one recovery outcome through the same repository authority."""
        self.repository.record_recovery_outcome(
            FetchAttempt.model_validate(attempt),
            SourceCursor.model_validate(cursor),
            ArtifactRecord.model_validate(artifact) if artifact is not None else None,
            AutomationIncident.model_validate(incident) if incident is not None else None,
            NotificationEvent.model_validate(notification) if notification is not None else None,
            disable_source=disable_source,
            pause_task=pause_task,
            silence_window_seconds=silence_window_seconds,
        )
