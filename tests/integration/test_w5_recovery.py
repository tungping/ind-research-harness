"""Offline failure-injection coverage for the MVP v0.2 W5 recovery slice."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Event

import httpx
import pytest
import respx
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from irh.application.automation_service import AutomationStateService
from irh.application.recovery import (
    DaemonLifecycleService,
    FileOutboxNotifier,
    RecoveryCoordinator,
    WebhookNotifier,
)
from irh.application.retrieval import SourceRetriever
from irh.application.scheduler import AutomationSchedulerService
from irh.application.service_templates import (
    ServicePlatform,
    render_service_template,
    write_service_template,
)
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.automation import (
    AutomationDaemonRun,
    AutomationIncident,
    AutomationSchedule,
    BreakerState,
    DaemonState,
    FetchAttempt,
    FetchResultClass,
    FetchTask,
    HttpSummary,
    IncidentDisposition,
    NotificationEvent,
    NotificationPayloadSummary,
    NotificationSeverity,
    RecoveryPolicy,
    RecoveryStatus,
    ScheduledWindow,
    SourceCursor,
    SourceDefinition,
    SourceType,
)
from irh.contracts.retrieval import RetrievalPolicy
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.notification import (
    FixtureWebhookPort,
    FixtureWebhookResult,
    WebhookEndpoint,
    WebhookUnknownAcceptanceError,
)
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.persistence.database import (
    downgrade_migrations,
    get_current_revision,
)
from irh.infrastructure.retrieval.http import HttpxHttpPort
from irh.ports.automation import AutomationRepositoryBusyError
from irh.ports.clock import SimulatedClock
from irh.ports.notification import WebhookResponse
from irh.ports.random import FixedRandomSource

TIMESTAMP = "2026-09-13T00:00:00+00:00"


class PublicFixtureResolver:
    """Resolve every fixture host to a documentation-only public address."""

    def resolve(self, hostname: str, port: int) -> tuple[str, ...]:
        del hostname, port
        return ("93.184.216.34",)


class FixtureScheduler:
    """Minimal APScheduler-compatible object used by the lifecycle tests."""

    def __init__(self, *, fail_on_start: bool = False) -> None:
        self.fail_on_start = fail_on_start
        self.added_jobs = 0
        self.shutdown_called = False

    def add_job(self, *args: object, **kwargs: object) -> None:
        del args, kwargs
        self.added_jobs += 1

    def start(self) -> None:
        if self.fail_on_start:
            raise RuntimeError("fixture scheduler start failed")

    def shutdown(self, *, wait: bool) -> None:
        del wait
        self.shutdown_called = True


def test_w5_retry_backoff_is_bounded_and_deterministic(tmp_path: Path) -> None:
    _, repository = _workspace_with_sources(tmp_path, ())
    coordinator = RecoveryCoordinator(
        repository,
        random_source=FixedRandomSource(1.0),
        policy=RecoveryPolicy(retry_base_seconds=10, retry_max_seconds=25),
    )
    try:
        assert (
            coordinator.retry_at(
                attempt_number=1,
                retry_after_seconds=999,
                now=TIMESTAMP,
            )
            == "2026-09-13T00:00:25+00:00"
        )
        assert (
            coordinator.retry_at(
                attempt_number=1,
                now=TIMESTAMP,
            )
            == "2026-09-13T00:00:11+00:00"
        )
        assert (
            coordinator.retry_at(
                attempt_number=4,
                now=TIMESTAMP,
            )
            == "2026-09-13T00:00:25+00:00"
        )
    finally:
        repository.close()


def _source(
    source_id: str = "source-1",
    host: str = "example.com",
    *,
    enabled: bool = True,
) -> SourceDefinition:
    return SourceDefinition(
        source_id=source_id,
        source_type=SourceType.RSS,
        seed_url=f"https://{host}/feed",
        allowed_hosts=[host],
        schedule="manual",
        enabled=enabled,
    )


def _robots_response(body: str = "User-agent: *\nAllow: /\n") -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/plain"}, text=body)


def _feed_body(url: str = "https://example.com/article") -> str:
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        f"<item><title>Fixture update</title><link>{url}</link></item>"
        "</channel></rss>"
    )


def _retriever(
    workspace: Path,
    repository: SqlAlchemyAutomationRepository,
    source: SourceDefinition,
    clock: SimulatedClock,
    *,
    recovery_policy: RecoveryPolicy | None = None,
) -> tuple[SourceRetriever, HttpxHttpPort]:
    port = HttpxHttpPort()
    retriever = SourceRetriever(
        source,
        http_port=port,
        artifact_store=ArtifactStore(workspace),
        state_service=AutomationStateService(repository),
        resolver=PublicFixtureResolver(),
        policy=RetrievalPolicy(robots_cache_ttl_seconds=0),
        clock=clock,
        sleeper=lambda _: None,
        recovery_policy=recovery_policy,
    )
    return retriever, port


def _workspace_with_sources(
    tmp_path: Path, sources: tuple[SourceDefinition, ...]
) -> tuple[Path, SqlAlchemyAutomationRepository]:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    for source in sources:
        repository.create_source(source)
    return workspace, repository


def _task_fixture(
    repository: SqlAlchemyAutomationRepository,
    *,
    source_id: str = "source-1",
    schedule_id: str = "schedule-1",
    window_id: str = "window-1",
    task_id: str = "task-1",
) -> FetchTask:
    repository.create_schedule(
        AutomationSchedule(
            schedule_id=schedule_id,
            topic_id="topic-1",
            trigger_rule="0 * * * *",
        )
    )
    repository.create_window(
        ScheduledWindow(
            window_id=window_id,
            schedule_id=schedule_id,
            scheduled_for_utc=TIMESTAMP,
            idempotency_key=f"key-{window_id}",
            policy_version="1.0",
        )
    )
    return repository.create_fetch_task(
        FetchTask(
            task_id=task_id,
            source_id=source_id,
            window_id=window_id,
            url="https://example.com/feed",
            canonical_url="https://example.com/feed",
        )
    )


def _retryable_attempt(
    task: FetchTask,
    *,
    attempt_id: str,
    attempt_no: int,
    when: str,
    status_code: int = 503,
) -> FetchAttempt:
    return FetchAttempt(
        attempt_id=attempt_id,
        task_id=task.task_id,
        attempt_no=attempt_no,
        started_at=when,
        finished_at=when,
        result_class=FetchResultClass.RETRYABLE,
        http_summary=HttpSummary(status_code=status_code),
        error_code=f"http_{status_code}",
    )


def _record_recovery_event(
    repository: SqlAlchemyAutomationRepository,
    source: SourceDefinition,
    task: FetchTask,
    *,
    when: str,
    attempt_no: int,
    incident_id: str,
    event_id: str,
    channel: str = "file",
    aggregation_key: str = "source:source-1:http_5xx_retry",
) -> None:
    """Record one deterministic source failure with an outbox event."""
    attempt = _retryable_attempt(
        task,
        attempt_id=f"event-attempt-{attempt_no}",
        attempt_no=attempt_no,
        when=when,
    )
    incident = AutomationIncident(
        incident_id=incident_id,
        taxonomy="http_5xx_retry",
        scope="source",
        source_id=source.source_id,
        window_id=task.window_id,
        disposition=IncidentDisposition.RETRY,
        related_attempt_ids=[attempt.attempt_id],
        recovery_status=RecoveryStatus.OPEN,
        opened_at=when,
        occurrence_count=1,
        last_seen_at=when,
        aggregation_key=aggregation_key,
    )
    event = NotificationEvent(
        event_id=event_id,
        event_type="http_5xx_retry",
        severity=NotificationSeverity.WARNING,
        idempotency_key=f"event-key-{event_id}",
        payload_summary=NotificationPayloadSummary(
            source_id=source.source_id,
            window_id=task.window_id,
            incident_id=incident_id,
            aggregation_key=aggregation_key,
            reason_code="http_5xx_retry",
            count=1,
            first_seen_at=when,
            last_seen_at=when,
        ),
        channel=channel,
    )
    repository.record_recovery_outcome(
        attempt,
        SourceCursor(source_id=source.source_id),
        None,
        incident,
        event,
        silence_window_seconds=300,
    )


def test_w5_retry_after_is_source_local(tmp_path: Path) -> None:
    source_one = _source()
    source_two = _source("source-2", "other.example.com")
    workspace, repository = _workspace_with_sources(tmp_path, (source_one, source_two))
    clock = SimulatedClock(TIMESTAMP)
    retriever_one, port_one = _retriever(workspace, repository, source_one, clock)
    retriever_two, port_two = _retriever(workspace, repository, source_two, clock)
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    429,
                    headers={"content-type": "text/plain", "retry-after": "17"},
                    text="rate limited",
                )
            )
            limited = retriever_one.probe(probe_id="retry-after")

        assert feed.call_count == 1
        assert limited.result_class is FetchResultClass.RETRYABLE
        assert limited.attempt.retry_at == "2026-09-13T00:00:17+00:00"
        assert limited.cursor.next_eligible_at == "2026-09-13T00:00:17+00:00"
        assert repository.get_cursor(source_two.source_id) is None

        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://other.example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://other.example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body("https://other.example.com/article"),
                )
            )
            unaffected = retriever_two.probe(probe_id="other-source")

        assert unaffected.result_class is FetchResultClass.SUCCESS
        assert unaffected.cursor.consecutive_failures == 0
        assert unaffected.cursor.next_eligible_at is None
    finally:
        port_one.close()
        port_two.close()
        repository.close()


def test_w5_consecutive_5xx_opens_and_single_half_open_probe(tmp_path: Path) -> None:
    source = _source()
    workspace, repository = _workspace_with_sources(tmp_path, (source,))
    clock = SimulatedClock(TIMESTAMP)
    recovery_policy = RecoveryPolicy(
        breaker_failure_threshold=3,
        breaker_open_seconds=120,
        breaker_probe_timeout_seconds=30,
    )
    retriever, port = _retriever(
        workspace, repository, source, clock, recovery_policy=recovery_policy
    )
    try:
        results = []
        for index in range(1, 4):
            with respx.mock(assert_all_called=True) as mock:
                mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
                feed = mock.get("https://example.com/feed").mock(
                    return_value=httpx.Response(
                        503,
                        headers={"content-type": "text/plain"},
                        text="temporary outage",
                    )
                )
                result = retriever.probe(probe_id=f"fivexx-{index}")
            assert feed.call_count == 1
            results.append(result)

        assert [result.cursor.consecutive_failures for result in results] == [1, 2, 3]
        assert results[-1].cursor.breaker_state is BreakerState.OPEN
        assert results[-1].cursor.breaker_open_until == "2026-09-13T00:02:00+00:00"

        with respx.mock(assert_all_called=True):
            blocked = retriever.probe(probe_id="fivexx-blocked")
        assert blocked.result_class is FetchResultClass.RETRYABLE
        assert blocked.error_code == "source_breaker_open"
        assert blocked.request_count == 0
        assert blocked.attempt.retry_at == "2026-09-13T00:02:00+00:00"

        clock.advance_by(timedelta(seconds=121))
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    200,
                    headers={"content-type": "application/rss+xml"},
                    text=_feed_body(),
                )
            )
            recovered = retriever.probe(probe_id="fivexx-recovered")
        assert recovered.result_class is FetchResultClass.SUCCESS
        assert recovered.cursor.breaker_state is BreakerState.CLOSED
        assert recovered.cursor.consecutive_failures == 0

        # A manually claimed half-open lease is not impersonated by an
        # unrelated retriever.  Only one repository claim may exist, and the
        # active lease fails closed before any HTTP side effect.
        repository.upsert_cursor(
            SourceCursor(
                source_id=source.source_id,
                consecutive_failures=3,
                breaker_state=BreakerState.OPEN,
                breaker_open_until=clock.now_iso(),
            )
        )
        now = clock.now_iso()

        def claim_probe() -> SourceCursor | None:
            return repository.claim_breaker_probe(
                source.source_id,
                now=now,
                probe_lease_seconds=recovery_policy.breaker_probe_timeout_seconds,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            claimed = list(executor.map(lambda _: claim_probe(), (0, 1)))
        successful_claims = [cursor for cursor in claimed if cursor is not None]
        assert len(successful_claims) == 1
        assert successful_claims[0].breaker_state is BreakerState.HALF_OPEN
        assert successful_claims[0].breaker_probe_until == "2026-09-13T00:02:31+00:00"
        with respx.mock(assert_all_called=False):
            blocked_claim = retriever.probe(probe_id="fivexx-claimed-by-other")
        assert blocked_claim.result_class is FetchResultClass.RETRYABLE
        assert blocked_claim.error_code == "source_breaker_probe_unavailable"
        assert blocked_claim.request_count == 0
    finally:
        port.close()
        repository.close()


@pytest.mark.parametrize("status", [401, 403])
def test_w5_permission_failure_pauses_without_retry(tmp_path: Path, status: int) -> None:
    source = _source()
    workspace, repository = _workspace_with_sources(tmp_path, (source,))
    clock = SimulatedClock(TIMESTAMP)
    retriever, port = _retriever(workspace, repository, source, clock)
    try:
        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://example.com/robots.txt").mock(return_value=_robots_response())
            feed = mock.get("https://example.com/feed").mock(
                return_value=httpx.Response(
                    status,
                    headers={"content-type": "text/plain"},
                    text="permission denied",
                )
            )
            result = retriever.probe(probe_id=f"permission-{status}")
        assert feed.call_count == 1
        assert result.result_class is FetchResultClass.FAILED
        assert result.attempt.retry_at is None
        assert result.error_code == f"http_{status}"
        assert repository.get_source(source.source_id) is not None
        assert repository.get_source(source.source_id).enabled is False  # type: ignore[union-attr]
        incidents = repository.list_incidents(recovery_status=RecoveryStatus.PAUSED.value)
        assert len(incidents) == 1
        assert incidents[0].taxonomy == "http_permission_denied"
        assert incidents[0].disposition.value == "PAUSE"

        with respx.mock(assert_all_called=True):
            paused = retriever.probe(probe_id=f"permission-{status}-no-replay")
        assert paused.error_code == "source_paused"
        assert paused.request_count == 0
        assert paused.attempt.retry_at is None
    finally:
        port.close()
        repository.close()


def test_w5_unknown_acceptance_never_replays(tmp_path: Path) -> None:
    source = _source()
    _, repository = _workspace_with_sources(tmp_path, (source,))
    task = _task_fixture(repository)
    attempt = FetchAttempt(
        attempt_id="unknown-attempt",
        task_id=task.task_id,
        attempt_no=1,
        started_at=TIMESTAMP,
        finished_at=TIMESTAMP,
        result_class=FetchResultClass.FAILED,
        http_summary=HttpSummary(),
        error_code="provider_result_unknown",
    )
    try:
        decision = RecoveryCoordinator(repository).record_unknown_acceptance(
            attempt,
            SourceCursor(source_id=source.source_id),
        )
        assert decision.result_class is FetchResultClass.UNKNOWN_ACCEPTANCE
        stored_attempt = repository.get_fetch_attempt(attempt.attempt_id)
        assert stored_attempt is not None
        assert stored_attempt.result_class is FetchResultClass.UNKNOWN_ACCEPTANCE
        paused_task = repository.get_fetch_task(task.task_id)
        assert paused_task is not None
        assert paused_task.state.value == "paused"
        assert (
            repository.claim_fetch_tasks(
                owner="new-owner",
                now="2026-09-13T00:01:00+00:00",
                lease_seconds=30,
                limit=1,
            )
            == []
        )
        incidents = repository.list_incidents()
        assert len(incidents) == 1
        assert incidents[0].taxonomy == "unknown_acceptance"
        assert incidents[0].disposition.value == "ESCALATE"
        assert incidents[0].recovery_status is RecoveryStatus.OPEN
    finally:
        repository.close()


def test_w5_incidents_and_notifications_aggregate_with_a_silence_window(
    tmp_path: Path,
) -> None:
    source = _source()
    _, repository = _workspace_with_sources(tmp_path, (source,))
    task = _task_fixture(repository)
    aggregation_key = "source:source-1:http_5xx_retry"

    def record(
        *,
        attempt_no: int,
        when: str,
        incident_id: str,
        event_id: str,
    ) -> None:
        attempt = FetchAttempt(
            attempt_id=f"aggregation-attempt-{attempt_no}",
            task_id=task.task_id,
            attempt_no=attempt_no,
            started_at=when,
            finished_at=when,
            result_class=FetchResultClass.RETRYABLE,
            http_summary=HttpSummary(status_code=503),
            error_code="http_503",
        )
        incident = AutomationIncident(
            incident_id=incident_id,
            taxonomy="http_5xx_retry",
            scope="source",
            source_id=source.source_id,
            window_id=task.window_id,
            disposition=IncidentDisposition.RETRY,
            related_attempt_ids=[attempt.attempt_id],
            recovery_status=RecoveryStatus.OPEN,
            opened_at=when,
            occurrence_count=1,
            last_seen_at=when,
            aggregation_key=aggregation_key,
        )
        event = NotificationEvent(
            event_id=event_id,
            event_type="http_5xx_retry",
            severity=NotificationSeverity.WARNING,
            idempotency_key=f"aggregation-key-{event_id}",
            payload_summary=NotificationPayloadSummary(
                source_id=source.source_id,
                window_id=task.window_id,
                incident_id=incident_id,
                aggregation_key=aggregation_key,
                reason_code="http_5xx_retry",
                count=1,
                first_seen_at=when,
                last_seen_at=when,
            ),
            channel="file",
        )
        repository.record_recovery_outcome(
            attempt,
            SourceCursor(source_id=source.source_id),
            None,
            incident,
            event,
            silence_window_seconds=300,
        )

    record(
        attempt_no=1,
        when=TIMESTAMP,
        incident_id="aggregation-incident-1",
        event_id="aggregation-event-1",
    )
    record(
        attempt_no=2,
        when="2026-09-13T00:01:00+00:00",
        incident_id="aggregation-incident-2",
        event_id="aggregation-event-2",
    )
    incidents = repository.list_incidents()
    notifications = repository.list_notifications()
    assert len(incidents) == 1
    assert incidents[0].incident_id == "aggregation-incident-1"
    assert incidents[0].occurrence_count == 2
    assert incidents[0].last_seen_at == "2026-09-13T00:01:00+00:00"
    assert incidents[0].related_attempt_ids == [
        "aggregation-attempt-1",
        "aggregation-attempt-2",
    ]
    assert len(notifications) == 1
    assert notifications[0].event_id == "aggregation-event-1"
    assert notifications[0].payload_summary.count == 2
    assert notifications[0].payload_summary.last_seen_at == "2026-09-13T00:01:00+00:00"

    record(
        attempt_no=3,
        when="2026-09-13T00:06:01+00:00",
        incident_id="aggregation-incident-3",
        event_id="aggregation-event-3",
    )
    assert len(repository.list_incidents()) == 2
    assert len(repository.list_notifications()) == 2

    concurrent_key = "source:source-1:concurrent_failure"

    def concurrent_create(index: int) -> AutomationIncident:
        return repository.create_incident(
            AutomationIncident(
                incident_id=f"concurrent-incident-{index}",
                taxonomy="concurrent_failure",
                scope="source",
                source_id=source.source_id,
                disposition=IncidentDisposition.DEGRADE,
                related_attempt_ids=[],
                recovery_status=RecoveryStatus.OPEN,
                opened_at="2026-09-13T00:10:00+00:00",
                aggregation_key=concurrent_key,
            ),
            silence_window_seconds=300,
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            concurrent_results = list(executor.map(concurrent_create, (1, 2)))
        concurrent_incidents = [
            incident
            for incident in repository.list_incidents()
            if incident.taxonomy == "concurrent_failure"
        ]
        assert len(concurrent_results) == 2
        assert len(concurrent_incidents) == 1
        assert concurrent_incidents[0].occurrence_count == 2
    finally:
        repository.close()


def test_w5_sent_file_notification_payload_is_immutable_after_same_window_occurrence(
    tmp_path: Path,
) -> None:
    source = _source()
    workspace, repository = _workspace_with_sources(tmp_path, (source,))
    task = _task_fixture(repository)
    clock = SimulatedClock(TIMESTAMP)
    try:
        coordinator = RecoveryCoordinator(repository, clock=clock)
        coordinator.persist_attempt(
            _retryable_attempt(
                task,
                attempt_id="sent-file-attempt-1",
                attempt_no=1,
                when=TIMESTAMP,
            ),
            SourceCursor(source_id=source.source_id),
        )
        notifier = FileOutboxNotifier(workspace, repository, clock=clock)
        first_event = repository.list_notifications()[0]
        sent = notifier.deliver(first_event)
        first_body = (workspace / "outbox" / "events" / f"{first_event.event_id}.json").read_bytes()
        assert sent.delivery_state.value == "sent"
        assert sent.payload_summary.count == 1

        clock.advance_by(timedelta(seconds=60))
        coordinator.persist_attempt(
            _retryable_attempt(
                task,
                attempt_id="sent-file-attempt-2",
                attempt_no=2,
                when=clock.now_iso(),
            ),
            SourceCursor(source_id=source.source_id),
        )

        stored = repository.get_notification(first_event.event_id)
        assert stored is not None
        assert stored.delivery_state.value == "sent"
        assert stored.payload_summary.count == 1
        assert len(repository.list_notifications()) == 1
        assert json.loads(first_body)["payload_summary"]["count"] == 1
        assert (
            workspace / "outbox" / "events" / f"{first_event.event_id}.json"
        ).read_bytes() == first_body
        incidents = repository.list_incidents()
        assert len(incidents) == 1
        assert incidents[0].occurrence_count == 2
    finally:
        repository.close()


def test_w5_sent_webhook_notification_payload_is_immutable_after_same_window_occurrence(
    tmp_path: Path,
) -> None:
    source = _source()
    _, repository = _workspace_with_sources(tmp_path, (source,))
    task = _task_fixture(repository)
    clock = SimulatedClock(TIMESTAMP)
    _record_recovery_event(
        repository,
        source,
        task,
        when=TIMESTAMP,
        attempt_no=1,
        incident_id="sent-webhook-incident-1",
        event_id="sent-webhook-event-1",
        channel="webhook",
    )
    transport = FixtureWebhookPort(
        [FixtureWebhookResult(response=WebhookResponse(204, {}, "https://hooks.example.com/"))]
    )
    notifier = WebhookNotifier(
        WebhookEndpoint("https://hooks.example.com/notify", ("hooks.example.com",)),
        transport,
        repository,
        resolver=PublicFixtureResolver(),
        clock=clock,
    )
    try:
        sent = notifier.deliver("sent-webhook-event-1")
        first_body = transport.calls[0][1]
        assert sent.delivery_state.value == "sent"
        assert sent.payload_summary.count == 1

        clock.advance_by(timedelta(seconds=60))
        _record_recovery_event(
            repository,
            source,
            task,
            when=clock.now_iso(),
            attempt_no=2,
            incident_id="sent-webhook-incident-2",
            event_id="sent-webhook-event-2",
            channel="webhook",
        )

        stored = repository.get_notification("sent-webhook-event-1")
        assert stored is not None
        assert stored.delivery_state.value == "sent"
        assert stored.payload_summary.count == 1
        assert len(repository.list_notifications()) == 1
        assert transport.calls[0][1] == first_body
        assert json.loads(first_body)["payload_summary"]["count"] == 1
        incidents = repository.list_incidents()
        assert len(incidents) == 1
        assert incidents[0].occurrence_count == 2
    finally:
        repository.close()


def test_w5_acknowledged_notification_payload_is_immutable_after_same_window_occurrence(
    tmp_path: Path,
) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, (_source(),))
    source = _source()
    task = _task_fixture(repository)
    try:
        _record_recovery_event(
            repository,
            source,
            task,
            when=TIMESTAMP,
            attempt_no=1,
            incident_id="ack-event-incident-1",
            event_id="ack-event-1",
        )
        with sqlite3.connect(workspace / "state.sqlite3") as connection:
            connection.execute(
                "UPDATE notification_events SET delivery_state = 'acknowledged', "
                "acknowledged_at = ? WHERE event_id = ?",
                (TIMESTAMP, "ack-event-1"),
            )

        _record_recovery_event(
            repository,
            source,
            task,
            when="2026-09-13T00:01:00+00:00",
            attempt_no=2,
            incident_id="ack-event-incident-2",
            event_id="ack-event-2",
        )
        stored = repository.get_notification("ack-event-1")
        assert stored is not None
        assert stored.delivery_state.value == "acknowledged"
        assert stored.payload_summary.count == 1
        assert len(repository.list_notifications()) == 1
        incidents = repository.list_incidents()
        assert len(incidents) == 1
        assert incidents[0].occurrence_count == 2
    finally:
        repository.close()


def test_w5_pending_and_failed_notification_merge_delivers_final_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, (_source(),))
    source = _source()
    task = _task_fixture(repository)
    clock = SimulatedClock(TIMESTAMP)
    try:
        _record_recovery_event(
            repository,
            source,
            task,
            when=TIMESTAMP,
            attempt_no=1,
            incident_id="pending-incident-1",
            event_id="pending-event-1",
        )
        clock.advance_by(timedelta(seconds=30))
        _record_recovery_event(
            repository,
            source,
            task,
            when=clock.now_iso(),
            attempt_no=2,
            incident_id="pending-incident-2",
            event_id="pending-event-2",
        )
        notifier = FileOutboxNotifier(workspace, repository, clock=clock)
        pending = repository.get_notification("pending-event-1")
        assert pending is not None
        assert pending.delivery_state.value == "pending"
        assert pending.payload_summary.count == 2
        delivered_pending = notifier.deliver(pending)
        pending_body = json.loads(
            (workspace / "outbox" / "events" / "pending-event-1.json").read_text(encoding="utf-8")
        )
        assert delivered_pending.delivery_state.value == "sent"
        assert delivered_pending.payload_summary.count == 2
        assert pending_body["payload_summary"]["count"] == 2

        _record_recovery_event(
            repository,
            source,
            task,
            when=clock.now_iso(),
            attempt_no=3,
            incident_id="failed-incident-1",
            event_id="failed-event-1",
            aggregation_key="source:source-1:failed_case",
        )
        failed_notifier = FileOutboxNotifier(workspace, repository, clock=clock)

        def fail_once(current: NotificationEvent) -> None:
            del current
            raise OSError("fixture disk full")

        with monkeypatch.context() as patch:
            patch.setattr(failed_notifier, "_write_atomically", fail_once)
            first_failed = failed_notifier.deliver("failed-event-1")
        assert first_failed.delivery_state.value == "failed"
        assert first_failed.payload_summary.count == 1

        clock.advance_by(timedelta(seconds=30))
        _record_recovery_event(
            repository,
            source,
            task,
            when=clock.now_iso(),
            attempt_no=4,
            incident_id="failed-incident-2",
            event_id="failed-event-2",
            aggregation_key="source:source-1:failed_case",
        )
        merged_failed = repository.get_notification("failed-event-1")
        assert merged_failed is not None
        assert merged_failed.delivery_state.value == "failed"
        assert merged_failed.payload_summary.count == 2
        delivered_failed = failed_notifier.deliver(merged_failed, force=True)
        failed_body = json.loads(
            (workspace / "outbox" / "events" / "failed-event-1.json").read_text(encoding="utf-8")
        )
        assert delivered_failed.delivery_state.value == "sent"
        assert delivered_failed.attempt_count == 2
        assert delivered_failed.payload_summary.count == 2
        assert failed_body["payload_summary"]["count"] == 2
        assert len(repository.list_notifications()) == 2
    finally:
        repository.close()


def test_w5_notification_delivery_race_fails_closed_on_payload_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, (_source(),))
    source = _source()
    task = _task_fixture(repository)
    clock = SimulatedClock(TIMESTAMP)
    delivery_started = Event()
    release_delivery = Event()
    try:
        _record_recovery_event(
            repository,
            source,
            task,
            when=TIMESTAMP,
            attempt_no=1,
            incident_id="race-incident-1",
            event_id="race-event-1",
        )
        notifier = FileOutboxNotifier(workspace, repository, clock=clock)
        original_write = notifier._write_atomically

        def paused_write(event: NotificationEvent) -> None:
            delivery_started.set()
            assert release_delivery.wait(timeout=5)
            original_write(event)

        monkeypatch.setattr(notifier, "_write_atomically", paused_write)
        with ThreadPoolExecutor(max_workers=2) as executor:
            delivery_future = executor.submit(notifier.deliver, "race-event-1")
            assert delivery_started.wait(timeout=5)
            occurrence_future = executor.submit(
                _record_recovery_event,
                repository,
                source,
                task,
                when="2026-09-13T00:01:00+00:00",
                attempt_no=2,
                incident_id="race-incident-2",
                event_id="race-event-2",
            )
            occurrence_future.result(timeout=5)
            release_delivery.set()
            result = delivery_future.result(timeout=5)

        assert result.delivery_state.value == "failed"
        assert result.last_error_code == "notification_payload_changed_during_delivery"
        stored = repository.get_notification("race-event-1")
        assert stored is not None
        assert stored.delivery_state.value == "failed"
        assert stored.payload_summary.count == 2
        assert stored.attempt_count == 1
        body = json.loads(
            (workspace / "outbox" / "events" / "race-event-1.json").read_text(encoding="utf-8")
        )
        assert body["payload_summary"]["count"] == 1
        assert len(repository.list_notifications()) == 1
        assert len(repository.list_incidents()) == 2
        assert any(
            incident.taxonomy == "notification_payload_changed_during_delivery"
            for incident in repository.list_incidents()
        )

        # The stale file is retained as evidence and the next delivery fails
        # closed rather than claiming that the new DB payload was delivered.
        retry = notifier.deliver(stored, force=True)
        assert retry.delivery_state.value == "failed"
        assert retry.last_error_code == "notification_content_conflict"
    finally:
        repository.close()


def test_w5_task_retry_budget_terminalizes_expired_lease(tmp_path: Path) -> None:
    source = _source()
    _, repository = _workspace_with_sources(tmp_path, (source,))
    task = _task_fixture(repository)
    try:
        claimed = repository.claim_fetch_tasks(
            owner="bounded-owner",
            now=TIMESTAMP,
            lease_seconds=30,
            limit=1,
            max_attempts=1,
        )
        assert len(claimed) == 1
        assert claimed[0].attempt_count == 1
        assert (
            repository.reclaim_expired_leases(now="2026-09-13T00:00:30+00:00", max_attempts=1) == 1
        )
        terminal = repository.get_fetch_task(task.task_id)
        assert terminal is not None
        assert terminal.state.value == "failed"
        assert terminal.lease_owner is None
        assert terminal.lease_until is None
        exhausted = [
            incident
            for incident in repository.list_incidents()
            if incident.taxonomy == "retry_exhausted"
        ]
        assert len(exhausted) == 1
        assert exhausted[0].disposition.value == "ESCALATE"
        assert (
            repository.claim_fetch_tasks(
                owner="new-owner",
                now="2026-09-13T00:01:00+00:00",
                lease_seconds=30,
                limit=1,
                max_attempts=1,
            )
            == []
        )
        assert (
            len(
                [
                    incident
                    for incident in repository.list_incidents()
                    if incident.taxonomy == "retry_exhausted"
                ]
            )
            == 1
        )
    finally:
        repository.close()


def test_w5_file_outbox_failure_is_durable_and_state_neutral(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, (_source(),))
    clock = SimulatedClock(TIMESTAMP)
    event = NotificationEvent(
        event_id="outbox-event",
        event_type="daemon_abnormal_exit",
        severity=NotificationSeverity.CRITICAL,
        idempotency_key="outbox-key",
        payload_summary=NotificationPayloadSummary(),
        channel="file",
    )
    repository.create_notification(event)
    notifier = FileOutboxNotifier(workspace, repository, clock=clock)
    try:
        with sqlite3.connect(workspace / "state.sqlite3") as connection:
            before_state = (
                connection.execute("SELECT COUNT(*) FROM canonical_revisions").fetchone()[0],
                connection.execute("SELECT COUNT(*) FROM report_builds").fetchone()[0],
            )

        def fail_write(current: NotificationEvent) -> None:
            del current
            raise OSError("disk full")

        with monkeypatch.context() as patch:
            patch.setattr(notifier, "_write_atomically", fail_write)
            failed = notifier.deliver(event)

        assert failed.delivery_state.value == "failed"
        assert failed.attempt_count == 1
        assert failed.last_error_code == "notification_write_failed"
        assert failed.next_attempt_at == "2026-09-13T00:01:00+00:00"
        assert not (workspace / "outbox" / "events" / "outbox-event.json").exists()
        incidents = repository.list_incidents()
        assert len(incidents) == 1
        assert incidents[0].taxonomy == "notification_write_failed"

        with sqlite3.connect(workspace / "state.sqlite3") as connection:
            after_state = (
                connection.execute("SELECT COUNT(*) FROM canonical_revisions").fetchone()[0],
                connection.execute("SELECT COUNT(*) FROM report_builds").fetchone()[0],
            )
        assert after_state == before_state

        assert notifier.deliver(failed).attempt_count == 1
        sent = notifier.deliver(failed, force=True)
        assert sent.delivery_state.value == "sent"
        assert sent.attempt_count == 2
        sent_again = notifier.deliver(sent)
        assert sent_again == sent
        assert sent_again.attempt_count == 2
        payload = json.loads(
            (workspace / "outbox" / "events" / "outbox-event.json").read_text(encoding="utf-8")
        )
        assert payload["event_id"] == event.event_id
        assert "raw" not in payload
    finally:
        repository.close()


def test_w5_file_outbox_failure_budget_is_terminal_and_non_recursive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, (_source(),))
    event = NotificationEvent(
        event_id="bounded-outbox-event",
        event_type="daemon_abnormal_exit",
        severity=NotificationSeverity.CRITICAL,
        idempotency_key="bounded-outbox-key",
        payload_summary=NotificationPayloadSummary(),
        channel="file",
    )
    repository.create_notification(event)
    notifier = FileOutboxNotifier(
        workspace,
        repository,
        clock=SimulatedClock(TIMESTAMP),
        policy=RecoveryPolicy(max_outbox_attempts=2, retry_base_seconds=1, retry_max_seconds=10),
    )

    def fail_write(current: NotificationEvent) -> None:
        del current
        raise OSError("disk full")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(notifier, "_write_atomically", fail_write)
            first = notifier.deliver(event)
            second = notifier.deliver(first, force=True)
            third = notifier.deliver(second, force=True)

        assert first.delivery_state.value == "failed"
        assert first.attempt_count == 1
        assert first.next_attempt_at == "2026-09-13T00:00:01+00:00"
        assert second.delivery_state.value == "failed"
        assert second.attempt_count == 2
        assert second.next_attempt_at is None
        assert third == second
        assert len(repository.list_notifications()) == 1
        incidents = repository.list_incidents()
        assert len(incidents) == 1
        assert incidents[0].taxonomy == "notification_write_failed"
        assert incidents[0].occurrence_count == 2
        assert incidents[0].disposition.value == "ESCALATE"
    finally:
        repository.close()


def test_w5_outbox_retry_missing_event_is_rejected(tmp_path: Path) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, ())
    repository.close()

    result = CliRunner().invoke(
        app,
        [
            "--workspace",
            str(workspace),
            "automation",
            "outbox",
            "retry",
            "missing-event",
            "--json",
        ],
    )

    assert result.exit_code != 0
    assert json.loads(result.stdout)["status"] == "not_found"


@pytest.mark.parametrize(
    ("fixture_kind", "status", "expected_state", "expected_error", "expected_taxonomy", "next_at"),
    (
        ("success", 204, "sent", None, None, None),
        (
            "timeout",
            None,
            "failed",
            "webhook_transport_error",
            "webhook_delivery_failed",
            "2026-09-13T00:01:00+00:00",
        ),
        (
            "server_error",
            503,
            "failed",
            "webhook_http_503",
            "webhook_delivery_failed",
            "2026-09-13T00:01:00+00:00",
        ),
        (
            "rate_limited",
            429,
            "failed",
            "webhook_http_429",
            "webhook_delivery_failed",
            "2026-09-13T00:00:17+00:00",
        ),
        ("unauthorized", 401, "failed", "webhook_http_401", "webhook_permission_denied", None),
        ("forbidden", 403, "failed", "webhook_http_403", "webhook_permission_denied", None),
        ("unknown_acceptance", None, "failed", "unknown_acceptance", "unknown_acceptance", None),
    ),
)
def test_w5_webhook_fixture_protocol_is_bounded_and_durable(
    tmp_path: Path,
    fixture_kind: str,
    status: int | None,
    expected_state: str,
    expected_error: str | None,
    expected_taxonomy: str | None,
    next_at: str | None,
) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, (_source(),))
    event = NotificationEvent(
        event_id=f"webhook-{fixture_kind}",
        event_type="http_5xx_retry",
        severity=NotificationSeverity.ERROR,
        idempotency_key=f"webhook-key-{fixture_kind}",
        payload_summary=NotificationPayloadSummary(
            source_id="source-1",
            reason_code="http_5xx_retry",
            count=1,
        ),
        channel="webhook",
    )
    repository.create_notification(event)
    endpoint_url = "https://hooks.example.com/notify"
    if fixture_kind == "timeout":
        fixture = FixtureWebhookResult(error=TimeoutError("fixture timeout"))
    elif fixture_kind == "unknown_acceptance":
        fixture = FixtureWebhookResult(
            error=WebhookUnknownAcceptanceError("request may have been accepted")
        )
    else:
        headers = {"Retry-After": "17"} if fixture_kind == "rate_limited" else {}
        fixture = FixtureWebhookResult(
            response=WebhookResponse(status or 204, headers, endpoint_url)
        )
    transport = FixtureWebhookPort([fixture])
    notifier = WebhookNotifier(
        WebhookEndpoint(endpoint_url, ("hooks.example.com",)),
        transport,
        repository,
        resolver=PublicFixtureResolver(),
        clock=SimulatedClock(TIMESTAMP),
        policy=RecoveryPolicy(retry_base_seconds=60, retry_max_seconds=300),
    )

    try:
        result = notifier.deliver(event)
        assert result.delivery_state.value == expected_state
        assert result.last_error_code == expected_error
        assert result.next_attempt_at == next_at
        assert len(transport.calls) == 1
        target, body, headers = transport.calls[0]
        assert target.url == endpoint_url
        assert headers["Idempotency-Key"] == event.idempotency_key
        encoded = json.loads(body)
        assert set(encoded) == {
            "schema_version",
            "event_id",
            "event_type",
            "severity",
            "idempotency_key",
            "payload_summary",
            "channel",
        }
        assert "raw" not in encoded
        assert "prompt" not in encoded
        assert "result" not in encoded
        incidents = repository.list_incidents()
        if expected_taxonomy is None:
            assert incidents == []
        else:
            assert len(incidents) == 1
            assert incidents[0].taxonomy == expected_taxonomy
    finally:
        repository.close()


def test_w5_webhook_policy_rejects_non_https_or_non_allowlisted_target(
    tmp_path: Path,
) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, (_source(),))
    event = NotificationEvent(
        event_id="webhook-policy-event",
        event_type="webhook_delivery",
        severity=NotificationSeverity.ERROR,
        idempotency_key="webhook-policy-key",
        payload_summary=NotificationPayloadSummary(),
        channel="webhook",
    )
    repository.create_notification(event)
    transport = FixtureWebhookPort(
        [FixtureWebhookResult(response=WebhookResponse(204, {}, "https://other.example/"))]
    )
    notifier = WebhookNotifier(
        WebhookEndpoint("http://hooks.example.com/notify", ("hooks.example.com",)),
        transport,
        repository,
        resolver=PublicFixtureResolver(),
        clock=SimulatedClock(TIMESTAMP),
    )
    try:
        result = notifier.deliver(event)
        assert result.delivery_state.value == "failed"
        assert result.last_error_code == "webhook_policy_rejected"
        assert result.next_attempt_at is None
        assert transport.calls == []
        incidents = repository.list_incidents()
        assert len(incidents) == 1
        assert incidents[0].taxonomy == "webhook_policy_rejected"
    finally:
        repository.close()


def test_w5_db_lock_is_explicit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, repository = _workspace_with_sources(tmp_path, ())

    def locked_commit(_: Session) -> None:
        raise OperationalError(
            "COMMIT",
            {},
            sqlite3.OperationalError("database is locked"),
        )

    monkeypatch.setattr(Session, "commit", locked_commit)
    try:
        with pytest.raises(AutomationRepositoryBusyError, match="writer is busy"):
            repository.create_source(_source())
        assert repository.get_source("source-1") is None
    finally:
        repository.close()


def test_w5_restart_marks_abnormal_and_reclaims_expired_leases(tmp_path: Path) -> None:
    source = _source()
    _, repository = _workspace_with_sources(tmp_path, (source,))
    task = _task_fixture(repository)
    repository.create_daemon_run(
        AutomationDaemonRun(
            daemon_id="old-daemon",
            owner="old-owner",
            state=DaemonState.RUNNING,
            started_at=TIMESTAMP,
            last_heartbeat_at=TIMESTAMP,
        )
    )
    repository.upsert_cursor(
        SourceCursor(
            source_id=source.source_id,
            breaker_state=BreakerState.HALF_OPEN,
            breaker_probe_until="2026-09-13T00:00:10+00:00",
        )
    )
    claimed = repository.claim_fetch_tasks(
        owner="old-owner",
        now=TIMESTAMP,
        lease_seconds=10,
        limit=1,
    )
    assert len(claimed) == 1
    assert claimed[0].task_id == task.task_id
    assert claimed[0].state.value == "leased"
    try:
        outcome = RecoveryCoordinator(
            repository,
            policy=RecoveryPolicy(breaker_open_seconds=30),
        ).recover_after_restart(
            owner="new-owner",
            now="2026-09-13T00:00:20+00:00",
        )
        assert outcome == {
            "abnormal_daemon_count": 1,
            "reclaimed_lease_count": 1,
            "recovered_breaker_count": 1,
        }
        old_run = repository.get_daemon_run("old-daemon")
        assert old_run is not None
        assert old_run.state is DaemonState.ABNORMAL
        assert old_run.stop_reason == "process_restart_without_graceful_stop"
        recovered_task = repository.get_fetch_task(task.task_id)
        assert recovered_task is not None
        assert recovered_task.state.value == "queued"
        cursor = repository.get_cursor(source.source_id)
        assert cursor is not None
        assert cursor.breaker_state is BreakerState.OPEN
        assert cursor.breaker_open_until == "2026-09-13T00:00:50+00:00"
        assert any(
            incident.taxonomy == "daemon_abnormal_exit" for incident in repository.list_incidents()
        )
    finally:
        repository.close()


def test_w5_fixed_clock_lifecycle_invocations_have_unique_run_ids(tmp_path: Path) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, ())
    clock = SimulatedClock(TIMESTAMP)
    scheduler_service = AutomationSchedulerService(repository, clock=clock)
    stop_event = Event()
    stop_event.set()

    def scheduler_factory(**kwargs: object) -> FixtureScheduler:
        del kwargs
        return FixtureScheduler()

    try:
        for owner in ("same-owner", "same-owner"):
            DaemonLifecycleService(
                repository,
                scheduler_service,
                owner=owner,
                clock=clock,
            ).run(stop_event=stop_event, scheduler_factory=scheduler_factory)
        runs = repository.list_daemon_runs()
        assert len(runs) == 2
        assert len({run.daemon_id for run in runs}) == 2
        assert all(run.state is DaemonState.STOPPED for run in runs)
        assert all(run.started_at == TIMESTAMP and run.stopped_at == TIMESTAMP for run in runs)
    finally:
        repository.close()


def test_w5_daemon_shutdown_releases_only_owner_leases(tmp_path: Path) -> None:
    source = _source()
    workspace, repository = _workspace_with_sources(tmp_path, (source,))
    task = _task_fixture(repository)
    clock = SimulatedClock(TIMESTAMP)
    claimed = repository.claim_fetch_tasks(
        owner="daemon-owner",
        now=TIMESTAMP,
        lease_seconds=30,
        limit=1,
    )
    assert claimed and claimed[0].task_id == task.task_id
    stop_event = Event()
    stop_event.set()
    scheduler_service = AutomationSchedulerService(repository, clock=clock)

    def scheduler_factory(**kwargs: object) -> FixtureScheduler:
        del kwargs
        return FixtureScheduler()

    try:
        result = DaemonLifecycleService(
            repository,
            scheduler_service,
            owner="daemon-owner",
            clock=clock,
        ).run(stop_event=stop_event, scheduler_factory=scheduler_factory)
        assert result.stopped is True
        released = repository.get_fetch_task(task.task_id)
        assert released is not None
        assert released.state.value == "queued"
        runs = repository.list_daemon_runs()
        assert len(runs) == 1
        assert runs[0].state is DaemonState.STOPPED
        assert runs[0].stopped_at == TIMESTAMP

        def failing_scheduler_factory(**kwargs: object) -> FixtureScheduler:
            del kwargs
            return FixtureScheduler(fail_on_start=True)

        with pytest.raises(RuntimeError, match="fixture scheduler start failed"):
            DaemonLifecycleService(
                repository,
                scheduler_service,
                owner="exploding-owner",
                clock=clock,
            ).run(stop_event=stop_event, scheduler_factory=failing_scheduler_factory)
        abnormal = [run for run in repository.list_daemon_runs() if run.owner == "exploding-owner"]
        assert len(abnormal) == 1
        assert abnormal[0].state is DaemonState.ABNORMAL
        assert abnormal[0].stop_reason == "runtimeerror"
    finally:
        repository.close()


def test_w5_service_templates_are_portable_and_pure(tmp_path: Path) -> None:
    for platform in (ServicePlatform.LAUNCHD, ServicePlatform.SYSTEMD):
        content = render_service_template(platform)
        assert "__IRH_EXECUTABLE__" in content
        assert "__IRH_WORKSPACE__" in content
        assert "__IRH_LOG_DIR__" in content
        assert "/Users/" not in content
        assert "secret" not in content.lower()
        assert "systemctl enable" not in content.lower()
        assert "systemctl start" not in content.lower()
        assert "launchctl load" not in content.lower()
        assert "launchctl start" not in content.lower()
        output = write_service_template(platform, tmp_path / f"{platform.value}.tmpl")
        assert output.read_text(encoding="utf-8") == content


def test_w5_doctor_reports_durable_automation_checks(tmp_path: Path) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, (_source(),))
    repository.create_schedule(
        AutomationSchedule(
            schedule_id="doctor-schedule",
            topic_id="topic-1",
            trigger_rule="0 * * * *",
        )
    )
    repository.close()

    result = CliRunner().invoke(
        app,
        ["--workspace", str(workspace), "doctor", "--json"],
    )

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["status"] == "ok"
    automation = payload["checks"]["automation"]
    assert automation["healthy"] is True
    assert automation["owner_lock"]["available"] is True
    assert automation["schedule_drift"] == {
        "checked_count": 1,
        "invalid_count": 0,
        "invalid": [],
        "healthy": True,
    }
    assert automation["stale_leases"] == {"count": 0, "healthy": True}
    assert automation["breaker"]["open_count"] == 0
    assert automation["breaker"]["half_open_count"] == 0
    assert automation["outbox"]["failed_count"] == 0
    assert automation["disk"]["free_bytes"] > 0


def test_w5_downgrade_refuses_non_empty_w5_without_partial_drop(tmp_path: Path) -> None:
    workspace, repository = _workspace_with_sources(tmp_path, (_source(),))
    try:
        repository.upsert_cursor(SourceCursor(source_id="source-1"))
        with pytest.raises(RuntimeError, match="Refusing lossy downgrade"):
            downgrade_migrations(
                db_path=workspace / "state.sqlite3", target="0005_batch_dedup_triage"
            )
        assert get_current_revision(db_path=workspace / "state.sqlite3") == (
            "0006_recovery_incident_outbox"
        )
        with sqlite3.connect(workspace / "state.sqlite3") as connection:
            columns = {row[1] for row in connection.execute("PRAGMA table_info(source_cursors)")}
            table = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='automation_daemon_runs'"
            ).fetchone()
        assert "breaker_probe_until" in columns
        assert table == ("automation_daemon_runs",)
    finally:
        repository.close()
