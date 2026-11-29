"""Deterministic W6 engineering demo using the production automation path."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Any

from pydantic import BaseModel, ConfigDict

from irh.application.automation_worker import (
    AutomationWorker,
    OfflineFixtureRetrieverFactory,
    WorkerCrashInjected,
)
from irh.application.backup import backup_workspace
from irh.application.recovery import DaemonLifecycleService
from irh.application.reporting import ReportService
from irh.application.restore import restore_workspace
from irh.application.scheduler import AutomationSchedulerService
from irh.application.workspace import check_workspace, init_workspace, load_workspace_config
from irh.contracts.automation import (
    AutomationMode,
    AutomationSchedule,
    CoalescePolicy,
    SourceDefinition,
    SourceType,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.persistence.database import get_current_revision, run_migrations
from irh.ports.clock import SimulatedClock


class EngineeringDemoResult(BaseModel):
    """Machine-readable W6 demo summary with paths and durable evidence."""

    model_config = ConfigDict(extra="forbid")

    scenario: str
    target_workspace: str
    fixture_path: str
    backup_path: str
    restored_path: str
    report_path: str
    report_build_count: int
    automation_status: dict[str, Any]
    database_logical_sha256: str
    restored_database_logical_sha256: str
    artifact_tree_sha256: str
    restored_artifact_tree_sha256: str
    workspace_id: str
    state_version: int
    migration_revision: str
    runtime_trace: dict[str, Any]
    doctor: dict[str, Any]


def _logical_database_digest(db_path: Path) -> str:
    """Hash durable rows while ignoring the path-scoped workspace UUID."""
    rows_by_table: dict[str, list[list[object]]] = {}
    with sqlite3.connect(db_path) as connection:
        workspace_row = connection.execute("SELECT workspace_id FROM workspace_meta").fetchone()
        workspace_id = str(workspace_row[0]) if workspace_row else None
        table_names = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for table_name in table_names:
            values: list[list[object]] = []
            for row in connection.execute(f"SELECT * FROM {table_name} ORDER BY rowid"):
                values.append(
                    [
                        "<workspace-id>"
                        if workspace_id is not None and value == workspace_id
                        else value
                        for value in row
                    ]
                )
            rows_by_table[table_name] = values
    payload = json.dumps(rows_by_table, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _artifact_tree_digest(workspace: Path) -> str:
    """Hash every database-referenced artifact and its on-disk content."""
    inventory: list[tuple[str, str, int, str | None]] = []
    with sqlite3.connect(workspace / "state.sqlite3") as connection:
        rows = connection.execute(
            "SELECT relative_path, sha256, byte_size FROM artifacts ORDER BY relative_path"
        ).fetchall()
    for relative_path, expected_hash, byte_size in rows:
        artifact_path = workspace / str(relative_path)
        disk_hash = (
            hashlib.sha256(artifact_path.read_bytes()).hexdigest()
            if artifact_path.is_file()
            else None
        )
        inventory.append((str(relative_path), str(expected_hash), int(byte_size), disk_hash))
    payload = json.dumps(inventory, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _rss_fixture(host: str, text: str) -> str:
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        f"<item><title>{text}</title><description>{text}</description>"
        f"<link>https://{host}/story</link></item></channel></rss>"
    )


def _write_fixture(path: Path) -> None:
    """Write the immutable HTTP/DNS fixture consumed by production ports."""
    routes: dict[str, dict[str, object]] = {}
    for host, text in (
        ("w6-crash.example.com", "A memory supplier completed a qualification run."),
        ("w6-serve.example.com", "A memory supplier published a capacity update."),
    ):
        routes[f"https://{host}/robots.txt"] = {
            "status_code": 200,
            "headers": {"content-type": "text/plain"},
            "body": "User-agent: *\nAllow: /\n",
        }
        routes[f"https://{host}/feed"] = {
            "status_code": 200,
            "headers": {"content-type": "application/rss+xml"},
            "body": _rss_fixture(host, text),
        }
    routes["https://w6-failed.example.com/robots.txt"] = {
        "status_code": 200,
        "headers": {"content-type": "text/plain"},
        "body": "User-agent: *\nDisallow: /\n",
    }
    routes["https://w6-failed.example.com/feed"] = {
        "status_code": 200,
        "headers": {"content-type": "application/rss+xml"},
        "body": _rss_fixture("w6-failed.example.com", "This body must not be fetched."),
    }
    path.write_text(
        json.dumps(
            {
                "schema_version": "mvp-0.2-w6-demo-fixture-v1",
                "dns": {
                    "w6-crash.example.com": ["93.184.216.34"],
                    "w6-serve.example.com": ["93.184.216.34"],
                    "w6-failed.example.com": ["93.184.216.34"],
                },
                "responses": routes,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )


class _OneShotScheduler:
    """Small APScheduler seam that fires registered jobs once in the demo."""

    def __init__(self, stop_event: Event) -> None:
        self.stop_event = stop_event
        self.jobs: list[tuple[Callable[..., Any], list[Any]]] = []

    def add_job(self, func: Callable[..., Any], **kwargs: Any) -> None:
        self.jobs.append((func, list(kwargs.get("args", []))))

    def start(self) -> None:
        for func, args in self.jobs:
            func(*args)
        self.stop_event.set()

    def shutdown(self, *, wait: bool) -> None:
        if wait:
            raise AssertionError("W6 demo scheduler must stop without waiting")


def _source(source_id: str, host: str) -> SourceDefinition:
    return SourceDefinition(
        source_id=source_id,
        source_type=SourceType.RSS,
        seed_url=f"https://{host}/feed",
        allowed_hosts=[host],
        schedule="0 * * * *",
        daily_request_limit=10,
    )


def _schedule(schedule_id: str) -> AutomationSchedule:
    return AutomationSchedule(
        schedule_id=schedule_id,
        topic_id="semiconductors-chips-memory",
        trigger_rule="0 * * * *",
        coalesce_policy=CoalescePolicy.LATEST,
        mode=AutomationMode.AUTOMATIC,
    )


def run_engineering_demo(out_dir: Path) -> EngineeringDemoResult:
    """Run init -> fixture -> tick -> worker -> recovery -> report -> restore."""
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"Demo target directory '{out_dir}' is not empty.")
    out_dir.mkdir(parents=True, exist_ok=True)

    workspace = out_dir / "workspace"
    fixture_path = out_dir / "automation-fixture.json"
    clock = SimulatedClock("2026-09-13T10:30:00+00:00")
    init_workspace(
        workspace,
        mode=WorkspaceMode.FIXTURE,
        topic_id="semiconductors-chips-memory",
        clock=clock,
    )
    _write_fixture(fixture_path)

    # init_workspace already migrates an empty database; running the migration
    # command twice is part of the demo so idempotence is observable.
    run_migrations(db_path=workspace / "state.sqlite3", target="head")
    run_migrations(db_path=workspace / "state.sqlite3", target="head")
    migration_revision = get_current_revision(db_path=workspace / "state.sqlite3")
    if migration_revision is None:
        raise RuntimeError("W6 demo migration did not produce a head revision")

    repository = SqlAlchemyAutomationRepository(workspace)
    try:
        # Add one source/schedule pair at a time.  The scheduler intentionally
        # creates tasks for every enabled source, so this keeps each demo
        # window's observed outcome attributable to one source.
        repository.create_source(_source("w6-crash-source", "w6-crash.example.com"))
        crash_schedule = repository.create_schedule(_schedule("w6-crash-schedule"))
        scheduler = AutomationSchedulerService(repository, clock=clock)
        retriever_factory = OfflineFixtureRetrieverFactory(
            workspace,
            repository=repository,
            fixture_path=fixture_path,
            clock=clock,
        )

        crash_tick = scheduler.tick(at=clock.now_iso(), schedule_id=crash_schedule.schedule_id)[0]
        crash_worker = AutomationWorker(
            repository,
            retriever_factory=retriever_factory,
            clock=clock,
            owner="w6-demo-crasher",
            crash_after="artifact",
        )
        crash_error: str | None = None
        try:
            crash_worker.run_once()
        except WorkerCrashInjected as exc:
            crash_error = str(exc)
        if crash_error is None:
            raise RuntimeError("W6 demo crash injection did not fire")

        clock.advance_by(timedelta(seconds=301))
        recovery_summary = AutomationWorker(
            repository,
            retriever_factory=retriever_factory,
            clock=clock,
            owner="w6-demo-recoverer",
        ).run_once()
        if recovery_summary.reused_artifact_count != 1:
            raise RuntimeError("W6 demo recovery did not reuse the saved artifact")

        repository.create_source(_source("w6-failed-source", "w6-failed.example.com"))
        failed_schedule = repository.create_schedule(_schedule("w6-failed-schedule"))
        failed_tick = scheduler.tick(at=clock.now_iso(), schedule_id=failed_schedule.schedule_id)[0]
        failed_summary = AutomationWorker(
            repository,
            retriever_factory=retriever_factory,
            clock=clock,
            owner="w6-demo-failure-worker",
        ).run_once()

        repository.create_source(_source("w6-serve-source", "w6-serve.example.com"))
        repository.create_schedule(_schedule("w6-serve-schedule"))
        # This is the same scheduler/runtime boundary used by
        # ``irh automation serve``.  The fake only replaces APScheduler's
        # wall-clock trigger so the demo remains deterministic and offline.
        stop_event = Event()
        runtime = DaemonLifecycleService(
            repository,
            scheduler,
            owner="w6-demo-runtime",
            clock=clock,
            daemon_id_factory=lambda: "w6-demo-daemon",
        )
        serve_result = runtime.run(
            stop_event=stop_event,
            scheduler_factory=lambda **_kwargs: _OneShotScheduler(stop_event),
            poll_interval_seconds=0,
            jitter_seconds=0,
            worker=AutomationWorker(
                repository,
                retriever_factory=retriever_factory,
                clock=clock,
                owner="w6-demo-serve-worker",
            ),
        )

        report_service = ReportService(workspace, clock=clock)
        try:
            report = report_service.build_pulse_report("2026-09-13", force=True)
        finally:
            report_service.close()
        if not Path(report.artifact_path).is_file():
            raise RuntimeError("W6 demo did not produce a Pulse artifact")

        with sqlite3.connect(workspace / "state.sqlite3") as connection:
            report_build_count = int(
                connection.execute("SELECT COUNT(*) FROM report_builds").fetchone()[0]
            )
            state_version = int(
                connection.execute("SELECT state_version FROM workspace_meta").fetchone()[0]
            )
        automation_status = repository.automation_status(now=clock.now_iso())
        doctor = check_workspace(workspace)
        runtime_trace: dict[str, Any] = {
            "migration": {
                "revision": migration_revision,
                "repeated_upgrade": "idempotent",
            },
            "crash_recovery": {
                "window_id": crash_tick.windows[0].window_id,
                "injected": True,
                "error": crash_error,
                "recovery": recovery_summary.model_dump(mode="json"),
            },
            "failure_path": {
                "window_id": failed_tick.windows[0].window_id,
                "worker": failed_summary.model_dump(mode="json"),
            },
            "runtime": {
                "entry": "DaemonLifecycleService -> AutomationSchedulerService.serve",
                "cli_equivalent": "irh automation serve",
                "serve": serve_result.model_dump(),
            },
            "report": {
                "build_id": report.build_id,
                "artifact_hash": report.artifact_hash,
                "artifact_path": report.artifact_path,
            },
        }
        workspace_id = load_workspace_config(workspace).workspace_id
    finally:
        repository.close()

    backup_path = out_dir / "backup"
    backup_workspace(workspace, backup_path, clock=clock)
    restored_path = out_dir / "restored-empty"
    restore_workspace(backup_path, restored_path)
    restored_doctor = check_workspace(restored_path)
    if not restored_doctor["valid"]:
        raise RuntimeError(f"W6 demo restored workspace is invalid: {restored_doctor}")

    return EngineeringDemoResult(
        scenario="mvp-0.2-engineering",
        target_workspace=str(workspace.resolve()),
        fixture_path=str(fixture_path.resolve()),
        backup_path=str(backup_path.resolve()),
        restored_path=str(restored_path.resolve()),
        report_path=str(Path(runtime_trace["report"]["artifact_path"]).resolve()),
        report_build_count=report_build_count,
        automation_status=automation_status,
        database_logical_sha256=_logical_database_digest(workspace / "state.sqlite3"),
        restored_database_logical_sha256=_logical_database_digest(restored_path / "state.sqlite3"),
        artifact_tree_sha256=_artifact_tree_digest(workspace),
        restored_artifact_tree_sha256=_artifact_tree_digest(restored_path),
        workspace_id=workspace_id,
        state_version=state_version,
        migration_revision=migration_revision,
        runtime_trace=runtime_trace,
        doctor={"workspace": doctor, "restored": restored_doctor},
    )
