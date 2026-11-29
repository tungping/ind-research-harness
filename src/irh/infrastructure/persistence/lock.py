"""Process concurrency lock for workspace writes."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import filelock


class WorkspaceBusyError(Exception):
    """Raised when another process holds the workspace write lock."""

    pass


@contextmanager
def workspace_lock(
    workspace_path: Path, timeout: float = 0.05
) -> Generator[filelock.FileLock, None, None]:
    """Context manager acquiring exclusive write lock on workspace."""
    with _lock_file(workspace_path / "writer.lock", workspace_path, timeout) as lock:
        yield lock


@contextmanager
def workspace_owner_lock(
    workspace_path: Path, timeout: float = 0.05
) -> Generator[filelock.FileLock, None, None]:
    """Acquire the singleton automation-daemon lock.

    The owner lock is separate from ``writer.lock`` because a daemon holds
    the former for its lifetime while repository transactions briefly take
    the latter.  This prevents a daemon from deadlocking itself while still
    rejecting a second daemon process.
    """
    with _lock_file(workspace_path / "automation-owner.lock", workspace_path, timeout) as lock:
        yield lock


@contextmanager
def _lock_file(
    lock_file: Path, workspace_path: Path, timeout: float
) -> Generator[filelock.FileLock, None, None]:
    lock = filelock.FileLock(str(lock_file), timeout=timeout)
    try:
        lock.acquire(timeout=timeout)
    except filelock.Timeout as exc:
        raise WorkspaceBusyError(
            f"Workspace at '{workspace_path}' is busy (locked by another process)."
        ) from exc

    try:
        yield lock
    finally:
        try:
            lock.release()
        except Exception:
            pass
