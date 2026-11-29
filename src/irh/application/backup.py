"""Workspace backup service using SQLite Backup API and artifact closure replication."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from irh.application.workspace import load_workspace_config
from irh.domain.common import IdFactory
from irh.infrastructure.persistence.lock import workspace_lock
from irh.ports.clock import Clock, SystemClock


class BackupError(Exception):
    """Raised when workspace backup fails."""

    pass


def _resolve_contained_path(
    base_dir: Path,
    raw_rel_path: str,
    *,
    err_cls: type[Exception],
    must_exist: bool,
) -> Path:
    """Resolve a relative path strictly inside base_dir, rejecting traversal and symlinks."""
    if not isinstance(raw_rel_path, str) or not raw_rel_path.strip():
        raise err_cls("Empty or whitespace relative path is forbidden.")
    if "\x00" in raw_rel_path or "\\" in raw_rel_path or raw_rel_path.startswith(("/", "\\")):
        raise err_cls(f"Forbidden path characters or absolute prefix in '{raw_rel_path}'.")

    rel = Path(raw_rel_path)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise err_cls(f"Path traversal or absolute path forbidden: '{raw_rel_path}'.")
    if all(part in ("", ".") for part in rel.parts):
        raise err_cls(f"Path cannot refer to root directory: '{raw_rel_path}'.")

    base_resolved = base_dir.resolve()
    current = base_dir
    for part in rel.parts:
        if part in ("", "."):
            continue
        current = current / part
        if current.is_symlink():
            raise err_cls(f"Symlink path component forbidden for '{raw_rel_path}'.")

    try:
        candidate = (base_dir / rel).resolve(strict=must_exist)
    except OSError as exc:
        raise err_cls(f"Contained path '{raw_rel_path}' could not be resolved: {exc}") from exc

    if candidate == base_resolved or not candidate.is_relative_to(base_resolved):
        raise err_cls(f"Path '{raw_rel_path}' escapes base directory '{base_dir}'.")

    return candidate


class BackupFileRecord(BaseModel):
    """Audit record for an immutable backed-up file."""

    model_config = ConfigDict(extra="forbid")

    path: str
    sha256: str
    byte_size: int


class BackupManifest(BaseModel):
    """Manifest describing a consistent, verifiable workspace backup."""

    model_config = ConfigDict(extra="forbid")

    manifest_version: str = "1.0"
    backup_id: str
    workspace_id: str
    source_workspace_path: str
    created_at: str
    database: BackupFileRecord
    config_files: list[BackupFileRecord] = Field(default_factory=list)
    artifacts: list[BackupFileRecord] = Field(default_factory=list)

    def canonical_json(self) -> str:
        """Produce deterministic JSON representation."""
        return json.dumps(self.model_dump(mode="json"), indent=2, sort_keys=True)


def backup_workspace(
    workspace_path: Path,
    out_dir: Path,
    clock: Clock | None = None,
) -> BackupManifest:
    """Create a consistent atomic backup of workspace using SQLite backup API and artifact closure."""
    clock = clock or SystemClock()

    if not (workspace_path / "workspace.toml").is_file():
        raise BackupError(
            f"'{workspace_path}' is not a valid IRH workspace (workspace.toml missing)."
        )

    # Acquire write lock on source workspace
    with workspace_lock(workspace_path):
        if out_dir.exists() and any(out_dir.iterdir()):
            raise BackupError(f"Target backup directory '{out_dir}' is not empty.")

        out_dir.mkdir(parents=True, exist_ok=True)
        ws_config = load_workspace_config(workspace_path)

        # 1. Atomic database backup via SQLite Backup API
        src_db = _resolve_contained_path(
            workspace_path, "state.sqlite3", err_cls=BackupError, must_exist=False
        )
        if not src_db.is_file():
            raise BackupError(f"Database 'state.sqlite3' missing in workspace '{workspace_path}'.")

        dst_db = _resolve_contained_path(
            out_dir, "state.sqlite3", err_cls=BackupError, must_exist=False
        )
        src_conn = sqlite3.connect(str(src_db))
        dst_conn = sqlite3.connect(str(dst_db))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        db_bytes = dst_db.read_bytes()
        db_hash = hashlib.sha256(db_bytes).hexdigest()
        db_record = BackupFileRecord(
            path="state.sqlite3",
            sha256=db_hash,
            byte_size=len(db_bytes),
        )

        # 2. Replicate configuration files
        config_records: list[BackupFileRecord] = []
        src_ws_toml = _resolve_contained_path(
            workspace_path, "workspace.toml", err_cls=BackupError, must_exist=True
        )
        dst_ws_toml = _resolve_contained_path(
            out_dir, "workspace.toml", err_cls=BackupError, must_exist=False
        )
        ws_toml_bytes = src_ws_toml.read_bytes()
        dst_ws_toml.write_bytes(ws_toml_bytes)
        config_records.append(
            BackupFileRecord(
                path="workspace.toml",
                sha256=hashlib.sha256(ws_toml_bytes).hexdigest(),
                byte_size=len(ws_toml_bytes),
            )
        )

        src_config_dir = workspace_path / "config"
        dst_config_dir = out_dir / "config"
        if src_config_dir.is_symlink():
            raise BackupError(
                f"Symlink config directory forbidden during backup: '{src_config_dir}'."
            )
        if src_config_dir.is_dir():
            dst_config_dir.mkdir(parents=True, exist_ok=True)
            for cfg_file in sorted(src_config_dir.iterdir()):
                if cfg_file.is_symlink():
                    raise BackupError(f"Symlink config file forbidden during backup: '{cfg_file}'.")
                if cfg_file.is_file():
                    rel_cfg = f"config/{cfg_file.name}"
                    src_cfg = _resolve_contained_path(
                        workspace_path, rel_cfg, err_cls=BackupError, must_exist=True
                    )
                    dst_cfg = _resolve_contained_path(
                        out_dir, rel_cfg, err_cls=BackupError, must_exist=False
                    )
                    content = src_cfg.read_bytes()
                    dst_cfg.write_bytes(content)
                    config_records.append(
                        BackupFileRecord(
                            path=rel_cfg,
                            sha256=hashlib.sha256(content).hexdigest(),
                            byte_size=len(content),
                        )
                    )

        # 3. Query artifacts table in backed-up DB to find all referenced artifacts
        artifact_records: list[BackupFileRecord] = []
        chk_conn = sqlite3.connect(str(dst_db))
        try:
            cursor = chk_conn.cursor()
            rows = cursor.execute(
                "SELECT sha256, relative_path, byte_size FROM artifacts ORDER BY sha256"
            ).fetchall()
        finally:
            chk_conn.close()

        for sha, rel_path, _byte_size in rows:
            src_art = _resolve_contained_path(
                workspace_path, rel_path, err_cls=BackupError, must_exist=True
            )
            if not src_art.is_file():
                raise BackupError(
                    f"Referenced artifact file '{rel_path}' ({sha}) missing on disk in source workspace."
                )

            dst_art = _resolve_contained_path(
                out_dir, rel_path, err_cls=BackupError, must_exist=False
            )
            dst_art.parent.mkdir(parents=True, exist_ok=True)
            content = src_art.read_bytes()
            actual_hash = hashlib.sha256(content).hexdigest()
            if actual_hash != sha:
                raise BackupError(
                    f"Artifact hash corruption detected during backup: expected {sha}, got {actual_hash}"
                )
            dst_art.write_bytes(content)
            artifact_records.append(
                BackupFileRecord(
                    path=rel_path,
                    sha256=sha,
                    byte_size=len(content),
                )
            )

        backup_id = IdFactory.make_id(
            ws_config.mode, seed=f"bkp-{ws_config.workspace_id}-{clock.now_iso()}"
        )
        manifest = BackupManifest(
            manifest_version="1.0",
            backup_id=backup_id,
            workspace_id=ws_config.workspace_id,
            source_workspace_path=str(workspace_path.resolve()),
            created_at=clock.now_iso(),
            database=db_record,
            config_files=config_records,
            artifacts=artifact_records,
        )

        manifest_path = out_dir / "backup-manifest.json"
        manifest_path.write_text(manifest.canonical_json(), encoding="utf-8")

        return manifest
