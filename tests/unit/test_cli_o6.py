"""Unit tests for O6 CLI commands: demo and eval run."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.cli.main import app

runner = CliRunner()


def test_cli_demo_command(tmp_path: Path) -> None:
    demo_out = tmp_path / "demo_cli_dir"

    res = runner.invoke(
        app, ["demo", "--scenario", "chips-memory", "--out", str(demo_out), "--json"]
    )
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["scenario"] == "chips-memory"
    assert data["total_days"] == 7
    assert (demo_out / "state.sqlite3").is_file()
    assert (demo_out / "workspace.toml").is_file()


def test_cli_eval_run_command(tmp_path: Path) -> None:
    suite_dir = Path("tests/fixtures/acceptance")
    eval_out = tmp_path / "eval_cli_dir"

    res = runner.invoke(
        app, ["eval", "run", "--suite", str(suite_dir), "--out", str(eval_out), "--json"]
    )
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["total_cases"] == 20
    assert data["passed_cases"] == 20
    assert data["failed_cases"] == 0
    assert (eval_out / "evaluation-report.json").is_file()
    assert (eval_out / "evaluation-report.md").is_file()
