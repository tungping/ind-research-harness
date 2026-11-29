"""Content-addressed local artifact store using SHA-256."""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from irh.ports.clock import Clock, SystemClock


class ArtifactRecord(BaseModel):
    """Metadata record for a stored artifact."""

    model_config = ConfigDict(extra="forbid")

    sha256: str
    byte_size: int
    relative_path: str
    media_type: str
    synthetic: bool
    created_at: str


class ArtifactStore:
    """Stores and retrieves immutable files keyed by SHA-256 with fsync guarantees."""

    def __init__(self, root_path: Path, *, readonly: bool = False) -> None:
        self.root_path = root_path
        self.readonly = readonly
        self.artifacts_base = root_path / "artifacts" / "sha256"
        if not readonly:
            self.artifacts_base.mkdir(parents=True, exist_ok=True)

    def store(
        self,
        data: bytes,
        media_type: str = "application/octet-stream",
        synthetic: bool = False,
        clock: Clock | None = None,
    ) -> ArtifactRecord:
        """Atomically store bytes, verifying SHA-256 with fsync before registration."""
        record, _created = self.store_with_created(
            data, media_type=media_type, synthetic=synthetic, clock=clock
        )
        return record

    def store_with_created(
        self,
        data: bytes,
        media_type: str = "application/octet-stream",
        synthetic: bool = False,
        clock: Clock | None = None,
    ) -> tuple[ArtifactRecord, bool]:
        """Store bytes and report whether this call created the content file."""
        if self.readonly:
            raise PermissionError("Read-only artifact store cannot write")
        if clock is None:
            clock = SystemClock()

        digest = hashlib.sha256(data).hexdigest()
        prefix = digest[:2]
        target_dir = self.artifacts_base / prefix
        target_dir.mkdir(parents=True, exist_ok=True)

        target_file = target_dir / digest
        rel_path = f"artifacts/sha256/{prefix}/{digest}"
        created = False

        if target_file.exists():
            # Already exists: verify byte size integrity
            actual_size = target_file.stat().st_size
            if actual_size != len(data):
                raise OSError(
                    f"Integrity error: existing artifact {digest} size ({actual_size}) != expected ({len(data)})"
                )
        else:
            # Write to temporary file with fsync, then atomic rename
            tmp_file = target_dir / f".tmp_{uuid.uuid4().hex}"
            try:
                with open(tmp_file, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                tmp_file.replace(target_file)
                created = True
            except Exception:
                if tmp_file.exists():
                    tmp_file.unlink(missing_ok=True)
                raise

        return (
            ArtifactRecord(
                sha256=digest,
                byte_size=len(data),
                relative_path=rel_path,
                media_type=media_type,
                synthetic=synthetic,
                created_at=clock.now_iso(),
            ),
            created,
        )

    @staticmethod
    def _validate_sha256(sha256: str) -> None:
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError(f"Invalid SHA-256 artifact digest: {sha256!r}")

    def retrieve(self, sha256: str) -> bytes:
        """Read artifact bytes and verify hash integrity."""
        self._validate_sha256(sha256)
        prefix = sha256[:2]
        target_file = self.artifacts_base / prefix / sha256
        if not target_file.is_file():
            raise FileNotFoundError(f"Artifact {sha256} not found at {target_file}")

        data = target_file.read_bytes()
        actual_hash = hashlib.sha256(data).hexdigest()
        if actual_hash != sha256:
            raise ValueError(f"Artifact {sha256} content corrupted (found {actual_hash})")
        return data

    def exists(self, sha256: str) -> bool:
        """Check if an artifact exists by sha256."""
        self._validate_sha256(sha256)
        prefix = sha256[:2]
        target_file = self.artifacts_base / prefix / sha256
        return target_file.is_file()

    def get_path(self, sha256: str) -> Path | None:
        """Get file path of artifact if it exists on disk."""
        self._validate_sha256(sha256)
        prefix = sha256[:2]
        target_file = self.artifacts_base / prefix / sha256
        if target_file.is_file():
            return target_file
        return None
