"""Unit tests for workspace initialization and validation."""

import hashlib
import tomllib
from pathlib import Path

import pytest

from irh.application.workspace import (
    WorkspaceInitError,
    check_workspace,
    init_workspace,
    load_workspace_config,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import PolicyVersionModel
from irh.ports.clock import SimulatedClock


def test_init_workspace_creates_structure_and_config(
    temp_dir: Path, sim_clock: SimulatedClock
) -> None:
    ws_path = temp_dir / "test_workspace"
    config = init_workspace(
        path=ws_path,
        mode=WorkspaceMode.OFFLINE,
        topic_id="semiconductors-chips-memory",
        clock=sim_clock,
    )

    assert config.mode == WorkspaceMode.OFFLINE
    assert config.state_version == 0
    assert config.topic_id == "semiconductors-chips-memory"
    assert config.created_at == "2026-09-01T00:00:00+00:00"

    # Verify directory structure
    assert (ws_path / "workspace.toml").is_file()
    assert (ws_path / "artifacts" / "sha256").is_dir()
    assert (ws_path / "inbox").is_dir()
    assert (ws_path / "exchanges").is_dir()
    assert (ws_path / "reports").is_dir()
    assert (ws_path / "logs").is_dir()
    assert (ws_path / "config" / "policy.toml").is_file()
    assert (ws_path / "config" / "topic.toml").is_file()

    # Verify check_workspace
    check = check_workspace(ws_path)
    assert check["valid"] is True
    assert check["missing_dirs"] == []


def test_init_workspace_refuses_non_empty_dir(temp_dir: Path) -> None:
    ws_path = temp_dir / "non_empty"
    ws_path.mkdir()
    (ws_path / "existing_file.txt").write_text("hello", encoding="utf-8")

    with pytest.raises(WorkspaceInitError, match="exists and is not empty"):
        init_workspace(path=ws_path)


def test_fixture_workspace_mode_persists(temp_dir: Path) -> None:
    ws_path = temp_dir / "fixture_ws"
    config = init_workspace(path=ws_path, mode=WorkspaceMode.FIXTURE)
    assert config.mode == WorkspaceMode.FIXTURE

    loaded = load_workspace_config(ws_path)
    assert loaded.mode == WorkspaceMode.FIXTURE


def test_custom_policy_name_is_consistent_with_registered_version(temp_dir: Path) -> None:
    ws_path = temp_dir / "custom_policy_workspace"
    policy_id = "mvp-0.4-wp0-nonproduction-eval"

    config = init_workspace(path=ws_path, policy_name=policy_id)
    policy_path = ws_path / "config" / "policy.toml"
    policy_content = policy_path.read_text(encoding="utf-8")
    policy_data = tomllib.loads(policy_content)

    assert config.policy_name == policy_id
    assert policy_data["policy_name"] == policy_id
    assert policy_data["network_enabled"] is False
    assert policy_data["max_external_calls"] == 0
    assert policy_data["api_spend_limit_usd"] == "0"

    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    try:
        session_factory = get_session_factory(engine)
        with session_factory() as session:
            policy_version = session.get(PolicyVersionModel, (policy_id, "1.0"))
            assert policy_version is not None
            assert (
                policy_version.canonical_hash
                == hashlib.sha256(policy_content.encode("utf-8")).hexdigest()
            )
            assert policy_version.payload_json == policy_content
    finally:
        engine.dispose()
