"""Integration tests for the MVP v0.2 W1 automation repository."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from irh.application.backup import backup_workspace
from irh.application.restore import restore_workspace
from irh.application.workspace import init_workspace
from irh.contracts.automation import (
    AutomationIncident,
    AutomationMetrics,
    AutomationSchedule,
    FetchAttempt,
    FetchResultClass,
    FetchTask,
    HttpSummary,
    IncidentDisposition,
    IngestionBatch,
    MetricRatio,
    NotificationEvent,
    NotificationPayloadSummary,
    NotificationSeverity,
    ScheduledWindow,
    SourceCursor,
    SourceDefinition,
    SourceType,
)
from irh.contracts.retrieval import RobotsSnapshot
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.persistence.database import get_current_revision
from irh.ports.automation import (
    AutomationConflictError,
    AutomationNotFoundError,
)

TIMESTAMP = "2026-09-13T00:00:00+00:00"


def _source() -> SourceDefinition:
    return SourceDefinition(
        source_id="source-1",
        source_type=SourceType.RSS,
        seed_url="https://example.com/feed",
        allowed_hosts=["example.com"],
        schedule="0 * * * *",
    )


def _schedule() -> AutomationSchedule:
    return AutomationSchedule(
        schedule_id="schedule-1",
        topic_id="topic-1",
        trigger_rule="0 * * * *",
    )


def _window() -> ScheduledWindow:
    return ScheduledWindow(
        window_id="window-1",
        schedule_id="schedule-1",
        scheduled_for_utc=TIMESTAMP,
        idempotency_key="window-key-1",
        policy_version="1.0",
    )


def test_repository_round_trips_all_w1_contracts(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)

    try:
        source = repository.create_source(_source())
        schedule = repository.create_schedule(_schedule())
        window = repository.create_window(_window())
        task = repository.create_fetch_task(
            FetchTask(
                task_id="task-1",
                source_id=source.source_id,
                window_id=window.window_id,
                url=source.seed_url,
                canonical_url=source.seed_url,
            )
        )
        attempt = repository.create_fetch_attempt(
            FetchAttempt(
                attempt_id="attempt-1",
                task_id=task.task_id,
                attempt_no=1,
                started_at=TIMESTAMP,
                finished_at=TIMESTAMP,
                result_class=FetchResultClass.SUCCESS,
                http_summary=HttpSummary(status_code=200, content_length=42),
            )
        )
        batch = repository.create_ingestion_batch(
            IngestionBatch(
                batch_id="batch-1",
                window_id=window.window_id,
                candidate_count=2,
                exact_duplicate_count=1,
                success_count=1,
            )
        )
        incident = repository.create_incident(
            AutomationIncident(
                incident_id="incident-1",
                taxonomy="source_timeout",
                scope="source",
                source_id=source.source_id,
                window_id=window.window_id,
                disposition=IncidentDisposition.RETRY,
                related_attempt_ids=[attempt.attempt_id],
                opened_at=TIMESTAMP,
            )
        )
        event = repository.create_notification(
            NotificationEvent(
                event_id="event-1",
                event_type="source_timeout",
                severity=NotificationSeverity.WARNING,
                idempotency_key="event-key-1",
                payload_summary=NotificationPayloadSummary(source_id=source.source_id),
                channel="file",
            )
        )
        metrics = repository.create_metrics(
            AutomationMetrics(
                metric_id="metric-1",
                window_or_range="2026-09-13",
                window_denominator=1,
                automatic_start_count=1,
                source_coverage={"source-1": MetricRatio(numerator=1, denominator=1)},
                duplicate_suppression=MetricRatio(numerator=1, denominator=2),
            )
        )

        assert repository.get_source(source.source_id) == source
        assert repository.list_sources() == [source]
        assert repository.get_schedule(schedule.schedule_id) == schedule
        assert repository.list_schedules(active_only=True) == [schedule]
        assert repository.get_window(window.window_id) == window
        assert repository.get_fetch_task(task.task_id) == task
        assert repository.get_fetch_attempt(attempt.attempt_id) == attempt
        assert repository.get_cursor(source.source_id) is None
        assert repository.upsert_cursor(SourceCursor(source_id=source.source_id)) == SourceCursor(
            source_id=source.source_id
        )
        assert repository.get_cursor(source.source_id) == SourceCursor(source_id=source.source_id)
        assert repository.get_ingestion_batch(batch.batch_id) == batch
        assert repository.get_incident(incident.incident_id) == incident
        assert repository.get_notification(event.event_id) == event
        assert repository.get_metrics(metrics.metric_id) == metrics
    finally:
        repository.close()


def test_source_loopback_fixture_policy_round_trips_as_default_denied_flag(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    source = _source().model_copy(update={"allow_loopback_http_for_tests": True})
    try:
        assert repository.create_source(source) == source
        assert repository.get_source(source.source_id) == source
    finally:
        repository.close()

    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute(
            "SELECT allow_loopback_http_for_tests FROM source_definitions WHERE source_id = ?",
            (source.source_id,),
        ).fetchone() == (1,)


def test_robots_snapshot_round_trips_only_artifact_reference_and_policy_metadata(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    source = repository.create_source(_source())
    artifact = ArtifactStore(workspace).store(
        b"User-agent: *\nAllow: /\nCrawl-delay: 3\n",
        media_type="text/plain",
    )
    repository.register_artifact(artifact)
    snapshot = RobotsSnapshot(
        source_id=source.source_id,
        artifact_hash=artifact.sha256,
        fetched_at=TIMESTAMP,
        allowed=True,
        crawl_delay_seconds=3,
        request_rate_requests=2,
        request_rate_seconds=10,
    )
    try:
        assert repository.upsert_robots_snapshot(snapshot) == snapshot
        assert repository.get_robots_snapshot(source.source_id) == snapshot
    finally:
        repository.close()

    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        row = connection.execute(
            "SELECT artifact_hash, allowed, crawl_delay_seconds, request_rate_requests, "
            "request_rate_seconds FROM source_robots WHERE source_id = ?",
            (source.source_id,),
        ).fetchone()
    assert row == (artifact.sha256, 1, 3.0, 2, 10)


def test_fetch_outcome_persists_artifact_attempt_and_cursor_atomically(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    source = repository.create_source(_source())
    repository.create_schedule(_schedule())
    window = repository.create_window(_window())
    task = repository.create_fetch_task(
        FetchTask(
            task_id="outcome-task",
            source_id=source.source_id,
            window_id=window.window_id,
            url=source.seed_url,
            canonical_url=source.seed_url,
        )
    )
    artifact = ArtifactStore(workspace).store(b"feed", media_type="application/rss+xml")
    attempt = FetchAttempt(
        attempt_id="outcome-attempt",
        task_id=task.task_id,
        attempt_no=1,
        started_at=TIMESTAMP,
        finished_at=TIMESTAMP,
        result_class=FetchResultClass.SUCCESS,
        http_summary=HttpSummary(status_code=200, content_length=artifact.byte_size),
        artifact_hash=artifact.sha256,
    )
    try:
        repository.record_fetch_outcome(attempt, SourceCursor(source_id=source.source_id), artifact)
        assert repository.get_fetch_attempt(attempt.attempt_id) == attempt
        assert repository.get_cursor(source.source_id) == SourceCursor(source_id=source.source_id)

        missing_artifact = ArtifactStore(workspace).store(
            b"missing-task", media_type="application/rss+xml"
        )
        with pytest.raises(AutomationNotFoundError, match="Fetch task"):
            repository.record_fetch_outcome(
                attempt.model_copy(
                    update={"attempt_id": "missing-attempt", "task_id": "missing-task"}
                ),
                SourceCursor(source_id=source.source_id),
                missing_artifact,
            )
    finally:
        repository.close()

    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM fetch_attempts WHERE attempt_id = 'missing-attempt'"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT COUNT(*) FROM artifacts WHERE sha256 = ?", (missing_artifact.sha256,)
        ).fetchone() == (0,)


def test_window_and_notification_idempotency_is_deterministic(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)

    try:
        repository.create_schedule(_schedule())
        first = repository.create_window(_window())
        repeated = repository.create_window(_window())
        assert repeated == first

        with pytest.raises(AutomationConflictError, match="different idempotency"):
            repository.create_window(
                _window().model_copy(
                    update={"window_id": "window-2", "idempotency_key": "window-key-2"}
                )
            )

        event = NotificationEvent(
            event_id="event-1",
            event_type="source_paused",
            severity=NotificationSeverity.WARNING,
            idempotency_key="same-event",
            channel="file",
        )
        assert repository.create_notification(event) == event
        assert repository.create_notification(event) == event

        with pytest.raises(AutomationConflictError, match="different event ID"):
            repository.create_notification(event.model_copy(update={"event_id": "event-2"}))
    finally:
        repository.close()


def test_repository_persists_canonical_utc_seconds(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)

    try:
        repository.create_schedule(_schedule())
        normalized = ScheduledWindow(
            window_id="window-normalized",
            schedule_id="schedule-1",
            scheduled_for_utc="2026-09-14T08:00:00.987654+08:00",
            idempotency_key="window-normalized-key",
            policy_version="1.0",
        )
        assert normalized.scheduled_for_utc == "2026-09-14T00:00:00+00:00"
        assert repository.create_window(normalized) == normalized
        stored = repository.get_window(normalized.window_id)
        assert stored is not None
        assert stored.scheduled_for_utc == "2026-09-14T00:00:00+00:00"
    finally:
        repository.close()


def test_schedule_update_uses_compare_and_swap_version(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)

    try:
        schedule = repository.create_schedule(_schedule())
        paused = AutomationSchedule(
            **{
                **schedule.model_dump(mode="json"),
                "status": "paused",
                "version": 2,
            }
        )
        assert repository.update_schedule(paused, expected_version=1) == paused
        assert repository.get_schedule(schedule.schedule_id) == paused

        with pytest.raises(AutomationConflictError, match="version CAS"):
            repository.update_schedule(
                AutomationSchedule(
                    **{
                        **paused.model_dump(mode="json"),
                        "status": "active",
                        "version": 2,
                    }
                ),
                expected_version=1,
            )
    finally:
        repository.close()


def test_schedule_cas_has_one_winner_across_two_connections(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    setup_repository = SqlAlchemyAutomationRepository(workspace)
    schedule = setup_repository.create_schedule(_schedule())
    setup_repository.close()

    barrier = Barrier(2)

    def update_from_second_connection(status: str) -> str:
        repository = SqlAlchemyAutomationRepository(workspace)
        try:
            barrier.wait(timeout=10)
            replacement = AutomationSchedule(
                **{
                    **schedule.model_dump(mode="json"),
                    "status": status,
                    "version": 2,
                }
            )
            repository.update_schedule(replacement, expected_version=1)
            return "ok"
        except AutomationConflictError:
            return "conflict"
        finally:
            repository.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(update_from_second_connection, ("paused", "active")))

    assert sorted(outcomes) == ["conflict", "ok"]
    final_repository = SqlAlchemyAutomationRepository(workspace)
    try:
        final_schedule = final_repository.get_schedule(schedule.schedule_id)
        assert final_schedule is not None
        assert final_schedule.version == 2
        assert final_schedule.status.value in {"active", "paused"}
    finally:
        final_repository.close()


def test_foreign_keys_and_missing_records_fail_closed(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)

    try:
        with pytest.raises(AutomationConflictError):
            repository.create_window(_window())

        with pytest.raises(AutomationNotFoundError):
            repository.upsert_cursor(SourceCursor(source_id="missing-source"))

        with pytest.raises(AutomationNotFoundError):
            repository.create_fetch_attempt(
                FetchAttempt(
                    attempt_id="attempt-1",
                    task_id="missing-task",
                    attempt_no=1,
                    started_at=TIMESTAMP,
                    result_class=FetchResultClass.FAILED,
                )
            )

        with pytest.raises(AutomationNotFoundError):
            repository.create_ingestion_batch(
                IngestionBatch(batch_id="batch-1", window_id="missing-window")
            )
    finally:
        repository.close()


def test_database_uniqueness_and_check_constraints_are_enforced(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)

    try:
        source = repository.create_source(_source())
        repository.create_schedule(_schedule())
        window = repository.create_window(_window())
        task = repository.create_fetch_task(
            FetchTask(
                task_id="task-1",
                source_id=source.source_id,
                window_id=window.window_id,
                url=source.seed_url,
                canonical_url=source.seed_url,
            )
        )
        attempt = FetchAttempt(
            attempt_id="attempt-1",
            task_id=task.task_id,
            attempt_no=1,
            started_at=TIMESTAMP,
            result_class=FetchResultClass.SUCCESS,
        )
        batch = IngestionBatch(batch_id="batch-1", window_id=window.window_id)
        incident = AutomationIncident(
            incident_id="incident-1",
            taxonomy="timeout",
            scope="source",
            source_id=source.source_id,
            disposition=IncidentDisposition.RETRY,
            opened_at=TIMESTAMP,
        )
        metrics = AutomationMetrics(metric_id="metric-1", window_or_range="day")

        repository.create_fetch_attempt(attempt)
        repository.create_ingestion_batch(batch)
        repository.create_incident(incident)
        repository.create_metrics(metrics)

        for duplicate in (
            lambda: repository.create_source(_source()),
            lambda: repository.create_schedule(_schedule()),
            lambda: repository.create_fetch_task(task),
            lambda: repository.create_fetch_attempt(attempt),
            lambda: repository.create_ingestion_batch(batch),
            lambda: repository.create_incident(incident),
            lambda: repository.create_metrics(metrics),
        ):
            with pytest.raises(AutomationConflictError):
                duplicate()
    finally:
        repository.close()

    conn = sqlite3.connect(workspace / "state.sqlite3")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO source_definitions(source_id, source_type, seed_url, allowed_hosts, "
            "timezone, schedule, robots_policy, max_response_bytes, redirect_policy, "
            "retention_policy, enabled, policy_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "invalid-source",
                "rss",
                "https://example.com/feed",
                '["example.com"]',
                "UTC",
                "0 * * * *",
                "fail_closed",
                0,
                "same_host",
                "default",
                1,
                "1.0",
            ),
        )
    conn.close()


def test_window_idempotency_is_atomic_across_forty_connections(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    setup_repository = SqlAlchemyAutomationRepository(workspace)
    setup_repository.create_schedule(_schedule())
    setup_repository.close()
    barrier = Barrier(40)

    def create_from_second_connection(_: int) -> tuple[ScheduledWindow | None, Exception | None]:
        repository = SqlAlchemyAutomationRepository(workspace)
        try:
            barrier.wait(timeout=30)
            return repository.create_window(_window()), None
        except Exception as exc:  # Assertion below must expose every unexpected error.
            return None, exc
        finally:
            repository.close()

    with ThreadPoolExecutor(max_workers=40) as executor:
        outcomes = list(executor.map(create_from_second_connection, range(40)))

    errors = [error for _result, error in outcomes if error is not None]
    assert errors == []
    results = [result for result, _error in outcomes]
    assert all(result == results[0] for result in results)
    assert results[0] is not None

    conn = sqlite3.connect(workspace / "state.sqlite3")
    count = conn.execute("SELECT COUNT(*) FROM scheduled_windows").fetchone()[0]
    conn.close()
    assert count == 1


def test_concurrent_window_identity_conflict_is_stable(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    setup_repository = SqlAlchemyAutomationRepository(workspace)
    setup_repository.create_schedule(_schedule())
    setup_repository.close()
    barrier = Barrier(2)
    candidates = (
        _window().model_copy(update={"window_id": "window-a", "idempotency_key": "key-a"}),
        _window().model_copy(update={"window_id": "window-b", "idempotency_key": "key-b"}),
    )

    def create_candidate(candidate: ScheduledWindow) -> str:
        repository = SqlAlchemyAutomationRepository(workspace)
        try:
            barrier.wait(timeout=10)
            repository.create_window(candidate)
            return "ok"
        except AutomationConflictError:
            return "conflict"
        finally:
            repository.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(create_candidate, candidates))

    assert sorted(outcomes) == ["conflict", "ok"]


def test_notification_idempotency_is_atomic_across_forty_connections(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    barrier = Barrier(40)
    event = NotificationEvent(
        event_id="event-1",
        event_type="source_paused",
        severity=NotificationSeverity.WARNING,
        idempotency_key="event-key-1",
        channel="file",
    )

    def enqueue_from_second_connection(_: int) -> tuple[NotificationEvent | None, Exception | None]:
        repository = SqlAlchemyAutomationRepository(workspace)
        try:
            barrier.wait(timeout=30)
            return repository.create_notification(event), None
        except Exception as exc:  # Assertion below must expose every unexpected error.
            return None, exc
        finally:
            repository.close()

    with ThreadPoolExecutor(max_workers=40) as executor:
        outcomes = list(executor.map(enqueue_from_second_connection, range(40)))

    errors = [error for _result, error in outcomes if error is not None]
    assert errors == []
    results = [result for result, _error in outcomes]
    assert all(result == results[0] for result in results)
    assert results[0] == event

    conn = sqlite3.connect(workspace / "state.sqlite3")
    count = conn.execute("SELECT COUNT(*) FROM notification_events").fetchone()[0]
    conn.close()
    assert count == 1


def test_concurrent_notification_payload_conflict_is_stable(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    barrier = Barrier(2)
    events = (
        NotificationEvent(
            event_id="event-a",
            event_type="source_paused",
            severity=NotificationSeverity.WARNING,
            idempotency_key="same-key",
            channel="file",
        ),
        NotificationEvent(
            event_id="event-b",
            event_type="source_paused",
            severity=NotificationSeverity.ERROR,
            idempotency_key="same-key",
            channel="file",
        ),
    )

    def enqueue_candidate(event: NotificationEvent) -> str:
        repository = SqlAlchemyAutomationRepository(workspace)
        try:
            barrier.wait(timeout=10)
            repository.create_notification(event)
            return "ok"
        except AutomationConflictError:
            return "conflict"
        finally:
            repository.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(enqueue_candidate, events))

    assert sorted(outcomes) == ["conflict", "ok"]


def test_raw_sql_cannot_bypass_automation_state_checks(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    source = repository.create_source(_source())
    schedule = repository.create_schedule(_schedule())
    window = repository.create_window(_window())
    task = repository.create_fetch_task(
        FetchTask(
            task_id="task-1",
            source_id=source.source_id,
            window_id=window.window_id,
            url=source.seed_url,
            canonical_url=source.seed_url,
        )
    )
    repository.create_fetch_attempt(
        FetchAttempt(
            attempt_id="attempt-2",
            task_id=task.task_id,
            attempt_no=2,
            started_at=TIMESTAMP,
            result_class=FetchResultClass.SUCCESS,
        )
    )
    repository.create_incident(
        AutomationIncident(
            incident_id="incident-1",
            taxonomy="timeout",
            scope="source",
            source_id=source.source_id,
            window_id=window.window_id,
            disposition=IncidentDisposition.RETRY,
            opened_at=TIMESTAMP,
        )
    )
    repository.create_notification(
        NotificationEvent(
            event_id="event-1",
            event_type="source_paused",
            severity=NotificationSeverity.WARNING,
            idempotency_key="event-key-1",
            channel="file",
        )
    )
    cursor = repository.upsert_cursor(SourceCursor(source_id=source.source_id))
    repository.close()

    conn = sqlite3.connect(workspace / "state.sqlite3")
    conn.execute("PRAGMA foreign_keys = ON")

    def assert_rejected(statement: str, parameters: tuple[object, ...]) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(statement, parameters)
        conn.rollback()

    assert_rejected(
        "INSERT INTO source_definitions(source_id, source_type, seed_url, allowed_hosts, "
        "timezone, schedule, robots_policy, max_response_bytes, redirect_policy, "
        "retention_policy, enabled, policy_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "source-bad",
            "bogus",
            source.seed_url,
            '["example.com"]',
            "UTC",
            "0 * * * *",
            "fail_closed",
            1000,
            "same_host",
            "default",
            1,
            "1.0",
        ),
    )
    assert_rejected(
        "INSERT INTO automation_schedules(schedule_id, topic_id, trigger_rule, timezone, "
        "coalesce_policy, misfire_grace_seconds, mode, status, version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("schedule-bad-policy", "topic-1", "0 * * * *", "UTC", "bogus", 0, "shadow", "active", 1),
    )
    assert_rejected(
        "INSERT INTO automation_schedules(schedule_id, topic_id, trigger_rule, timezone, "
        "coalesce_policy, misfire_grace_seconds, mode, status, version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("schedule-bad-mode", "topic-1", "0 * * * *", "UTC", "latest", 0, "bogus", "active", 1),
    )
    assert_rejected(
        "UPDATE source_cursors SET breaker_state = 'open', breaker_open_until = NULL "
        "WHERE source_id = ?",
        (cursor.source_id,),
    )
    assert_rejected(
        "INSERT INTO scheduled_windows(window_id, schedule_id, scheduled_for_utc, started_at, "
        "ended_at, trigger_source, status, coverage, idempotency_key, policy_version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "window-bad-time",
            schedule.schedule_id,
            TIMESTAMP,
            "2026-09-13T01:00:00+00:00",
            TIMESTAMP,
            "schedule",
            "completed",
            "{}",
            "window-bad-time-key",
            "1.0",
        ),
    )
    assert_rejected(
        "INSERT INTO fetch_tasks(task_id, source_id, window_id, url, canonical_url, state, "
        "lease_owner, lease_until, attempt_count, priority) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "task-bad-lease",
            source.source_id,
            window.window_id,
            source.seed_url,
            source.seed_url,
            "leased",
            None,
            None,
            0,
            0,
        ),
    )
    assert_rejected(
        "INSERT INTO fetch_attempts(attempt_id, task_id, attempt_no, started_at, finished_at, "
        "result_class, http_summary, permission_or_cost_status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "attempt-bad-result",
            task.task_id,
            1,
            TIMESTAMP,
            TIMESTAMP,
            "bogus",
            "{}",
            "not_applicable",
        ),
    )
    assert_rejected(
        "INSERT INTO ingestion_batches(batch_id, window_id, candidate_count, "
        "exact_duplicate_count, near_duplicate_group_count, success_count, partial_count, "
        "failed_count, downstream_state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("batch-bad-counts", window.window_id, 1, 0, 0, 4, 0, 3, "not_started"),
    )
    assert_rejected(
        "INSERT INTO automation_incidents(incident_id, taxonomy, scope, source_id, window_id, "
        "disposition, related_attempt_ids, recovery_status, opened_at, resolved_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "incident-bad-disposition",
            "timeout",
            "source",
            source.source_id,
            window.window_id,
            "bogus",
            "[]",
            "open",
            TIMESTAMP,
            None,
        ),
    )
    assert_rejected(
        "INSERT INTO notification_events(event_id, event_type, severity, idempotency_key, "
        "payload_summary, channel, delivery_state, acknowledged_at, attempt_count) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "event-bad-severity",
            "incident",
            "bogus",
            "event-bad-key",
            "{}",
            "file",
            "pending",
            None,
            0,
        ),
    )
    assert_rejected(
        "INSERT INTO automation_metrics(metric_id, window_or_range, window_denominator, "
        "automatic_start_count, manual_start_count, source_coverage, duplicate_suppression, "
        "latency, retry, recovery, omissions) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("metric-bad-counts", "day", 1, 2, 0, "{}", "{}", "{}", "{}", "{}", "{}"),
    )
    conn.close()


def test_sqlite_rejects_garbage_in_every_persisted_utc_timestamp(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    source = repository.create_source(_source())
    repository.create_schedule(_schedule())
    window = repository.create_window(_window())
    task = repository.create_fetch_task(
        FetchTask(
            task_id="task-time-check",
            source_id=source.source_id,
            window_id=window.window_id,
            url=source.seed_url,
            canonical_url=source.seed_url,
        )
    )
    attempt = repository.create_fetch_attempt(
        FetchAttempt(
            attempt_id="attempt-time-check",
            task_id=task.task_id,
            attempt_no=1,
            started_at=TIMESTAMP,
            result_class=FetchResultClass.SUCCESS,
        )
    )
    incident = repository.create_incident(
        AutomationIncident(
            incident_id="incident-time-check",
            taxonomy="timeout",
            scope="source",
            source_id=source.source_id,
            window_id=window.window_id,
            disposition=IncidentDisposition.RETRY,
            opened_at=TIMESTAMP,
        )
    )
    event = repository.create_notification(
        NotificationEvent(
            event_id="event-time-check",
            event_type="source_paused",
            severity=NotificationSeverity.WARNING,
            idempotency_key="event-time-check-key",
            channel="file",
        )
    )
    repository.upsert_cursor(SourceCursor(source_id=source.source_id))
    repository.close()

    conn = sqlite3.connect(workspace / "state.sqlite3")
    conn.execute("PRAGMA foreign_keys = ON")

    def assert_rejected(statement: str, parameters: tuple[object, ...]) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(statement, parameters)
        conn.rollback()

    invalid_timestamps = (
        "not-a-timestamp",
        "2026-01-01",
        "2026-01-01 00:00:00",
        "2026-02-30T00:00:00+00:00",
        "2026-01-01T00:00:00+08:00",
        "2026-01-01T00:00:00.123+00:00",
    )
    for invalid in invalid_timestamps:
        for column in ("last_success_at", "last_attempt_at", "next_eligible_at"):
            assert_rejected(
                f"UPDATE source_cursors SET {column} = ? WHERE source_id = ?",
                (invalid, source.source_id),
            )
        assert_rejected(
            "UPDATE source_cursors SET breaker_state = 'open', breaker_open_until = ? "
            "WHERE source_id = ?",
            (invalid, source.source_id),
        )

        assert_rejected(
            "UPDATE scheduled_windows SET scheduled_for_utc = ? WHERE window_id = ?",
            (invalid, window.window_id),
        )
        assert_rejected(
            "UPDATE scheduled_windows SET status = 'running', started_at = ?, ended_at = NULL "
            "WHERE window_id = ?",
            (invalid, window.window_id),
        )
        assert_rejected(
            "UPDATE scheduled_windows SET status = 'completed', started_at = ?, ended_at = ? "
            "WHERE window_id = ?",
            (TIMESTAMP, invalid, window.window_id),
        )

        assert_rejected(
            "UPDATE fetch_tasks SET state = 'leased', lease_owner = 'worker', lease_until = ? "
            "WHERE task_id = ?",
            (invalid, task.task_id),
        )

        assert_rejected(
            "UPDATE fetch_attempts SET started_at = ? WHERE attempt_id = ?",
            (invalid, attempt.attempt_id),
        )
        assert_rejected(
            "UPDATE fetch_attempts SET finished_at = ? WHERE attempt_id = ?",
            (invalid, attempt.attempt_id),
        )
        assert_rejected(
            "UPDATE fetch_attempts SET retry_at = ? WHERE attempt_id = ?",
            (invalid, attempt.attempt_id),
        )

        assert_rejected(
            "UPDATE automation_incidents SET opened_at = ? WHERE incident_id = ?",
            (invalid, incident.incident_id),
        )
        assert_rejected(
            "UPDATE automation_incidents SET recovery_status = 'recovered', resolved_at = ? "
            "WHERE incident_id = ?",
            (invalid, incident.incident_id),
        )

        assert_rejected(
            "UPDATE notification_events SET delivery_state = 'acknowledged', acknowledged_at = ? "
            "WHERE event_id = ?",
            (invalid, event.event_id),
        )
    conn.close()


def test_automation_state_survives_backup_and_restore(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    repository.create_source(_source())
    repository.create_schedule(_schedule())
    repository.create_window(_window())
    repository.close()

    backup_dir = tmp_path / "backup"
    backup_workspace(workspace, backup_dir)
    restored = tmp_path / "restored"
    result = restore_workspace(backup_dir, restored)

    assert result.status == "ok"
    assert get_current_revision(db_path=restored / "state.sqlite3") == "0007_source_request_budget"

    restored_repository = SqlAlchemyAutomationRepository(restored)
    try:
        assert restored_repository.get_source("source-1") == _source()
        assert restored_repository.get_schedule("schedule-1") == _schedule()
        assert restored_repository.get_window("window-1") == _window()
    finally:
        restored_repository.close()
