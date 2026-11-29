"""Unit tests for restricted-$HOME graceful degradation and version single-source-of-truth."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

import irh
from irh.application.auth_manager import (
    CredentialsStore,
    build_auth_status_overview,
    get_credentials_path,
    load_credentials_store,
)
from irh.application.cli_config import (
    _read_raw_json,
    discover_workspace_path,
    get_user_config_path,
)
from irh.application.service_adapter import build_dify_openapi_schema
from irh.cli.main import CLI_VERSION, app
from irh.infrastructure.persistence import database

runner = CliRunner()


def test_restricted_home_permission_error_degrades_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User config, credentials, auth overview, and `irh schema check` tolerate PermissionError."""
    restricted_home = tmp_path / "restricted_home"
    monkeypatch.setenv("HOME", str(restricted_home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("IRH_CLI_CONFIG_PATH", raising=False)
    monkeypatch.delenv("IRH_CREDENTIALS_PATH", raising=False)

    user_cfg_path = get_user_config_path()
    cred_path = get_credentials_path()
    outside_cwd = tmp_path / "outside"
    outside_cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(outside_cwd)

    orig_is_file = Path.is_file

    def guarded_is_file(self: Path) -> bool:
        if (
            self == user_cfg_path
            or self == cred_path
            or restricted_home in self.parents
            or self == restricted_home
        ):
            raise PermissionError(13, "Permission denied", str(self))
        if str(self).startswith("/opt/homebrew/bin/"):
            return False
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", guarded_is_file)
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    assert _read_raw_json(user_cfg_path) == {}
    assert load_credentials_store() == CredentialsStore()
    overview = build_auth_status_overview()
    assert overview["credentials_path"] == str(cred_path)
    assert overview["credentials_file_exists"] is False
    assert discover_workspace_path(cwd=outside_cwd) == (None, "none")

    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.chdir(repo_root)
    result = runner.invoke(app, ["schema", "check"])
    assert result.exit_code == 0, result.output

    cfg_result = runner.invoke(app, ["config", "show", "--json"])
    assert cfg_result.exit_code == 0, cfg_result.output
    assert '"user_config_exists": false' in cfg_result.stdout


def test_discover_workspace_path_tolerates_permission_error_on_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """discover_workspace_path degrades cleanly when candidate directories deny stat()."""
    blocked_dir = tmp_path / "blocked_ws"
    blocked_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(tmp_path / "nonexistent" / "config.json"))

    orig_is_file = Path.is_file

    def blocked_is_file(self: Path) -> bool:
        if self.parent == blocked_dir:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", blocked_is_file)
    assert discover_workspace_path(cwd=blocked_dir) == (None, "none")


def test_version_single_source_of_truth() -> None:
    """CLI_VERSION and Dify OpenAPI version match irh.__version__."""
    assert irh.__version__ == CLI_VERSION
    assert build_dify_openapi_schema()["info"]["version"] == irh.__version__


def test_get_alembic_config_requires_packaged_alembic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_get_alembic_config raises FileNotFoundError if packaged alembic.ini is absent."""
    fake_db_file = tmp_path / "a" / "b" / "c" / "database.py"
    fake_db_file.parent.mkdir(parents=True, exist_ok=True)
    fake_db_file.write_text("# stub", encoding="utf-8")
    monkeypatch.setattr(database, "__file__", str(fake_db_file))

    with pytest.raises(FileNotFoundError, match="Packaged Alembic config not found"):
        database._get_alembic_config()


def test_run_review_prints_hold_reason_and_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`irh run review` prints HOLD status, wait_reason, and review gaps when held at NEEDS_REVIEW."""
    from irh.application import ask_workflow
    from irh.application.ask_workflow import RunReviewOutcome

    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        ask_workflow,
        "review_and_advance_run",
        lambda *_args, **_kwargs: RunReviewOutcome(
            run_id="run-123",
            contract_id="ctr-123",
            reviewer_id="codex:gpt-6-luna",
            blind_review_id="rev-b",
            compare_review_id="rev-c",
            review_verdict="NEEDS_REVIEW",
            lifecycle="WAITING",
            stage="VERIFY",
            resolution=None,
            commit_disposition=None,
            checkpoint_version=0,
            wait_reason="NEEDS_REVIEW",
            identified_gaps=["claim-17 cross-source date conflict (Nov 22 vs Nov 23)"],
            review_hold_items=[
                "claim-17 [NEEDS_REVIEW] (QA-REV-04): Reuters cites Nov 22 while AP cites Nov 23"
            ],
        ),
    )

    res = runner.invoke(app, ["--workspace", str(ws), "run", "review", "run-123"])
    assert res.exit_code == 0, res.output
    assert "HOLD (WAITING / VERIFY / NEEDS_REVIEW, State: v0)" in res.stdout
    assert "Hold / Review Reasons:" in res.stdout
    assert "claim-17 [NEEDS_REVIEW] (QA-REV-04)" in res.stdout
    assert "claim-17 cross-source date conflict" in res.stdout
