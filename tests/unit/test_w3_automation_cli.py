"""Offline CLI tests for the W3 automation command surface."""

from __future__ import annotations

import json
import signal
from pathlib import Path
from threading import Event

from typer.testing import CliRunner, Result

from irh.application.workspace import init_workspace
from irh.cli.commands.automation import (
    _install_serve_signal_handlers,
    _restore_serve_signal_handlers,
)
from irh.cli.main import app
from irh.contracts.automation import SourceDefinition, SourceType
from irh.domain.common import ExitCode
from irh.infrastructure.persistence.automation_repository import (
    SqlAlchemyAutomationRepository,
)
from irh.infrastructure.persistence.lock import workspace_lock

runner = CliRunner()


def _workspace_with_source(path: Path) -> None:
    init_workspace(path)
    repository = SqlAlchemyAutomationRepository(path)
    try:
        repository.create_source(
            SourceDefinition(
                source_id="source-1",
                source_type=SourceType.RSS,
                seed_url="https://example.com/feed",
                allowed_hosts=["example.com"],
                schedule="manual",
            )
        )
    finally:
        repository.close()


def _add_schedule(path: Path, *, trigger: str = "0 * * * *", grace: int = 0) -> Result:
    return runner.invoke(
        app,
        [
            "-w",
            str(path),
            "automation",
            "schedule",
            "add",
            "schedule-1",
            "--topic",
            "semiconductors-chips-memory",
            "--trigger",
            trigger,
            "--misfire-grace-seconds",
            str(grace),
            "--json",
        ],
    )


def test_schedule_mutations_tick_and_status_share_json_contract(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    _workspace_with_source(workspace)

    added = _add_schedule(workspace)
    assert added.exit_code == ExitCode.SUCCESS, added.output
    added_data = json.loads(added.output)
    assert added_data["schema_version"] == "mvp-0.2"
    assert added_data["status"] == "ok"
    assert added_data["schedule"]["version"] == 1

    listed = runner.invoke(
        app,
        ["-w", str(workspace), "automation", "schedule", "list", "--json"],
    )
    assert listed.exit_code == ExitCode.SUCCESS
    assert [item["schedule_id"] for item in json.loads(listed.output)["schedules"]] == [
        "schedule-1"
    ]

    shown = runner.invoke(
        app,
        ["-w", str(workspace), "automation", "schedule", "show", "schedule-1", "--json"],
    )
    assert shown.exit_code == ExitCode.SUCCESS
    assert json.loads(shown.output)["schedule"]["timezone"] == "UTC"

    paused = runner.invoke(
        app,
        ["-w", str(workspace), "automation", "schedule", "pause", "schedule-1", "--json"],
    )
    assert paused.exit_code == ExitCode.SUCCESS
    assert json.loads(paused.output)["schedule"]["status"] == "paused"

    resumed = runner.invoke(
        app,
        ["-w", str(workspace), "automation", "schedule", "resume", "schedule-1", "--json"],
    )
    assert resumed.exit_code == ExitCode.SUCCESS
    assert json.loads(resumed.output)["schedule"]["version"] == 3

    ticked = runner.invoke(
        app,
        [
            "-w",
            str(workspace),
            "automation",
            "tick",
            "--at",
            "2026-09-13T10:00:00+00:00",
            "--json",
        ],
    )
    assert ticked.exit_code == ExitCode.SUCCESS, ticked.output
    tick_data = json.loads(ticked.output)
    assert tick_data["status"] == "ok"
    assert tick_data["results"][0]["created_window_count"] == 1
    assert tick_data["results"][0]["windows"][0]["policy_version"] == "3"

    status = runner.invoke(
        app,
        ["--json", "-w", str(workspace), "automation", "status"],
    )
    assert status.exit_code == ExitCode.SUCCESS
    status_data = json.loads(status.output)
    assert status_data["schema_version"] == "mvp-0.2"
    assert status_data["automation"]["windows"]["total"] == 1
    assert status_data["automation"]["queue"]["total"] == 1

    once = runner.invoke(
        app,
        ["-w", str(workspace), "automation", "serve", "--once", "--json"],
    )
    assert once.exit_code == ExitCode.SUCCESS, once.output
    assert json.loads(once.output)["mode"] == "once"


def test_invalid_schedule_and_workspace_busy_are_explicit_rejections(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    _workspace_with_source(workspace)

    invalid = _add_schedule(workspace, trigger="not a cron rule")
    assert invalid.exit_code == ExitCode.REJECTED
    assert json.loads(invalid.output)["status"] == "rejected"

    missing_workspace = runner.invoke(app, ["--json", "automation", "status"])
    assert missing_workspace.exit_code == ExitCode.USAGE_ERROR
    assert json.loads(missing_workspace.output)["status"] == "usage_error"

    with workspace_lock(workspace, timeout=0.05):
        busy = runner.invoke(
            app,
            [
                "-w",
                str(workspace),
                "automation",
                "tick",
                "--at",
                "2026-09-13T10:00:00+00:00",
                "--json",
            ],
        )
    assert busy.exit_code == ExitCode.WORKSPACE_BUSY
    assert json.loads(busy.output)["status"] == "busy"


def test_serve_signal_handler_is_testable_and_sets_stop_event() -> None:
    stop_event = Event()
    previous = _install_serve_signal_handlers(stop_event, output_json=False)
    try:
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        assert stop_event.is_set()
    finally:
        _restore_serve_signal_handlers(previous)
