from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from irh.application.policy_version import (
    PolicyVersionError,
    activate_policy_version,
    register_policy_version,
)
from irh.application.workspace import init_workspace
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import PolicyVersionModel

POLICY_ID = "mvp-0.4-wp0-nonproduction-eval"


def _workspace(path: Path) -> Path:
    init_workspace(path, policy_name=POLICY_ID)
    return path


def _payload(path: Path, *, policy_id: str = POLICY_ID, calls: int = 1) -> Path:
    target = path / "policy-v1.1.toml"
    target.write_text(
        "\n".join(
            [
                f'policy_name = "{policy_id}"',
                "network_enabled = true",
                'api_spend_limit_usd = "0"',
                f"max_external_calls = {calls}",
                "max_run_active_seconds = 300",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return target


def _versions(workspace: Path) -> list[PolicyVersionModel]:
    engine = create_sqlite_engine(workspace / "state.sqlite3")
    try:
        factory = get_session_factory(engine)
        with factory() as session:
            return list(
                session.scalars(
                    select(PolicyVersionModel).where(PolicyVersionModel.policy_id == POLICY_ID)
                ).all()
            )
    finally:
        engine.dispose()


def test_register_keeps_existing_zero_call_policy_active(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path / "workspace")
    policy_path = workspace / "config" / "policy.toml"
    original_active = policy_path.read_bytes()
    payload_path = _payload(tmp_path)

    result = register_policy_version(workspace, payload_path, "1.1")

    assert result.policy_id == POLICY_ID
    assert result.version == "1.1"
    assert result.registered_new is True
    assert result.activated is False
    assert result.active_version_before == "1.0"
    assert result.active_version_after == "1.0"
    assert policy_path.read_bytes() == original_active
    assert {row.version for row in _versions(workspace)} == {"1.0", "1.1"}


def test_registration_is_idempotent_for_identical_version_payload(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path / "workspace")
    payload_path = _payload(tmp_path)

    first = register_policy_version(workspace, payload_path, "1.1")
    second = register_policy_version(workspace, payload_path, "1.1")

    assert first.registered_new is True
    assert second.registered_new is False
    assert second.active_version_after == "1.0"
    assert len(_versions(workspace)) == 2


def test_registration_rejects_version_reuse_with_different_bytes(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path / "workspace")
    first_payload = _payload(tmp_path)
    register_policy_version(workspace, first_payload, "1.1")
    changed_payload = _payload(tmp_path, calls=2)

    with pytest.raises(PolicyVersionError, match="already registered with different bytes"):
        register_policy_version(workspace, changed_payload, "1.1")


def test_registration_rejects_payload_for_another_policy_id(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path / "workspace")
    payload_path = _payload(tmp_path, policy_id="another-policy")
    original_active = (workspace / "config" / "policy.toml").read_bytes()

    with pytest.raises(PolicyVersionError, match="policy_name must match"):
        register_policy_version(workspace, payload_path, "1.1")

    assert (workspace / "config" / "policy.toml").read_bytes() == original_active
    assert {row.version for row in _versions(workspace)} == {"1.0"}


def test_registration_rejects_duplicate_payload_hash_under_new_version(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path / "workspace")
    active_payload = workspace / "config" / "policy.toml"
    duplicate = tmp_path / "duplicate.toml"
    duplicate.write_bytes(active_payload.read_bytes())

    with pytest.raises(PolicyVersionError, match="already registered under another version"):
        register_policy_version(workspace, duplicate, "2.0")

    assert {row.version for row in _versions(workspace)} == {"1.0"}


def test_activate_rejects_external_policy_without_preflight_receipt(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path / "workspace")
    payload_path = _payload(tmp_path)
    register_policy_version(workspace, payload_path, "1.1")
    active_before = (workspace / "config" / "policy.toml").read_bytes()

    with pytest.raises(PolicyVersionError, match="preflight receipt is required"):
        activate_policy_version(workspace, "1.1")

    active = (workspace / "config" / "policy.toml").read_bytes()
    assert active == active_before
    assert active != payload_path.read_bytes()
    assert len(_versions(workspace)) == 2


def test_wp0_receipt_gate_does_not_change_other_policy_activation(tmp_path: Path) -> None:
    workspace = tmp_path / "unrelated-workspace"
    init_workspace(workspace, policy_name="unrelated-external-policy")
    payload_path = _payload(tmp_path, policy_id="unrelated-external-policy")
    register_policy_version(workspace, payload_path, "1.1")

    result = activate_policy_version(workspace, "1.1")

    assert result.activated is True
    assert result.active_version_before == "1.0"
    assert result.active_version_after == "1.1"
    assert (workspace / "config" / "policy.toml").read_bytes() == payload_path.read_bytes()


def test_activate_rejects_an_unregistered_version_without_changing_active_file(
    tmp_path: Path,
) -> None:
    workspace = _workspace(tmp_path / "workspace")
    active_path = workspace / "config" / "policy.toml"
    original_active = active_path.read_bytes()

    with pytest.raises(PolicyVersionError, match="is not registered"):
        activate_policy_version(workspace, "1.1")

    assert active_path.read_bytes() == original_active
