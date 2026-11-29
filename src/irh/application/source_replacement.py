"""Local replacement interface: true read-only preview or owner-locked apply."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event

from irh.application.automation_service import AutomationStateService
from irh.contracts.automation import SourceDefinition
from irh.contracts.source_replacement import SourceReplacementResult
from irh.infrastructure.persistence.automation_repository import SqlAlchemyAutomationRepository
from irh.infrastructure.persistence.lock import workspace_lock, workspace_owner_lock
from irh.ports.automation import AutomationSchemaError


def replace_source(
    workspace: Path,
    old_id: str,
    new_source: SourceDefinition,
    *,
    apply: bool = False,
    expected_old_policy_hash: str | None = None,
) -> SourceReplacementResult:
    """Preview never creates a DB/lock or changes persistent PRAGMA settings.

    Apply requires a hash, obtains the existing owner/writer locks and repeats
    checks inside BEGIN IMMEDIATE. No network, migration or budget initialization.
    """
    new_source = SourceDefinition.model_validate(new_source)
    if apply and not expected_old_policy_hash:
        raise ValueError("--apply requires --expected-old-policy-hash from preview")
    if not apply and expected_old_policy_hash is not None:
        raise ValueError("expected hash is only used with --apply")
    db = workspace.resolve() / "state.sqlite3"
    if not db.is_file() or not (workspace / "workspace.toml").is_file():
        raise AutomationSchemaError("Replacement requires an existing workspace database/config")
    # SQLite mode=ro on WAL can still create/change shared-memory sidecars.
    # Never silently change journal mode or use immutable=1 on an active DB.
    with db.open("rb") as stream:
        header = stream.read(20)
    if header[18:20] == b"\x02\x02":
        raise AutomationSchemaError(
            "Replacement BLOCKED_WAL: mode=ro can create WAL/SHM sidecars; "
            "this workflow supports the existing default rollback-journal workspace only"
        )
    uri = db.as_uri() + ("?mode=rw" if apply else "?mode=ro")
    engine = create_engine(
        "sqlite://",
        creator=lambda: sqlite3.connect(uri, uri=True, timeout=0.05),
    )

    @event.listens_for(engine, "connect")
    def connect(connection: Any, _: Any) -> None:
        connection.isolation_level = None
        connection.execute("PRAGMA foreign_keys=ON")

    @event.listens_for(engine, "begin")
    def begin(connection: Any) -> None:
        immediate = connection.get_execution_options().get("irh_immediate_transaction", False)
        connection.exec_driver_sql("BEGIN IMMEDIATE" if immediate else "BEGIN")

    try:
        repository = SqlAlchemyAutomationRepository(workspace, engine=engine)
        service = AutomationStateService(repository)
        if not apply:
            return service.replace_source(old_id, new_source)
        with workspace_owner_lock(workspace), workspace_lock(workspace):
            return service.replace_source(
                old_id,
                new_source,
                expected_old_policy_hash=expected_old_policy_hash,
            )
    finally:
        engine.dispose()
