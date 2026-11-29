"""Contract-level tests for MVP v0.2 W1 automation state."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from irh.contracts.automation import (
    AutomationIncident,
    AutomationMetrics,
    AutomationMode,
    AutomationSchedule,
    BreakerState,
    DeliveryState,
    FetchAttempt,
    FetchResultClass,
    FetchTask,
    FetchTaskState,
    HttpSummary,
    IncidentDisposition,
    IngestionBatch,
    MetricRatio,
    NotificationEvent,
    NotificationPayloadSummary,
    NotificationSeverity,
    RecoveryStatus,
    ScheduledWindow,
    SourceCursor,
    SourceDefinition,
    SourceType,
    WindowStatus,
)

TIMESTAMP = "2026-09-13T00:00:00+00:00"


def test_source_definition_normalizes_and_restricts_source_boundary() -> None:
    source = SourceDefinition(
        source_id="source-1",
        source_type=SourceType.RSS,
        seed_url="https://NEWS.Example.com/feed",
        allowed_hosts=["news.example.com"],
        schedule="0 * * * *",
    )

    assert source.allowed_hosts == ["news.example.com"]
    assert source.timezone == "UTC"
    assert source.robots_policy.value == "fail_closed"

    with pytest.raises(ValidationError, match="https"):
        SourceDefinition(
            source_id="source-1",
            source_type=SourceType.RSS,
            seed_url="http://example.com/feed",
            allowed_hosts=["example.com"],
            schedule="0 * * * *",
        )

    for seed_url, allowed_hosts in (
        ("https://attacker.com/a", ["com"]),
        ("https://attacker.co.uk/a", ["co.uk"]),
        ("https://evil-example.com/a", ["example.com"]),
    ):
        with pytest.raises(ValidationError, match="covered"):
            SourceDefinition(
                source_id="source-1",
                source_type=SourceType.RSS,
                seed_url=seed_url,
                allowed_hosts=allowed_hosts,
                schedule="0 * * * *",
            )

    with pytest.raises(ValidationError, match="covered"):
        SourceDefinition(
            source_id="source-1",
            source_type=SourceType.RSS,
            seed_url="https://other.example.net/feed",
            allowed_hosts=["example.com"],
            schedule="0 * * * *",
        )


def test_contracts_forbid_unknown_fields_and_naive_timestamps() -> None:
    with pytest.raises(ValidationError):
        SourceCursor.model_validate({"source_id": "source-1", "unexpected": True})

    with pytest.raises(ValidationError, match="timezone offset"):
        ScheduledWindow(
            window_id="window-1",
            schedule_id="schedule-1",
            scheduled_for_utc="2026-09-13T00:00:00",
            idempotency_key="window-key",
            policy_version="1.0",
        )

    normalized_window = ScheduledWindow(
        window_id="window-2",
        schedule_id="schedule-1",
        scheduled_for_utc="2026-09-13T08:00:00.987654+08:00",
        idempotency_key="window-key-2",
        policy_version="1.0",
    )
    assert normalized_window.scheduled_for_utc == "2026-09-13T00:00:00+00:00"

    with pytest.raises(ValidationError, match="non-negative"):
        ScheduledWindow(
            window_id="window-1",
            schedule_id="schedule-1",
            scheduled_for_utc=TIMESTAMP,
            coverage={"failed": -1},
            idempotency_key="window-key",
            policy_version="1.0",
        )


@pytest.mark.parametrize(
    "forbidden_field",
    [
        "authorization",
        "cookie",
        "api_key",
        "token",
        "secret",
        "prompt",
        "stdout",
        "stderr",
        "raw_output",
        "body",
        "answer",
        "source_quote",
        "message",
    ],
)
def test_summary_contracts_are_typed_bounded_and_closed(forbidden_field: str) -> None:
    with pytest.raises(ValidationError):
        FetchAttempt.model_validate(
            {
                "attempt_id": "attempt-1",
                "task_id": "task-1",
                "attempt_no": 1,
                "started_at": TIMESTAMP,
                "result_class": "success",
                "http_summary": {forbidden_field: "must not persist"},
            }
        )

    with pytest.raises(ValidationError):
        NotificationEvent.model_validate(
            {
                "event_id": "event-1",
                "event_type": "source_paused",
                "severity": "warning",
                "idempotency_key": "event-key",
                "channel": "file",
                "payload_summary": {forbidden_field: "must not notify"},
            }
        )

    attempt = FetchAttempt(
        attempt_id="attempt-2",
        task_id="task-1",
        attempt_no=1,
        started_at=TIMESTAMP,
        result_class=FetchResultClass.SUCCESS,
        http_summary=HttpSummary(status_code=200, content_length=42),
    )
    event = NotificationEvent(
        event_id="event-2",
        event_type="source_paused",
        severity=NotificationSeverity.WARNING,
        idempotency_key="event-key-2",
        channel="file",
        payload_summary=NotificationPayloadSummary(source_id="source-1", count=1),
    )
    assert isinstance(attempt.http_summary, HttpSummary)
    assert isinstance(event.payload_summary, NotificationPayloadSummary)
    assert FetchAttempt.model_json_schema()["$defs"]["HttpSummary"]["additionalProperties"] is False
    assert (
        NotificationEvent.model_json_schema()["$defs"]["NotificationPayloadSummary"][
            "additionalProperties"
        ]
        is False
    )


def test_notification_summary_rejects_free_text_and_provider_output() -> None:
    with pytest.raises(ValidationError):
        NotificationEvent.model_validate(
            {
                "event_id": "event-raw-output",
                "event_type": "source_paused",
                "severity": "warning",
                "idempotency_key": "event-raw-output-key",
                "channel": "file",
                "payload_summary": {
                    "message": "Authorization: Bearer TOP-SECRET raw provider output"
                },
            }
        )

    with pytest.raises(ValidationError):
        NotificationPayloadSummary.model_validate(
            {"reason_code": "Authorization: Bearer TOP-SECRET"}
        )


@pytest.mark.parametrize(
    "final_url",
    (
        "https://user:password@example.com/path#secret",
        "https://example.com/path#secret",
        "http://example.com/path",
        "https://example.com:8443/path",
    ),
)
def test_http_summary_final_url_uses_safe_https_url_boundary(final_url: str) -> None:
    with pytest.raises(ValidationError):
        HttpSummary(final_url=final_url)

    assert HttpSummary(final_url="https://example.com/path").final_url == (
        "https://example.com/path"
    )


def test_cross_field_state_and_time_invariants_are_fail_closed() -> None:
    earlier = "2026-09-13T00:00:00+00:00"
    later = "2026-09-13T01:00:00+00:00"

    with pytest.raises(ValidationError, match="ended_at"):
        ScheduledWindow(
            window_id="window-1",
            schedule_id="schedule-1",
            scheduled_for_utc=earlier,
            started_at=later,
            ended_at=earlier,
            status=WindowStatus.COMPLETED,
            idempotency_key="window-key",
            policy_version="1.0",
        )
    with pytest.raises(ValidationError, match="planned"):
        ScheduledWindow(
            window_id="window-1",
            schedule_id="schedule-1",
            scheduled_for_utc=earlier,
            started_at=earlier,
            idempotency_key="window-key",
            policy_version="1.0",
        )

    with pytest.raises(ValidationError, match="finished_at"):
        FetchAttempt(
            attempt_id="attempt-1",
            task_id="task-1",
            attempt_no=1,
            started_at=later,
            finished_at=earlier,
            result_class=FetchResultClass.FAILED,
        )

    with pytest.raises(ValidationError, match="resolved_at"):
        AutomationIncident(
            incident_id="incident-1",
            taxonomy="timeout",
            scope="source",
            disposition=IncidentDisposition.RETRY,
            opened_at=later,
            resolved_at=earlier,
            recovery_status=RecoveryStatus.RECOVERED,
        )
    with pytest.raises(ValidationError, match="resolved_at"):
        AutomationIncident(
            incident_id="incident-1",
            taxonomy="timeout",
            scope="source",
            disposition=IncidentDisposition.RETRY,
            opened_at=earlier,
            resolved_at=later,
        )

    with pytest.raises(ValidationError, match="breaker_open_until"):
        SourceCursor(source_id="source-1", breaker_state=BreakerState.OPEN)
    with pytest.raises(ValidationError, match="only allowed"):
        SourceCursor(
            source_id="source-1", breaker_state=BreakerState.CLOSED, breaker_open_until=later
        )

    with pytest.raises(ValidationError, match="lease_owner"):
        FetchTask(
            task_id="task-1",
            source_id="source-1",
            window_id="window-1",
            url="https://example.com/feed",
            canonical_url="https://example.com/feed",
            state=FetchTaskState.LEASED,
            lease_until=later,
        )
    with pytest.raises(ValidationError, match="only allowed"):
        FetchTask(
            task_id="task-1",
            source_id="source-1",
            window_id="window-1",
            url="https://example.com/feed",
            canonical_url="https://example.com/feed",
            lease_owner="owner-1",
        )

    with pytest.raises(ValidationError, match="acknowledged_at"):
        NotificationEvent(
            event_id="event-1",
            event_type="incident",
            severity=NotificationSeverity.ERROR,
            idempotency_key="event-key",
            channel="file",
            delivery_state=DeliveryState.ACKNOWLEDGED,
        )
    with pytest.raises(ValidationError, match="only allowed"):
        NotificationEvent(
            event_id="event-1",
            event_type="incident",
            severity=NotificationSeverity.ERROR,
            idempotency_key="event-key",
            channel="file",
            acknowledged_at=later,
        )

    assert (
        ScheduledWindow(
            window_id="window-running",
            schedule_id="schedule-1",
            scheduled_for_utc=earlier,
            started_at=earlier,
            status=WindowStatus.RUNNING,
            idempotency_key="window-running-key",
            policy_version="1.0",
        ).started_at
        == earlier
    )
    assert (
        ScheduledWindow(
            window_id="window-completed",
            schedule_id="schedule-1",
            scheduled_for_utc=earlier,
            started_at=earlier,
            ended_at=later,
            status=WindowStatus.COMPLETED,
            idempotency_key="window-completed-key",
            policy_version="1.0",
        ).ended_at
        == later
    )
    assert (
        SourceCursor(
            source_id="source-1", breaker_state=BreakerState.OPEN, breaker_open_until=later
        ).breaker_open_until
        == later
    )
    assert (
        FetchTask(
            task_id="task-leased",
            source_id="source-1",
            window_id="window-1",
            url="https://example.com/feed",
            canonical_url="https://example.com/feed",
            state=FetchTaskState.LEASED,
            lease_owner="owner-1",
            lease_until=later,
        ).lease_owner
        == "owner-1"
    )
    assert (
        NotificationEvent(
            event_id="event-ack",
            event_type="incident",
            severity=NotificationSeverity.ERROR,
            idempotency_key="event-ack-key",
            channel="file",
            delivery_state=DeliveryState.ACKNOWLEDGED,
            acknowledged_at=later,
        ).acknowledged_at
        == later
    )


def test_batch_and_metric_denominators_are_self_consistent() -> None:
    assert (
        IngestionBatch(
            batch_id="batch-1",
            window_id="window-1",
            candidate_count=2,
            exact_duplicate_count=1,
            success_count=1,
        ).candidate_count
        == 2
    )

    with pytest.raises(ValidationError, match="candidate_count"):
        IngestionBatch(
            batch_id="batch-2",
            window_id="window-1",
            candidate_count=1,
            success_count=4,
            failed_count=3,
        )

    with pytest.raises(ValidationError, match="numerator"):
        MetricRatio(numerator=2, denominator=1)
    with pytest.raises(ValidationError, match="numerator"):
        AutomationMetrics(
            metric_id="metric-1",
            window_or_range="day",
            source_coverage={"source-1": MetricRatio(numerator=2, denominator=1)},
        )
    with pytest.raises(ValidationError, match="window_denominator"):
        AutomationMetrics(
            metric_id="metric-2",
            window_or_range="day",
            window_denominator=1,
            automatic_start_count=2,
        )
    with pytest.raises(ValidationError, match="window_denominator"):
        AutomationMetrics(
            metric_id="metric-3",
            window_or_range="day",
            window_denominator=1,
            automatic_start_count=1,
            manual_start_count=1,
        )
    with pytest.raises(ValidationError, match="valid dictionary"):
        AutomationMetrics.model_validate(
            {
                "metric_id": "metric-4",
                "window_or_range": "day",
                "source_coverage": {"source-1": "1.0"},
            }
        )


def test_contract_defaults_encode_safe_durable_states() -> None:
    cursor = SourceCursor(source_id="source-1")
    schedule = AutomationSchedule(
        schedule_id="schedule-1",
        topic_id="topic-1",
        trigger_rule="0 * * * *",
    )
    task = FetchTask(
        task_id="task-1",
        source_id="source-1",
        window_id="window-1",
        url="https://example.com/feed",
        canonical_url="https://example.com/feed",
    )
    attempt = FetchAttempt(
        attempt_id="attempt-1",
        task_id="task-1",
        attempt_no=1,
        started_at=TIMESTAMP,
        result_class=FetchResultClass.NO_CHANGE,
    )
    batch = IngestionBatch(batch_id="batch-1", window_id="window-1")
    incident = AutomationIncident(
        incident_id="incident-1",
        taxonomy="permission",
        scope="source",
        disposition=IncidentDisposition.PAUSE,
        opened_at=TIMESTAMP,
    )
    notification = NotificationEvent(
        event_id="event-1",
        event_type="source_paused",
        severity=NotificationSeverity.WARNING,
        idempotency_key="event-key",
        channel="file",
    )
    metrics = AutomationMetrics(metric_id="metric-1", window_or_range="2026-09-13")

    assert cursor.breaker_state is BreakerState.CLOSED
    assert schedule.mode is AutomationMode.SHADOW
    assert task.attempt_count == 0
    assert attempt.permission_or_cost_status == "not_applicable"
    assert batch.downstream_state == "not_started"
    assert incident.recovery_status.value == "open"
    assert notification.delivery_state.value == "pending"
    assert metrics.window_denominator == 0
