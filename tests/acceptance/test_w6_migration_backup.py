"""W6 migration baseline and empty-target backup/restore acceptance."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from irh.application.backup import backup_workspace
from irh.application.restore import RestoreError, restore_workspace
from irh.application.scheduler import AutomationSchedulerService
from irh.application.workspace import init_workspace, load_workspace_config
from irh.contracts.automation import (
    AutomationDaemonRun,
    AutomationIncident,
    AutomationMetrics,
    AutomationMode,
    AutomationSchedule,
    DaemonState,
    IncidentDisposition,
    MetricRatio,
    NotificationEvent,
    NotificationPayloadSummary,
    NotificationSeverity,
    SourceDefinition,
    SourceType,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.persistence.database import (
    downgrade_migrations,
    get_current_revision,
    run_migrations,
)
from irh.ports.clock import SimulatedClock

TIMESTAMP = "2026-09-13T00:00:00+00:00"
HEAD_REVISION = "0007_source_request_budget"


def _core_digest(db_path: Path) -> str:
    """Digest v0.1 business rows while excluding additive W6 tables."""
    queries = {
        "workspace_meta": "SELECT workspace_id, mode, state_version, active_policy_id FROM workspace_meta",
        "policy_versions": "SELECT policy_id, version, canonical_hash, payload_json FROM policy_versions",
        "artifacts": "SELECT sha256, relative_path, byte_size, media_type, synthetic, created_at FROM artifacts",
        "report_builds": "SELECT build_id, run_id, topic_id, window, state_version, input_hash, template_version, artifact_hash, status FROM report_builds",
        "commits": "SELECT commit_id, state_version, parent_version, proposal_id, run_id, policy_id, committed_at FROM commits",
        "canonical_revisions": "SELECT object_id, revision, kind, topic_id, commit_id, validity, assessment_status, confidence, superseded_by, retraction_reason, payload_json, search_text FROM canonical_revisions",
    }
    rows_by_table: dict[str, object] = {}
    with sqlite3.connect(db_path) as connection:
        for table_name, query in queries.items():
            rows_by_table[table_name] = [list(row) for row in connection.execute(query).fetchall()]
    payload = json.dumps(rows_by_table, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _table_counts(db_path: Path, tables: tuple[str, ...]) -> dict[str, int]:
    with sqlite3.connect(db_path) as connection:
        return {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables
        }


def _artifact_digest(workspace: Path) -> str:
    artifact_files = sorted(path for path in (workspace / "artifacts").rglob("*") if path.is_file())
    payload = [
        (str(path.relative_to(workspace)), hashlib.sha256(path.read_bytes()).hexdigest())
        for path in artifact_files
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _logical_database_digest(db_path: Path) -> str:
    """Hash durable table contents, independent of SQLite page layout."""
    rows_by_table: dict[str, object] = {}
    with sqlite3.connect(db_path) as connection:
        table_names = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            ).fetchall()
        ]
        for table_name in table_names:
            rows_by_table[table_name] = [
                list(row)
                for row in connection.execute(
                    f"SELECT * FROM {table_name} ORDER BY rowid"
                ).fetchall()
            ]
    payload = json.dumps(rows_by_table, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _seed_v01_fixture(path: Path) -> tuple[str, str]:
    """Create a disposable v0.1 workspace copy with readable report data."""
    init_workspace(path, mode=WorkspaceMode.OFFLINE, clock=SimulatedClock(TIMESTAMP))
    downgrade_migrations(db_path=path / "state.sqlite3", target="0001_initial_schema")
    artifact_content = b"stable v0.1 report artifact\n"
    artifact_hash = hashlib.sha256(artifact_content).hexdigest()
    artifact_path = path / "artifacts" / "sha256" / artifact_hash
    artifact_path.write_bytes(artifact_content)
    with sqlite3.connect(path / "state.sqlite3") as connection:
        connection.execute(
            "INSERT INTO artifacts(sha256, relative_path, byte_size, media_type, synthetic, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                artifact_hash,
                f"artifacts/sha256/{artifact_hash}",
                len(artifact_content),
                "text/plain",
                1,
                TIMESTAMP,
            ),
        )
        connection.execute(
            "INSERT INTO report_builds(build_id, run_id, topic_id, window, state_version, "
            "input_hash, template_version, artifact_hash, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "report-v01-baseline",
                None,
                "semiconductors-chips-memory",
                "2026-09-13",
                0,
                "input-digest",
                "mvp-0.1",
                artifact_hash,
                "ok",
            ),
        )
        connection.commit()
    return artifact_hash, artifact_path.relative_to(path).as_posix()


def test_v01_upgrade_and_automation_backup_restore(tmp_path: Path) -> None:
    """Prove additive migration and a separate truly-empty automation restore."""
    v01_workspace = tmp_path / "v01-source"
    artifact_hash, artifact_relative_path = _seed_v01_fixture(v01_workspace)
    v01_db = v01_workspace / "state.sqlite3"
    before_digest = _core_digest(v01_db)
    before_counts = _table_counts(
        v01_db,
        ("workspace_meta", "policy_versions", "artifacts", "report_builds", "commits"),
    )
    with sqlite3.connect(v01_db) as connection:
        before_report = connection.execute(
            "SELECT build_id, artifact_hash, status FROM report_builds WHERE build_id = ?",
            ("report-v01-baseline",),
        ).fetchone()

    v01_backup = tmp_path / "v01-backup"
    backup_workspace(v01_workspace, v01_backup, clock=SimulatedClock(TIMESTAMP))
    v01_restored = tmp_path / "v01-restored"
    restore_workspace(v01_backup, v01_restored)
    assert get_current_revision(db_path=v01_restored / "state.sqlite3") == "0001_initial_schema"
    assert _core_digest(v01_restored / "state.sqlite3") == before_digest
    assert _artifact_digest(v01_restored) == _artifact_digest(v01_workspace)

    run_migrations(db_path=v01_restored / "state.sqlite3", target="head")
    run_migrations(db_path=v01_restored / "state.sqlite3", target="head")
    assert get_current_revision(db_path=v01_restored / "state.sqlite3") == HEAD_REVISION
    assert _core_digest(v01_restored / "state.sqlite3") == before_digest
    assert (
        _table_counts(
            v01_restored / "state.sqlite3",
            ("workspace_meta", "policy_versions", "artifacts", "report_builds", "commits"),
        )
        == before_counts
    )
    with sqlite3.connect(v01_restored / "state.sqlite3") as connection:
        assert (
            connection.execute(
                "SELECT build_id, artifact_hash, status FROM report_builds WHERE build_id = ?",
                ("report-v01-baseline",),
            ).fetchone()
            == before_report
        )
        assert connection.execute("SELECT COUNT(*) FROM source_definitions").fetchone() == (0,)

    source_config = load_workspace_config(v01_workspace)
    restored_config = load_workspace_config(v01_restored)
    assert restored_config.workspace_id == source_config.workspace_id
    assert restored_config.topic_id == source_config.topic_id
    assert artifact_relative_path in {
        record["path"]
        for record in json.loads((v01_backup / "backup-manifest.json").read_text(encoding="utf-8"))[
            "artifacts"
        ]
    }
    assert (
        artifact_hash
        == hashlib.sha256((v01_backup / artifact_relative_path).read_bytes()).hexdigest()
    )

    automated_workspace = tmp_path / "automated-source"
    clock = SimulatedClock("2026-09-13T10:30:00+00:00")
    init_workspace(automated_workspace, mode=WorkspaceMode.OFFLINE, clock=clock)
    repository = SqlAlchemyAutomationRepository(automated_workspace)
    try:
        source = repository.create_source(
            SourceDefinition(
                source_id="w6-source",
                source_type=SourceType.RSS,
                seed_url="https://w6.example.com/feed",
                allowed_hosts=["w6.example.com"],
                schedule="0 * * * *",
            )
        )
        schedule = repository.create_schedule(
            AutomationSchedule(
                schedule_id="w6-schedule",
                topic_id="semiconductors-chips-memory",
                trigger_rule="0 * * * *",
                mode=AutomationMode.AUTOMATIC,
            )
        )
        tick_results = AutomationSchedulerService(repository, clock=clock).tick(
            schedule_id=schedule.schedule_id
        )
        assert tick_results[0].created_window_count >= 1
        repository.create_incident(
            AutomationIncident(
                incident_id="w6-incident",
                taxonomy="fixture_timeout",
                scope="source",
                source_id=source.source_id,
                disposition=IncidentDisposition.RETRY,
                opened_at=TIMESTAMP,
            )
        )
        repository.create_notification(
            NotificationEvent(
                event_id="w6-notification",
                event_type="fixture_incident",
                severity=NotificationSeverity.WARNING,
                idempotency_key="w6-notification-key",
                payload_summary=NotificationPayloadSummary(source_id=source.source_id),
                channel="file",
            )
        )
        repository.create_metrics(
            AutomationMetrics(
                metric_id="w6-metrics",
                window_or_range="2026-09-13",
                window_denominator=1,
                automatic_start_count=1,
                source_coverage={source.source_id: MetricRatio(numerator=1, denominator=1)},
            )
        )
        repository.create_daemon_run(
            AutomationDaemonRun(
                daemon_id="w6-daemon",
                owner="w6-test",
                state=DaemonState.STOPPED,
                started_at="2026-09-13T10:30:00+00:00",
                stopped_at="2026-09-13T10:31:00+00:00",
                last_heartbeat_at="2026-09-13T10:30:30+00:00",
                stop_reason="fixture-complete",
            )
        )
    finally:
        repository.close()

    automation_before = _table_counts(
        automated_workspace / "state.sqlite3",
        (
            "source_definitions",
            "automation_schedules",
            "scheduled_windows",
            "fetch_tasks",
            "automation_incidents",
            "notification_events",
            "automation_metrics",
            "automation_daemon_runs",
        ),
    )
    automation_db_digest = _logical_database_digest(automated_workspace / "state.sqlite3")
    automation_backup = tmp_path / "automation-backup"
    backup_workspace(automated_workspace, automation_backup, clock=clock)
    (automated_workspace / "source-only-marker.txt").write_text(
        "must not be restored", encoding="utf-8"
    )
    with pytest.raises(RestoreError, match="not empty"):
        restore_workspace(automation_backup, automated_workspace)
    assert _logical_database_digest(automated_workspace / "state.sqlite3") == automation_db_digest

    automation_restored = tmp_path / "automation-restored-empty"
    restore_result = restore_workspace(automation_backup, automation_restored)
    assert restore_result.status == "ok"
    assert get_current_revision(db_path=automation_restored / "state.sqlite3") == HEAD_REVISION
    assert (
        _table_counts(
            automation_restored / "state.sqlite3",
            (
                "source_definitions",
                "automation_schedules",
                "scheduled_windows",
                "fetch_tasks",
                "automation_incidents",
                "notification_events",
                "automation_metrics",
                "automation_daemon_runs",
            ),
        )
        == automation_before
    )
    assert _logical_database_digest(automation_restored / "state.sqlite3") == automation_db_digest
    assert not (automation_restored / "source-only-marker.txt").exists()
    assert (automation_restored / "workspace.toml").is_file()
    assert (automation_restored / "outbox" / "events").is_dir()
