"""Read-only W8 status and evidence export.

The exporter reports only rows that exist in the workspace.  In particular it
does not fill missing natural days, infer a restart from a process exit, or
turn an empty/blocked retrieval into ``NO_CHANGE``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from irh.application.live_network import load_w8_frozen_inputs
from irh.contracts.automation import AutomationMode, FetchResultClass, WindowStatus
from irh.ports.automation import AutomationRepository


def _dump(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


def _natural_day(scheduled_for_utc: str, timezone: str) -> str:
    instant = datetime.fromisoformat(scheduled_for_utc).astimezone(ZoneInfo(timezone))
    return instant.date().isoformat()


def _duration_ms(started_at: str, finished_at: str | None) -> float | None:
    if finished_at is None:
        return None
    started = datetime.fromisoformat(started_at)
    finished = datetime.fromisoformat(finished_at)
    return max(0.0, (finished - started).total_seconds() * 1000.0)


def export_w8_evidence(
    repository: AutomationRepository,
    *,
    schedule_id: str,
    source_config_path: Path,
    network_profile_path: Path,
    implementation_commit: str | None = None,
) -> dict[str, Any]:
    """Build a bounded, non-mutating evidence view of durable W8 state."""
    config, config_sha256, configured_sources, binding = load_w8_frozen_inputs(
        source_config_path,
        network_profile_path,
    )
    schedule = repository.get_schedule(schedule_id)
    if schedule is None:
        raise ValueError(f"W8 schedule does not exist: {schedule_id}")
    schedule_mismatches: list[str] = []
    if schedule.trigger_rule != "0 11 * * *":
        schedule_mismatches.append("trigger_rule")
    if schedule.timezone != config["report_timezone"]:
        schedule_mismatches.append("timezone")
    if schedule.mode is not AutomationMode.AUTOMATIC:
        schedule_mismatches.append("mode")
    if schedule_mismatches:
        raise ValueError("W8 schedule configuration mismatch: " + ", ".join(schedule_mismatches))

    configured_by_id = {source.source_id: source for source in configured_sources}
    persisted_sources = repository.list_sources(enabled_only=True)
    persisted_by_id = {source.source_id: source for source in persisted_sources}
    source_mismatches = sorted(
        source_id
        for source_id in set(configured_by_id) | set(persisted_by_id)
        if source_id not in configured_by_id
        or source_id not in persisted_by_id
        or configured_by_id[source_id].model_dump(mode="json")
        != persisted_by_id[source_id].model_dump(mode="json")
    )
    if source_mismatches:
        raise ValueError(
            "W8 enabled sources do not match the frozen source config: "
            + ", ".join(source_mismatches)
        )

    windows = repository.list_windows(schedule_id=schedule_id)
    natural_days: list[dict[str, Any]] = []
    daily_keys: list[tuple[str, str]] = []
    for window in windows:
        natural_day = _natural_day(window.scheduled_for_utc, schedule.timezone)
        daily_keys.append((window.schedule_id, natural_day))
        natural_days.append(
            {
                "schedule_id": window.schedule_id,
                "natural_day": natural_day,
                "window_id": window.window_id,
                "scheduled_for_utc": window.scheduled_for_utc,
                "trigger_source": window.trigger_source.value,
                "status": window.status.value,
                "coverage": dict(window.coverage),
                "idempotency_key": window.idempotency_key,
            }
        )
    duplicate_daily_keys = sorted(
        f"{schedule_id}:{natural_day}"
        for (schedule_id, natural_day), count in Counter(daily_keys).items()
        if count > 1
    )
    window_idempotency_keys = [window.idempotency_key for window in windows]
    duplicate_idempotency_keys = sorted(
        key for key, count in Counter(window_idempotency_keys).items() if count > 1
    )

    tasks = []
    configured_source_ids = set(configured_by_id)
    for window in windows:
        window_tasks = repository.list_fetch_tasks(window_id=window.window_id)
        window_source_ids = [task.source_id for task in window_tasks]
        if (
            len(window_source_ids) != len(configured_source_ids)
            or set(window_source_ids) != configured_source_ids
        ):
            raise ValueError(f"W8 window source configuration mismatch: {window.window_id}")
        tasks.extend(window_tasks)
    task_by_id = {task.task_id: task for task in tasks}
    attempts = [
        attempt for task in tasks for attempt in repository.list_fetch_attempts(task.task_id)
    ]
    result_counts = Counter({result.value: 0 for result in FetchResultClass})
    result_counts.update(attempt.result_class.value for attempt in attempts)
    trigger_counts = Counter(window.trigger_source.value for window in windows)
    window_status_counts = Counter({status.value: 0 for status in WindowStatus})
    window_status_counts.update(window.status.value for window in windows)
    durations = [
        duration
        for attempt in attempts
        if (duration := _duration_ms(attempt.started_at, attempt.finished_at)) is not None
    ]
    failure_classes = {
        "retryable",
        "failed",
        "rejected",
        "unknown_acceptance",
    }

    source_counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "task_denominator": 0,
            "attempt_denominator": 0,
            "success_numerator": 0,
            "no_change_numerator": 0,
            "failure_numerator": 0,
        }
    )
    for task in tasks:
        source_counts[task.source_id]["task_denominator"] += 1
        task_attempts = repository.list_fetch_attempts(task.task_id)
        source_counts[task.source_id]["attempt_denominator"] += len(task_attempts)
        for attempt in task_attempts:
            if attempt.result_class.value == "success":
                source_counts[task.source_id]["success_numerator"] += 1
            elif attempt.result_class.value == "no_change":
                source_counts[task.source_id]["no_change_numerator"] += 1
            elif attempt.result_class.value in failure_classes:
                source_counts[task.source_id]["failure_numerator"] += 1
    for source_id in configured_by_id:
        source_counts.setdefault(
            source_id,
            {
                "task_denominator": 0,
                "attempt_denominator": 0,
                "success_numerator": 0,
                "no_change_numerator": 0,
                "failure_numerator": 0,
            },
        )

    incidents = repository.list_incidents()
    notifications = repository.list_notifications()
    daemon_runs = repository.list_daemon_runs()
    records = [
        {
            "task_id": attempt.task_id,
            "source_id": task_by_id[attempt.task_id].source_id
            if attempt.task_id in task_by_id
            else None,
            "attempt_id": attempt.attempt_id,
            "attempt_no": attempt.attempt_no,
            "result_class": attempt.result_class.value,
            "error_code": attempt.error_code,
            "started_at": attempt.started_at,
            "finished_at": attempt.finished_at,
            "latency_ms": _duration_ms(attempt.started_at, attempt.finished_at),
        }
        for attempt in attempts
    ]

    return {
        "schema": "irh.mvp-0.2-w8-evidence.v1",
        "status": "W8_PREP_ONLY_UNVERIFIED",
        "acceptance": {
            "final_gate": "NOT_RUN",
            "measured_window_observed": bool(windows),
            "missing_days_fabricated": False,
            "independent_acceptance": "PENDING",
        },
        "implementation_snapshot": {
            "commit": implementation_commit or "UNVERIFIED",
            "commit_required_for_final_gate": True,
        },
        "frozen_inputs": {
            "source_config_path": str(Path(source_config_path).resolve()),
            "source_config_sha256": config_sha256,
            "network_profile_path": str(Path(network_profile_path).resolve()),
            "network_profile_sha256": binding.sha256,
            "profile_id": binding.profile.profile_id,
            "route_kind": "socks5_http1",
            "source_ids": sorted(configured_by_id),
            "source_persisted_config_match": not source_mismatches,
            "source_config_mismatches": source_mismatches,
        },
        "schedule": _dump(schedule),
        "windows": {
            "observed": natural_days,
            "observed_count": len(natural_days),
            "unique_scheduled_windows": len(set(daily_keys)),
            "duplicate_natural_day_keys": duplicate_daily_keys,
            "duplicate_idempotency_keys": duplicate_idempotency_keys,
            "status_counts": dict(sorted(window_status_counts.items())),
        },
        "trigger_provenance": {
            "by_source": dict(sorted(trigger_counts.items())),
            "automatic_start_numerator": sum(
                count for source, count in trigger_counts.items() if source != "manual"
            ),
            "automatic_start_denominator": len(windows),
            "manual_start_numerator": trigger_counts.get("manual", 0),
            "manual_start_denominator": len(windows),
        },
        "source_denominators": dict(sorted(source_counts.items())),
        "retrieval": {
            "attempts": records,
            "result_counts": dict(sorted(result_counts.items())),
            "calls": {
                "observed_numerator": len(attempts),
                "task_denominator": len(tasks),
            },
            "latency_ms": {
                "measured_numerator": len(durations),
                "attempt_denominator": len(attempts),
                "total": sum(durations),
                "average": sum(durations) / len(durations) if durations else None,
            },
            "failures": {
                "numerator": sum(result_counts.get(name, 0) for name in failure_classes),
                "denominator": len(attempts),
            },
        },
        "incidents": [_dump(incident) for incident in incidents],
        "outbox": [_dump(notification) for notification in notifications],
        "daemon_runs": {
            "observed_count": len(daemon_runs),
            "records": [_dump(run) for run in daemon_runs],
            "restart_evidence": {
                "status": "UNVERIFIED",
                "reason": "restart correlation is established by the W8 day-7 drill, not inferred here",
            },
        },
        "research_executor_calls": 0,
        "external_notifications": "disabled",
        "config_digest_recomputed": config_sha256,
    }
