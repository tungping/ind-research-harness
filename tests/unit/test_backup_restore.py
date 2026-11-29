"""Unit and integration tests for workspace backup and restore operations."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tomllib
from pathlib import Path

import pytest

from irh.application.backup import BackupError, backup_workspace
from irh.application.ingest import ingest_manifest
from irh.application.restore import RestoreError, restore_workspace
from irh.application.runner import ControlledRunner
from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ConfidenceLevel, LinkRelation
from irh.contracts.research import QuestionType
from irh.contracts.result import (
    ProposedClaim,
    ProposedLink,
    ProposedThesis,
    ResultPackage,
)
from irh.domain.common import WorkspaceMode
from irh.ports.clock import SimulatedClock


@pytest.fixture
def populated_workspace(tmp_path: Path) -> Path:
    ws_dir = tmp_path / "orig_ws"
    clock = SimulatedClock("2026-09-01T10:00:00Z")
    init_workspace(ws_dir, mode=WorkspaceMode.OFFLINE, clock=clock)

    # Ingest document
    doc_path = tmp_path / "sample.txt"
    doc_path.write_text("TSMC N2 enters risk production in 2024.", encoding="utf-8")
    manifest_data = {
        "manifest_id": "man-backup-01",
        "sources": [
            {
                "path": "sample.txt",
                "source_type": "txt",
                "publisher": "TSMC",
                "canonical_locator": "https://tsmc.example.com/n2",
                "identity_key": "tsmc:n2:2024-09",
                "published_at": "2024-09-01",
                "synthetic": True,
            }
        ],
    }
    manifest_file = tmp_path / "source-manifest.json"
    manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")

    report = ingest_manifest(ws_dir, manifest_file, clock=clock)
    snap_id = report.items[0].snapshot_id
    assert snap_id is not None

    # Run research and commit
    runner = ControlledRunner(ws_dir, clock=clock)
    run_id, contract = runner.create_run("What is the N2 node timeline?", QuestionType.FACTUAL)

    from irh.contracts.result import Citation, Completeness

    quote_text = "TSMC N2 enters risk production in 2024."
    pkg = ResultPackage(
        run_id=run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="exec-offline",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        simulated=False,
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-n2-risk",
                title="TSMC N2 Risk Production",
                statement=quote_text,
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=contract.permitted_source_ids[0]
                        if contract.permitted_source_ids
                        else "src-1",
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote=quote_text,
                    )
                ],
            )
        ],
        proposed_theses=[
            ProposedThesis(
                thesis_id="ths-n2-schedule",
                title="TSMC Leading Node Cadence",
                statement="TSMC maintains 2-year cadence with N2 risk production in 2024.",
                confidence=ConfidenceLevel.MEDIUM,
                falsifiers=["TSMC delays N2 risk production to 2025"],
            )
        ],
        proposed_links=[
            ProposedLink(
                source_id="ths-n2-schedule",
                target_id="clm-n2-risk",
                relation=LinkRelation.SUPPORTS,
            )
        ],
        failed_searches=[],
        unmet_requirements=[],
    )

    run = runner.execute_run(run_id, result_package=pkg)
    assert run.resolution == "COMMITTED"
    runner.close()

    return ws_dir


def test_backup_and_restore_full_fidelity(populated_workspace: Path, tmp_path: Path) -> None:
    clock = SimulatedClock("2026-09-02T12:00:00Z")
    backup_dir = tmp_path / "backup_out"

    # 1. Backup workspace
    manifest = backup_workspace(populated_workspace, backup_dir, clock=clock)
    assert manifest.manifest_version == "1.0"
    assert (backup_dir / "backup-manifest.json").is_file()
    assert (backup_dir / "state.sqlite3").is_file()
    assert (backup_dir / "workspace.toml").is_file()
    assert len(manifest.artifacts) >= 1

    # 2. Rejection of non-empty destination
    dirty_dir = tmp_path / "dirty_restore"
    dirty_dir.mkdir(parents=True)
    (dirty_dir / "existing_file.txt").write_text("not empty", encoding="utf-8")
    with pytest.raises(RestoreError, match="not empty"):
        restore_workspace(backup_dir, dirty_dir)

    # 3. Successful restoration into empty directory
    restored_dir = tmp_path / "restored_ws"
    result = restore_workspace(backup_dir, restored_dir)
    assert result.status == "ok"
    assert result.database_check == "ok"
    assert result.foreign_key_violations == 0
    assert result.artifacts_restored == len(manifest.artifacts)

    # 4. Verify canonical state query in restored workspace
    authority = StateAuthority(restored_dir, clock=clock)
    active = authority.get_current_state()
    obj_ids = {o.object_id for o in active}
    assert "clm-n2-risk" in obj_ids
    assert "ths-n2-schedule" in obj_ids

    # Explain object works and provenance matches original
    explanation = authority.explain_object("ths-n2-schedule")
    assert explanation.object_id == "ths-n2-schedule"
    assert len(explanation.supporting_links) == 1
    assert explanation.supporting_links[0].target_id == "clm-n2-risk"
    authority.close()


def test_backup_fails_if_source_not_workspace(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    out_dir = tmp_path / "out"
    with pytest.raises(BackupError, match="not a valid IRH workspace"):
        backup_workspace(empty_dir, out_dir)


def test_restore_fails_on_corrupted_manifest_hash(
    populated_workspace: Path, tmp_path: Path
) -> None:
    backup_dir = tmp_path / "backup_tampered"
    backup_workspace(populated_workspace, backup_dir)

    # Tamper with restored database file
    db_file = backup_dir / "state.sqlite3"
    db_file.write_bytes(db_file.read_bytes() + b"\x00")

    target_dir = tmp_path / "restore_tampered"
    with pytest.raises(RestoreError, match="Database hash mismatch"):
        restore_workspace(backup_dir, target_dir)


def test_restore_rejects_path_traversal_in_manifest(
    populated_workspace: Path, tmp_path: Path
) -> None:
    backup_dir = tmp_path / "backup_traversal"
    backup_workspace(populated_workspace, backup_dir)

    manifest_path = backup_dir / "backup-manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))

    for bad_path in ("../etc/passwd", "/tmp/abs_escape", "config\\evil.toml"):
        tampered = json.loads(json.dumps(manifest_data))
        tampered["config_files"][0]["path"] = bad_path
        manifest_path.write_text(json.dumps(tampered), encoding="utf-8")

        target_dir = tmp_path / f"restore_{abs(hash(bad_path))}"
        with pytest.raises(RestoreError):
            restore_workspace(backup_dir, target_dir)


def test_restore_rejects_symlink_escape_in_backup(
    populated_workspace: Path, tmp_path: Path
) -> None:
    backup_dir = tmp_path / "backup_symlink"
    backup_workspace(populated_workspace, backup_dir)

    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("SECRET_CONTENT", encoding="utf-8")
    outside_hash = hashlib.sha256(b"SECRET_CONTENT").hexdigest()

    cfg_link = backup_dir / "config" / "leak.toml"
    cfg_link.parent.mkdir(parents=True, exist_ok=True)
    cfg_link.symlink_to(outside_secret)

    manifest_path = backup_dir / "backup-manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_data["config_files"].append(
        {"path": "config/leak.toml", "sha256": outside_hash, "byte_size": 14}
    )
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

    with pytest.raises(RestoreError, match="Symlink"):
        restore_workspace(backup_dir, tmp_path / "restore_sym")


def test_backup_rejects_symlink_and_malicious_artifact_path(
    populated_workspace: Path, tmp_path: Path
) -> None:
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("outside", encoding="utf-8")

    # 1. Symlink in config/
    cfg_link = populated_workspace / "config" / "evil.toml"
    cfg_link.parent.mkdir(parents=True, exist_ok=True)
    cfg_link.symlink_to(outside_file)
    with pytest.raises(BackupError, match="Symlink"):
        backup_workspace(populated_workspace, tmp_path / "bkp_sym_cfg")
    cfg_link.unlink()

    # 2. Malicious relative_path in SQLite artifacts table
    db_path = populated_workspace / "state.sqlite3"
    outside_hash = hashlib.sha256(b"outside").hexdigest()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO artifacts (sha256, relative_path, byte_size, media_type, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (outside_hash, "../outside.txt", 7, "text/plain", "2026-09-01T10:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(BackupError):
        backup_workspace(populated_workspace, tmp_path / "bkp_trav_db")


def test_restore_rejects_malicious_sqlite_artifact_relative_path(
    populated_workspace: Path, tmp_path: Path
) -> None:
    backup_dir = tmp_path / "backup_db_trav"
    backup_workspace(populated_workspace, backup_dir)

    outside_file = tmp_path / "outside_art.txt"
    outside_file.write_bytes(b"evil")
    outside_hash = hashlib.sha256(b"evil").hexdigest()

    db_file = backup_dir / "state.sqlite3"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute(
            "INSERT INTO artifacts (sha256, relative_path, byte_size, media_type, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (outside_hash, "../outside_art.txt", 4, "text/plain", "2026-09-01T10:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()

    manifest_path = backup_dir / "backup-manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    db_bytes = db_file.read_bytes()
    manifest_data["database"]["sha256"] = hashlib.sha256(db_bytes).hexdigest()
    manifest_data["database"]["byte_size"] = len(db_bytes)
    manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")

    with pytest.raises(RestoreError):
        restore_workspace(backup_dir, tmp_path / "restore_db_trav")


def test_restore_handles_and_rejects_toml_injection_in_ids(
    populated_workspace: Path, tmp_path: Path
) -> None:
    backup_dir = tmp_path / "backup_toml"
    backup_workspace(populated_workspace, backup_dir)

    manifest_path = backup_dir / "backup-manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Newlines in backup_id must be rejected fail-closed
    bad_manifest = json.loads(json.dumps(manifest_data))
    bad_manifest["backup_id"] = 'bkp-1"\n[injected]\nevil = "true'
    manifest_path.write_text(json.dumps(bad_manifest), encoding="utf-8")
    with pytest.raises(RestoreError, match="control characters"):
        restore_workspace(backup_dir, tmp_path / "restore_toml_nl")

    # Quotes/backslashes without control chars are safely TOML-escaped
    quoted_manifest = json.loads(json.dumps(manifest_data))
    quoted_manifest["backup_id"] = 'bkp-"quoted"\\id'
    manifest_path.write_text(json.dumps(quoted_manifest), encoding="utf-8")
    target_dir = tmp_path / "restore_toml_ok"
    res = restore_workspace(backup_dir, target_dir)
    assert res.backup_id == 'bkp-"quoted"\\id'
    parsed_toml = tomllib.loads((target_dir / "workspace.toml").read_text(encoding="utf-8"))
    assert parsed_toml["restored_from_backup_id"] == 'bkp-"quoted"\\id'
