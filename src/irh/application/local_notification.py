"""Explicit macOS local notification delivery for bounded W8 tests."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from irh.application.recovery import (
    FileOutboxNotifier,
    NotificationDeliveryError,
    _timestamp,
)
from irh.contracts.automation import IncidentDisposition, NotificationEvent
from irh.ports.automation import AutomationConflictError, AutomationRepository
from irh.ports.clock import Clock


def _apple_script_literal(value: str) -> str:
    """Escape a bounded string for an AppleScript string literal."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


class MacOSLocalNotificationNotifier(FileOutboxNotifier):
    """Send an already-persisted ``channel=local`` event through osascript.

    A successful ``osascript`` exit proves acceptance by the local macOS
    notification API.  It does not prove that a human saw or acknowledged the
    banner; that distinction is retained in the delivery evidence file.
    """

    def __init__(
        self,
        workspace_path: Path,
        repository: AutomationRepository,
        *,
        clock: Clock | None = None,
        executable: Path = Path("/usr/bin/osascript"),
        timeout_seconds: float = 10.0,
    ) -> None:
        super().__init__(workspace_path, repository, clock=clock)
        if timeout_seconds <= 0 or timeout_seconds > 60:
            raise ValueError("local notification timeout must be between 0 and 60 seconds")
        self.executable = executable
        self.timeout_seconds = timeout_seconds
        self.delivery_evidence_path = workspace_path / "outbox" / "local-notification-tests"
        self.delivery_evidence_path.mkdir(parents=True, exist_ok=True)

    def _write_delivery_evidence(self, event: NotificationEvent, payload: dict[str, object]) -> None:
        target = self.delivery_evidence_path / f"{event.event_id}.json"
        data = (json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        if target.exists():
            if target.read_bytes() != data:
                raise NotificationDeliveryError(
                    f"local notification evidence '{event.event_id}' already differs"
                )
            return
        temporary = target.with_name(f".{target.name}.tmp")
        try:
            with temporary.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(target)
            directory_fd = os.open(self.delivery_evidence_path, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def _read_delivery_evidence(self, event: NotificationEvent) -> dict[str, object] | None:
        target = self.delivery_evidence_path / f"{event.event_id}.json"
        if not target.exists():
            return None
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise NotificationDeliveryError(
                f"local notification evidence '{event.event_id}' is unreadable"
            ) from exc
        if not isinstance(payload, dict) or payload.get("event_id") != event.event_id:
            raise NotificationDeliveryError(
                f"local notification evidence '{event.event_id}' has invalid identity"
            )
        return payload

    def _intent_path(self, event: NotificationEvent) -> Path:
        return self.delivery_evidence_path / f"{event.event_id}.intent.json"

    def _read_send_intent(self, event: NotificationEvent) -> dict[str, object] | None:
        target = self._intent_path(event)
        if not target.exists():
            return None
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise NotificationDeliveryError(
                f"local notification send intent '{event.event_id}' is unreadable"
            ) from exc
        if not isinstance(payload, dict) or payload.get("event_id") != event.event_id:
            raise NotificationDeliveryError(
                f"local notification send intent '{event.event_id}' has invalid identity"
            )
        return payload

    def _write_send_intent(
        self,
        event: NotificationEvent,
        *,
        state: str,
        attempted_at: str,
    ) -> None:
        target = self._intent_path(event)
        payload = {
            "schema_version": "mvp-0.2-w8-local-notification-intent.v1",
            "event_id": event.event_id,
            "channel": event.channel,
            "state": state,
            "attempted_at": attempted_at,
            "notification_payload_sha256": hashlib.sha256(self._bytes(event)).hexdigest(),
        }
        data = (json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        temporary = target.with_name(f".{target.name}.tmp")
        try:
            with temporary.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(target)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def deliver(self, event: NotificationEvent | str, *, force: bool = False) -> NotificationEvent:
        current = (
            self.repository.get_notification(event)
            if isinstance(event, str)
            else self.repository.get_notification(event.event_id)
        )
        if current is None:
            raise NotificationDeliveryError("local notification event does not exist")
        if current.channel != "local":
            raise NotificationDeliveryError(
                f"MacOSLocalNotificationNotifier cannot deliver channel '{current.channel}'"
            )
        if current.event_type != "w8_test_notification":
            raise NotificationDeliveryError(
                "MacOSLocalNotificationNotifier only accepts w8_test_notification events"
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
        lock = FileLock(str(self.delivery_evidence_path / f".{current.event_id}.lock"))
        try:
            with lock.acquire(timeout=0):
                existing_evidence = self._read_delivery_evidence(current)
                if existing_evidence is not None:
                    accepted = (
                        existing_evidence.get("accepted_by_macos_notification_api") is True
                    )
                    if accepted:
                        attempted_at = existing_evidence.get("attempted_at")
                        if not isinstance(attempted_at, str):
                            raise NotificationDeliveryError(
                                f"local notification evidence '{current.event_id}' has no timestamp"
                            )
                        try:
                            return self.repository.update_notification_delivery(
                                current.event_id,
                                expected_states={"pending", "failed"},
                                delivery_state="sent",
                                attempted_at=attempted_at,
                                expected_payload_summary=current.payload_summary,
                            )
                        except AutomationConflictError as exc:
                            latest = self.repository.get_notification(current.event_id)
                            if latest is not None and latest.delivery_state.value in {
                                "sent",
                                "acknowledged",
                            }:
                                return latest
                            raise NotificationDeliveryError(
                                "local notification evidence exists but state reconciliation failed"
                            ) from exc
                    return current
                existing_intent = self._read_send_intent(current)
                if existing_intent is not None:
                    intent_state = existing_intent.get("state")
                    if intent_state != "send_started":
                        return current
                    attempted_at = existing_intent.get("attempted_at")
                    if not isinstance(attempted_at, str):
                        attempted_at = now
                    self._write_delivery_evidence(
                        current,
                        {
                            "schema_version": "mvp-0.2-w8-local-notification.v1",
                            "event_id": current.event_id,
                            "channel": "local",
                            "delivery_state": "unknown_acceptance",
                            "accepted_by_macos_notification_api": "UNKNOWN",
                            "human_view_acknowledgement": "UNVERIFIED",
                            "attempted_at": attempted_at,
                            "reason": "send_started_without_final_result",
                        },
                    )
                    return self._record_notification_failure(
                        current,
                        error_code="local_notification_unknown_acceptance",
                        attempted_at=now,
                        taxonomy="local_notification_unknown_acceptance",
                        disposition=IncidentDisposition.ESCALATE,
                        retryable=False,
                    )
                self._write_atomically(current)
                self._write_send_intent(current, state="send_started", attempted_at=now)
                title = f"IRH W8 {current.severity.value.upper()}"
                body = f"TEST {current.event_type} {current.payload_summary.reason_code or 'notification'}"
                script = (
                    f'display notification "{_apple_script_literal(body)}" '
                    f'with title "{_apple_script_literal(title)}"'
                )
                try:
                    result = subprocess.run(
                        [str(self.executable), "-e", script],
                        capture_output=True,
                        text=True,
                        timeout=self.timeout_seconds,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    self._write_delivery_evidence(
                        current,
                        {
                            "schema_version": "mvp-0.2-w8-local-notification.v1",
                            "event_id": current.event_id,
                            "channel": "local",
                            "delivery_state": "failed",
                            "accepted_by_macos_notification_api": False,
                            "human_view_acknowledgement": "UNVERIFIED",
                            "attempted_at": now,
                            "error_type": type(exc).__name__,
                        },
                    )
                    self._write_send_intent(current, state="completed", attempted_at=now)
                    return self._record_notification_failure(
                        current,
                        error_code="local_notification_process_failed",
                        attempted_at=now,
                        taxonomy="local_notification_process_failed",
                    )
                accepted = result.returncode == 0
                self._write_delivery_evidence(
                    current,
                    {
                        "schema_version": "mvp-0.2-w8-local-notification.v1",
                        "event_id": current.event_id,
                        "channel": "local",
                        "delivery_state": "sent" if accepted else "failed",
                        "accepted_by_macos_notification_api": accepted,
                        "human_view_acknowledgement": "UNVERIFIED",
                        "attempted_at": now,
                        "process_returncode": result.returncode,
                        "stderr_present": bool(result.stderr),
                    },
                )
                self._write_send_intent(current, state="completed", attempted_at=now)
                if not accepted:
                    return self._record_notification_failure(
                        current,
                        error_code="local_notification_api_rejected",
                        attempted_at=now,
                        taxonomy="local_notification_api_rejected",
                    )
                try:
                    return self.repository.update_notification_delivery(
                        current.event_id,
                        expected_states={"pending", "failed"},
                        delivery_state="sent",
                        attempted_at=now,
                        expected_payload_summary=current.payload_summary,
                    )
                except AutomationConflictError as exc:
                    latest = self.repository.get_notification(current.event_id)
                    if latest is None:
                        raise
                    if latest.delivery_state.value in {"sent", "acknowledged"}:
                        return latest
                    raise NotificationDeliveryError(
                        "local notification delivery state changed during delivery"
                    ) from exc
        except FileLockTimeout as exc:
            raise NotificationDeliveryError("local notification delivery is already in progress") from exc
