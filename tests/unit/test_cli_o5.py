"""Unit tests for O5 CLI commands: run resume, run cancel, backup and restore."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.application.runner import ControlledRunner
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.contracts.research import QuestionType
from irh.domain.common import WorkspaceMode

runner = CliRunner()


def test_cli_run_cancel(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_cancel"
    init_workspace(ws_dir, mode=WorkspaceMode.OFFLINE)

    ctrl = ControlledRunner(ws_dir)
    run_id, _ = ctrl.create_run("Is wafer demand rising?", QuestionType.FACTUAL)
    ctrl.close()

    result = runner.invoke(app, ["--workspace", str(ws_dir), "run", "cancel", run_id, "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["run_id"] == run_id
    assert data["lifecycle"] == "CANCELLED"
    assert data["stage"] == "ABORT"


def test_cli_run_resume_waiting(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_resume"
    init_workspace(ws_dir, mode=WorkspaceMode.OFFLINE)

    ctrl = ControlledRunner(ws_dir)
    run_id, _ = ctrl.create_run("Is wafer demand rising?", QuestionType.FACTUAL)
    ctrl.close()

    # Resume when no result package exists -> returns code 10 (WAITING_FOR_INPUT)
    result = runner.invoke(app, ["--workspace", str(ws_dir), "run", "resume", run_id, "--json"])
    assert result.exit_code == 10
    data = json.loads(result.stdout)
    assert data["lifecycle"] == "WAITING"


def test_cli_backup_and_restore(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_src"
    init_workspace(ws_dir, mode=WorkspaceMode.OFFLINE)
    backup_dir = tmp_path / "backup_cli"
    restored_dir = tmp_path / "ws_restored"

    # Backup
    bkp_res = runner.invoke(
        app, ["--workspace", str(ws_dir), "backup", "--out", str(backup_dir), "--json"]
    )
    assert bkp_res.exit_code == 0
    bkp_data = json.loads(bkp_res.stdout)
    assert bkp_data["manifest_version"] == "1.0"
    assert (backup_dir / "backup-manifest.json").is_file()

    # Restore
    rst_res = runner.invoke(
        app, ["--workspace", str(restored_dir), "restore", "--from", str(backup_dir), "--json"]
    )
    assert rst_res.exit_code == 0
    rst_data = json.loads(rst_res.stdout)
    assert rst_data["status"] == "ok"
    assert rst_data["database_check"] == "ok"
    assert (restored_dir / "state.sqlite3").is_file()
    assert (restored_dir / "workspace.toml").is_file()
