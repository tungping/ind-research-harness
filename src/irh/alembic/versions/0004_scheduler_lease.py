"""Add an explicit CAS token for W3 fetch-task leases."""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0004_scheduler_lease"
down_revision: str | None = "0003_retrieval_policy"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _has_column(bind: Any, table_name: str, column_name: str) -> bool:
    inspector = sa.inspect(bind)
    return column_name in {column["name"] for column in inspector.get_columns(table_name)}


def _has_index(bind: Any, table_name: str, index_name: str) -> bool:
    inspector = sa.inspect(bind)
    return index_name in {index["name"] for index in inspector.get_indexes(table_name)}


def _normalized_type(value: object) -> str:
    return str(value or "").strip().upper()


def _normalized_default(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    while len(normalized) >= 2 and normalized[0] == "(" and normalized[-1] == ")":
        normalized = normalized[1:-1].strip()
    if len(normalized) >= 2 and normalized[0] == "'" and normalized[-1] == "'":
        normalized = normalized[1:-1].replace("''", "'")
    return normalized.strip().upper()


def _validate_lease_version_signature(bind: Any) -> None:
    rows = bind.execute(sa.text('PRAGMA table_info("fetch_tasks")')).fetchall()
    matches = [row for row in rows if str(row[1]) == "lease_version"]
    if not matches:
        return
    if len(matches) != 1:
        raise RuntimeError(
            "fetch_tasks has incompatible schema signature: duplicate lease_version columns"
        )
    row = matches[0]
    signature = (
        _normalized_type(row[2]),
        int(row[3]),
        _normalized_default(row[4]),
    )
    if signature != ("INTEGER", 1, "0"):
        raise RuntimeError(
            "fetch_tasks has incompatible schema signature: lease_version must be "
            "INTEGER NOT NULL DEFAULT 0"
        )


def _index_signature(
    bind: Any, table_name: str, index_name: str
) -> tuple[bool, tuple[str, ...], bool] | None:
    rows = bind.execute(sa.text(f'PRAGMA index_list("{table_name}")')).fetchall()
    matching = [row for row in rows if str(row[1]) == index_name]
    if not matching:
        global_match = bind.execute(
            sa.text(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'index' AND name = :index_name"
            ),
            {"index_name": index_name},
        ).fetchone()
        if global_match is not None:
            raise RuntimeError(
                f"{table_name} has incompatible schema signature: index '{index_name}' "
                "belongs to another table"
            )
        return None
    row = matching[0]
    columns = tuple(
        str(info[2])
        for info in bind.execute(sa.text(f'PRAGMA index_info("{index_name}")')).fetchall()
        if info[2] is not None
    )
    return bool(int(row[2])), columns, bool(int(row[4]))


def _validate_window_source_index_signature(bind: Any) -> None:
    signature = _index_signature(bind, "fetch_tasks", "uq_fetch_task_window_source")
    if signature is None:
        return
    unique, columns, partial = signature
    if not unique or columns != ("window_id", "source_id") or partial:
        raise RuntimeError(
            "fetch_tasks has incompatible schema signature: index "
            "'uq_fetch_task_window_source' must be UNIQUE(window_id, source_id)"
        )


def _validate_existing_signature(bind: Any) -> None:
    inspector = sa.inspect(bind)
    if "fetch_tasks" not in inspector.get_table_names():
        raise RuntimeError(
            "fetch_tasks has incompatible schema signature: table is missing before 0004"
        )
    # All checks happen before either DDL operation so a malformed interrupted
    # migration cannot be stamped or partially repaired by a retry.
    _validate_lease_version_signature(bind)
    _validate_window_source_index_signature(bind)


def upgrade() -> None:
    bind = op.get_bind()
    _validate_existing_signature(bind)
    if not _has_column(bind, "fetch_tasks", "lease_version"):
        op.add_column(
            "fetch_tasks",
            sa.Column("lease_version", sa.Integer(), nullable=False, server_default="0"),
        )
    if not _has_index(bind, "fetch_tasks", "uq_fetch_task_window_source"):
        op.create_index(
            "uq_fetch_task_window_source",
            "fetch_tasks",
            ["window_id", "source_id"],
            unique=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "fetch_tasks" not in inspector.get_table_names():
        return
    if _has_column(bind, "fetch_tasks", "lease_version"):
        task_count = int(bind.execute(sa.text("SELECT COUNT(*) FROM fetch_tasks")).scalar_one())
        if task_count:
            raise RuntimeError(
                "Refusing lossy downgrade of W3 scheduler lease state; fetch_tasks is non-empty"
            )
        if _has_index(bind, "fetch_tasks", "uq_fetch_task_window_source"):
            op.drop_index("uq_fetch_task_window_source", table_name="fetch_tasks")
        op.drop_column("fetch_tasks", "lease_version")
