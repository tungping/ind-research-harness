from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from irh.application.local_notification import MacOSLocalNotificationNotifier
from irh.application.recovery import NotificationDeliveryError
from irh.application.workspace import init_workspace
from irh.contracts.automation import (
    NotificationEvent,
    NotificationPayloadSummary,
    NotificationSeverity,
)
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)


def _event(*, event_type: str = "w8_test_notification") -> NotificationEvent:
    return NotificationEvent(
        event_id="w8-test-notification-01",
        event_type=event_type,
        severity=NotificationSeverity.INFO,
        idempotency_key="w8-test-notification-01",
        payload_summary=NotificationPayloadSummary(reason_code="setup_test", count=1),
        channel="local",
    )


def test_local_notification_acceptance_is_durable_and_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("irh.application.local_notification.subprocess.run", fake_run)
    event = repository.create_notification(_event())
    notifier = MacOSLocalNotificationNotifier(
        workspace,
        repository,
        executable=Path("/usr/bin/osascript"),
    )
    try:
        sent = notifier.deliver(event)
        repeated = notifier.deliver(event)
        assert sent.delivery_state.value == "sent"
        assert repeated.delivery_state.value == "sent"
        assert len(calls) == 1
        evidence = json.loads(
            (
                workspace / "outbox" / "local-notification-tests" / f"{event.event_id}.json"
            ).read_text(encoding="utf-8")
        )
        assert evidence["accepted_by_macos_notification_api"] is True
        assert evidence["human_view_acknowledgement"] == "UNVERIFIED"
    finally:
        repository.close()


def test_local_notification_rejects_non_test_events_before_spawn(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    try:
        event = repository.create_notification(_event(event_type="incident"))
        notifier = MacOSLocalNotificationNotifier(workspace, repository)
        with pytest.raises(NotificationDeliveryError, match="only accepts w8_test_notification"):
            notifier.deliver(event)
    finally:
        repository.close()


def test_local_notification_does_not_resend_after_unfinished_send_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    init_workspace(workspace)
    repository = SqlAlchemyAutomationRepository(workspace)
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("irh.application.local_notification.subprocess.run", fake_run)
    event = repository.create_notification(_event())
    notifier = MacOSLocalNotificationNotifier(workspace, repository)
    try:
        notifier._write_send_intent(
            event,
            state="send_started",
            attempted_at="2026-09-13T10:00:00+00:00",
        )
        result = notifier.deliver(event)
        assert calls == []
        assert result.delivery_state.value == "failed"
        evidence = json.loads(
            (
                workspace / "outbox" / "local-notification-tests" / f"{event.event_id}.json"
            ).read_text(encoding="utf-8")
        )
        assert evidence["delivery_state"] == "unknown_acceptance"
        assert evidence["accepted_by_macos_notification_api"] == "UNKNOWN"
    finally:
        repository.close()
