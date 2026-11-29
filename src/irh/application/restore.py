"""Workspace restore service: reconstruct verified workspace from backup snapshot."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from irh.application.backup import BackupManifest, _resolve_contained_path


class RestoreError(Exception):
    """Raised when workspace restoration fails."""

    pass


class RestoreResult(BaseModel):
    """Result details of a verified workspace restoration."""

    model_config = ConfigDict(extra="forbid")

    status: str
    backup_id: str
    workspace_id: str
    restored_path: str
    database_check: str
    foreign_key_violations: int
    artifacts_restored: int
    config_files_restored: int


def restore_workspace(
    backup_dir: Path,
    target_dir: Path,
) -> RestoreResult:
    """Restore workspace into an empty target directory, validating integrity, foreign keys, and artifact closure."""
    manifest_path = _resolve_contained_path(
        backup_dir, "backup-manifest.json", err_cls=RestoreError, must_exist=False
    )
    if not manifest_path.is_file():
        raise RestoreError(f"Backup manifest missing: '{manifest_path}'.")

    try:
        manifest = BackupManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RestoreError(f"Invalid backup manifest '{manifest_path}': {exc}") from exc

    # Enforce safe destination: target directory MUST be non-existent or empty
    if target_dir.exists() and any(target_dir.iterdir()):
        raise RestoreError(
            f"Target directory '{target_dir}' is not empty. Cannot overwrite existing data."
        )

    target_dir.mkdir(parents=True, exist_ok=True)

    # 1. Reconstruct empty workspace structure
    (target_dir / "artifacts" / "sha256").mkdir(parents=True, exist_ok=True)
    (target_dir / "inbox").mkdir(parents=True, exist_ok=True)
    (target_dir / "exchanges").mkdir(parents=True, exist_ok=True)
    (target_dir / "reports").mkdir(parents=True, exist_ok=True)
    (target_dir / "logs").mkdir(parents=True, exist_ok=True)
    (target_dir / "outbox" / "events").mkdir(parents=True, exist_ok=True)
    (target_dir / "config").mkdir(parents=True, exist_ok=True)

    # 2. Restore database
    src_db = _resolve_contained_path(
        backup_dir, manifest.database.path, err_cls=RestoreError, must_exist=True
    )
    if not src_db.is_file():
        raise RestoreError(f"Database file '{manifest.database.path}' missing in backup directory.")

    db_bytes = src_db.read_bytes()
    actual_db_hash = hashlib.sha256(db_bytes).hexdigest()
    if actual_db_hash != manifest.database.sha256:
        raise RestoreError(
            f"Database hash mismatch: expected {manifest.database.sha256}, got {actual_db_hash}"
        )

    dst_db = _resolve_contained_path(
        target_dir, manifest.database.path, err_cls=RestoreError, must_exist=False
    )
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    dst_db.write_bytes(db_bytes)

    # 3. Restore configuration files
    for cf in manifest.config_files:
        src_cfg = _resolve_contained_path(
            backup_dir, cf.path, err_cls=RestoreError, must_exist=True
        )
        if not src_cfg.is_file():
            raise RestoreError(f"Config file '{cf.path}' missing in backup directory.")

        cfg_bytes = src_cfg.read_bytes()
        actual_cfg_hash = hashlib.sha256(cfg_bytes).hexdigest()
        if actual_cfg_hash != cf.sha256:
            raise RestoreError(
                f"Config file '{cf.path}' hash mismatch: expected {cf.sha256}, got {actual_cfg_hash}"
            )

        dst_cfg = _resolve_contained_path(
            target_dir, cf.path, err_cls=RestoreError, must_exist=False
        )
        dst_cfg.parent.mkdir(parents=True, exist_ok=True)
        dst_cfg.write_bytes(cfg_bytes)

    # 4. Restore artifacts
    for art in manifest.artifacts:
        src_art = _resolve_contained_path(
            backup_dir, art.path, err_cls=RestoreError, must_exist=True
        )
        if not src_art.is_file():
            raise RestoreError(f"Artifact '{art.path}' missing in backup directory.")

        art_bytes = src_art.read_bytes()
        actual_art_hash = hashlib.sha256(art_bytes).hexdigest()
        if actual_art_hash != art.sha256:
            raise RestoreError(
                f"Artifact '{art.path}' hash mismatch: expected {art.sha256}, got {actual_art_hash}"
            )

        dst_art = _resolve_contained_path(
            target_dir, art.path, err_cls=RestoreError, must_exist=False
        )
        dst_art.parent.mkdir(parents=True, exist_ok=True)
        dst_art.write_bytes(art_bytes)

    # 5. Execute SQLite integrity_check and foreign_key_check
    conn = sqlite3.connect(str(dst_db))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        cursor = conn.cursor()

        integrity_rows = cursor.execute("PRAGMA integrity_check;").fetchall()
        if integrity_rows != [("ok",)]:
            raise RestoreError(f"SQLite integrity_check failed: {integrity_rows}")

        fk_rows = cursor.execute("PRAGMA foreign_key_check;").fetchall()
        if len(fk_rows) > 0:
            raise RestoreError(
                f"SQLite foreign_key_check failed with {len(fk_rows)} violations: {fk_rows}"
            )

        # 6. Verify artifact closure against database table
        db_artifacts = cursor.execute(
            "SELECT sha256, relative_path FROM artifacts ORDER BY sha256"
        ).fetchall()
        for sha, rel_path in db_artifacts:
            disk_art = _resolve_contained_path(
                target_dir, rel_path, err_cls=RestoreError, must_exist=True
            )
            if not disk_art.is_file():
                raise RestoreError(
                    f"Artifact closure error: artifact {sha} ({rel_path}) missing on disk after restore."
                )
            content = disk_art.read_bytes()
            actual_hash = hashlib.sha256(content).hexdigest()
            if actual_hash != sha:
                raise RestoreError(
                    f"Artifact closure error: artifact {sha} ({rel_path}) corrupted on disk."
                )
    finally:
        conn.close()

    # 7. Record restore lineage in workspace.toml
    ws_toml_path = _resolve_contained_path(
        target_dir, "workspace.toml", err_cls=RestoreError, must_exist=False
    )
    if ws_toml_path.is_file():
        for field_name, field_val in (
            ("backup_id", manifest.backup_id),
            ("workspace_id", manifest.workspace_id),
        ):
            if any(ch in field_val for ch in ("\r", "\n", "\x00")):
                raise RestoreError(f"Unsafe control characters in manifest.{field_name}.")
        text = ws_toml_path.read_text(encoding="utf-8")
        if "restored_from_backup_id" not in text:
            text += f"\nrestored_from_backup_id = {json.dumps(manifest.backup_id)}\n"
            text += f"restored_from_workspace_id = {json.dumps(manifest.workspace_id)}\n"
            ws_toml_path.write_text(text, encoding="utf-8")

    return RestoreResult(
        status="ok",
        backup_id=manifest.backup_id,
        workspace_id=manifest.workspace_id,
        restored_path=str(target_dir.resolve()),
        database_check="ok",
        foreign_key_violations=0,
        artifacts_restored=len(manifest.artifacts),
        config_files_restored=len(manifest.config_files),
    )
