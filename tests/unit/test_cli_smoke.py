"""Smoke tests for CLI entry point and commands."""

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.cli.main import app
from irh.domain.common import ExitCode

runner = CliRunner()


def test_cli_help() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Industry Research Harness" in result.output
    assert "init" in result.output
    assert "doctor" in result.output
    assert "scan" in result.output
    assert "relay" in result.output
    assert "qa" in result.output
    assert "state" in result.output


def test_cli_doctor_global_json() -> None:
    result = runner.invoke(app, ["--json", "doctor"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["status"] == "ok"
    assert data["checks"]["python"]["compatible"] is True
    assert data["checks"]["sqlite"]["foreign_keys"] is True


def test_cli_init_and_doctor_with_workspace(temp_dir: Path) -> None:
    ws_path = temp_dir / "cli_ws"

    # Init
    init_res = runner.invoke(app, ["init", "--path", str(ws_path), "--mode", "offline"])
    assert init_res.exit_code == ExitCode.SUCCESS
    assert "Successfully initialized workspace" in init_res.output

    # Doctor on initialized workspace
    doc_res = runner.invoke(app, ["-w", str(ws_path), "doctor"])
    assert doc_res.exit_code == ExitCode.SUCCESS
    assert "PASS" in doc_res.output


def test_cli_init_refuses_overwrite(temp_dir: Path) -> None:
    ws_path = temp_dir / "already_exists"
    ws_path.mkdir()
    (ws_path / "dummy.txt").write_text("data")

    res = runner.invoke(app, ["init", "--path", str(ws_path)])
    assert res.exit_code == ExitCode.USAGE_ERROR
    assert "exists and is not empty" in " ".join(res.output.split())
