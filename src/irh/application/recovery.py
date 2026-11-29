"""Deterministic W5 recovery, incident and offline outbox orchestration."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import httpx

from irh.contracts.automation import (
    AutomationDaemonRun,
    AutomationIncident,
    BreakerState,
    DaemonState,
    FetchAttempt,
    FetchResultClass,
    IncidentDisposition,
    NotificationEvent,
    NotificationPayloadSummary,
    NotificationSeverity,
    RecoveryPolicy,
    RecoveryStatus,
    SourceCursor,
)
from irh.domain.common import IdFactory, WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactRecord
from irh.infrastructure.notification import (
    WebhookEndpoint,
    WebhookPolicyError,
    WebhookUnknownAcceptanceError,
    validate_webhook_target,
)
from irh.ports.automation import (
    AutomationConflictError,
    AutomationNotFoundError,
    AutomationRepository,
)
from irh.ports.clock import Clock, SystemClock
from irh.ports.notification import WebhookPort
from irh.ports.random import RandomSource, SystemRandomSource


class RecoveryServiceError(Exception):
    """Base error for deterministic W5 recovery operations."""


class NotificationDeliveryError(RecoveryServiceError):
    """Raised only for an unsupported or internally inconsistent delivery."""


@dataclass(frozen=True)
class RecoveryDecision:
    """Bounded decision made from one already-observed attempt."""

    result_class: FetchResultClass
    retry_at: str | None
    disposition: IncidentDisposition
    taxonomy: str
    severity: NotificationSeverity
    disable_source: bool = False
    pause_task: bool = False


def _utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("recovery time must include an explicit timezone")
    return value.astimezone(UTC).replace(microsecond=0)


def _timestamp(value: datetime | str) -> str:
    return _utc(value).isoformat(timespec="seconds")


def _notification_bytes(event: NotificationEvent) -> bytes:
    """Serialize only the closed, bounded notification contract."""
    value = {
        "schema_version": "mvp-0.2",
        "event_id": event.event_id,
        "event_type": event.event_type,
        "severity": event.severity.value,
        "idempotency_key": event.idempotency_key,
        "payload_summary": event.payload_summary.model_dump(mode="json"),
        "channel": event.channel,
    }
    return (json.dumps(value, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def _retry_after_header(headers: Any) -> int | None:
    """Read only a bounded delta-seconds Retry-After value."""
    raw: str | None = None
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            raw = str(value).strip()
            break
    if raw is None or not raw.isdigit():
        return None
    return int(raw)


def _persist_notification_failure(
    repository: AutomationRepository,
    event: NotificationEvent,
    *,
    clock: Clock,
    policy: RecoveryPolicy,
    error_code: str,
    taxonomy: str,
    disposition: IncidentDisposition,
    retryable: bool,
    attempted_at: str,
    retry_after_seconds: int | None = None,
) -> NotificationEvent:
    """Persist one failure without enqueueing a notification about that failure.

    The failed outbox row is the durable boundary.  A stable incident identity
    aggregates repeated failures for the same event and taxonomy, while the
    finite attempt counter prevents a notification channel from recursively
    generating unbounded state.
    """
    latest = repository.get_notification(event.event_id)
    if latest is not None:
        # A delivery race may have allowed aggregation to update the pending
        # row after the caller loaded it.  Persist the failure against the
        # authoritative row and its current payload, never a stale object.
        event = latest
    coordinator = RecoveryCoordinator(repository, clock=clock, policy=policy)
    attempt_number = event.attempt_count + 1
    next_attempt = (
        coordinator.retry_at(
            attempt_number=attempt_number,
            retry_after_seconds=retry_after_seconds,
            now=attempted_at,
        )
        if retryable and attempt_number < policy.max_outbox_attempts
        else None
    )
    terminal_disposition = (
        IncidentDisposition.ESCALATE if retryable and next_attempt is None else disposition
    )
    failed = repository.update_notification_delivery(
        event.event_id,
        expected_states={"pending", "failed"},
        delivery_state="failed",
        attempted_at=attempted_at,
        next_attempt_at=next_attempt,
        error_code=error_code,
    )
    source_id = event.payload_summary.source_id
    if source_id is not None and repository.get_source(source_id) is None:
        source_id = None
    window_id = event.payload_summary.window_id
    if window_id is not None and repository.get_window(window_id) is None:
        window_id = None
    incident = AutomationIncident(
        incident_id=IdFactory.make_id(
            WorkspaceMode.FIXTURE,
            seed=f"w5-notification-failure:{event.event_id}:{taxonomy}",
        ),
        taxonomy=taxonomy,
        scope="notification",
        source_id=source_id,
        window_id=window_id,
        disposition=terminal_disposition,
        related_attempt_ids=[],
        recovery_status=RecoveryStatus.OPEN,
        opened_at=attempted_at,
        occurrence_count=attempt_number,
        last_seen_at=attempted_at,
        aggregation_key=f"notification:{event.event_id}:{taxonomy}",
    )
    try:
        repository.create_incident(
            incident,
            silence_window_seconds=policy.incident_silence_window_seconds,
        )
    except AutomationConflictError:
        # The stable incident identity makes a repeated root/error idempotent.
        # No second notification event is created: doing so would recurse when
        # this channel is the one that failed.
        pass
    return failed


class RecoveryCoordinator:
    """Apply W5 policy to a completed observation without performing I/O."""

    _PERMISSION_CODES: Final = frozenset({401, 403})

    def __init__(
        self,
        repository: AutomationRepository,
        *,
        clock: Clock | None = None,
        random_source: RandomSource | None = None,
        policy: RecoveryPolicy | None = None,
    ) -> None:
        self.repository = repository
        self.clock = clock or SystemClock()
        self.random_source = random_source or SystemRandomSource()
        self.policy = policy or RecoveryPolicy()

    def retry_at(
        self,
        *,
        attempt_number: int,
        retry_after_seconds: int | None = None,
        now: datetime | str | None = None,
    ) -> str:
        """Return a bounded retry timestamp; Retry-After wins when supplied."""
        if attempt_number < 1:
            raise ValueError("attempt_number must be positive")
        current = _utc(now if now is not None else self.clock.now())
        if retry_after_seconds is not None:
            seconds = max(0, min(retry_after_seconds, self.policy.retry_max_seconds))
        else:
            exponent = min(attempt_number - 1, 20)
            base = min(
                self.policy.retry_max_seconds,
                self.policy.retry_base_seconds * (2**exponent),
            )
            jitter = self.random_source.uniform(0.0, min(1.0, float(base) / 4.0))
            seconds = min(self.policy.retry_max_seconds, int(base + jitter))
        return (current + timedelta(seconds=seconds)).isoformat(timespec="seconds")

    def classify(
        self,
        *,
        attempt: FetchAttempt,
        cursor: SourceCursor,
        now: datetime | str | None = None,
    ) -> RecoveryDecision:
        """Classify an attempt with explicit status and no keyword guessing."""
        current = _utc(now if now is not None else self.clock.now())
        status = attempt.http_summary.status_code
        if attempt.result_class is FetchResultClass.UNKNOWN_ACCEPTANCE:
            return RecoveryDecision(
                result_class=FetchResultClass.UNKNOWN_ACCEPTANCE,
                retry_at=None,
                disposition=IncidentDisposition.ESCALATE,
                taxonomy="unknown_acceptance",
                severity=NotificationSeverity.CRITICAL,
                pause_task=True,
            )
        if status in self._PERMISSION_CODES:
            return RecoveryDecision(
                result_class=FetchResultClass.FAILED,
                retry_at=None,
                disposition=IncidentDisposition.PAUSE,
                taxonomy="http_permission_denied",
                severity=NotificationSeverity.ERROR,
                disable_source=True,
                pause_task=True,
            )
        if attempt.result_class is FetchResultClass.REJECTED and attempt.error_code in {
            "robots_denied_or_unavailable",
            "robots_forbidden",
            "robots_cache_invalid",
        }:
            return RecoveryDecision(
                result_class=FetchResultClass.FAILED,
                retry_at=None,
                disposition=IncidentDisposition.PAUSE,
                taxonomy=(
                    "robots_cache_invalid"
                    if attempt.error_code == "robots_cache_invalid"
                    else "robots_permission_denied"
                ),
                severity=NotificationSeverity.ERROR,
                disable_source=attempt.error_code == "robots_forbidden",
                pause_task=True,
            )
        if status == 429:
            return RecoveryDecision(
                result_class=FetchResultClass.RETRYABLE,
                retry_at=self.retry_at(
                    attempt_number=attempt.attempt_no,
                    retry_after_seconds=attempt.http_summary.retry_after_seconds,
                    now=current,
                ),
                disposition=IncidentDisposition.RETRY,
                taxonomy="http_429_rate_limited",
                severity=NotificationSeverity.WARNING,
            )
        if status is not None and 500 <= status <= 599:
            opened = cursor.breaker_state is BreakerState.OPEN
            return RecoveryDecision(
                result_class=FetchResultClass.RETRYABLE,
                retry_at=self.retry_at(attempt_number=attempt.attempt_no, now=current),
                disposition=IncidentDisposition.PAUSE if opened else IncidentDisposition.RETRY,
                taxonomy="http_5xx_breaker" if opened else "http_5xx_retry",
                severity=NotificationSeverity.ERROR if opened else NotificationSeverity.WARNING,
            )
        if attempt.result_class is FetchResultClass.RETRYABLE:
            return RecoveryDecision(
                result_class=FetchResultClass.RETRYABLE,
                retry_at=attempt.retry_at
                or self.retry_at(attempt_number=attempt.attempt_no, now=current),
                disposition=IncidentDisposition.RETRY,
                taxonomy="transport_retry",
                severity=NotificationSeverity.WARNING,
            )
        if attempt.result_class is FetchResultClass.FAILED:
            return RecoveryDecision(
                result_class=FetchResultClass.FAILED,
                retry_at=None,
                disposition=IncidentDisposition.DEGRADE,
                taxonomy=attempt.error_code or "retrieval_failed",
                severity=NotificationSeverity.ERROR,
            )
        return RecoveryDecision(
            result_class=attempt.result_class,
            retry_at=attempt.retry_at,
            disposition=IncidentDisposition.DEGRADE,
            taxonomy="retrieval_observation",
            severity=NotificationSeverity.INFO,
        )

    @staticmethod
    def _incident_id(attempt: FetchAttempt, taxonomy: str) -> str:
        return IdFactory.make_id(
            WorkspaceMode.FIXTURE,
            seed=f"w5-incident:{attempt.attempt_id}:{taxonomy}",
        )

    @staticmethod
    def _aggregation_key(*, source_id: str, scope: str, taxonomy: str) -> str:
        return f"{scope}:{source_id}:{taxonomy}"

    @staticmethod
    def _event_id(incident: AutomationIncident) -> str:
        return IdFactory.make_id(
            WorkspaceMode.FIXTURE,
            seed=f"w5-notification:{incident.incident_id}",
        )

    def persist_attempt(
        self,
        attempt: FetchAttempt,
        cursor: SourceCursor,
        artifact: ArtifactRecord | None = None,
    ) -> RecoveryDecision:
        """Persist the attempt and any incident/outbox atomically."""
        attempt = FetchAttempt.model_validate(attempt)
        cursor = SourceCursor.model_validate(cursor)
        decision = self.classify(attempt=attempt, cursor=cursor)
        if (
            decision.result_class is FetchResultClass.RETRYABLE
            and attempt.attempt_no >= self.policy.max_attempts_per_task
        ):
            attempt = attempt.model_copy(
                update={
                    "result_class": FetchResultClass.FAILED,
                    "retry_at": None,
                    "error_code": "retry_exhausted",
                }
            )
            decision = replace(
                decision,
                result_class=FetchResultClass.FAILED,
                retry_at=None,
                disposition=IncidentDisposition.ESCALATE,
                taxonomy="retry_exhausted",
                severity=NotificationSeverity.ERROR,
                pause_task=True,
            )
        if decision.taxonomy == "retrieval_observation":
            self.repository.record_fetch_outcome(attempt, cursor, artifact)
            return decision

        opened_at = attempt.finished_at or attempt.started_at
        aggregation_key = self._aggregation_key(
            source_id=cursor.source_id,
            scope="source",
            taxonomy=decision.taxonomy,
        )
        incident = AutomationIncident(
            incident_id=self._incident_id(attempt, decision.taxonomy),
            taxonomy=decision.taxonomy,
            scope="source",
            source_id=cursor.source_id,
            disposition=decision.disposition,
            related_attempt_ids=[attempt.attempt_id],
            recovery_status=(
                RecoveryStatus.PAUSED if decision.disable_source else RecoveryStatus.OPEN
            ),
            opened_at=opened_at,
            resolved_at=opened_at if decision.disable_source else None,
            occurrence_count=1,
            last_seen_at=opened_at,
            aggregation_key=aggregation_key,
        )
        event = NotificationEvent(
            event_id=self._event_id(incident),
            event_type=decision.taxonomy,
            severity=decision.severity,
            idempotency_key=f"w5-notify:{incident.incident_id}",
            payload_summary=NotificationPayloadSummary(
                source_id=cursor.source_id,
                incident_id=incident.incident_id,
                aggregation_key=aggregation_key,
                reason_code=decision.taxonomy,
                first_seen_at=incident.opened_at,
                last_seen_at=incident.opened_at,
                count=1,
            ),
            channel="file",
        )
        self.repository.record_recovery_outcome(
            attempt,
            cursor,
            artifact,
            incident,
            event,
            disable_source=decision.disable_source,
            pause_task=decision.pause_task,
            silence_window_seconds=self.policy.incident_silence_window_seconds,
        )
        return decision

    def record_unknown_acceptance(
        self,
        attempt: FetchAttempt,
        cursor: SourceCursor,
        artifact: ArtifactRecord | None = None,
    ) -> RecoveryDecision:
        """Persist a provider-unknown result and pause it at reconciliation."""
        unknown = attempt.model_copy(
            update={
                "result_class": FetchResultClass.UNKNOWN_ACCEPTANCE,
                "retry_at": None,
                "error_code": "unknown_acceptance",
            }
        )
        return self.persist_attempt(unknown, cursor, artifact)

    def recover_after_restart(
        self, *, owner: str, now: datetime | str | None = None
    ) -> dict[str, int]:
        """Close the restart boundary before a new daemon starts work."""
        current = _timestamp(now if now is not None else self.clock.now())
        abnormal = self.repository.mark_abnormal_daemon_runs(
            now=current,
            reason="process_restart_without_graceful_stop",
        )
        for run in abnormal:
            incident = AutomationIncident(
                incident_id=IdFactory.make_id(
                    WorkspaceMode.FIXTURE,
                    seed=f"w5-daemon-abnormal:{run.daemon_id}",
                ),
                taxonomy="daemon_abnormal_exit",
                scope="daemon",
                disposition=IncidentDisposition.ESCALATE,
                recovery_status=RecoveryStatus.UNRESOLVED,
                opened_at=run.stopped_at or current,
                related_attempt_ids=[],
            )
            event = NotificationEvent(
                event_id=self._event_id(incident),
                event_type=incident.taxonomy,
                severity=NotificationSeverity.CRITICAL,
                idempotency_key=f"w5-notify:{incident.incident_id}",
                payload_summary=NotificationPayloadSummary(
                    incident_id=incident.incident_id,
                    reason_code=incident.taxonomy,
                    count=1,
                ),
                channel="file",
            )
            try:
                self.repository.create_incident(incident)
                self.repository.create_notification(event)
            except AutomationConflictError:
                # Stable IDs make repeated restart recovery idempotent.
                pass
        recovered_leases = self.repository.reclaim_expired_leases(
            now=current,
            max_attempts=self.policy.max_attempts_per_task,
        )
        recovered_breakers = self.repository.recover_stale_breakers(
            now=current,
            reopen_seconds=self.policy.breaker_open_seconds,
        )
        del owner  # Owner is part of the caller's audit context, not a bypass token.
        return {
            "abnormal_daemon_count": len(abnormal),
            "reclaimed_lease_count": recovered_leases,
            "recovered_breaker_count": recovered_breakers,
        }


class FileOutboxNotifier:
    """Offline notifier that writes only bounded event summaries to local files."""

    def __init__(
        self,
        workspace_path: Path,
        repository: AutomationRepository,
        *,
        clock: Clock | None = None,
        policy: RecoveryPolicy | None = None,
    ) -> None:
        self.workspace_path = workspace_path
        self.repository = repository
        self.clock = clock or SystemClock()
        self.policy = policy or RecoveryPolicy()
        self.events_path = workspace_path / "outbox" / "events"
        self.events_path.mkdir(parents=True, exist_ok=True)

    def _target(self, event: NotificationEvent) -> Path:
        return self.events_path / f"{event.event_id}.json"

    @staticmethod
    def _bytes(event: NotificationEvent) -> bytes:
        return _notification_bytes(event)

    def _write_atomically(self, event: NotificationEvent) -> None:
        target = self._target(event)
        data = self._bytes(event)
        if target.exists():
            if target.read_bytes() != data:
                raise NotificationDeliveryError(
                    f"outbox event '{event.event_id}' already has different content"
                )
            return
        temporary = target.with_name(f".{event.event_id}.tmp")
        try:
            with temporary.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(target)
            directory_fd = os.open(self.events_path, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def _record_notification_failure(
        self,
        event: NotificationEvent,
        *,
        error_code: str,
        attempted_at: str,
        taxonomy: str = "notification_write_failed",
        disposition: IncidentDisposition = IncidentDisposition.RETRY,
        retryable: bool = True,
        retry_after_seconds: int | None = None,
    ) -> NotificationEvent:
        return _persist_notification_failure(
            self.repository,
            event,
            clock=self.clock,
            policy=self.policy,
            error_code=error_code,
            taxonomy=taxonomy,
            disposition=disposition,
            retryable=retryable,
            attempted_at=attempted_at,
            retry_after_seconds=retry_after_seconds,
        )

    def deliver(self, event: NotificationEvent | str, *, force: bool = False) -> NotificationEvent:
        """Deliver one local event, preserving SQLite state on every failure."""
        current = (
            self.repository.get_notification(event)
            if isinstance(event, str)
            else self.repository.get_notification(event.event_id)
        )
        if current is None:
            raise AutomationNotFoundError(
                f"Notification event '{event if isinstance(event, str) else event.event_id}' does not exist"
            )
        if current.channel != "file":
            raise NotificationDeliveryError(
                f"FileOutboxNotifier cannot deliver channel '{current.channel}'"
            )
        if current.delivery_state.value in {"sent", "acknowledged"}:
            return current
        if (
            current.delivery_state.value == "failed"
            and current.attempt_count >= self.policy.max_outbox_attempts
            and current.next_attempt_at is None
        ):
            return current
        now = _timestamp(self.clock.now())
        if not force and current.next_attempt_at is not None and current.next_attempt_at > now:
            return current
        try:
            self._write_atomically(current)
        except OSError:
            return self._record_notification_failure(
                current,
                error_code="notification_write_failed",
                attempted_at=now,
            )
        except NotificationDeliveryError:
            return self._record_notification_failure(
                current,
                error_code="notification_content_conflict",
                attempted_at=now,
                taxonomy="notification_content_conflict",
                disposition=IncidentDisposition.DEGRADE,
                retryable=False,
            )
        try:
            return self.repository.update_notification_delivery(
                current.event_id,
                expected_states={"pending", "failed"},
                delivery_state="sent",
                attempted_at=now,
                expected_payload_summary=current.payload_summary,
            )
        except AutomationConflictError:
            latest = self.repository.get_notification(current.event_id)
            if latest is None:
                raise
            if latest.delivery_state.value in {"sent", "acknowledged"}:
                # Another delivery won the CAS.  Its immutable event body is
                # authoritative and no second root notification is needed.
                return latest
            return self._record_notification_failure(
                latest,
                error_code="notification_payload_changed_during_delivery",
                attempted_at=now,
                taxonomy="notification_payload_changed_during_delivery",
                disposition=IncidentDisposition.DEGRADE,
                retryable=False,
            )


class WebhookNotifier:
    """Provider-neutral HTTPS notifier with explicit fail-closed outcomes."""

    def __init__(
        self,
        endpoint: WebhookEndpoint,
        transport: WebhookPort,
        repository: AutomationRepository,
        *,
        resolver: Any,
        clock: Clock | None = None,
        policy: RecoveryPolicy | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        if timeout_seconds <= 0 or timeout_seconds > 300:
            raise ValueError("webhook timeout_seconds must be between 0 and 300")
        self.endpoint = endpoint
        self.transport = transport
        self.repository = repository
        self.resolver = resolver
        self.clock = clock or SystemClock()
        self.policy = policy or RecoveryPolicy()
        self.timeout_seconds = timeout_seconds

    def deliver(self, event: NotificationEvent | str, *, force: bool = False) -> NotificationEvent:
        """Deliver one webhook event without exposing raw response content."""
        event_id = event if isinstance(event, str) else event.event_id
        current = self.repository.get_notification(event_id)
        if current is None:
            raise AutomationNotFoundError(f"Notification event '{event_id}' does not exist")
        if current.channel != "webhook":
            raise NotificationDeliveryError(
                f"WebhookNotifier cannot deliver channel '{current.channel}'"
            )
        if current.delivery_state.value in {"sent", "acknowledged"}:
            return current
        if (
            current.delivery_state.value == "failed"
            and current.attempt_count >= self.policy.max_outbox_attempts
            and current.next_attempt_at is None
        ):
            return current
        now = _timestamp(self.clock.now())
        if not force and current.next_attempt_at is not None and current.next_attempt_at > now:
            return current

        try:
            target = validate_webhook_target(self.endpoint, resolver=self.resolver)
            response = self.transport.post(
                target,
                body=_notification_bytes(current),
                headers={
                    "Content-Type": "application/json",
                    "Idempotency-Key": current.idempotency_key,
                },
                timeout_seconds=self.timeout_seconds,
            )
        except WebhookUnknownAcceptanceError:
            return _persist_notification_failure(
                self.repository,
                current,
                clock=self.clock,
                policy=self.policy,
                error_code="unknown_acceptance",
                taxonomy="unknown_acceptance",
                disposition=IncidentDisposition.ESCALATE,
                retryable=False,
                attempted_at=now,
            )
        except WebhookPolicyError:
            return _persist_notification_failure(
                self.repository,
                current,
                clock=self.clock,
                policy=self.policy,
                error_code="webhook_policy_rejected",
                taxonomy="webhook_policy_rejected",
                disposition=IncidentDisposition.DEGRADE,
                retryable=False,
                attempted_at=now,
            )
        except (httpx.TimeoutException, httpx.TransportError, OSError, TimeoutError):
            return _persist_notification_failure(
                self.repository,
                current,
                clock=self.clock,
                policy=self.policy,
                error_code="webhook_transport_error",
                taxonomy="webhook_delivery_failed",
                disposition=IncidentDisposition.RETRY,
                retryable=True,
                attempted_at=now,
            )

        status = response.status_code
        if 200 <= status <= 299:
            try:
                return self.repository.update_notification_delivery(
                    current.event_id,
                    expected_states={"pending", "failed"},
                    delivery_state="sent",
                    attempted_at=now,
                    expected_payload_summary=current.payload_summary,
                )
            except AutomationConflictError:
                latest = self.repository.get_notification(current.event_id)
                if latest is None:
                    raise
                if latest.delivery_state.value in {"sent", "acknowledged"}:
                    return latest
                return _persist_notification_failure(
                    self.repository,
                    latest,
                    clock=self.clock,
                    policy=self.policy,
                    error_code="unknown_acceptance",
                    taxonomy="unknown_acceptance",
                    disposition=IncidentDisposition.ESCALATE,
                    retryable=False,
                    attempted_at=now,
                )
        if status in {401, 403}:
            return _persist_notification_failure(
                self.repository,
                current,
                clock=self.clock,
                policy=self.policy,
                error_code=f"webhook_http_{status}",
                taxonomy="webhook_permission_denied",
                disposition=IncidentDisposition.PAUSE,
                retryable=False,
                attempted_at=now,
            )
        if 300 <= status <= 399:
            return _persist_notification_failure(
                self.repository,
                current,
                clock=self.clock,
                policy=self.policy,
                error_code="webhook_redirect_rejected",
                taxonomy="webhook_redirect_rejected",
                disposition=IncidentDisposition.DEGRADE,
                retryable=False,
                attempted_at=now,
            )
        if status in {408, 425, 429} or 500 <= status <= 599:
            return _persist_notification_failure(
                self.repository,
                current,
                clock=self.clock,
                policy=self.policy,
                error_code=f"webhook_http_{status}",
                taxonomy="webhook_delivery_failed",
                disposition=IncidentDisposition.RETRY,
                retryable=True,
                attempted_at=now,
                retry_after_seconds=_retry_after_header(response.headers),
            )
        return _persist_notification_failure(
            self.repository,
            current,
            clock=self.clock,
            policy=self.policy,
            error_code="webhook_unknown_status",
            taxonomy="unknown_acceptance",
            disposition=IncidentDisposition.ESCALATE,
            retryable=False,
            attempted_at=now,
        )


class DaemonLifecycleService:
    """Run the existing scheduler with a durable start/stop boundary."""

    def __init__(
        self,
        repository: Any,
        scheduler: Any,
        *,
        owner: str,
        clock: Clock | None = None,
        daemon_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.repository = repository
        self.scheduler = scheduler
        self.owner = owner
        self.clock = clock or SystemClock()
        self.daemon_id_factory = daemon_id_factory or IdFactory.make_id

    def run(self, **kwargs: object) -> Any:
        now = _timestamp(self.clock.now())
        # A lifecycle invocation is an audit record, not a deterministic
        # singleton.  UUID4 keeps fixed-clock back-to-back runs distinct while
        # the owner and timestamps remain durable fields on the run row.
        daemon_id = self.daemon_id_factory()
        RecoveryCoordinator(self.repository, clock=self.clock).recover_after_restart(
            owner=self.owner,
            now=now,
        )
        started = AutomationDaemonRun(
            daemon_id=daemon_id,
            owner=self.owner,
            state=DaemonState.RUNNING,
            started_at=now,
            last_heartbeat_at=now,
        )
        self.repository.create_daemon_run(started)
        try:
            result = self.scheduler.serve(owner=self.owner, **kwargs)
        except BaseException as exc:
            reason = type(exc).__name__.lower()
            try:
                self.repository.finish_daemon_run(
                    daemon_id,
                    state=DaemonState.ABNORMAL.value,
                    stopped_at=_timestamp(self.clock.now()),
                    stop_reason=reason,
                )
            finally:
                raise
        self.repository.finish_daemon_run(
            daemon_id,
            state=DaemonState.STOPPED.value,
            stopped_at=_timestamp(self.clock.now()),
            stop_reason="requested",
        )
        return result
