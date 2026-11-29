"""Add the W5 recovery, outbox, and daemon lifecycle state.

SQLite lets an interrupted additive migration leave a valid subset of the
requested columns. This revision validates the complete existing schema
signature before issuing any DDL. A valid prefix may be resumed; a same-named
object with a different signature is rejected fail-closed.
"""

import re
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import context, op

revision: str = "0006_recovery_incident_outbox"
down_revision: str | None = "0005_batch_dedup_triage"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_BASE_COLUMNS: dict[str, tuple[tuple[str, str, int, int, str | None], ...]] = {
    "source_cursors": (
        ("source_id", "VARCHAR", 1, 1, None),
        ("etag", "VARCHAR", 0, 0, None),
        ("last_modified", "VARCHAR", 0, 0, None),
        ("last_success_at", "VARCHAR", 0, 0, None),
        ("last_attempt_at", "VARCHAR", 0, 0, None),
        ("last_content_hash", "VARCHAR", 0, 0, None),
        ("next_eligible_at", "VARCHAR", 0, 0, None),
        ("consecutive_failures", "INTEGER", 1, 0, "0"),
        ("breaker_state", "VARCHAR", 1, 0, None),
        ("breaker_open_until", "VARCHAR", 0, 0, None),
    ),
    "automation_incidents": (
        ("incident_id", "VARCHAR", 1, 1, None),
        ("taxonomy", "VARCHAR", 1, 0, None),
        ("scope", "VARCHAR", 1, 0, None),
        ("source_id", "VARCHAR", 0, 0, None),
        ("window_id", "VARCHAR", 0, 0, None),
        ("disposition", "VARCHAR", 1, 0, None),
        ("related_attempt_ids", "TEXT", 1, 0, None),
        ("recovery_status", "VARCHAR", 1, 0, None),
        ("opened_at", "VARCHAR", 1, 0, None),
        ("resolved_at", "VARCHAR", 0, 0, None),
    ),
    "notification_events": (
        ("event_id", "VARCHAR", 1, 1, None),
        ("event_type", "VARCHAR", 1, 0, None),
        ("severity", "VARCHAR", 1, 0, None),
        ("idempotency_key", "VARCHAR", 1, 0, None),
        ("payload_summary", "TEXT", 1, 0, None),
        ("channel", "VARCHAR", 1, 0, None),
        ("delivery_state", "VARCHAR", 1, 0, None),
        ("acknowledged_at", "VARCHAR", 0, 0, None),
        ("attempt_count", "INTEGER", 1, 0, "0"),
    ),
}

_W5_ADDITIONS: dict[str, tuple[tuple[str, str, int, int, str | None], ...]] = {
    "source_cursors": (("breaker_probe_until", "VARCHAR", 0, 0, None),),
    "automation_incidents": (
        ("acknowledged_at", "VARCHAR", 0, 0, None),
        ("acknowledged_by", "VARCHAR", 0, 0, None),
        ("occurrence_count", "INTEGER", 1, 0, "1"),
        ("last_seen_at", "VARCHAR", 0, 0, None),
        ("aggregation_key", "VARCHAR", 0, 0, None),
    ),
    "notification_events": (
        ("last_attempt_at", "VARCHAR", 0, 0, None),
        ("next_attempt_at", "VARCHAR", 0, 0, None),
        ("last_error_code", "VARCHAR", 0, 0, None),
    ),
}

_DAEMON_COLUMNS: tuple[tuple[str, str, int, int, str | None], ...] = (
    ("daemon_id", "VARCHAR", 1, 1, None),
    ("owner", "VARCHAR", 1, 0, None),
    ("state", "VARCHAR", 1, 0, None),
    ("started_at", "VARCHAR", 1, 0, None),
    ("stopped_at", "VARCHAR", 0, 0, None),
    ("last_heartbeat_at", "VARCHAR", 0, 0, None),
    ("stop_reason", "VARCHAR", 0, 0, None),
)

_EXPECTED_FOREIGN_KEYS: dict[str, tuple[tuple[str, str, str, str, str, str], ...]] = {
    "source_cursors": (
        ("source_id", "source_definitions", "source_id", "NO ACTION", "NO ACTION", "NONE"),
    ),
    "automation_incidents": (
        ("source_id", "source_definitions", "source_id", "NO ACTION", "NO ACTION", "NONE"),
        ("window_id", "scheduled_windows", "window_id", "NO ACTION", "NO ACTION", "NONE"),
    ),
    "notification_events": (),
    "automation_daemon_runs": (),
}

_EXPECTED_UNIQUE_COLUMNS: dict[str, tuple[tuple[str, ...], ...]] = {
    "source_cursors": (),
    "automation_incidents": (),
    "notification_events": (("idempotency_key",),),
    "automation_daemon_runs": (),
}

_EXPECTED_INDEXES: dict[str, dict[str, tuple[bool, tuple[str, ...], bool]]] = {
    "source_cursors": {},
    "automation_incidents": {
        "ix_automation_incidents_status": (False, ("recovery_status",), False),
        "ix_automation_incidents_source": (False, ("source_id",), False),
    },
    "notification_events": {
        "ix_notification_events_delivery": (False, ("delivery_state",), False),
    },
    "automation_daemon_runs": {
        "ix_daemon_runs_state": (False, ("state",), False),
        "ix_daemon_runs_owner": (False, ("owner",), False),
    },
}

_BASE_CHECKS: dict[str, dict[str, str]] = {
    "source_cursors": {
        "ck_cursor_breaker_state_valid": "breaker_state IN ('closed', 'open', 'half_open')",
        "ck_cursor_breaker_window_consistent": (
            "(breaker_state = 'open' AND breaker_open_until IS NOT NULL) OR "
            "(breaker_state <> 'open' AND breaker_open_until IS NULL)"
        ),
        "ck_cursor_last_success_timestamp_valid": (
            "last_success_at IS NULL OR (julianday(last_success_at) IS NOT NULL AND "
            "last_success_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_success_at))"
        ),
        "ck_cursor_last_attempt_timestamp_valid": (
            "last_attempt_at IS NULL OR (julianday(last_attempt_at) IS NOT NULL AND "
            "last_attempt_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_attempt_at))"
        ),
        "ck_cursor_next_eligible_timestamp_valid": (
            "next_eligible_at IS NULL OR (julianday(next_eligible_at) IS NOT NULL AND "
            "next_eligible_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', next_eligible_at))"
        ),
        "ck_cursor_breaker_timestamp_valid": (
            "breaker_open_until IS NULL OR (julianday(breaker_open_until) IS NOT NULL AND "
            "breaker_open_until = strftime('%Y-%m-%dT%H:%M:%S+00:00', breaker_open_until))"
        ),
    },
    "automation_incidents": {
        "ck_incident_disposition_valid": "disposition IN ('RETRY', 'DEGRADE', 'PAUSE', 'ESCALATE')",
        "ck_incident_recovery_status_valid": (
            "recovery_status IN ('open', 'recovered', 'paused', 'unresolved')"
        ),
        "ck_incident_resolution_consistent": (
            "(recovery_status IN ('open', 'unresolved') AND resolved_at IS NULL) OR "
            "(recovery_status IN ('recovered', 'paused') AND resolved_at IS NOT NULL)"
        ),
        "ck_incident_opened_timestamp_valid": (
            "julianday(opened_at) IS NOT NULL AND opened_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', opened_at)"
        ),
        "ck_incident_resolved_timestamp_valid": (
            "resolved_at IS NULL OR (julianday(resolved_at) IS NOT NULL AND "
            "resolved_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', resolved_at))"
        ),
        "ck_incident_time_order": "resolved_at IS NULL OR julianday(resolved_at) >= julianday(opened_at)",
    },
    "notification_events": {
        "ck_notification_severity_valid": "severity IN ('info', 'warning', 'error', 'critical')",
        "ck_notification_delivery_state_valid": (
            "delivery_state IN ('pending', 'sent', 'failed', 'acknowledged')"
        ),
        "ck_notification_ack_consistent": (
            "(delivery_state = 'acknowledged' AND acknowledged_at IS NOT NULL) OR "
            "(delivery_state <> 'acknowledged' AND acknowledged_at IS NULL)"
        ),
        "ck_notification_ack_timestamp_valid": (
            "acknowledged_at IS NULL OR (julianday(acknowledged_at) IS NOT NULL AND "
            "acknowledged_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', acknowledged_at))"
        ),
        "ck_notification_attempt_nonnegative": "attempt_count >= 0",
    },
}

_W5_INCIDENT_CHECKS: dict[str, str] = {
    "ck_incident_occurrence_count_positive": "occurrence_count >= 1",
    "ck_incident_last_seen_timestamp_valid": (
        "last_seen_at IS NULL OR (julianday(last_seen_at) IS NOT NULL AND "
        "last_seen_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_seen_at))"
    ),
    "ck_incident_last_seen_order": (
        "last_seen_at IS NULL OR julianday(last_seen_at) >= julianday(opened_at)"
    ),
    "ck_incident_aggregation_key_valid": (
        "aggregation_key IS NULL OR length(aggregation_key) BETWEEN 1 AND 256"
    ),
}

_DAEMON_CHECKS: dict[str, str] = {
    "ck_daemon_run_state_valid": (
        "state IN ('starting', 'running', 'stopping', 'stopped', 'abnormal')"
    ),
    "ck_daemon_run_time_order": (
        "stopped_at IS NULL OR julianday(stopped_at) >= julianday(started_at)"
    ),
    "ck_daemon_run_heartbeat_order": (
        "last_heartbeat_at IS NULL OR julianday(last_heartbeat_at) >= julianday(started_at)"
    ),
    "ck_daemon_run_terminal_time": "state IN ('starting', 'running') OR stopped_at IS NOT NULL",
    "ck_daemon_run_abnormal_reason": "state <> 'abnormal' OR stop_reason IS NOT NULL",
}


def _table_names(bind: Any) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _object_signature(bind: Any, object_name: str) -> tuple[str, str] | None:
    row = bind.execute(
        sa.text(
            "SELECT type, sql FROM sqlite_master "
            "WHERE name = :object_name AND type IN ('table', 'view')"
        ),
        {"object_name": object_name},
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1] or "")


def _normalize_type(value: object) -> str:
    return str(value or "").strip().upper().split("(", 1)[0]


def _normalize_default(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    while len(normalized) >= 2 and normalized[0] == "(" and normalized[-1] == ")":
        normalized = normalized[1:-1].strip()
    if len(normalized) >= 2 and normalized[0] == "'" and normalized[-1] == "'":
        normalized = normalized[1:-1].replace("''", "'")
    return normalized.strip().upper()


def _column_signature(
    bind: Any, table_name: str
) -> tuple[tuple[str, str, int, int, str | None], ...]:
    rows = bind.execute(sa.text(f'PRAGMA table_info("{table_name}")')).fetchall()
    return tuple(
        (
            str(row[1]),
            _normalize_type(row[2]),
            int(row[3]),
            int(row[5]),
            _normalize_default(row[4]),
        )
        for row in rows
    )


def _foreign_key_signature(
    bind: Any, table_name: str
) -> tuple[tuple[str, str, str, str, str, str], ...]:
    rows = bind.execute(sa.text(f'PRAGMA foreign_key_list("{table_name}")')).fetchall()
    return tuple(
        sorted(
            (
                str(row[3]),
                str(row[2]),
                str(row[4]),
                str(row[5]).upper(),
                str(row[6]).upper(),
                str(row[7]).upper(),
            )
            for row in rows
        )
    )


def _index_signature(
    bind: Any, table_name: str, index_name: str
) -> tuple[bool, tuple[str, ...], bool] | None:
    rows = bind.execute(sa.text(f'PRAGMA index_list("{table_name}")')).fetchall()
    matching = [row for row in rows if str(row[1]) == index_name]
    if not matching:
        owner = bind.execute(
            sa.text(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'index' AND name = :index_name"
            ),
            {"index_name": index_name},
        ).fetchone()
        if owner is not None:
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


def _unique_columns(bind: Any, table_name: str) -> list[tuple[str, ...]]:
    values: list[tuple[str, ...]] = []
    for row in bind.execute(sa.text(f'PRAGMA index_list("{table_name}")')).fetchall():
        if int(row[2]) != 1 or str(row[3]) == "pk":
            continue
        values.append(
            tuple(
                str(info[2])
                for info in bind.execute(sa.text(f'PRAGMA index_info("{str(row[1])}")')).fetchall()
                if info[2] is not None
            )
        )
    return sorted(values)


def _named_check_expression(sql: str, name: str) -> str | None:
    """Extract one named CHECK body, including nested function calls."""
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


def _normalize_expression(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


def _check_signature(bind: Any, table_name: str, expected_checks: dict[str, str]) -> None:
    object_signature = _object_signature(bind, table_name)
    if object_signature is None or object_signature[0] != "table":
        raise RuntimeError(f"{table_name} has incompatible schema signature: object is not a table")
    sql = object_signature[1]
    actual_count = len(re.findall(r"\bcheck\s*\(", sql, flags=re.IGNORECASE))
    if actual_count != len(expected_checks):
        raise RuntimeError(f"{table_name} has incompatible schema signature: check constraints")
    actual: dict[str, str] = {}
    for name in expected_checks:
        expression = _named_check_expression(sql, name)
        if expression is None:
            raise RuntimeError(f"{table_name} has incompatible schema signature: check constraints")
        actual[name] = _normalize_expression(expression)
    expected = {
        name: _normalize_expression(expression) for name, expression in expected_checks.items()
    }
    if actual != expected:
        raise RuntimeError(f"{table_name} has incompatible schema signature: check constraints")


def _validate_columns(
    bind: Any,
    table_name: str,
    expected_columns: tuple[tuple[str, str, int, int, str | None], ...],
    *,
    allow_valid_prefix: bool,
) -> tuple[tuple[str, str, int, int, str | None], ...]:
    actual = _column_signature(bind, table_name)
    expected = tuple(
        (name, _normalize_type(kind), not_null, primary_key, _normalize_default(default))
        for name, kind, not_null, primary_key, default in expected_columns
    )
    valid = actual == expected[: len(actual)] if allow_valid_prefix else actual == expected
    if not valid:
        raise RuntimeError(
            f"{table_name} has incompatible schema signature: columns, types, nullability, "
            "defaults, primary key, or order"
        )
    return actual


def _validate_indexes_and_constraints(bind: Any, table_name: str, *, require_indexes: bool) -> None:
    if _foreign_key_signature(bind, table_name) != tuple(
        sorted(_EXPECTED_FOREIGN_KEYS[table_name])
    ):
        raise RuntimeError(f"{table_name} has incompatible schema signature: foreign keys")
    if _unique_columns(bind, table_name) != sorted(_EXPECTED_UNIQUE_COLUMNS[table_name]):
        raise RuntimeError(f"{table_name} has incompatible schema signature: unique constraints")

    expected_indexes = _EXPECTED_INDEXES[table_name]
    actual_named: set[str] = set()
    for row in bind.execute(sa.text(f'PRAGMA index_list("{table_name}")')).fetchall():
        if str(row[3]) not in {"pk", "u"}:
            actual_named.add(str(row[1]))
    unexpected = actual_named - set(expected_indexes)
    if unexpected:
        raise RuntimeError(
            f"{table_name} has incompatible schema signature: unexpected indexes "
            + ", ".join(sorted(unexpected))
        )
    for index_name, expected_signature in expected_indexes.items():
        actual_signature = _index_signature(bind, table_name, index_name)
        if actual_signature is None:
            if require_indexes:
                raise RuntimeError(
                    f"{table_name} has incompatible schema signature: missing index '{index_name}'"
                )
            continue
        if actual_signature != expected_signature:
            raise RuntimeError(
                f"{table_name} has incompatible schema signature: index '{index_name}'"
            )


def _incident_checks_for_columns(
    actual_columns: tuple[tuple[str, str, int, int, str | None], ...],
) -> dict[str, str]:
    checks = dict(_BASE_CHECKS["automation_incidents"])
    present = {row[0] for row in actual_columns}
    if "occurrence_count" in present:
        checks["ck_incident_occurrence_count_positive"] = _W5_INCIDENT_CHECKS[
            "ck_incident_occurrence_count_positive"
        ]
    if "last_seen_at" in present:
        checks.update(
            {
                name: _W5_INCIDENT_CHECKS[name]
                for name in (
                    "ck_incident_last_seen_timestamp_valid",
                    "ck_incident_last_seen_order",
                )
            }
        )
    if "aggregation_key" in present:
        checks["ck_incident_aggregation_key_valid"] = _W5_INCIDENT_CHECKS[
            "ck_incident_aggregation_key_valid"
        ]
    return checks


def _validate_existing_schema(bind: Any, *, allow_valid_prefix: bool) -> None:
    required = set(_BASE_COLUMNS)
    missing = sorted(required - _table_names(bind))
    if missing:
        raise RuntimeError(
            "Cannot apply W5 recovery migration before W1 automation tables exist: "
            + ", ".join(missing)
        )

    for table_name, base_columns in _BASE_COLUMNS.items():
        expected_columns = base_columns + _W5_ADDITIONS[table_name]
        actual_columns = _validate_columns(
            bind,
            table_name,
            expected_columns,
            allow_valid_prefix=allow_valid_prefix,
        )
        _validate_indexes_and_constraints(bind, table_name, require_indexes=True)
        if table_name == "automation_incidents":
            _check_signature(bind, table_name, _incident_checks_for_columns(actual_columns))
        else:
            _check_signature(bind, table_name, _BASE_CHECKS[table_name])

    daemon = _object_signature(bind, "automation_daemon_runs")
    if daemon is None:
        for index_name in _EXPECTED_INDEXES["automation_daemon_runs"]:
            _index_signature(bind, "automation_daemon_runs", index_name)
        return
    _validate_columns(
        bind,
        "automation_daemon_runs",
        _DAEMON_COLUMNS,
        allow_valid_prefix=False,
    )
    _validate_indexes_and_constraints(bind, "automation_daemon_runs", require_indexes=False)
    _check_signature(bind, "automation_daemon_runs", _DAEMON_CHECKS)


def _column_defs() -> dict[str, tuple[sa.Column[Any], ...]]:
    """Return additive columns with database-level W5 checks."""
    return {
        "source_cursors": (sa.Column("breaker_probe_until", sa.String(), nullable=True),),
        "automation_incidents": (
            sa.Column("acknowledged_at", sa.String(), nullable=True),
            sa.Column("acknowledged_by", sa.String(), nullable=True),
            sa.Column(
                "occurrence_count",
                sa.Integer(),
                sa.CheckConstraint(
                    _W5_INCIDENT_CHECKS["ck_incident_occurrence_count_positive"],
                    name="ck_incident_occurrence_count_positive",
                ),
                nullable=False,
                server_default="1",
            ),
            sa.Column(
                "last_seen_at",
                sa.String(),
                sa.CheckConstraint(
                    _W5_INCIDENT_CHECKS["ck_incident_last_seen_timestamp_valid"],
                    name="ck_incident_last_seen_timestamp_valid",
                ),
                sa.CheckConstraint(
                    _W5_INCIDENT_CHECKS["ck_incident_last_seen_order"],
                    name="ck_incident_last_seen_order",
                ),
                nullable=True,
            ),
            sa.Column(
                "aggregation_key",
                sa.String(),
                sa.CheckConstraint(
                    _W5_INCIDENT_CHECKS["ck_incident_aggregation_key_valid"],
                    name="ck_incident_aggregation_key_valid",
                ),
                nullable=True,
            ),
        ),
        "notification_events": (
            sa.Column("last_attempt_at", sa.String(), nullable=True),
            sa.Column("next_attempt_at", sa.String(), nullable=True),
            sa.Column("last_error_code", sa.String(), nullable=True),
        ),
    }


def _daemon_table() -> None:
    op.create_table(
        "automation_daemon_runs",
        sa.Column("daemon_id", sa.String(), nullable=False),
        sa.Column("owner", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("started_at", sa.String(), nullable=False),
        sa.Column("stopped_at", sa.String(), nullable=True),
        sa.Column("last_heartbeat_at", sa.String(), nullable=True),
        sa.Column("stop_reason", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("daemon_id"),
        *(sa.CheckConstraint(expression, name=name) for name, expression in _DAEMON_CHECKS.items()),
    )


def _create_index_if_missing(bind: Any, name: str, table_name: str, columns: Sequence[str]) -> None:
    signature = _index_signature(bind, table_name, name)
    if signature is None:
        op.create_index(name, table_name, list(columns))


def _target_is_below_w4() -> bool:
    target = context.get_revision_argument()
    return target in {
        "base",
        "0001_initial_schema",
        "0002_automation_schema",
        "0003_retrieval_policy",
        "0004_scheduler_lease",
    }


def _assert_downgrade_preconditions(bind: Any) -> None:
    """Reject known downstream data loss before changing any W5 schema."""
    w5_tables = (
        "automation_daemon_runs",
        "notification_events",
        "automation_incidents",
        "source_cursors",
    )
    non_empty_w5 = [
        table_name
        for table_name in w5_tables
        if int(bind.execute(sa.text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar_one())
    ]
    if non_empty_w5:
        raise RuntimeError(
            "Refusing lossy downgrade of W5 state; non-empty tables: " + ", ".join(non_empty_w5)
        )

    if not _target_is_below_w4():
        return
    w4_tables = (
        "batch_runs",
        "batch_items",
        "dedup_candidates",
        "provenance_groups",
        "triage_decisions",
    )
    non_empty_w4 = [
        table_name
        for table_name in w4_tables
        if int(bind.execute(sa.text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar_one())
    ]
    if non_empty_w4:
        raise RuntimeError("Refusing lossy downgrade of W4 state; " + ", ".join(non_empty_w4))


def upgrade() -> None:
    bind = op.get_bind()
    _validate_existing_schema(bind, allow_valid_prefix=True)

    for table_name, columns in _column_defs().items():
        existing = {
            str(row[1])
            for row in bind.execute(sa.text(f'PRAGMA table_info("{table_name}")')).fetchall()
        }
        for column in columns:
            if column.name not in existing:
                op.add_column(table_name, column)
                existing.add(column.name)

    if _object_signature(bind, "automation_daemon_runs") is None:
        _daemon_table()
    _create_index_if_missing(bind, "ix_daemon_runs_state", "automation_daemon_runs", ("state",))
    _create_index_if_missing(bind, "ix_daemon_runs_owner", "automation_daemon_runs", ("owner",))


def downgrade() -> None:
    bind = op.get_bind()
    _validate_existing_schema(bind, allow_valid_prefix=False)
    _assert_downgrade_preconditions(bind)

    daemon_indexes = {
        str(row[1])
        for row in bind.execute(sa.text('PRAGMA index_list("automation_daemon_runs")')).fetchall()
    }
    if "ix_daemon_runs_owner" in daemon_indexes:
        op.drop_index("ix_daemon_runs_owner", table_name="automation_daemon_runs")
    if "ix_daemon_runs_state" in daemon_indexes:
        op.drop_index("ix_daemon_runs_state", table_name="automation_daemon_runs")
    op.drop_table("automation_daemon_runs")

    for table_name, column_names in (
        (
            "notification_events",
            ("last_error_code", "next_attempt_at", "last_attempt_at"),
        ),
        (
            "automation_incidents",
            (
                "aggregation_key",
                "last_seen_at",
                "occurrence_count",
                "acknowledged_by",
                "acknowledged_at",
            ),
        ),
        ("source_cursors", ("breaker_probe_until",)),
    ):
        for column_name in column_names:
            op.drop_column(table_name, column_name)
