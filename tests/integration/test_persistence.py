"""Integration tests for database persistence and filelock concurrency."""

from pathlib import Path

import pytest
from sqlalchemy import text

from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine
from irh.infrastructure.persistence.lock import WorkspaceBusyError, workspace_lock


def test_sqlite_foreign_keys_strictly_enforced(temp_dir: Path) -> None:
    db_file = temp_dir / "test_fk.sqlite3"
    engine = create_sqlite_engine(db_file)
    with engine.connect() as conn:
        res = conn.execute(text("PRAGMA foreign_keys;")).scalar()
        assert res == 1
    engine.dispose()


def test_workspace_lock_concurrency_raises_busy(temp_dir: Path) -> None:
    ws_path = temp_dir / "locked_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # Acquire lock in first context
    with workspace_lock(ws_path, timeout=0.05):
        # Second acquisition should fail with WorkspaceBusyError
        with pytest.raises(WorkspaceBusyError, match="busy"):
            with workspace_lock(ws_path, timeout=0.05):
                pass
