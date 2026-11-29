"""Add W2 retrieval policy and durable robots cache metadata."""

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003_retrieval_policy"
down_revision: str | None = "0002_automation_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_EXPECTED_LOOPBACK_COLUMN = (
    "allow_loopback_http_for_tests",
    "BOOLEAN",
    1,
    "0",
    0,
)
_EXPECTED_ROBOTS_COLUMNS = (
    ("source_id", "VARCHAR", 1, None, 1),
    ("artifact_hash", "VARCHAR", 1, None, 0),
    ("fetched_at", "VARCHAR", 1, None, 0),
    ("etag", "VARCHAR", 0, None, 0),
    ("last_modified", "VARCHAR", 0, None, 0),
    ("allowed", "BOOLEAN", 1, None, 0),
    ("crawl_delay_seconds", "FLOAT", 0, None, 0),
    ("request_rate_requests", "INTEGER", 0, None, 0),
    ("request_rate_seconds", "INTEGER", 0, None, 0),
    ("parser_version", "VARCHAR", 1, None, 0),
)
_EXPECTED_ROBOTS_FOREIGN_KEYS = frozenset(
    {
        ("source_id", "source_definitions", "source_id"),
        ("artifact_hash", "artifacts", "sha256"),
    }
)
_EXPECTED_ROBOTS_CHECK_EXPRESSIONS = {
    "ck_source_robots_crawl_delay_valid": (
        "crawl_delay_seconds IS NULL OR (crawl_delay_seconds >= 0 AND crawl_delay_seconds <= 86400)"
    ),
    "ck_source_robots_request_rate_consistent": (
        "(request_rate_requests IS NULL AND request_rate_seconds IS NULL) OR "
        "(request_rate_requests > 0 AND request_rate_seconds > 0)"
    ),
    "ck_source_robots_fetched_at_utc": (
        "julianday(fetched_at) IS NOT NULL AND "
        "fetched_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', fetched_at)"
    ),
}


def _object_signature(bind: sa.Connection, table_name: str) -> tuple[str, str] | None:
    row = bind.execute(
        sa.text(
            "SELECT type, sql FROM sqlite_master "
            "WHERE name = :table_name AND type IN ('table', 'view')"
        ),
        {"table_name": table_name},
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1] or "")


def _column_signature(bind: sa.Connection, table_name: str) -> tuple[tuple[object, ...], ...]:
    rows = bind.execute(sa.text(f'PRAGMA table_info("{table_name}")')).fetchall()
    return tuple(
        (
            str(row[1]),
            str(row[2] or "").strip().upper(),
            int(row[3]),
            row[4],
            int(row[5]),
        )
        for row in rows
    )


def _raise_incompatible(table_name: str, reason: str) -> None:
    raise RuntimeError(f"{table_name} has incompatible schema signature: {reason}")


def _normalized_expression(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


def _named_check_expression(sql: str, name: str) -> str | None:
    """Extract one complete named CHECK body, including nested functions."""
    match = re.search(
        rf"\bconstraint\s+{re.escape(name)}\s+check\s*\(",
        sql,
        flags=re.IGNORECASE,
    )
    if match is None:
        return None
    opening = match.end() - 1
    depth = 0
    quoted = False
    index = opening
    while index < len(sql):
        character = sql[index]
        if quoted:
            if character == "'":
                if index + 1 < len(sql) and sql[index + 1] == "'":
                    index += 2
                    continue
                quoted = False
        elif character == "'":
            quoted = True
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return sql[opening + 1 : index]
        index += 1
    return None


def _validate_loopback_column(bind: sa.Connection) -> None:
    object_signature = _object_signature(bind, "source_definitions")
    if object_signature is None or object_signature[0] != "table":
        _raise_incompatible("source_definitions", "object is not a table")
    signature = _column_signature(bind, "source_definitions")
    matches = [row for row in signature if row[0] == _EXPECTED_LOOPBACK_COLUMN[0]]
    if matches and matches[0] != _EXPECTED_LOOPBACK_COLUMN:
        _raise_incompatible("source_definitions", "loopback policy column")


def _validate_robots_table(bind: sa.Connection) -> None:
    object_signature = _object_signature(bind, "source_robots")
    if object_signature is None:
        return
    if object_signature[0] != "table":
        _raise_incompatible("source_robots", "object is not a table")

    if _column_signature(bind, "source_robots") != _EXPECTED_ROBOTS_COLUMNS:
        _raise_incompatible(
            "source_robots", "columns, types, nullability, defaults, or primary key"
        )

    foreign_keys = {
        (str(row[3]), str(row[2]), str(row[4]))
        for row in bind.execute(sa.text('PRAGMA foreign_key_list("source_robots")')).fetchall()
    }
    if foreign_keys != _EXPECTED_ROBOTS_FOREIGN_KEYS:
        _raise_incompatible("source_robots", "foreign keys")

    indexes = bind.execute(sa.text('PRAGMA index_list("source_robots")')).fetchall()
    if len(indexes) != 1 or int(indexes[0][2]) != 1 or str(indexes[0][3]) != "pk":
        _raise_incompatible("source_robots", "unique/index signature")
    index_columns = bind.execute(sa.text(f'PRAGMA index_info("{str(indexes[0][1])}")')).fetchall()
    if [(int(row[0]), str(row[2])) for row in index_columns] != [(0, "source_id")]:
        _raise_incompatible("source_robots", "primary key columns")

    actual_check_names = {
        match.group(1).lower()
        for match in re.finditer(
            r"\bconstraint\s+([a-z_][a-z0-9_]*)\s+check\b",
            object_signature[1],
            flags=re.IGNORECASE,
        )
    }
    expected_check_names = {name.lower() for name in _EXPECTED_ROBOTS_CHECK_EXPRESSIONS}
    if actual_check_names != expected_check_names:
        _raise_incompatible("source_robots", "named check constraints")
    if len(re.findall(r"\bcheck\s*\(", object_signature[1], flags=re.IGNORECASE)) != len(
        _EXPECTED_ROBOTS_CHECK_EXPRESSIONS
    ):
        _raise_incompatible("source_robots", "extra or missing check constraints")
    for name, expected_expression in _EXPECTED_ROBOTS_CHECK_EXPRESSIONS.items():
        actual_expression = _named_check_expression(object_signature[1], name)
        if actual_expression is None or _normalized_expression(
            actual_expression
        ) != _normalized_expression(expected_expression):
            _raise_incompatible("source_robots", f"check expression {name}")


def upgrade() -> None:
    """Add default-deny fixture policy and one durable robots snapshot per source."""
    bind = op.get_bind()
    _validate_loopback_column(bind)
    _validate_robots_table(bind)

    columns = {
        str(row[1])
        for row in bind.execute(sa.text('PRAGMA table_info("source_definitions")')).fetchall()
    }
    if "allow_loopback_http_for_tests" not in columns:
        op.add_column(
            "source_definitions",
            sa.Column(
                "allow_loopback_http_for_tests",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
            ),
        )

    robots_columns = {
        str(row[1])
        for row in bind.execute(sa.text('PRAGMA table_info("source_robots")')).fetchall()
    }
    if not robots_columns:
        op.create_table(
            "source_robots",
            sa.Column(
                "source_id",
                sa.String,
                sa.ForeignKey("source_definitions.source_id"),
                primary_key=True,
            ),
            sa.Column(
                "artifact_hash", sa.String, sa.ForeignKey("artifacts.sha256"), nullable=False
            ),
            sa.Column("fetched_at", sa.String, nullable=False),
            sa.Column("etag", sa.String, nullable=True),
            sa.Column("last_modified", sa.String, nullable=True),
            sa.Column("allowed", sa.Boolean, nullable=False),
            sa.Column("crawl_delay_seconds", sa.Float, nullable=True),
            sa.Column("request_rate_requests", sa.Integer, nullable=True),
            sa.Column("request_rate_seconds", sa.Integer, nullable=True),
            sa.Column("parser_version", sa.String, nullable=False),
            sa.CheckConstraint(
                "crawl_delay_seconds IS NULL OR "
                "(crawl_delay_seconds >= 0 AND crawl_delay_seconds <= 86400)",
                name="ck_source_robots_crawl_delay_valid",
            ),
            sa.CheckConstraint(
                "(request_rate_requests IS NULL AND request_rate_seconds IS NULL) OR "
                "(request_rate_requests > 0 AND request_rate_seconds > 0)",
                name="ck_source_robots_request_rate_consistent",
            ),
            sa.CheckConstraint(
                "julianday(fetched_at) IS NOT NULL AND "
                "fetched_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', fetched_at)",
                name="ck_source_robots_fetched_at_utc",
            ),
        )
    else:
        # The complete signature was checked before any DDL above.  Keep this
        # branch explicit so a future change cannot silently accept a partial
        # table after the preflight has been bypassed.
        _validate_robots_table(bind)


def downgrade() -> None:
    """Refuse to discard an explicitly enabled fixture-only policy."""
    bind = op.get_bind()
    automation_tables = (
        "source_definitions",
        "source_robots",
        "source_cursors",
        "automation_schedules",
        "scheduled_windows",
        "fetch_tasks",
        "fetch_attempts",
        "ingestion_batches",
        "automation_incidents",
        "notification_events",
        "automation_metrics",
    )
    if any(
        bind.execute(sa.text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar_one()
        for table_name in automation_tables
    ):
        raise RuntimeError("Refusing lossy downgrade: automation state is not empty")
    enabled = bind.execute(
        sa.text("SELECT COUNT(*) FROM source_definitions WHERE allow_loopback_http_for_tests = 1")
    ).scalar_one()
    if enabled:
        raise RuntimeError("Refusing lossy downgrade: loopback HTTP test policy is in use")
    bind.execute(sa.text('DROP TABLE IF EXISTS "source_robots"'))
    op.drop_column("source_definitions", "allow_loopback_http_for_tests")
