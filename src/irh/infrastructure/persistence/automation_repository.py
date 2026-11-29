"""SQLAlchemy implementation of the MVP v0.2 automation repository port."""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from irh.application.workspace import load_workspace_config
from irh.contracts.automation import (
    AutomationDaemonRun,
    AutomationIncident,
    AutomationMetrics,
    AutomationSchedule,
    DaemonState,
    DeliveryState,
    FetchAttempt,
    FetchTask,
    FetchTaskState,
    IncidentDisposition,
    IngestionBatch,
    NotificationEvent,
    NotificationPayloadSummary,
    RecoveryStatus,
    ScheduledWindow,
    SourceCursor,
    SourceDefinition,
    SourceRequestBudgetDecision,
    SourceRequestBudgetStatus,
    WindowStatus,
)
from irh.contracts.retrieval import RobotsSnapshot
from irh.contracts.source_replacement import SourceReplacementResult, source_policy_hash
from irh.domain.common import IdFactory, WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactRecord
from irh.infrastructure.persistence.database import (
    create_sqlite_engine,
    get_current_revision,
    get_head_revision,
    get_session_factory,
)
from irh.infrastructure.persistence.models import (
    ArtifactModel,
    AutomationDaemonRunModel,
    AutomationIncidentModel,
    AutomationMetricsModel,
    AutomationScheduleModel,
    FetchAttemptModel,
    FetchTaskModel,
    IngestionBatchModel,
    NotificationEventModel,
    ScheduledWindowModel,
    SourceCursorModel,
    SourceDefinitionModel,
    SourceRequestBudgetModel,
    SourceRequestLeaseModel,
    SourceRobotsModel,
    WorkspaceMetaModel,
)
from irh.ports.automation import (
    AutomationConflictError,
    AutomationNotFoundError,
    AutomationRepository,
    AutomationRepositoryBusyError,
    AutomationRepositoryError,
    AutomationSchemaError,
)


def _json(value: Any) -> str:
    """Serialize an embedded contract value deterministically."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    )


def _json_default(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    raise TypeError(f"Unsupported JSON value: {type(value).__name__}")


def _dict(value: str) -> dict[str, Any]:
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise AutomationRepositoryError("stored JSON value is not an object")
    return parsed


def _list(value: str) -> list[str]:
    parsed = json.loads(value)
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise AutomationRepositoryError("stored JSON value is not a string list")
    return parsed


def _canonical_utc(value: str) -> str:
    """Normalize an aware timestamp for lexicographic SQLite comparisons."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("timestamp must be a valid ISO-8601 value") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include an explicit timezone offset")
    return parsed.astimezone(UTC).isoformat(timespec="seconds")


class SqlAlchemyAutomationRepository(AutomationRepository):
    """Persist automation contracts in the workspace's single SQLite database."""

    def __init__(self, workspace_path: Path, engine: Engine | None = None) -> None:
        self.workspace_path = workspace_path
        self._owns_engine = engine is None
        self.engine = engine or create_sqlite_engine(workspace_path / "state.sqlite3")
        self.session_factory = get_session_factory(self.engine)

        try:
            self.workspace_id = load_workspace_config(workspace_path).workspace_id
            current = get_current_revision(engine=self.engine)
            head = get_head_revision()
        except Exception as exc:
            self.close()
            raise AutomationSchemaError(f"Unable to inspect workspace schema: {exc}") from exc
        if current != head:
            self.close()
            raise AutomationSchemaError(
                f"Workspace schema must be upgraded before using automation state: "
                f"current={current!r}, head={head!r}"
            )

    def close(self) -> None:
        """Dispose an engine owned by this repository."""
        if self._owns_engine:
            self.engine.dispose()

    @contextmanager
    def _read_session(self) -> Iterator[Session]:
        with self.session_factory() as session:
            self._assert_workspace(session)
            yield session

    @contextmanager
    def _write_session(self) -> Iterator[Session]:
        with self.session_factory() as session:
            try:
                # Serialize SQLite writers before the workspace read.  A
                # deferred transaction can otherwise hold a shared read lock
                # and fail immediately while being upgraded to a writer.
                session.connection(execution_options={"irh_immediate_transaction": True})
                self._assert_workspace(session)
                yield session
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                raise AutomationConflictError(
                    f"Automation persistence constraint failed: {exc.orig}"
                ) from exc
            except OperationalError as exc:
                session.rollback()
                message = str(exc.orig).lower()
                if "locked" in message or "busy" in message:
                    raise AutomationRepositoryBusyError(
                        f"Automation persistence writer is busy: {exc.orig}"
                    ) from exc
                raise AutomationRepositoryError(
                    f"Automation persistence operation failed: {exc.orig}"
                ) from exc

    def _assert_workspace(self, session: Session) -> None:
        meta = session.get(WorkspaceMetaModel, self.workspace_id)
        if meta is None:
            raise AutomationSchemaError(
                f"Workspace metadata for '{self.workspace_id}' is missing from state database"
            )

    @staticmethod
    def _source_from_row(row: SourceDefinitionModel) -> SourceDefinition:
        return SourceDefinition.model_validate(
            {
                "source_id": row.source_id,
                "source_type": row.source_type,
                "seed_url": row.seed_url,
                "allowed_hosts": _list(row.allowed_hosts),
                "timezone": row.timezone,
                "schedule": row.schedule,
                "robots_policy": row.robots_policy,
                "max_response_bytes": row.max_response_bytes,
                "redirect_policy": row.redirect_policy,
                "retention_policy": row.retention_policy,
                "enabled": row.enabled,
                "policy_version": row.policy_version,
                "allow_loopback_http_for_tests": row.allow_loopback_http_for_tests,
                "max_concurrent_requests": row.max_concurrent_requests,
                "minimum_request_interval_seconds": row.minimum_request_interval_seconds,
                "daily_request_limit": row.daily_request_limit,
            }
        )

    @staticmethod
    def _cursor_from_row(row: SourceCursorModel) -> SourceCursor:
        return SourceCursor.model_validate(
            {
                "source_id": row.source_id,
                "etag": row.etag,
                "last_modified": row.last_modified,
                "last_success_at": row.last_success_at,
                "last_attempt_at": row.last_attempt_at,
                "last_content_hash": row.last_content_hash,
                "next_eligible_at": row.next_eligible_at,
                "consecutive_failures": row.consecutive_failures,
                "breaker_state": row.breaker_state,
                "breaker_open_until": row.breaker_open_until,
                "breaker_probe_until": row.breaker_probe_until,
            }
        )

    @staticmethod
    def _robots_from_row(row: SourceRobotsModel) -> RobotsSnapshot:
        return RobotsSnapshot.model_validate(
            {
                "source_id": row.source_id,
                "artifact_hash": row.artifact_hash,
                "fetched_at": row.fetched_at,
                "etag": row.etag,
                "last_modified": row.last_modified,
                "allowed": row.allowed,
                "crawl_delay_seconds": row.crawl_delay_seconds,
                "request_rate_requests": row.request_rate_requests,
                "request_rate_seconds": row.request_rate_seconds,
                "parser_version": row.parser_version,
            }
        )

    @staticmethod
    def _schedule_from_row(row: AutomationScheduleModel) -> AutomationSchedule:
        return AutomationSchedule.model_validate(
            {
                "schedule_id": row.schedule_id,
                "topic_id": row.topic_id,
                "trigger_rule": row.trigger_rule,
                "timezone": row.timezone,
                "coalesce_policy": row.coalesce_policy,
                "misfire_grace_seconds": row.misfire_grace_seconds,
                "mode": row.mode,
                "status": row.status,
                "version": row.version,
            }
        )

    @staticmethod
    def _window_from_row(row: ScheduledWindowModel) -> ScheduledWindow:
        return ScheduledWindow.model_validate(
            {
                "window_id": row.window_id,
                "schedule_id": row.schedule_id,
                "scheduled_for_utc": row.scheduled_for_utc,
                "started_at": row.started_at,
                "ended_at": row.ended_at,
                "trigger_source": row.trigger_source,
                "status": row.status,
                "coverage": _dict(row.coverage),
                "idempotency_key": row.idempotency_key,
                "policy_version": row.policy_version,
            }
        )

    @staticmethod
    def _task_from_row(row: FetchTaskModel) -> FetchTask:
        return FetchTask.model_validate(
            {
                "task_id": row.task_id,
                "source_id": row.source_id,
                "window_id": row.window_id,
                "url": row.url,
                "canonical_url": row.canonical_url,
                "state": row.state,
                "lease_owner": row.lease_owner,
                "lease_until": row.lease_until,
                "lease_version": row.lease_version,
                "attempt_count": row.attempt_count,
                "priority": row.priority,
            }
        )

    @staticmethod
    def _attempt_from_row(row: FetchAttemptModel) -> FetchAttempt:
        return FetchAttempt.model_validate(
            {
                "attempt_id": row.attempt_id,
                "task_id": row.task_id,
                "attempt_no": row.attempt_no,
                "started_at": row.started_at,
                "finished_at": row.finished_at,
                "result_class": row.result_class,
                "http_summary": _dict(row.http_summary),
                "artifact_hash": row.artifact_hash,
                "retry_at": row.retry_at,
                "permission_or_cost_status": row.permission_or_cost_status,
                "error_code": row.error_code,
            }
        )

    @staticmethod
    def _batch_from_row(row: IngestionBatchModel) -> IngestionBatch:
        return IngestionBatch.model_validate(
            {
                "batch_id": row.batch_id,
                "window_id": row.window_id,
                "candidate_count": row.candidate_count,
                "exact_duplicate_count": row.exact_duplicate_count,
                "near_duplicate_group_count": row.near_duplicate_group_count,
                "success_count": row.success_count,
                "partial_count": row.partial_count,
                "failed_count": row.failed_count,
                "downstream_state": row.downstream_state,
            }
        )

    @staticmethod
    def _incident_from_row(row: AutomationIncidentModel) -> AutomationIncident:
        return AutomationIncident.model_validate(
            {
                "incident_id": row.incident_id,
                "taxonomy": row.taxonomy,
                "scope": row.scope,
                "source_id": row.source_id,
                "window_id": row.window_id,
                "disposition": row.disposition,
                "related_attempt_ids": _list(row.related_attempt_ids),
                "recovery_status": row.recovery_status,
                "opened_at": row.opened_at,
                "resolved_at": row.resolved_at,
                "acknowledged_at": row.acknowledged_at,
                "acknowledged_by": row.acknowledged_by,
                "occurrence_count": row.occurrence_count,
                "last_seen_at": row.last_seen_at,
                "aggregation_key": row.aggregation_key,
            }
        )

    @staticmethod
    def _notification_from_row(row: NotificationEventModel) -> NotificationEvent:
        return NotificationEvent.model_validate(
            {
                "event_id": row.event_id,
                "event_type": row.event_type,
                "severity": row.severity,
                "idempotency_key": row.idempotency_key,
                "payload_summary": _dict(row.payload_summary),
                "channel": row.channel,
                "delivery_state": row.delivery_state,
                "acknowledged_at": row.acknowledged_at,
                "attempt_count": row.attempt_count,
                "last_attempt_at": row.last_attempt_at,
                "next_attempt_at": row.next_attempt_at,
                "last_error_code": row.last_error_code,
            }
        )

    @staticmethod
    def _metrics_from_row(row: AutomationMetricsModel) -> AutomationMetrics:
        return AutomationMetrics.model_validate(
            {
                "metric_id": row.metric_id,
                "window_or_range": row.window_or_range,
                "window_denominator": row.window_denominator,
                "automatic_start_count": row.automatic_start_count,
                "manual_start_count": row.manual_start_count,
                "source_coverage": _dict(row.source_coverage),
                "duplicate_suppression": _dict(row.duplicate_suppression),
                "latency": _dict(row.latency),
                "retry": _dict(row.retry),
                "recovery": _dict(row.recovery),
                "omissions": _dict(row.omissions),
            }
        )

    @staticmethod
    def _daemon_from_row(row: AutomationDaemonRunModel) -> AutomationDaemonRun:
        return AutomationDaemonRun.model_validate(
            {
                "daemon_id": row.daemon_id,
                "owner": row.owner,
                "state": row.state,
                "started_at": row.started_at,
                "stopped_at": row.stopped_at,
                "last_heartbeat_at": row.last_heartbeat_at,
                "stop_reason": row.stop_reason,
            }
        )

    def create_source(self, source: SourceDefinition) -> SourceDefinition:
        source = SourceDefinition.model_validate(source)
        with self._write_session() as session:
            if session.get(SourceDefinitionModel, source.source_id) is not None:
                raise AutomationConflictError(f"Source '{source.source_id}' already exists")
            session.add(
                SourceDefinitionModel(
                    source_id=source.source_id,
                    source_type=source.source_type.value,
                    seed_url=source.seed_url,
                    allowed_hosts=_json(source.allowed_hosts),
                    timezone=source.timezone,
                    schedule=source.schedule,
                    robots_policy=source.robots_policy.value,
                    max_response_bytes=source.max_response_bytes,
                    redirect_policy=source.redirect_policy.value,
                    retention_policy=source.retention_policy,
                    enabled=source.enabled,
                    policy_version=source.policy_version,
                    allow_loopback_http_for_tests=source.allow_loopback_http_for_tests,
                    max_concurrent_requests=source.max_concurrent_requests,
                    minimum_request_interval_seconds=source.minimum_request_interval_seconds,
                    daily_request_limit=source.daily_request_limit,
                )
            )
            session.flush()
        return source

    def replace_source(
        self,
        old_id: str,
        new_source: SourceDefinition,
        *,
        expected_old_policy_hash: str | None = None,
    ) -> SourceReplacementResult:
        """Check and mutate in one existing transaction; never transfer history."""
        new_source = SourceDefinition.model_validate(new_source)
        if new_source.source_id == old_id:
            raise AutomationConflictError("Replacement requires a new source_id")
        context = self._read_session if expected_old_policy_hash is None else self._write_session
        with context() as session:
            old_row = session.get(SourceDefinitionModel, old_id)
            if old_row is None:
                raise AutomationNotFoundError(f"Source '{old_id}' does not exist")
            if session.get(SourceDefinitionModel, new_source.source_id) is not None:
                raise AutomationConflictError(f"Source '{new_source.source_id}' already exists")
            old_source = self._source_from_row(old_row)
            old_hash = source_policy_hash(old_source)
            if expected_old_policy_hash is not None and expected_old_policy_hash != old_hash:
                raise AutomationConflictError("Old source policy hash changed; preview again")
            blockers: list[str] = []
            for daemon_row in session.scalars(
                select(AutomationDaemonRunModel).where(
                    AutomationDaemonRunModel.state.in_(["starting", "running", "stopping"])
                )
            ):
                blockers.append(f"daemon:{daemon_row.daemon_id}:{daemon_row.state}")
            for window_row in session.scalars(
                select(ScheduledWindowModel).where(
                    ScheduledWindowModel.status == WindowStatus.RUNNING.value
                )
            ):
                blockers.append(f"window:{window_row.window_id}:running")
            for task_row in session.scalars(
                select(FetchTaskModel).where(
                    (FetchTaskModel.state == FetchTaskState.LEASED.value)
                    | (
                        (FetchTaskModel.source_id == old_id)
                        & FetchTaskModel.state.in_(["queued", "deferred"])
                    )
                )
            ):
                blockers.append(f"task:{task_row.task_id}:{task_row.state}")
            for lease_row in session.scalars(
                select(SourceRequestLeaseModel).where(
                    SourceRequestLeaseModel.source_id == old_id,
                    SourceRequestLeaseModel.state == "active",
                )
            ):
                blockers.append(f"source_lease:{lease_row.reservation_id}:active")
            budget = session.get(SourceRequestBudgetModel, old_id)
            if budget is not None and budget.active_count:
                blockers.append(f"source_budget:{old_id}:active_count={budget.active_count}")
            before = sorted(
                session.scalars(
                    select(SourceDefinitionModel.source_id).where(
                        SourceDefinitionModel.enabled.is_(True)
                    )
                ).all()
            )
            after = sorted(
                [s for s in before if s != old_id]
                + ([new_source.source_id] if new_source.enabled else [])
            )
            result = SourceReplacementResult(
                status="preview",
                workspace_id=self.workspace_id,
                old_source=old_source,
                new_source=new_source,
                expected_old_policy_hash=old_hash,
                new_policy_hash=source_policy_hash(new_source),
                enabled_before=before,
                enabled_after=after,
                schedules=[
                    self._schedule_from_row(row)
                    for row in session.scalars(
                        select(AutomationScheduleModel).order_by(
                            AutomationScheduleModel.schedule_id
                        )
                    )
                ],
                blockers=sorted(blockers),
            )
            if expected_old_policy_hash is not None:
                if blockers:
                    raise AutomationRepositoryBusyError(
                        "Replacement BLOCKED: " + ", ".join(blockers)
                    )
                fields = new_source.model_dump(mode="json")
                fields["allowed_hosts"] = _json(new_source.allowed_hosts)
                session.add(SourceDefinitionModel(**fields))
                session.flush()
                old_row.enabled = False
                session.flush()
                result.old_source_after = self._source_from_row(old_row)
                result.old_policy_hash_after = source_policy_hash(result.old_source_after)
                result.status = "applied"
            return result

    @staticmethod
    def _source_budget_day(source: SourceDefinition, now: str) -> str:
        timestamp = datetime.fromisoformat(_canonical_utc(now))
        return timestamp.astimezone(ZoneInfo(source.timezone)).date().isoformat()

    @staticmethod
    def _next_local_day(source: SourceDefinition, now: str) -> str:
        timestamp = datetime.fromisoformat(_canonical_utc(now))
        local = timestamp.astimezone(ZoneInfo(source.timezone))
        next_local = datetime.combine(
            local.date() + timedelta(days=1), datetime.min.time(), tzinfo=local.tzinfo
        )
        return next_local.astimezone(UTC).isoformat(timespec="seconds")

    @staticmethod
    def _max_timestamp(*values: str | None) -> str | None:
        parsed = [datetime.fromisoformat(value) for value in values if value is not None]
        return max(parsed).isoformat(timespec="seconds") if parsed else None

    def reserve_source_request(
        self,
        source_id: str,
        *,
        now: str,
        lease_seconds: int = 300,
        not_before: str | None = None,
    ) -> SourceRequestBudgetDecision:
        """Atomically reserve one source request before opening an HTTP port."""
        if lease_seconds < 1:
            raise ValueError("source request lease must be positive")
        now = _canonical_utc(now)
        not_before = _canonical_utc(not_before) if not_before is not None else None
        timestamp = datetime.fromisoformat(now)
        lease_until = (timestamp + timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")
        with self._write_session() as session:
            source_row = session.get(SourceDefinitionModel, source_id)
            if source_row is None:
                raise AutomationNotFoundError(f"Source '{source_id}' does not exist")
            source = self._source_from_row(source_row)
            budget_day = self._source_budget_day(source, now)
            budget = session.get(SourceRequestBudgetModel, source_id)
            if budget is None:
                budget = SourceRequestBudgetModel(
                    source_id=source_id,
                    budget_day=budget_day,
                    request_count=0,
                    active_count=0,
                    next_eligible_at=None,
                    updated_at=now,
                )
                session.add(budget)
                session.flush()
            elif budget.budget_day != budget_day:
                previous_next = budget.next_eligible_at
                budget.budget_day = budget_day
                budget.request_count = 0
                budget.next_eligible_at = (
                    previous_next
                    if previous_next is not None
                    and datetime.fromisoformat(previous_next) > timestamp
                    else None
                )

            session.execute(
                update(SourceRequestLeaseModel)
                .where(
                    SourceRequestLeaseModel.source_id == source_id,
                    SourceRequestLeaseModel.state == "active",
                    SourceRequestLeaseModel.lease_until <= now,
                )
                .values(state="expired", released_at=now)
            )
            active_leases = session.scalars(
                select(SourceRequestLeaseModel).where(
                    SourceRequestLeaseModel.source_id == source_id,
                    SourceRequestLeaseModel.state == "active",
                )
            ).all()
            budget.active_count = len(active_leases)
            budget.updated_at = now
            current_next = self._max_timestamp(budget.next_eligible_at, not_before)
            if current_next is not None and datetime.fromisoformat(current_next) > timestamp:
                return SourceRequestBudgetDecision(
                    source_id=source_id,
                    reserved=False,
                    reason="minimum_interval",
                    budget_day=budget_day,
                    request_count=budget.request_count,
                    active_count=budget.active_count,
                    daily_request_limit=source.daily_request_limit,
                    max_concurrent_requests=source.max_concurrent_requests,
                    next_eligible_at=current_next,
                )
            if budget.request_count >= source.daily_request_limit:
                return SourceRequestBudgetDecision(
                    source_id=source_id,
                    reserved=False,
                    reason="daily_request_limit",
                    budget_day=budget_day,
                    request_count=budget.request_count,
                    active_count=budget.active_count,
                    daily_request_limit=source.daily_request_limit,
                    max_concurrent_requests=source.max_concurrent_requests,
                    next_eligible_at=self._next_local_day(source, now),
                )
            if budget.active_count >= source.max_concurrent_requests:
                active_until = min(
                    (datetime.fromisoformat(lease.lease_until) for lease in active_leases),
                    default=timestamp + timedelta(seconds=lease_seconds),
                )
                return SourceRequestBudgetDecision(
                    source_id=source_id,
                    reserved=False,
                    reason="concurrency_limit",
                    budget_day=budget_day,
                    request_count=budget.request_count,
                    active_count=budget.active_count,
                    daily_request_limit=source.daily_request_limit,
                    max_concurrent_requests=source.max_concurrent_requests,
                    next_eligible_at=active_until.isoformat(timespec="seconds"),
                )

            reservation_id = IdFactory.make_id(
                WorkspaceMode.FIXTURE,
                seed=f"source-request:{source_id}:{budget_day}:{budget.request_count + 1}",
            )
            budget.request_count += 1
            budget.active_count += 1
            source_next = (
                timestamp + timedelta(seconds=source.minimum_request_interval_seconds)
                if source.minimum_request_interval_seconds > 0
                else None
            )
            budget.next_eligible_at = (
                source_next.isoformat(timespec="seconds") if source_next else None
            )
            budget.updated_at = now
            session.add(
                SourceRequestLeaseModel(
                    reservation_id=reservation_id,
                    source_id=source_id,
                    budget_day=budget_day,
                    acquired_at=now,
                    lease_until=lease_until,
                    state="active",
                    released_at=None,
                )
            )
            session.flush()
            return SourceRequestBudgetDecision(
                source_id=source_id,
                reserved=True,
                reason=None,
                budget_day=budget_day,
                request_count=budget.request_count,
                active_count=budget.active_count,
                daily_request_limit=source.daily_request_limit,
                max_concurrent_requests=source.max_concurrent_requests,
                next_eligible_at=budget.next_eligible_at,
                reservation_id=reservation_id,
                lease_until=lease_until,
            )

    def release_source_request(
        self,
        reservation_id: str,
        *,
        now: str,
        next_eligible_at: str | None = None,
    ) -> SourceRequestBudgetStatus:
        """Release one reservation while retaining its consumed request count."""
        now = _canonical_utc(now)
        next_eligible_at = (
            _canonical_utc(next_eligible_at) if next_eligible_at is not None else None
        )
        with self._write_session() as session:
            lease = session.get(SourceRequestLeaseModel, reservation_id)
            if lease is None:
                raise AutomationNotFoundError(
                    f"Source request reservation '{reservation_id}' does not exist"
                )
            source_row = session.get(SourceDefinitionModel, lease.source_id)
            if source_row is None:  # pragma: no cover - protected by FK
                raise AutomationNotFoundError(f"Source '{lease.source_id}' does not exist")
            source = self._source_from_row(source_row)
            budget = session.get(SourceRequestBudgetModel, lease.source_id)
            if budget is None:  # pragma: no cover - reservation requires a budget row
                raise AutomationRepositoryError(
                    f"Source request budget for '{lease.source_id}' is missing"
                )
            if lease.state == "active":
                lease.state = "released"
                lease.released_at = now
                budget.active_count = max(0, budget.active_count - 1)
            existing_next = budget.next_eligible_at
            budget.next_eligible_at = self._max_timestamp(existing_next, next_eligible_at)
            budget.updated_at = now
            session.flush()
            return SourceRequestBudgetStatus(
                source_id=source.source_id,
                budget_day=budget.budget_day,
                request_count=budget.request_count,
                active_count=budget.active_count,
                daily_request_limit=source.daily_request_limit,
                max_concurrent_requests=source.max_concurrent_requests,
                next_eligible_at=budget.next_eligible_at,
                updated_at=budget.updated_at,
            )

    def set_source_request_next_eligible(
        self,
        source_id: str,
        *,
        now: str,
        next_eligible_at: str,
    ) -> SourceRequestBudgetStatus:
        """Persist a stricter interval learned after a response is parsed."""
        now = _canonical_utc(now)
        next_eligible_at = _canonical_utc(next_eligible_at)
        with self._write_session() as session:
            source_row = session.get(SourceDefinitionModel, source_id)
            if source_row is None:
                raise AutomationNotFoundError(f"Source '{source_id}' does not exist")
            source = self._source_from_row(source_row)
            budget_day = self._source_budget_day(source, now)
            budget = session.get(SourceRequestBudgetModel, source_id)
            if budget is None or budget.budget_day != budget_day:
                if budget is None:
                    budget = SourceRequestBudgetModel(
                        source_id=source_id,
                        budget_day=budget_day,
                        request_count=0,
                        active_count=0,
                        next_eligible_at=None,
                        updated_at=now,
                    )
                    session.add(budget)
                else:
                    previous_next = budget.next_eligible_at
                    budget.budget_day = budget_day
                    budget.request_count = 0
                    budget.next_eligible_at = (
                        previous_next
                        if previous_next is not None
                        and datetime.fromisoformat(previous_next) > datetime.fromisoformat(now)
                        else None
                    )
            budget.next_eligible_at = self._max_timestamp(budget.next_eligible_at, next_eligible_at)
            budget.active_count = len(
                session.scalars(
                    select(SourceRequestLeaseModel).where(
                        SourceRequestLeaseModel.source_id == source_id,
                        SourceRequestLeaseModel.state == "active",
                        SourceRequestLeaseModel.lease_until > now,
                    )
                ).all()
            )
            budget.updated_at = now
            session.flush()
            return SourceRequestBudgetStatus(
                source_id=source_id,
                budget_day=budget.budget_day,
                request_count=budget.request_count,
                active_count=budget.active_count,
                daily_request_limit=source.daily_request_limit,
                max_concurrent_requests=source.max_concurrent_requests,
                next_eligible_at=budget.next_eligible_at,
                updated_at=budget.updated_at,
            )

    def get_source_request_budget(self, source_id: str, *, now: str) -> SourceRequestBudgetStatus:
        """Read the persisted source budget without allocating a request."""
        now = _canonical_utc(now)
        with self._read_session() as session:
            source_row = session.get(SourceDefinitionModel, source_id)
            if source_row is None:
                raise AutomationNotFoundError(f"Source '{source_id}' does not exist")
            source = self._source_from_row(source_row)
            budget_day = self._source_budget_day(source, now)
            budget = session.get(SourceRequestBudgetModel, source_id)
            active_count = len(
                session.scalars(
                    select(SourceRequestLeaseModel).where(
                        SourceRequestLeaseModel.source_id == source_id,
                        SourceRequestLeaseModel.state == "active",
                        SourceRequestLeaseModel.lease_until > now,
                    )
                ).all()
            )
            if budget is None:
                return SourceRequestBudgetStatus(
                    source_id=source_id,
                    budget_day=budget_day,
                    request_count=0,
                    active_count=active_count,
                    daily_request_limit=source.daily_request_limit,
                    max_concurrent_requests=source.max_concurrent_requests,
                    next_eligible_at=None,
                    updated_at=now,
                )
            if budget.budget_day != budget_day:
                next_eligible_at = (
                    budget.next_eligible_at
                    if budget.next_eligible_at is not None
                    and datetime.fromisoformat(budget.next_eligible_at)
                    > datetime.fromisoformat(now)
                    else None
                )
                return SourceRequestBudgetStatus(
                    source_id=source_id,
                    budget_day=budget_day,
                    request_count=0,
                    active_count=active_count,
                    daily_request_limit=source.daily_request_limit,
                    max_concurrent_requests=source.max_concurrent_requests,
                    next_eligible_at=next_eligible_at,
                    updated_at=budget.updated_at,
                )
            return SourceRequestBudgetStatus(
                source_id=source_id,
                budget_day=budget_day,
                request_count=budget.request_count,
                active_count=active_count,
                daily_request_limit=source.daily_request_limit,
                max_concurrent_requests=source.max_concurrent_requests,
                next_eligible_at=budget.next_eligible_at,
                updated_at=budget.updated_at,
            )

    def list_source_request_budgets(self, *, now: str) -> list[SourceRequestBudgetStatus]:
        return [
            self.get_source_request_budget(source.source_id, now=now)
            for source in self.list_sources()
        ]

    def get_source(self, source_id: str) -> SourceDefinition | None:
        with self._read_session() as session:
            row = session.get(SourceDefinitionModel, source_id)
            return self._source_from_row(row) if row is not None else None

    def list_sources(self, *, enabled_only: bool = False) -> list[SourceDefinition]:
        with self._read_session() as session:
            stmt = select(SourceDefinitionModel).order_by(SourceDefinitionModel.source_id)
            if enabled_only:
                stmt = stmt.where(SourceDefinitionModel.enabled.is_(True))
            return [self._source_from_row(row) for row in session.scalars(stmt).all()]

    def set_source_enabled(
        self, source_id: str, *, enabled: bool, expected_enabled: bool
    ) -> SourceDefinition:
        with self._write_session() as session:
            result = session.execute(
                update(SourceDefinitionModel)
                .where(
                    SourceDefinitionModel.source_id == source_id,
                    SourceDefinitionModel.enabled == expected_enabled,
                )
                .values(enabled=enabled)
                .returning(SourceDefinitionModel.source_id)
            )
            if result.scalar_one_or_none() is None:
                if session.get(SourceDefinitionModel, source_id) is None:
                    raise AutomationNotFoundError(f"Source '{source_id}' does not exist")
                raise AutomationConflictError(
                    f"Source '{source_id}' enabled-state CAS failed at {expected_enabled}"
                )
            row = session.get(SourceDefinitionModel, source_id)
            if row is None:  # pragma: no cover - protected by the returning row
                raise AutomationRepositoryError(f"Source '{source_id}' disappeared after update")
            session.flush()
            return self._source_from_row(row)

    def register_artifact(self, record: ArtifactRecord) -> ArtifactRecord:
        record = ArtifactRecord.model_validate(record)
        with self._write_session() as session:
            existing = session.get(ArtifactModel, record.sha256)
            if existing is None:
                session.add(
                    ArtifactModel(
                        sha256=record.sha256,
                        relative_path=record.relative_path,
                        byte_size=record.byte_size,
                        media_type=record.media_type,
                        synthetic=record.synthetic,
                        created_at=record.created_at,
                    )
                )
                session.flush()
            elif (
                existing.relative_path != record.relative_path
                or existing.byte_size != record.byte_size
                or existing.media_type != record.media_type
            ):
                raise AutomationConflictError(
                    f"Artifact '{record.sha256}' is already registered with different metadata"
                )
        return record

    def _record_fetch_outcome_in_session(
        self,
        session: Session,
        attempt: FetchAttempt,
        cursor: SourceCursor,
        artifact: ArtifactRecord | None,
    ) -> None:
        if session.get(FetchTaskModel, attempt.task_id) is None:
            raise AutomationNotFoundError(f"Fetch task '{attempt.task_id}' does not exist")
        if session.get(SourceDefinitionModel, cursor.source_id) is None:
            raise AutomationNotFoundError(f"Source '{cursor.source_id}' does not exist")
        task = session.get(FetchTaskModel, attempt.task_id)
        if task is not None and task.source_id != cursor.source_id:
            raise AutomationConflictError(
                f"Fetch attempt '{attempt.attempt_id}' source does not match its task"
            )

        if artifact is not None:
            existing_artifact = session.get(ArtifactModel, artifact.sha256)
            if existing_artifact is None:
                session.add(
                    ArtifactModel(
                        sha256=artifact.sha256,
                        relative_path=artifact.relative_path,
                        byte_size=artifact.byte_size,
                        media_type=artifact.media_type,
                        synthetic=artifact.synthetic,
                        created_at=artifact.created_at,
                    )
                )
            elif (
                existing_artifact.relative_path != artifact.relative_path
                or existing_artifact.byte_size != artifact.byte_size
                or existing_artifact.media_type != artifact.media_type
            ):
                raise AutomationConflictError(
                    f"Artifact '{artifact.sha256}' is already registered with different metadata"
                )

        session.add(
            FetchAttemptModel(
                attempt_id=attempt.attempt_id,
                task_id=attempt.task_id,
                attempt_no=attempt.attempt_no,
                started_at=attempt.started_at,
                finished_at=attempt.finished_at,
                result_class=attempt.result_class.value,
                http_summary=_json(attempt.http_summary),
                artifact_hash=attempt.artifact_hash,
                retry_at=attempt.retry_at,
                permission_or_cost_status=attempt.permission_or_cost_status,
                error_code=attempt.error_code,
            )
        )

        row = session.get(SourceCursorModel, cursor.source_id)
        values = cursor.model_dump(mode="json")
        if row is None:
            row = SourceCursorModel(source_id=cursor.source_id)
            session.add(row)
        for field_name in (
            "etag",
            "last_modified",
            "last_success_at",
            "last_attempt_at",
            "last_content_hash",
            "next_eligible_at",
            "consecutive_failures",
            "breaker_state",
            "breaker_open_until",
            "breaker_probe_until",
        ):
            value = values[field_name]
            if hasattr(value, "value"):
                value = value.value
            setattr(row, field_name, value)

    @staticmethod
    def _incident_seen_at(row: AutomationIncidentModel) -> str:
        return row.last_seen_at or row.opened_at

    def _find_recent_incident_in_session(
        self,
        session: Session,
        incident: AutomationIncident,
        *,
        silence_window_seconds: int,
    ) -> AutomationIncidentModel | None:
        """Find one active aggregate without making a second state authority."""
        if silence_window_seconds < 0 or not incident.aggregation_key:
            return None
        candidates = session.scalars(
            select(AutomationIncidentModel)
            .where(
                AutomationIncidentModel.aggregation_key == incident.aggregation_key,
                AutomationIncidentModel.taxonomy == incident.taxonomy,
                AutomationIncidentModel.scope == incident.scope,
                AutomationIncidentModel.source_id == incident.source_id,
                AutomationIncidentModel.recovery_status.in_(("open", "unresolved")),
            )
            .order_by(
                AutomationIncidentModel.last_seen_at.desc(),
                AutomationIncidentModel.opened_at.desc(),
                AutomationIncidentModel.incident_id,
            )
        ).all()
        current = datetime.fromisoformat(incident.last_seen_at or incident.opened_at)
        for candidate in candidates:
            seen = datetime.fromisoformat(self._incident_seen_at(candidate))
            delta = (current - seen).total_seconds()
            if 0 <= delta <= silence_window_seconds:
                return candidate
        return None

    def _add_incident_in_session(
        self,
        session: Session,
        incident: AutomationIncident,
        *,
        silence_window_seconds: int = 0,
        aggregate: bool = False,
    ) -> AutomationIncident:
        if incident.source_id and session.get(SourceDefinitionModel, incident.source_id) is None:
            raise AutomationNotFoundError(f"Source '{incident.source_id}' does not exist")
        if incident.window_id and session.get(ScheduledWindowModel, incident.window_id) is None:
            raise AutomationNotFoundError(f"Scheduled window '{incident.window_id}' does not exist")
        existing = session.get(AutomationIncidentModel, incident.incident_id)
        if existing is not None:
            if aggregate and incident.aggregation_key == existing.aggregation_key:
                prior_attempts = _list(existing.related_attempt_ids)
                related_attempts = list(prior_attempts)
                for attempt_id in incident.related_attempt_ids:
                    if attempt_id not in related_attempts:
                        related_attempts.append(attempt_id)
                # The incident identity is also an idempotency key.  A
                # repeated write of the same occurrence must not inflate the
                # count; channel retries pass their monotonically increasing
                # attempt number as occurrence_count and therefore still
                # advance the aggregate exactly once per attempt.
                existing.occurrence_count = max(
                    existing.occurrence_count,
                    incident.occurrence_count,
                )
                existing.last_seen_at = max(
                    self._incident_seen_at(existing),
                    incident.last_seen_at or incident.opened_at,
                )
                existing.disposition = incident.disposition.value
                existing.recovery_status = incident.recovery_status.value
                existing.resolved_at = incident.resolved_at
                existing.related_attempt_ids = _json(related_attempts)
                session.flush()
                return self._incident_from_row(existing)
            if self._incident_from_row(existing) != incident:
                raise AutomationConflictError(
                    f"Incident '{incident.incident_id}' already exists with a different payload"
                )
            return incident
        aggregate_row = (
            self._find_recent_incident_in_session(
                session,
                incident,
                silence_window_seconds=silence_window_seconds,
            )
            if aggregate
            else None
        )
        if aggregate_row is not None:
            prior_attempts = _list(aggregate_row.related_attempt_ids)
            related_attempts = list(prior_attempts)
            for attempt_id in incident.related_attempt_ids:
                if attempt_id not in related_attempts:
                    related_attempts.append(attempt_id)
            last_seen_at = max(
                self._incident_seen_at(aggregate_row), incident.last_seen_at or incident.opened_at
            )
            occurrence_count = aggregate_row.occurrence_count + incident.occurrence_count
            aggregate_row.occurrence_count = occurrence_count
            aggregate_row.last_seen_at = last_seen_at
            aggregate_row.disposition = incident.disposition.value
            aggregate_row.recovery_status = incident.recovery_status.value
            aggregate_row.resolved_at = incident.resolved_at
            aggregate_row.related_attempt_ids = _json(related_attempts)
            session.flush()
            return self._incident_from_row(aggregate_row)
        session.add(
            AutomationIncidentModel(
                incident_id=incident.incident_id,
                taxonomy=incident.taxonomy,
                scope=incident.scope,
                source_id=incident.source_id,
                window_id=incident.window_id,
                disposition=incident.disposition.value,
                related_attempt_ids=_json(incident.related_attempt_ids),
                recovery_status=incident.recovery_status.value,
                opened_at=incident.opened_at,
                resolved_at=incident.resolved_at,
                acknowledged_at=incident.acknowledged_at,
                acknowledged_by=incident.acknowledged_by,
                occurrence_count=incident.occurrence_count,
                last_seen_at=incident.last_seen_at,
                aggregation_key=incident.aggregation_key,
            )
        )
        session.flush()
        return incident

    @staticmethod
    def _notification_aggregation_key(event: NotificationEvent) -> str | None:
        return event.payload_summary.aggregation_key

    def _find_notification_by_aggregation_in_session(
        self,
        session: Session,
        event: NotificationEvent,
        *,
        silence_window_seconds: int,
    ) -> NotificationEventModel | None:
        aggregation_key = self._notification_aggregation_key(event)
        if not aggregation_key or silence_window_seconds < 0:
            return None
        incoming_seen = event.payload_summary.last_seen_at or event.payload_summary.first_seen_at
        if incoming_seen is None:
            return None
        incoming_datetime = datetime.fromisoformat(incoming_seen)
        rows = session.scalars(
            select(NotificationEventModel)
            .where(
                NotificationEventModel.event_type == event.event_type,
                NotificationEventModel.channel == event.channel,
            )
            .order_by(NotificationEventModel.event_id)
        ).all()
        for row in rows:
            try:
                payload = _dict(row.payload_summary)
            except (json.JSONDecodeError, AutomationRepositoryError):
                continue
            if payload.get("aggregation_key") != aggregation_key:
                continue
            stored_seen = payload.get("last_seen_at") or payload.get("first_seen_at")
            if not isinstance(stored_seen, str):
                continue
            try:
                delta = (incoming_datetime - datetime.fromisoformat(stored_seen)).total_seconds()
            except ValueError:
                continue
            if 0 <= delta <= silence_window_seconds:
                return row
        return None

    def _add_or_merge_notification_in_session(
        self,
        session: Session,
        event: NotificationEvent,
        *,
        silence_window_seconds: int = 300,
    ) -> NotificationEvent:
        existing = self._find_notification_by_aggregation_in_session(
            session,
            event,
            silence_window_seconds=silence_window_seconds,
        )
        if existing is None:
            self._add_notification_in_session(session, event)
            return event
        stored = self._notification_from_row(existing)
        if stored.delivery_state in {DeliveryState.SENT, DeliveryState.ACKNOWLEDGED}:
            # A sent/acknowledged event is an immutable external contract.  A
            # later incident still aggregates in ``automation_incidents`` but
            # must not rewrite the body represented by this event ID.
            return stored
        if stored.last_error_code == "unknown_acceptance":
            # The body may already have reached an external endpoint.  Keep
            # the terminal unknown boundary immutable for the same reason.
            return stored
        incoming_summary = event.payload_summary
        stored_summary = stored.payload_summary
        merged_summary = stored_summary.model_copy(
            update={
                "source_id": incoming_summary.source_id or stored_summary.source_id,
                "window_id": incoming_summary.window_id or stored_summary.window_id,
                "incident_id": stored_summary.incident_id or incoming_summary.incident_id,
                "aggregation_key": incoming_summary.aggregation_key
                or stored_summary.aggregation_key,
                "reason_code": incoming_summary.reason_code or stored_summary.reason_code,
                "count": max(stored_summary.count or 0, incoming_summary.count or 0),
                "first_seen_at": min(
                    value
                    for value in (
                        stored_summary.first_seen_at,
                        incoming_summary.first_seen_at,
                    )
                    if value is not None
                )
                if stored_summary.first_seen_at or incoming_summary.first_seen_at
                else None,
                "last_seen_at": max(
                    value
                    for value in (
                        stored_summary.last_seen_at,
                        incoming_summary.last_seen_at,
                    )
                    if value is not None
                )
                if stored_summary.last_seen_at or incoming_summary.last_seen_at
                else None,
            }
        )
        candidate = stored.model_copy(update={"payload_summary": merged_summary})
        existing.payload_summary = _json(merged_summary)
        session.flush()
        return candidate

    def _add_notification_in_session(self, session: Session, event: NotificationEvent) -> None:
        existing_by_id = session.get(NotificationEventModel, event.event_id)
        existing_by_key = session.scalars(
            select(NotificationEventModel).where(
                NotificationEventModel.idempotency_key == event.idempotency_key
            )
        ).first()
        existing = existing_by_id or existing_by_key
        if existing is not None:
            if self._notification_from_row(existing) != event:
                raise AutomationConflictError(
                    "Notification idempotency key or event ID already exists with a different payload"
                )
            return
        session.add(
            NotificationEventModel(
                event_id=event.event_id,
                event_type=event.event_type,
                severity=event.severity.value,
                idempotency_key=event.idempotency_key,
                payload_summary=_json(event.payload_summary),
                channel=event.channel,
                delivery_state=event.delivery_state.value,
                acknowledged_at=event.acknowledged_at,
                attempt_count=event.attempt_count,
                last_attempt_at=event.last_attempt_at,
                next_attempt_at=event.next_attempt_at,
                last_error_code=event.last_error_code,
            )
        )

    def record_fetch_outcome(
        self,
        attempt: FetchAttempt,
        cursor: SourceCursor,
        artifact: ArtifactRecord | None,
    ) -> None:
        """Atomically persist the durable records produced by one probe."""
        attempt = FetchAttempt.model_validate(attempt)
        cursor = SourceCursor.model_validate(cursor)
        artifact = ArtifactRecord.model_validate(artifact) if artifact is not None else None
        with self._write_session() as session:
            self._record_fetch_outcome_in_session(session, attempt, cursor, artifact)
            session.flush()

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
        """Persist outcome, recovery records and optional pause atomically."""
        attempt = FetchAttempt.model_validate(attempt)
        cursor = SourceCursor.model_validate(cursor)
        artifact = ArtifactRecord.model_validate(artifact) if artifact is not None else None
        incident = AutomationIncident.model_validate(incident) if incident is not None else None
        notification = NotificationEvent.model_validate(notification) if notification else None
        if notification is not None and incident is None:
            raise ValueError("notification requires a related incident")
        with self._write_session() as session:
            self._record_fetch_outcome_in_session(session, attempt, cursor, artifact)
            persisted_incident = incident
            if incident is not None:
                persisted_incident = self._add_incident_in_session(
                    session,
                    incident,
                    silence_window_seconds=silence_window_seconds,
                    aggregate=True,
                )
            if notification is not None:
                if persisted_incident is None:  # pragma: no cover - checked above
                    raise AutomationRepositoryError("recovery notification has no incident")
                summary = notification.payload_summary.model_copy(
                    update={
                        "incident_id": persisted_incident.incident_id,
                        "aggregation_key": persisted_incident.aggregation_key,
                        "count": persisted_incident.occurrence_count,
                        "first_seen_at": persisted_incident.opened_at,
                        "last_seen_at": persisted_incident.last_seen_at
                        or persisted_incident.opened_at,
                    }
                )
                aggregate_notification = notification.model_copy(
                    update={"payload_summary": summary}
                )
                self._add_or_merge_notification_in_session(
                    session,
                    aggregate_notification,
                    silence_window_seconds=silence_window_seconds,
                )
            if disable_source:
                session.execute(
                    update(SourceDefinitionModel)
                    .where(SourceDefinitionModel.source_id == cursor.source_id)
                    .values(enabled=False)
                )
            if pause_task:
                session.execute(
                    update(FetchTaskModel)
                    .where(FetchTaskModel.task_id == attempt.task_id)
                    .values(
                        state=FetchTaskState.PAUSED.value,
                        lease_owner=None,
                        lease_until=None,
                    )
                )
            session.flush()

    def get_cursor(self, source_id: str) -> SourceCursor | None:
        with self._read_session() as session:
            row = session.get(SourceCursorModel, source_id)
            return self._cursor_from_row(row) if row is not None else None

    def upsert_cursor(self, cursor: SourceCursor) -> SourceCursor:
        cursor = SourceCursor.model_validate(cursor)
        values = cursor.model_dump(mode="json")
        with self._write_session() as session:
            if session.get(SourceDefinitionModel, cursor.source_id) is None:
                raise AutomationNotFoundError(f"Source '{cursor.source_id}' does not exist")
            row = session.get(SourceCursorModel, cursor.source_id)
            if row is None:
                row = SourceCursorModel(source_id=cursor.source_id)
                session.add(row)
            for field_name in (
                "etag",
                "last_modified",
                "last_success_at",
                "last_attempt_at",
                "last_content_hash",
                "next_eligible_at",
                "consecutive_failures",
                "breaker_state",
                "breaker_open_until",
                "breaker_probe_until",
            ):
                value = values[field_name]
                if hasattr(value, "value"):
                    value = value.value
                setattr(row, field_name, value)
            session.flush()
        return cursor

    def claim_breaker_probe(
        self, source_id: str, *, now: str, probe_lease_seconds: int
    ) -> SourceCursor | None:
        """Claim exactly one expired breaker window for a half-open probe."""
        if probe_lease_seconds < 1:
            raise ValueError("breaker probe lease must be positive")
        now = _canonical_utc(now)
        probe_until = (
            datetime.fromisoformat(now) + timedelta(seconds=probe_lease_seconds)
        ).isoformat(timespec="seconds")
        with self._write_session() as session:
            if session.get(SourceDefinitionModel, source_id) is None:
                raise AutomationNotFoundError(f"Source '{source_id}' does not exist")
            changed = session.execute(
                update(SourceCursorModel)
                .where(
                    SourceCursorModel.source_id == source_id,
                    SourceCursorModel.breaker_state == "open",
                    SourceCursorModel.breaker_open_until.is_not(None),
                    SourceCursorModel.breaker_open_until <= now,
                )
                .values(
                    breaker_state="half_open",
                    breaker_open_until=None,
                    breaker_probe_until=probe_until,
                    last_attempt_at=now,
                )
                .returning(SourceCursorModel.source_id)
            )
            if changed.scalar_one_or_none() is None:
                return None
            row = session.get(SourceCursorModel, source_id)
            if row is None:  # pragma: no cover - protected by returning row
                raise AutomationRepositoryError(f"Source cursor '{source_id}' disappeared")
            return self._cursor_from_row(row)

    def recover_stale_breakers(self, *, now: str, reopen_seconds: int = 300) -> int:
        """Turn abandoned half-open probes back into an explicit open pause."""
        if reopen_seconds < 1:
            raise ValueError("breaker reopen duration must be positive")
        now = _canonical_utc(now)
        reopen_until = (datetime.fromisoformat(now) + timedelta(seconds=reopen_seconds)).isoformat(
            timespec="seconds"
        )
        with self._write_session() as session:
            changed = session.execute(
                update(SourceCursorModel)
                .where(
                    SourceCursorModel.breaker_state == "half_open",
                    SourceCursorModel.breaker_probe_until.is_not(None),
                    SourceCursorModel.breaker_probe_until <= now,
                )
                .values(
                    breaker_state="open",
                    breaker_open_until=reopen_until,
                    breaker_probe_until=None,
                    next_eligible_at=reopen_until,
                )
                .returning(SourceCursorModel.source_id)
            )
            return len(changed.scalars().all())

    def get_robots_snapshot(self, source_id: str) -> RobotsSnapshot | None:
        with self._read_session() as session:
            row = session.get(SourceRobotsModel, source_id)
            return self._robots_from_row(row) if row is not None else None

    def upsert_robots_snapshot(self, snapshot: RobotsSnapshot) -> RobotsSnapshot:
        snapshot = RobotsSnapshot.model_validate(snapshot)
        with self._write_session() as session:
            if session.get(SourceDefinitionModel, snapshot.source_id) is None:
                raise AutomationNotFoundError(f"Source '{snapshot.source_id}' does not exist")
            if session.get(ArtifactModel, snapshot.artifact_hash) is None:
                raise AutomationNotFoundError(
                    f"Artifact '{snapshot.artifact_hash}' is not registered"
                )
            row = session.get(SourceRobotsModel, snapshot.source_id)
            if row is None:
                row = SourceRobotsModel(source_id=snapshot.source_id)
                session.add(row)
            values = snapshot.model_dump(mode="json")
            for field_name, value in values.items():
                setattr(row, field_name, value)
            session.flush()
        return snapshot

    def create_schedule(self, schedule: AutomationSchedule) -> AutomationSchedule:
        schedule = AutomationSchedule.model_validate(schedule)
        with self._write_session() as session:
            session.add(
                AutomationScheduleModel(
                    schedule_id=schedule.schedule_id,
                    topic_id=schedule.topic_id,
                    trigger_rule=schedule.trigger_rule,
                    timezone=schedule.timezone,
                    coalesce_policy=schedule.coalesce_policy.value,
                    misfire_grace_seconds=schedule.misfire_grace_seconds,
                    mode=schedule.mode.value,
                    status=schedule.status.value,
                    version=schedule.version,
                )
            )
            session.flush()
        return schedule

    def get_schedule(self, schedule_id: str) -> AutomationSchedule | None:
        with self._read_session() as session:
            row = session.get(AutomationScheduleModel, schedule_id)
            return self._schedule_from_row(row) if row is not None else None

    def list_schedules(self, *, active_only: bool = False) -> list[AutomationSchedule]:
        with self._read_session() as session:
            stmt = select(AutomationScheduleModel).order_by(AutomationScheduleModel.schedule_id)
            if active_only:
                stmt = stmt.where(AutomationScheduleModel.status == "active")
            return [self._schedule_from_row(row) for row in session.scalars(stmt).all()]

    def update_schedule(
        self,
        schedule: AutomationSchedule,
        *,
        expected_version: int,
    ) -> AutomationSchedule:
        schedule = AutomationSchedule.model_validate(schedule)
        if schedule.version != expected_version + 1:
            raise AutomationConflictError(
                "Updated schedule version must be exactly expected_version + 1"
            )
        with self._write_session() as session:
            result = session.execute(
                update(AutomationScheduleModel)
                .where(
                    AutomationScheduleModel.schedule_id == schedule.schedule_id,
                    AutomationScheduleModel.version == expected_version,
                )
                .values(
                    topic_id=schedule.topic_id,
                    trigger_rule=schedule.trigger_rule,
                    timezone=schedule.timezone,
                    coalesce_policy=schedule.coalesce_policy.value,
                    misfire_grace_seconds=schedule.misfire_grace_seconds,
                    mode=schedule.mode.value,
                    status=schedule.status.value,
                    version=schedule.version,
                )
                .returning(AutomationScheduleModel.schedule_id)
            )
            if len(result.scalars().all()) != 1:
                raise AutomationConflictError(
                    f"Schedule '{schedule.schedule_id}' version CAS failed at {expected_version}"
                )
            session.flush()
        return schedule

    def create_window(self, window: ScheduledWindow) -> ScheduledWindow:
        window = ScheduledWindow.model_validate(window)
        with self._write_session() as session:
            result = session.execute(
                sqlite_insert(ScheduledWindowModel)
                .values(
                    window_id=window.window_id,
                    schedule_id=window.schedule_id,
                    scheduled_for_utc=window.scheduled_for_utc,
                    started_at=window.started_at,
                    ended_at=window.ended_at,
                    trigger_source=window.trigger_source.value,
                    status=window.status.value,
                    coverage=_json(window.coverage),
                    idempotency_key=window.idempotency_key,
                    policy_version=window.policy_version,
                )
                .on_conflict_do_nothing()
                .returning(ScheduledWindowModel.window_id)
            )
            if result.scalar_one_or_none() is not None:
                session.flush()
                return window

            existing_identity = session.scalars(
                select(ScheduledWindowModel).where(
                    ScheduledWindowModel.schedule_id == window.schedule_id,
                    ScheduledWindowModel.scheduled_for_utc == window.scheduled_for_utc,
                    ScheduledWindowModel.policy_version == window.policy_version,
                )
            ).first()
            existing_idempotency = session.scalars(
                select(ScheduledWindowModel).where(
                    ScheduledWindowModel.idempotency_key == window.idempotency_key
                )
            ).first()
            if existing_identity is not None:
                stored_window = self._window_from_row(existing_identity)
                if existing_identity.idempotency_key != window.idempotency_key:
                    raise AutomationConflictError(
                        "Scheduled window identity already exists with a different idempotency key"
                    )
                if stored_window == window:
                    return stored_window
                raise AutomationConflictError(
                    "Scheduled window idempotency key already exists with a different payload"
                )
            if existing_idempotency is not None:
                stored_window = self._window_from_row(existing_idempotency)
                if stored_window == window:
                    return stored_window
                raise AutomationConflictError(
                    "Scheduled window idempotency key already exists with a different identity "
                    "or payload"
                )
            raise AutomationConflictError(
                "Scheduled window insert was rejected without an identifiable conflict"
            )

    def get_window(self, window_id: str) -> ScheduledWindow | None:
        with self._read_session() as session:
            row = session.get(ScheduledWindowModel, window_id)
            return self._window_from_row(row) if row is not None else None

    def create_fetch_task(self, task: FetchTask) -> FetchTask:
        task = FetchTask.model_validate(task)
        with self._write_session() as session:
            session.add(
                FetchTaskModel(
                    task_id=task.task_id,
                    source_id=task.source_id,
                    window_id=task.window_id,
                    url=task.url,
                    canonical_url=task.canonical_url,
                    state=task.state.value,
                    lease_owner=task.lease_owner,
                    lease_until=task.lease_until,
                    lease_version=task.lease_version,
                    attempt_count=task.attempt_count,
                    priority=task.priority,
                )
            )
            session.flush()
        return task

    def get_fetch_task(self, task_id: str) -> FetchTask | None:
        with self._read_session() as session:
            row = session.get(FetchTaskModel, task_id)
            return self._task_from_row(row) if row is not None else None

    def list_windows(self, *, schedule_id: str | None = None) -> list[ScheduledWindow]:
        with self._read_session() as session:
            stmt = select(ScheduledWindowModel).order_by(
                ScheduledWindowModel.scheduled_for_utc,
                ScheduledWindowModel.window_id,
            )
            if schedule_id is not None:
                stmt = stmt.where(ScheduledWindowModel.schedule_id == schedule_id)
            return [self._window_from_row(row) for row in session.scalars(stmt).all()]

    def list_fetch_tasks(
        self,
        *,
        window_id: str | None = None,
        states: set[str] | None = None,
    ) -> list[FetchTask]:
        with self._read_session() as session:
            stmt = select(FetchTaskModel).order_by(
                FetchTaskModel.priority.desc(), FetchTaskModel.task_id
            )
            if window_id is not None:
                stmt = stmt.where(FetchTaskModel.window_id == window_id)
            if states:
                stmt = stmt.where(FetchTaskModel.state.in_(sorted(states)))
            return [self._task_from_row(row) for row in session.scalars(stmt).all()]

    @staticmethod
    def _window_identity_matches(stored: ScheduledWindow, candidate: ScheduledWindow) -> bool:
        return (
            stored.schedule_id == candidate.schedule_id
            and stored.scheduled_for_utc == candidate.scheduled_for_utc
            and stored.policy_version == candidate.policy_version
            and stored.idempotency_key == candidate.idempotency_key
        )

    @staticmethod
    def _task_identity_matches(stored: FetchTask, candidate: FetchTask) -> bool:
        return (
            stored.task_id == candidate.task_id
            and stored.source_id == candidate.source_id
            and stored.window_id == candidate.window_id
            and stored.url == candidate.url
            and stored.canonical_url == candidate.canonical_url
            and stored.priority == candidate.priority
        )

    def ensure_window_with_tasks(
        self, window: ScheduledWindow, tasks: Sequence[FetchTask]
    ) -> tuple[ScheduledWindow, list[FetchTask], bool]:
        """Atomically create a window and its initial queue tasks.

        The operation is intentionally separate from ``create_window``: a tick
        may be retried after a process interruption, and a previously created
        window must be allowed to fill in only its missing initial tasks while
        leaving mutable task state (lease/completion) untouched.
        """
        window = ScheduledWindow.model_validate(window)
        task_list = [FetchTask.model_validate(task) for task in tasks]
        if any(task.window_id != window.window_id for task in task_list):
            raise AutomationConflictError("All queue tasks must belong to the scheduled window")
        if len({task.task_id for task in task_list}) != len(task_list):
            raise AutomationConflictError("Initial queue tasks must have unique task IDs")
        if len({task.source_id for task in task_list}) != len(task_list):
            raise AutomationConflictError(
                "A scheduled window may contain at most one initial task per source"
            )

        with self._write_session() as session:
            if session.get(AutomationScheduleModel, window.schedule_id) is None:
                raise AutomationNotFoundError(f"Schedule '{window.schedule_id}' does not exist")
            for task in task_list:
                if session.get(SourceDefinitionModel, task.source_id) is None:
                    raise AutomationNotFoundError(f"Source '{task.source_id}' does not exist")

            result = session.execute(
                sqlite_insert(ScheduledWindowModel)
                .values(
                    window_id=window.window_id,
                    schedule_id=window.schedule_id,
                    scheduled_for_utc=window.scheduled_for_utc,
                    started_at=window.started_at,
                    ended_at=window.ended_at,
                    trigger_source=window.trigger_source.value,
                    status=window.status.value,
                    coverage=_json(window.coverage),
                    idempotency_key=window.idempotency_key,
                    policy_version=window.policy_version,
                )
                .on_conflict_do_nothing()
                .returning(ScheduledWindowModel.window_id)
            )
            created = result.scalar_one_or_none() is not None

            if created:
                stored_window = window
                session.flush()
            else:
                by_id = session.get(ScheduledWindowModel, window.window_id)
                by_identity = session.scalars(
                    select(ScheduledWindowModel).where(
                        ScheduledWindowModel.schedule_id == window.schedule_id,
                        ScheduledWindowModel.scheduled_for_utc == window.scheduled_for_utc,
                        ScheduledWindowModel.policy_version == window.policy_version,
                    )
                ).first()
                by_key = session.scalars(
                    select(ScheduledWindowModel).where(
                        ScheduledWindowModel.idempotency_key == window.idempotency_key
                    )
                ).first()
                existing = by_id or by_identity or by_key
                if existing is None:  # pragma: no cover - immediate transaction protects this
                    raise AutomationConflictError(
                        "Scheduled window insert was rejected without an identifiable conflict"
                    )
                stored_window = self._window_from_row(existing)
                if not self._window_identity_matches(stored_window, window):
                    raise AutomationConflictError(
                        "Scheduled window identity already exists with a different payload"
                    )

            stored_tasks: list[FetchTask] = []
            for task in task_list:
                existing_task = session.get(FetchTaskModel, task.task_id)
                if existing_task is None:
                    session.add(
                        FetchTaskModel(
                            task_id=task.task_id,
                            source_id=task.source_id,
                            window_id=task.window_id,
                            url=task.url,
                            canonical_url=task.canonical_url,
                            state=task.state.value,
                            lease_owner=task.lease_owner,
                            lease_until=task.lease_until,
                            lease_version=task.lease_version,
                            attempt_count=task.attempt_count,
                            priority=task.priority,
                        )
                    )
                    session.flush()
                    stored_tasks.append(task)
                    continue

                stored_task = self._task_from_row(existing_task)
                if not self._task_identity_matches(stored_task, task):
                    raise AutomationConflictError(
                        f"Fetch task '{task.task_id}' already exists with a different identity"
                    )
                stored_tasks.append(stored_task)

            return stored_window, stored_tasks, created

    def start_window(
        self, window_id: str, *, started_at: str, expected_status: str = "planned"
    ) -> ScheduledWindow:
        started_at = _canonical_utc(started_at)
        with self._write_session() as session:
            row = session.get(ScheduledWindowModel, window_id)
            if row is None:
                raise AutomationNotFoundError(f"Scheduled window '{window_id}' does not exist")
            stored = self._window_from_row(row)
            if stored.status.value != expected_status:
                if stored.status is WindowStatus.RUNNING and stored.started_at == started_at:
                    return stored
                raise AutomationConflictError(
                    f"Scheduled window '{window_id}' status CAS failed at {expected_status}"
                )
            session.execute(
                update(ScheduledWindowModel)
                .where(
                    ScheduledWindowModel.window_id == window_id,
                    ScheduledWindowModel.status == expected_status,
                )
                .values(status="running", started_at=started_at)
            )
            session.flush()
            updated = session.get(ScheduledWindowModel, window_id)
            if updated is None:  # pragma: no cover - protected by the row above
                raise AutomationRepositoryError(f"Scheduled window '{window_id}' disappeared")
            return self._window_from_row(updated)

    def update_window_coverage(
        self,
        window_id: str,
        *,
        coverage: dict[str, int],
        expected_status: str = "running",
    ) -> ScheduledWindow:
        """Persist a full durable-task coverage snapshot without finishing a window."""
        with self._write_session() as session:
            row = session.get(ScheduledWindowModel, window_id)
            if row is None:
                raise AutomationNotFoundError(f"Scheduled window '{window_id}' does not exist")
            stored = self._window_from_row(row)
            if stored.status.value != expected_status:
                if stored.coverage == coverage:
                    return stored
                raise AutomationConflictError(
                    f"Scheduled window '{window_id}' coverage CAS failed at {expected_status}"
                )
            session.execute(
                update(ScheduledWindowModel)
                .where(
                    ScheduledWindowModel.window_id == window_id,
                    ScheduledWindowModel.status == expected_status,
                )
                .values(coverage=_json(coverage))
            )
            session.flush()
            updated = session.get(ScheduledWindowModel, window_id)
            if updated is None:  # pragma: no cover - protected by the row above
                raise AutomationRepositoryError(f"Scheduled window '{window_id}' disappeared")
            return self._window_from_row(updated)

    def finish_window(
        self,
        window_id: str,
        *,
        status: str,
        ended_at: str,
        coverage: dict[str, int],
        expected_status: str = "running",
    ) -> ScheduledWindow:
        try:
            terminal_status = WindowStatus(status)
        except ValueError as exc:
            raise ValueError("Window finish status must be completed, partial, or failed") from exc
        if terminal_status not in {
            WindowStatus.COMPLETED,
            WindowStatus.PARTIAL,
            WindowStatus.FAILED,
        }:
            raise ValueError("Window finish status must be completed, partial, or failed")
        ended_at = _canonical_utc(ended_at)
        with self._write_session() as session:
            row = session.get(ScheduledWindowModel, window_id)
            if row is None:
                raise AutomationNotFoundError(f"Scheduled window '{window_id}' does not exist")
            stored = self._window_from_row(row)
            candidate = stored.model_copy(
                update={"status": terminal_status, "ended_at": ended_at, "coverage": coverage}
            )
            if stored.status.value != expected_status:
                if (
                    stored.status is terminal_status
                    and stored.ended_at == ended_at
                    and stored.coverage == candidate.coverage
                ):
                    return stored
                raise AutomationConflictError(
                    f"Scheduled window '{window_id}' status CAS failed at {expected_status}"
                )
            session.execute(
                update(ScheduledWindowModel)
                .where(
                    ScheduledWindowModel.window_id == window_id,
                    ScheduledWindowModel.status == expected_status,
                )
                .values(
                    status=terminal_status.value,
                    ended_at=ended_at,
                    coverage=_json(candidate.coverage),
                )
            )
            session.flush()
            updated = session.get(ScheduledWindowModel, window_id)
            if updated is None:  # pragma: no cover - protected by the row above
                raise AutomationRepositoryError(f"Scheduled window '{window_id}' disappeared")
            return self._window_from_row(updated)

    def _mark_task_retry_exhausted_in_session(
        self, session: Session, row: FetchTaskModel, *, now: str
    ) -> None:
        """Terminalize one over-budget task and create one durable incident."""
        row.state = FetchTaskState.FAILED.value
        row.lease_owner = None
        row.lease_until = None
        incident = AutomationIncident(
            incident_id=IdFactory.make_id(
                WorkspaceMode.FIXTURE,
                seed=f"w5-task-retry-exhausted:{row.task_id}",
            ),
            taxonomy="retry_exhausted",
            scope="task",
            source_id=row.source_id,
            window_id=row.window_id,
            disposition=IncidentDisposition.ESCALATE,
            related_attempt_ids=[],
            recovery_status=RecoveryStatus.UNRESOLVED,
            opened_at=now,
            occurrence_count=1,
            last_seen_at=now,
            aggregation_key=f"task:{row.task_id}:retry_exhausted",
        )
        self._add_incident_in_session(
            session,
            incident,
            silence_window_seconds=300,
            aggregate=True,
        )

    def reclaim_expired_leases(self, *, now: str, max_attempts: int = 3) -> int:
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        now = _canonical_utc(now)
        with self._write_session() as session:
            rows = session.scalars(
                select(FetchTaskModel).where(
                    FetchTaskModel.state == FetchTaskState.LEASED.value,
                    FetchTaskModel.lease_until.is_not(None),
                    FetchTaskModel.lease_until <= now,
                )
            ).all()
            changed = 0
            for row in rows:
                if row.attempt_count >= max_attempts:
                    self._mark_task_retry_exhausted_in_session(session, row, now=now)
                else:
                    row.state = FetchTaskState.QUEUED.value
                    row.lease_owner = None
                    row.lease_until = None
                changed += 1
            session.flush()
            return changed

    def claim_fetch_tasks(
        self,
        *,
        owner: str,
        now: str,
        lease_seconds: int,
        limit: int,
        max_attempts: int = 3,
    ) -> list[FetchTask]:
        if not owner.strip():
            raise ValueError("lease owner must not be empty")
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        if limit < 1:
            raise ValueError("claim limit must be positive")
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        now = _canonical_utc(now)
        lease_until = (datetime.fromisoformat(now) + timedelta(seconds=lease_seconds)).isoformat(
            timespec="seconds"
        )
        with self._write_session() as session:
            expired_rows = session.scalars(
                select(FetchTaskModel).where(
                    FetchTaskModel.state == FetchTaskState.LEASED.value,
                    FetchTaskModel.lease_until.is_not(None),
                    FetchTaskModel.lease_until <= now,
                )
            ).all()
            for row in expired_rows:
                if row.attempt_count >= max_attempts:
                    self._mark_task_retry_exhausted_in_session(session, row, now=now)
                else:
                    row.state = FetchTaskState.QUEUED.value
                    row.lease_owner = None
                    row.lease_until = None
            queued_over_budget = session.scalars(
                select(FetchTaskModel).where(
                    FetchTaskModel.state == FetchTaskState.QUEUED.value,
                    FetchTaskModel.attempt_count >= max_attempts,
                )
            ).all()
            for row in queued_over_budget:
                self._mark_task_retry_exhausted_in_session(session, row, now=now)
            rows = session.scalars(
                select(FetchTaskModel)
                .where(
                    FetchTaskModel.state == FetchTaskState.QUEUED.value,
                    FetchTaskModel.attempt_count < max_attempts,
                )
                .order_by(FetchTaskModel.priority.desc(), FetchTaskModel.task_id)
                .limit(limit)
            ).all()
            claimed: list[FetchTask] = []
            for row in rows:
                row.state = FetchTaskState.LEASED.value
                row.lease_owner = owner
                row.lease_until = lease_until
                row.lease_version += 1
                row.attempt_count += 1
                session.flush()
                claimed.append(self._task_from_row(row))
            return claimed

    def renew_fetch_task(
        self,
        task_id: str,
        *,
        owner: str,
        lease_version: int,
        now: str,
        lease_until: str,
    ) -> FetchTask:
        now = _canonical_utc(now)
        lease_until = _canonical_utc(lease_until)
        with self._write_session() as session:
            row = session.get(FetchTaskModel, task_id)
            if row is None:
                raise AutomationNotFoundError(f"Fetch task '{task_id}' does not exist")
            result = session.execute(
                update(FetchTaskModel)
                .where(
                    FetchTaskModel.task_id == task_id,
                    FetchTaskModel.state == FetchTaskState.LEASED.value,
                    FetchTaskModel.lease_owner == owner,
                    FetchTaskModel.lease_version == lease_version,
                    FetchTaskModel.lease_until.is_not(None),
                    FetchTaskModel.lease_until > now,
                    FetchTaskModel.lease_until < lease_until,
                )
                .values(lease_until=lease_until)
                .returning(FetchTaskModel.task_id)
            )
            if result.scalar_one_or_none() is None:
                raise AutomationConflictError(
                    f"Fetch task '{task_id}' lease CAS failed for owner/version"
                )
            updated = session.get(FetchTaskModel, task_id)
            if updated is None:  # pragma: no cover - protected by the returning row
                raise AutomationRepositoryError(f"Fetch task '{task_id}' disappeared")
            return self._task_from_row(updated)

    def complete_fetch_task(
        self,
        task_id: str,
        *,
        owner: str,
        lease_version: int,
        now: str,
        state: str = "completed",
    ) -> FetchTask:
        try:
            terminal_state = FetchTaskState(state)
        except ValueError as exc:
            raise ValueError(f"Unknown fetch task completion state '{state}'") from exc
        if terminal_state not in {
            FetchTaskState.COMPLETED,
            FetchTaskState.DEFERRED,
            FetchTaskState.FAILED,
            FetchTaskState.PAUSED,
        }:
            raise ValueError(
                "Fetch task completion state must be completed, deferred, failed, or paused"
            )
        now = _canonical_utc(now)
        with self._write_session() as session:
            row = session.get(FetchTaskModel, task_id)
            if row is None:
                raise AutomationNotFoundError(f"Fetch task '{task_id}' does not exist")
            result = session.execute(
                update(FetchTaskModel)
                .where(
                    FetchTaskModel.task_id == task_id,
                    FetchTaskModel.state == FetchTaskState.LEASED.value,
                    FetchTaskModel.lease_owner == owner,
                    FetchTaskModel.lease_version == lease_version,
                    FetchTaskModel.lease_until.is_not(None),
                    FetchTaskModel.lease_until > now,
                )
                .values(
                    state=terminal_state.value,
                    lease_owner=None,
                    lease_until=None,
                )
                .returning(FetchTaskModel.task_id)
            )
            if result.scalar_one_or_none() is None:
                raise AutomationConflictError(
                    f"Fetch task '{task_id}' completion CAS failed for owner/version"
                )
            updated = session.get(FetchTaskModel, task_id)
            if updated is None:  # pragma: no cover - protected by the returning row
                raise AutomationRepositoryError(f"Fetch task '{task_id}' disappeared")
            return self._task_from_row(updated)

    def release_fetch_tasks(self, *, owner: str) -> int:
        if not owner.strip():
            raise ValueError("lease owner must not be empty")
        with self._write_session() as session:
            result = session.execute(
                update(FetchTaskModel)
                .where(
                    FetchTaskModel.state == FetchTaskState.LEASED.value,
                    FetchTaskModel.lease_owner == owner,
                )
                .values(
                    state=FetchTaskState.QUEUED.value,
                    lease_owner=None,
                    lease_until=None,
                )
                .returning(FetchTaskModel.task_id)
            )
            return len(result.scalars().all())

    def automation_status(self, *, now: str) -> dict[str, object]:
        now = _canonical_utc(now)
        with self._read_session() as session:
            schedules = session.scalars(select(AutomationScheduleModel)).all()
            windows = session.scalars(select(ScheduledWindowModel)).all()
            tasks = session.scalars(select(FetchTaskModel)).all()
            cursors = session.scalars(select(SourceCursorModel)).all()
            incidents = session.scalars(select(AutomationIncidentModel)).all()
            notifications = session.scalars(select(NotificationEventModel)).all()
            daemon_runs = session.scalars(select(AutomationDaemonRunModel)).all()
            metrics = session.scalars(select(AutomationMetricsModel)).all()
            source_budgets = self.list_source_request_budgets(now=now)
            schedule_status: dict[str, int] = {}
            window_status: dict[str, int] = {}
            task_state: dict[str, int] = {}
            breaker_state: dict[str, int] = {}
            incident_status: dict[str, int] = {}
            notification_state: dict[str, int] = {}
            daemon_state: dict[str, int] = {}
            owners: set[str] = set()
            for schedule in schedules:
                schedule_status[schedule.status] = schedule_status.get(schedule.status, 0) + 1
            for window in windows:
                window_status[window.status] = window_status.get(window.status, 0) + 1
            for task in tasks:
                task_state[task.state] = task_state.get(task.state, 0) + 1
                if task.state == FetchTaskState.LEASED.value and task.lease_owner:
                    owners.add(task.lease_owner)
            for cursor in cursors:
                breaker_state[cursor.breaker_state] = breaker_state.get(cursor.breaker_state, 0) + 1
            for incident in incidents:
                incident_status[incident.recovery_status] = (
                    incident_status.get(incident.recovery_status, 0) + 1
                )
            for notification in notifications:
                notification_state[notification.delivery_state] = (
                    notification_state.get(notification.delivery_state, 0) + 1
                )
            for daemon_run in daemon_runs:
                daemon_state[daemon_run.state] = daemon_state.get(daemon_run.state, 0) + 1
            expired_leases = sum(
                task.state == FetchTaskState.LEASED.value
                and task.lease_until is not None
                and task.lease_until <= now
                for task in tasks
            )
            return {
                "as_of": now,
                "schedules": {
                    "total": len(schedules),
                    "by_status": dict(sorted(schedule_status.items())),
                },
                "windows": {
                    "total": len(windows),
                    "by_status": dict(sorted(window_status.items())),
                },
                "queue": {
                    "total": len(tasks),
                    "by_state": dict(sorted(task_state.items())),
                    "active_owners": sorted(owners),
                    "expired_leases": expired_leases,
                },
                "breakers": {
                    "total": len(cursors),
                    "by_state": dict(sorted(breaker_state.items())),
                },
                "incidents": {
                    "total": len(incidents),
                    "by_status": dict(sorted(incident_status.items())),
                    "unacknowledged": sum(
                        incident.acknowledged_at is None for incident in incidents
                    ),
                },
                "outbox": {
                    "total": len(notifications),
                    "by_state": dict(sorted(notification_state.items())),
                },
                "metrics": {
                    "total": len(metrics),
                    "windows": sorted(metric.window_or_range for metric in metrics),
                },
                "source_budgets": {
                    "total": len(source_budgets),
                    "items": [budget.model_dump(mode="json") for budget in source_budgets],
                },
                "daemons": {
                    "total": len(daemon_runs),
                    "by_state": dict(sorted(daemon_state.items())),
                    "active_owners": sorted(
                        {
                            daemon_run.owner
                            for daemon_run in daemon_runs
                            if daemon_run.state in {"starting", "running"}
                        }
                    ),
                },
            }

    def create_fetch_attempt(self, attempt: FetchAttempt) -> FetchAttempt:
        attempt = FetchAttempt.model_validate(attempt)
        with self._write_session() as session:
            if session.get(FetchTaskModel, attempt.task_id) is None:
                raise AutomationNotFoundError(f"Fetch task '{attempt.task_id}' does not exist")
            session.add(
                FetchAttemptModel(
                    attempt_id=attempt.attempt_id,
                    task_id=attempt.task_id,
                    attempt_no=attempt.attempt_no,
                    started_at=attempt.started_at,
                    finished_at=attempt.finished_at,
                    result_class=attempt.result_class.value,
                    http_summary=_json(attempt.http_summary),
                    artifact_hash=attempt.artifact_hash,
                    retry_at=attempt.retry_at,
                    permission_or_cost_status=attempt.permission_or_cost_status,
                    error_code=attempt.error_code,
                )
            )
            session.flush()
        return attempt

    def get_fetch_attempt(self, attempt_id: str) -> FetchAttempt | None:
        with self._read_session() as session:
            row = session.get(FetchAttemptModel, attempt_id)
            return self._attempt_from_row(row) if row is not None else None

    def list_fetch_attempts(self, task_id: str) -> list[FetchAttempt]:
        with self._read_session() as session:
            rows = session.scalars(
                select(FetchAttemptModel)
                .where(FetchAttemptModel.task_id == task_id)
                .order_by(FetchAttemptModel.attempt_no, FetchAttemptModel.attempt_id)
            ).all()
            return [self._attempt_from_row(row) for row in rows]

    def create_ingestion_batch(self, batch: IngestionBatch) -> IngestionBatch:
        batch = IngestionBatch.model_validate(batch)
        with self._write_session() as session:
            if session.get(ScheduledWindowModel, batch.window_id) is None:
                raise AutomationNotFoundError(
                    f"Scheduled window '{batch.window_id}' does not exist"
                )
            session.add(
                IngestionBatchModel(
                    batch_id=batch.batch_id,
                    window_id=batch.window_id,
                    candidate_count=batch.candidate_count,
                    exact_duplicate_count=batch.exact_duplicate_count,
                    near_duplicate_group_count=batch.near_duplicate_group_count,
                    success_count=batch.success_count,
                    partial_count=batch.partial_count,
                    failed_count=batch.failed_count,
                    downstream_state=batch.downstream_state,
                )
            )
            session.flush()
        return batch

    def get_ingestion_batch(self, batch_id: str) -> IngestionBatch | None:
        with self._read_session() as session:
            row = session.get(IngestionBatchModel, batch_id)
            return self._batch_from_row(row) if row is not None else None

    def create_incident(
        self, incident: AutomationIncident, *, silence_window_seconds: int = 300
    ) -> AutomationIncident:
        incident = AutomationIncident.model_validate(incident)
        with self._write_session() as session:
            existing = session.get(AutomationIncidentModel, incident.incident_id)
            if existing is not None and not incident.aggregation_key:
                raise AutomationConflictError(f"Incident '{incident.incident_id}' already exists")
            return self._add_incident_in_session(
                session,
                incident,
                silence_window_seconds=silence_window_seconds,
                aggregate=bool(incident.aggregation_key),
            )

    def get_incident(self, incident_id: str) -> AutomationIncident | None:
        with self._read_session() as session:
            row = session.get(AutomationIncidentModel, incident_id)
            return self._incident_from_row(row) if row is not None else None

    def list_incidents(self, *, recovery_status: str | None = None) -> list[AutomationIncident]:
        with self._read_session() as session:
            stmt = select(AutomationIncidentModel).order_by(
                AutomationIncidentModel.opened_at,
                AutomationIncidentModel.incident_id,
            )
            if recovery_status is not None:
                stmt = stmt.where(AutomationIncidentModel.recovery_status == recovery_status)
            return [self._incident_from_row(row) for row in session.scalars(stmt).all()]

    def acknowledge_incident(
        self,
        incident_id: str,
        *,
        acknowledged_at: str,
        acknowledged_by: str | None = None,
    ) -> AutomationIncident:
        acknowledged_at = _canonical_utc(acknowledged_at)
        with self._write_session() as session:
            row = session.get(AutomationIncidentModel, incident_id)
            if row is None:
                raise AutomationNotFoundError(f"Incident '{incident_id}' does not exist")
            stored = self._incident_from_row(row)
            if stored.acknowledged_at is not None:
                if (
                    stored.acknowledged_at == acknowledged_at
                    and stored.acknowledged_by == acknowledged_by
                ):
                    return stored
                raise AutomationConflictError(
                    f"Incident '{incident_id}' is already acknowledged with different metadata"
                )
            candidate = stored.model_copy(
                update={
                    "acknowledged_at": acknowledged_at,
                    "acknowledged_by": acknowledged_by,
                }
            )
            changed = session.execute(
                update(AutomationIncidentModel)
                .where(
                    AutomationIncidentModel.incident_id == incident_id,
                    AutomationIncidentModel.acknowledged_at.is_(None),
                )
                .values(
                    acknowledged_at=acknowledged_at,
                    acknowledged_by=acknowledged_by,
                )
                .returning(AutomationIncidentModel.incident_id)
            )
            if changed.scalar_one_or_none() is None:
                raise AutomationConflictError(
                    f"Incident '{incident_id}' acknowledgement CAS failed"
                )
            session.flush()
            return candidate

    def create_notification(self, event: NotificationEvent) -> NotificationEvent:
        event = NotificationEvent.model_validate(event)
        with self._write_session() as session:
            result = session.execute(
                sqlite_insert(NotificationEventModel)
                .values(
                    event_id=event.event_id,
                    event_type=event.event_type,
                    severity=event.severity.value,
                    idempotency_key=event.idempotency_key,
                    payload_summary=_json(event.payload_summary),
                    channel=event.channel,
                    delivery_state=event.delivery_state.value,
                    acknowledged_at=event.acknowledged_at,
                    attempt_count=event.attempt_count,
                    last_attempt_at=event.last_attempt_at,
                    next_attempt_at=event.next_attempt_at,
                    last_error_code=event.last_error_code,
                )
                .on_conflict_do_nothing()
                .returning(NotificationEventModel.event_id)
            )
            if result.scalar_one_or_none() is not None:
                session.flush()
                return event

            existing_idempotency = session.scalars(
                select(NotificationEventModel).where(
                    NotificationEventModel.idempotency_key == event.idempotency_key
                )
            ).first()
            existing_event_id = session.get(NotificationEventModel, event.event_id)
            if existing_idempotency is not None:
                stored_event = self._notification_from_row(existing_idempotency)
                if stored_event == event:
                    return stored_event
                if stored_event.event_id != event.event_id:
                    raise AutomationConflictError(
                        "Notification idempotency key already exists with a different event ID "
                        "or payload"
                    )
                raise AutomationConflictError(
                    "Notification idempotency key already exists with a different payload"
                )
            if existing_event_id is not None:
                raise AutomationConflictError(
                    "Notification event ID already exists with a different idempotency key or "
                    "payload"
                )
            raise AutomationConflictError(
                "Notification insert was rejected without an identifiable conflict"
            )

    def get_notification(self, event_id: str) -> NotificationEvent | None:
        with self._read_session() as session:
            row = session.get(NotificationEventModel, event_id)
            return self._notification_from_row(row) if row is not None else None

    def list_notifications(
        self, *, delivery_states: set[str] | None = None
    ) -> list[NotificationEvent]:
        with self._read_session() as session:
            stmt = select(NotificationEventModel).order_by(
                NotificationEventModel.last_attempt_at,
                NotificationEventModel.event_id,
            )
            if delivery_states:
                stmt = stmt.where(
                    NotificationEventModel.delivery_state.in_(sorted(delivery_states))
                )
            return [self._notification_from_row(row) for row in session.scalars(stmt).all()]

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
        if not expected_states:
            raise ValueError("expected notification states must not be empty")
        if delivery_state not in {"pending", "sent", "failed"}:
            raise ValueError("delivery transition must target pending, sent, or failed")
        attempted_at = _canonical_utc(attempted_at)
        if next_attempt_at is not None:
            next_attempt_at = _canonical_utc(next_attempt_at)
        with self._write_session() as session:
            row = session.get(NotificationEventModel, event_id)
            if row is None:
                raise AutomationNotFoundError(f"Notification event '{event_id}' does not exist")
            stored = self._notification_from_row(row)
            if (
                expected_payload_summary is not None
                and stored.payload_summary != expected_payload_summary
            ):
                raise AutomationConflictError(
                    f"Notification '{event_id}' payload changed during delivery"
                )
            if stored.delivery_state.value not in expected_states:
                if stored.delivery_state.value == delivery_state:
                    return stored
                raise AutomationConflictError(
                    f"Notification '{event_id}' delivery CAS failed from {stored.delivery_state.value}"
                )
            candidate = stored.model_copy(
                update={
                    "delivery_state": DeliveryState(delivery_state),
                    "attempt_count": stored.attempt_count + 1,
                    "last_attempt_at": attempted_at,
                    "next_attempt_at": next_attempt_at,
                    "last_error_code": error_code,
                }
            )
            delivery_conditions = [
                NotificationEventModel.event_id == event_id,
                NotificationEventModel.delivery_state.in_(sorted(expected_states)),
            ]
            if expected_payload_summary is not None:
                delivery_conditions.append(
                    NotificationEventModel.payload_summary == _json(expected_payload_summary)
                )
            changed = session.execute(
                update(NotificationEventModel)
                .where(*delivery_conditions)
                .values(
                    delivery_state=delivery_state,
                    attempt_count=NotificationEventModel.attempt_count + 1,
                    last_attempt_at=attempted_at,
                    next_attempt_at=next_attempt_at,
                    last_error_code=error_code,
                )
                .returning(NotificationEventModel.event_id)
            )
            if changed.scalar_one_or_none() is None:
                raise AutomationConflictError(f"Notification '{event_id}' delivery CAS failed")
            session.flush()
            return candidate

    def create_metrics(self, metrics: AutomationMetrics) -> AutomationMetrics:
        metrics = AutomationMetrics.model_validate(metrics)
        with self._write_session() as session:
            session.add(
                AutomationMetricsModel(
                    metric_id=metrics.metric_id,
                    window_or_range=metrics.window_or_range,
                    window_denominator=metrics.window_denominator,
                    automatic_start_count=metrics.automatic_start_count,
                    manual_start_count=metrics.manual_start_count,
                    source_coverage=_json(metrics.source_coverage),
                    duplicate_suppression=_json(metrics.duplicate_suppression),
                    latency=_json(metrics.latency),
                    retry=_json(metrics.retry),
                    recovery=_json(metrics.recovery),
                    omissions=_json(metrics.omissions),
                )
            )
            session.flush()
        return metrics

    def get_metrics(self, metric_id: str) -> AutomationMetrics | None:
        with self._read_session() as session:
            row = session.get(AutomationMetricsModel, metric_id)
            return self._metrics_from_row(row) if row is not None else None

    def list_metrics(self, *, window_or_range: str | None = None) -> list[AutomationMetrics]:
        with self._read_session() as session:
            stmt = select(AutomationMetricsModel).order_by(
                AutomationMetricsModel.window_or_range,
                AutomationMetricsModel.metric_id,
            )
            if window_or_range is not None:
                stmt = stmt.where(AutomationMetricsModel.window_or_range == window_or_range)
            return [self._metrics_from_row(row) for row in session.scalars(stmt).all()]

    def create_daemon_run(self, run: AutomationDaemonRun) -> AutomationDaemonRun:
        run = AutomationDaemonRun.model_validate(run)
        with self._write_session() as session:
            session.add(
                AutomationDaemonRunModel(
                    daemon_id=run.daemon_id,
                    owner=run.owner,
                    state=run.state.value,
                    started_at=run.started_at,
                    stopped_at=run.stopped_at,
                    last_heartbeat_at=run.last_heartbeat_at,
                    stop_reason=run.stop_reason,
                )
            )
            session.flush()
        return run

    def get_daemon_run(self, daemon_id: str) -> AutomationDaemonRun | None:
        with self._read_session() as session:
            row = session.get(AutomationDaemonRunModel, daemon_id)
            return self._daemon_from_row(row) if row is not None else None

    def list_daemon_runs(self, *, active_only: bool = False) -> list[AutomationDaemonRun]:
        with self._read_session() as session:
            stmt = select(AutomationDaemonRunModel).order_by(
                AutomationDaemonRunModel.started_at,
                AutomationDaemonRunModel.daemon_id,
            )
            if active_only:
                stmt = stmt.where(
                    AutomationDaemonRunModel.state.in_(
                        (DaemonState.STARTING.value, DaemonState.RUNNING.value)
                    )
                )
            return [self._daemon_from_row(row) for row in session.scalars(stmt).all()]

    def mark_abnormal_daemon_runs(self, *, now: str, reason: str) -> list[AutomationDaemonRun]:
        if not reason.strip():
            raise ValueError("abnormal daemon reason must not be empty")
        now = _canonical_utc(now)
        with self._write_session() as session:
            rows = session.scalars(
                select(AutomationDaemonRunModel)
                .where(
                    AutomationDaemonRunModel.state.in_(
                        (DaemonState.STARTING.value, DaemonState.RUNNING.value)
                    )
                )
                .order_by(AutomationDaemonRunModel.started_at, AutomationDaemonRunModel.daemon_id)
            ).all()
            marked: list[AutomationDaemonRun] = []
            for row in rows:
                row.state = DaemonState.ABNORMAL.value
                row.stopped_at = now
                row.last_heartbeat_at = row.last_heartbeat_at or now
                row.stop_reason = reason
                marked.append(self._daemon_from_row(row))
            session.flush()
            return marked

    def finish_daemon_run(
        self,
        daemon_id: str,
        *,
        state: str,
        stopped_at: str,
        stop_reason: str | None = None,
    ) -> AutomationDaemonRun:
        try:
            terminal_state = DaemonState(state)
        except ValueError as exc:
            raise ValueError(f"Unknown daemon terminal state '{state}'") from exc
        if terminal_state not in {
            DaemonState.STOPPING,
            DaemonState.STOPPED,
            DaemonState.ABNORMAL,
        }:
            raise ValueError("daemon finish state must be stopping, stopped, or abnormal")
        stopped_at = _canonical_utc(stopped_at)
        if terminal_state is DaemonState.ABNORMAL and not (stop_reason or "").strip():
            raise ValueError("abnormal daemon finish requires stop_reason")
        with self._write_session() as session:
            row = session.get(AutomationDaemonRunModel, daemon_id)
            if row is None:
                raise AutomationNotFoundError(f"Daemon run '{daemon_id}' does not exist")
            stored = self._daemon_from_row(row)
            if stored.state in {
                DaemonState.STOPPING,
                DaemonState.STOPPED,
                DaemonState.ABNORMAL,
            }:
                candidate = stored.model_copy(
                    update={
                        "state": terminal_state,
                        "stopped_at": stopped_at,
                        "stop_reason": stop_reason,
                    }
                )
                if candidate == stored:
                    return stored
                raise AutomationConflictError(f"Daemon run '{daemon_id}' is already terminal")
            candidate = stored.model_copy(
                update={
                    "state": terminal_state,
                    "stopped_at": stopped_at,
                    "stop_reason": stop_reason,
                }
            )
            changed = session.execute(
                update(AutomationDaemonRunModel)
                .where(
                    AutomationDaemonRunModel.daemon_id == daemon_id,
                    AutomationDaemonRunModel.state.in_(
                        (DaemonState.STARTING.value, DaemonState.RUNNING.value)
                    ),
                )
                .values(
                    state=terminal_state.value,
                    stopped_at=stopped_at,
                    stop_reason=stop_reason,
                )
                .returning(AutomationDaemonRunModel.daemon_id)
            )
            if changed.scalar_one_or_none() is None:
                raise AutomationConflictError(f"Daemon run '{daemon_id}' lifecycle CAS failed")
            session.flush()
            return candidate
