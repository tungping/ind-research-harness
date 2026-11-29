"""Persisted automation state for MVP v0.2 W1.

This migration is deliberately additive.  It does not rewrite any v0.1 row or
create a second state authority; the scheduler and later services will use
these tables in the same state.sqlite3 database.
"""

import re
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002_automation_schema"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_AUTOMATION_TABLE_CREATION_ORDER = (
    "source_definitions",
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

# These signatures are checked before any DDL is issued. An interrupted upgrade
# may leave a valid prefix behind, but a same-named table with a different shape
# must never be silently accepted by the if_not_exists retry path.
_EXPECTED_COLUMNS: dict[str, tuple[tuple[str, str, int, int, str | None], ...]] = {
    "source_definitions": (
        ("source_id", "VARCHAR", 1, 1, None),
        ("source_type", "VARCHAR", 1, 0, None),
        ("seed_url", "VARCHAR", 1, 0, None),
        ("allowed_hosts", "TEXT", 1, 0, None),
        ("timezone", "VARCHAR", 1, 0, None),
        ("schedule", "VARCHAR", 1, 0, None),
        ("robots_policy", "VARCHAR", 1, 0, None),
        ("max_response_bytes", "INTEGER", 1, 0, None),
        ("redirect_policy", "VARCHAR", 1, 0, None),
        ("retention_policy", "VARCHAR", 1, 0, None),
        ("enabled", "BOOLEAN", 1, 0, "1"),
        ("policy_version", "VARCHAR", 1, 0, None),
    ),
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
    "automation_schedules": (
        ("schedule_id", "VARCHAR", 1, 1, None),
        ("topic_id", "VARCHAR", 1, 0, None),
        ("trigger_rule", "VARCHAR", 1, 0, None),
        ("timezone", "VARCHAR", 1, 0, None),
        ("coalesce_policy", "VARCHAR", 1, 0, None),
        ("misfire_grace_seconds", "INTEGER", 1, 0, None),
        ("mode", "VARCHAR", 1, 0, None),
        ("status", "VARCHAR", 1, 0, None),
        ("version", "INTEGER", 1, 0, None),
    ),
    "scheduled_windows": (
        ("window_id", "VARCHAR", 1, 1, None),
        ("schedule_id", "VARCHAR", 1, 0, None),
        ("scheduled_for_utc", "VARCHAR", 1, 0, None),
        ("started_at", "VARCHAR", 0, 0, None),
        ("ended_at", "VARCHAR", 0, 0, None),
        ("trigger_source", "VARCHAR", 1, 0, None),
        ("status", "VARCHAR", 1, 0, None),
        ("coverage", "TEXT", 1, 0, None),
        ("idempotency_key", "VARCHAR", 1, 0, None),
        ("policy_version", "VARCHAR", 1, 0, None),
    ),
    "fetch_tasks": (
        ("task_id", "VARCHAR", 1, 1, None),
        ("source_id", "VARCHAR", 1, 0, None),
        ("window_id", "VARCHAR", 1, 0, None),
        ("url", "VARCHAR", 1, 0, None),
        ("canonical_url", "VARCHAR", 1, 0, None),
        ("state", "VARCHAR", 1, 0, None),
        ("lease_owner", "VARCHAR", 0, 0, None),
        ("lease_until", "VARCHAR", 0, 0, None),
        ("attempt_count", "INTEGER", 1, 0, "0"),
        ("priority", "INTEGER", 1, 0, "0"),
    ),
    "fetch_attempts": (
        ("attempt_id", "VARCHAR", 1, 1, None),
        ("task_id", "VARCHAR", 1, 0, None),
        ("attempt_no", "INTEGER", 1, 0, None),
        ("started_at", "VARCHAR", 1, 0, None),
        ("finished_at", "VARCHAR", 0, 0, None),
        ("result_class", "VARCHAR", 1, 0, None),
        ("http_summary", "TEXT", 1, 0, None),
        ("artifact_hash", "VARCHAR", 0, 0, None),
        ("retry_at", "VARCHAR", 0, 0, None),
        ("permission_or_cost_status", "VARCHAR", 1, 0, None),
        ("error_code", "VARCHAR", 0, 0, None),
    ),
    "ingestion_batches": (
        ("batch_id", "VARCHAR", 1, 1, None),
        ("window_id", "VARCHAR", 1, 0, None),
        ("candidate_count", "INTEGER", 1, 0, "0"),
        ("exact_duplicate_count", "INTEGER", 1, 0, "0"),
        ("near_duplicate_group_count", "INTEGER", 1, 0, "0"),
        ("success_count", "INTEGER", 1, 0, "0"),
        ("partial_count", "INTEGER", 1, 0, "0"),
        ("failed_count", "INTEGER", 1, 0, "0"),
        ("downstream_state", "VARCHAR", 1, 0, None),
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
    "automation_metrics": (
        ("metric_id", "VARCHAR", 1, 1, None),
        ("window_or_range", "VARCHAR", 1, 0, None),
        ("window_denominator", "INTEGER", 1, 0, "0"),
        ("automatic_start_count", "INTEGER", 1, 0, "0"),
        ("manual_start_count", "INTEGER", 1, 0, "0"),
        ("source_coverage", "TEXT", 1, 0, None),
        ("duplicate_suppression", "TEXT", 1, 0, None),
        ("latency", "TEXT", 1, 0, None),
        ("retry", "TEXT", 1, 0, None),
        ("recovery", "TEXT", 1, 0, None),
        ("omissions", "TEXT", 1, 0, None),
    ),
}

_EXPECTED_FOREIGN_KEYS: dict[str, tuple[tuple[str, str, str, str, str], ...]] = {
    "source_cursors": (("source_id", "source_definitions", "source_id", "NO ACTION", "NO ACTION"),),
    "scheduled_windows": (
        ("schedule_id", "automation_schedules", "schedule_id", "NO ACTION", "NO ACTION"),
    ),
    "fetch_tasks": (
        ("source_id", "source_definitions", "source_id", "NO ACTION", "NO ACTION"),
        ("window_id", "scheduled_windows", "window_id", "NO ACTION", "NO ACTION"),
    ),
    "fetch_attempts": (("task_id", "fetch_tasks", "task_id", "NO ACTION", "NO ACTION"),),
    "ingestion_batches": (
        ("window_id", "scheduled_windows", "window_id", "NO ACTION", "NO ACTION"),
    ),
    "automation_incidents": (
        ("source_id", "source_definitions", "source_id", "NO ACTION", "NO ACTION"),
        ("window_id", "scheduled_windows", "window_id", "NO ACTION", "NO ACTION"),
    ),
}

_EXPECTED_UNIQUE_COLUMNS: dict[str, tuple[tuple[str, ...], ...]] = {
    "scheduled_windows": (
        ("schedule_id", "scheduled_for_utc", "policy_version"),
        ("idempotency_key",),
    ),
    "fetch_attempts": (("task_id", "attempt_no"),),
    "ingestion_batches": (("window_id",),),
    "notification_events": (("idempotency_key",),),
}

_EXPECTED_NAMED_INDEXES: dict[str, dict[str, tuple[str, ...]]] = {
    "scheduled_windows": {
        "ix_scheduled_windows_schedule_time": ("schedule_id", "scheduled_for_utc"),
    },
    "fetch_tasks": {
        "ix_fetch_tasks_queue_state": ("state", "priority"),
        "ix_fetch_tasks_window": ("window_id",),
    },
    "fetch_attempts": {"ix_fetch_attempts_task": ("task_id", "attempt_no")},
    "automation_incidents": {
        "ix_automation_incidents_status": ("recovery_status",),
        "ix_automation_incidents_source": ("source_id",),
    },
    "notification_events": {"ix_notification_events_delivery": ("delivery_state",)},
}

_EXPECTED_CHECKS: dict[str, tuple[str, ...]] = {
    "source_definitions": (
        "source_type IN ('rss', 'atom', 'html', 'sitemap')",
        "robots_policy IN ('fail_closed', 'require_allow')",
        "redirect_policy IN ('same_host', 'same_origin')",
        "max_response_bytes > 0",
    ),
    "source_cursors": (
        "breaker_state IN ('closed', 'open', 'half_open')",
        "(breaker_state = 'open' AND breaker_open_until IS NOT NULL) OR "
        "(breaker_state <> 'open' AND breaker_open_until IS NULL)",
        "last_success_at IS NULL OR (julianday(last_success_at) IS NOT NULL AND "
        "last_success_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_success_at))",
        "last_attempt_at IS NULL OR (julianday(last_attempt_at) IS NOT NULL AND "
        "last_attempt_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_attempt_at))",
        "next_eligible_at IS NULL OR (julianday(next_eligible_at) IS NOT NULL AND "
        "next_eligible_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', next_eligible_at))",
        "breaker_open_until IS NULL OR (julianday(breaker_open_until) IS NOT NULL AND "
        "breaker_open_until = strftime('%Y-%m-%dT%H:%M:%S+00:00', breaker_open_until))",
    ),
    "automation_schedules": (
        "coalesce_policy IN ('latest', 'none')",
        "mode IN ('shadow', 'automatic')",
        "status IN ('active', 'paused')",
        "misfire_grace_seconds >= 0",
        "version >= 1",
    ),
    "scheduled_windows": (
        "trigger_source IN ('schedule', 'manual', 'recovery', 'catch_up')",
        "status IN ('planned', 'running', 'completed', 'partial', 'failed', 'paused')",
        "julianday(scheduled_for_utc) IS NOT NULL AND scheduled_for_utc = "
        "strftime('%Y-%m-%dT%H:%M:%S+00:00', scheduled_for_utc)",
        "started_at IS NULL OR (julianday(started_at) IS NOT NULL AND started_at = "
        "strftime('%Y-%m-%dT%H:%M:%S+00:00', started_at))",
        "ended_at IS NULL OR (julianday(ended_at) IS NOT NULL AND ended_at = "
        "strftime('%Y-%m-%dT%H:%M:%S+00:00', ended_at))",
        "ended_at IS NULL OR started_at IS NOT NULL",
        "started_at IS NULL OR ended_at IS NULL OR julianday(ended_at) >= julianday(started_at)",
        "status <> 'planned' OR (started_at IS NULL AND ended_at IS NULL)",
        "status <> 'running' OR (started_at IS NOT NULL AND ended_at IS NULL)",
        "status NOT IN ('completed', 'partial', 'failed') OR "
        "(started_at IS NOT NULL AND ended_at IS NOT NULL)",
        "status <> 'paused' OR ended_at IS NULL",
    ),
    "fetch_tasks": (
        "state IN ('queued', 'leased', 'completed', 'deferred', 'failed', 'paused')",
        "(state = 'leased' AND lease_owner IS NOT NULL AND lease_until IS NOT NULL) OR "
        "(state <> 'leased' AND lease_owner IS NULL AND lease_until IS NULL)",
        "lease_until IS NULL OR (julianday(lease_until) IS NOT NULL AND lease_until = "
        "strftime('%Y-%m-%dT%H:%M:%S+00:00', lease_until))",
        "attempt_count >= 0",
    ),
    "fetch_attempts": (
        "result_class IN ('success', 'no_change', 'retryable', 'failed', 'rejected', 'unknown_acceptance')",
        "julianday(started_at) IS NOT NULL AND started_at = "
        "strftime('%Y-%m-%dT%H:%M:%S+00:00', started_at)",
        "finished_at IS NULL OR (julianday(finished_at) IS NOT NULL AND finished_at = "
        "strftime('%Y-%m-%dT%H:%M:%S+00:00', finished_at))",
        "retry_at IS NULL OR (julianday(retry_at) IS NOT NULL AND retry_at = "
        "strftime('%Y-%m-%dT%H:%M:%S+00:00', retry_at))",
        "finished_at IS NULL OR julianday(finished_at) >= julianday(started_at)",
        "attempt_no >= 1",
    ),
    "ingestion_batches": (
        "candidate_count >= 0",
        "exact_duplicate_count >= 0",
        "near_duplicate_group_count >= 0",
        "success_count >= 0",
        "partial_count >= 0",
        "failed_count >= 0",
        "candidate_count = success_count + partial_count + failed_count + exact_duplicate_count",
        "near_duplicate_group_count <= candidate_count",
    ),
    "automation_incidents": (
        "disposition IN ('RETRY', 'DEGRADE', 'PAUSE', 'ESCALATE')",
        "recovery_status IN ('open', 'recovered', 'paused', 'unresolved')",
        "(recovery_status IN ('open', 'unresolved') AND resolved_at IS NULL) OR "
        "(recovery_status IN ('recovered', 'paused') AND resolved_at IS NOT NULL)",
        "julianday(opened_at) IS NOT NULL AND opened_at = "
        "strftime('%Y-%m-%dT%H:%M:%S+00:00', opened_at)",
        "resolved_at IS NULL OR (julianday(resolved_at) IS NOT NULL AND resolved_at = "
        "strftime('%Y-%m-%dT%H:%M:%S+00:00', resolved_at))",
        "resolved_at IS NULL OR julianday(resolved_at) >= julianday(opened_at)",
    ),
    "notification_events": (
        "severity IN ('info', 'warning', 'error', 'critical')",
        "delivery_state IN ('pending', 'sent', 'failed', 'acknowledged')",
        "(delivery_state = 'acknowledged' AND acknowledged_at IS NOT NULL) OR "
        "(delivery_state <> 'acknowledged' AND acknowledged_at IS NULL)",
        "acknowledged_at IS NULL OR (julianday(acknowledged_at) IS NOT NULL AND "
        "acknowledged_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', acknowledged_at))",
        "attempt_count >= 0",
    ),
    "automation_metrics": (
        "window_denominator >= 0",
        "automatic_start_count >= 0",
        "manual_start_count >= 0",
        "automatic_start_count + manual_start_count <= window_denominator",
    ),
}


def _normalize_sql_type(value: str) -> str:
    return value.upper().split("(", 1)[0]


def _normalize_default(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip().strip("'").strip('"').lower()


def _normalize_sql(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


def _pragma_rows(bind: sa.engine.Connection, statement: str) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in bind.execute(sa.text(statement)).fetchall()]


def _validate_existing_table_signature(bind: sa.engine.Connection, table_name: str) -> None:
    actual_columns = [
        (
            str(row[1]),
            _normalize_sql_type(str(row[2])),
            int(row[3]),
            int(row[5]),
            _normalize_default(None if row[4] is None else str(row[4])),
        )
        for row in _pragma_rows(bind, f'PRAGMA table_info("{table_name}")')
    ]
    expected_columns = [
        (name, _normalize_sql_type(column_type), notnull, primary_key, _normalize_default(default))
        for name, column_type, notnull, primary_key, default in _EXPECTED_COLUMNS[table_name]
    ]
    if actual_columns != expected_columns:
        raise RuntimeError(
            f"Refusing to resume 0002 migration: existing table '{table_name}' "
            "has an incompatible schema signature"
        )

    actual_foreign_keys = sorted(
        (
            str(row[3]),
            str(row[2]),
            str(row[4]),
            str(row[5]),
            str(row[6]),
        )
        for row in _pragma_rows(bind, f'PRAGMA foreign_key_list("{table_name}")')
    )
    expected_foreign_keys = sorted(_EXPECTED_FOREIGN_KEYS.get(table_name, ()))
    if actual_foreign_keys != expected_foreign_keys:
        raise RuntimeError(
            f"Refusing to resume 0002 migration: existing table '{table_name}' "
            "has incompatible foreign keys"
        )

    index_rows = _pragma_rows(bind, f'PRAGMA index_list("{table_name}")')
    expected_indexes = _EXPECTED_NAMED_INDEXES.get(table_name, {})
    actual_named_indexes: dict[str, tuple[str, ...]] = {}
    actual_unique_columns: list[tuple[str, ...]] = []
    for row in index_rows:
        index_name = str(row[1])
        columns = tuple(
            str(info[2])
            for info in _pragma_rows(bind, f'PRAGMA index_info("{index_name}")')
            if info[2] is not None
        )
        if str(row[3]) == "u":
            actual_unique_columns.append(columns)
        elif str(row[3]) != "pk":
            actual_named_indexes[index_name] = columns
    for index_name, expected_index_columns in expected_indexes.items():
        if (
            index_name in actual_named_indexes
            and actual_named_indexes[index_name] != expected_index_columns
        ):
            raise RuntimeError(
                f"Refusing to resume 0002 migration: existing index '{index_name}' "
                "has an incompatible schema signature"
            )
    unexpected_indexes = set(actual_named_indexes) - set(expected_indexes)
    if unexpected_indexes:
        raise RuntimeError(
            f"Refusing to resume 0002 migration: existing table '{table_name}' "
            f"has unexpected indexes: {', '.join(sorted(unexpected_indexes))}"
        )
    expected_unique_columns = sorted(_EXPECTED_UNIQUE_COLUMNS.get(table_name, ()))
    if sorted(actual_unique_columns) != expected_unique_columns:
        raise RuntimeError(
            f"Refusing to resume 0002 migration: existing table '{table_name}' "
            "has incompatible unique constraints"
        )

    table_sql_row = bind.execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"),
        {"name": table_name},
    ).first()
    table_sql = "" if table_sql_row is None or table_sql_row[0] is None else str(table_sql_row[0])
    normalized_table_sql = _normalize_sql(table_sql)
    expected_checks = _EXPECTED_CHECKS[table_name]
    if normalized_table_sql.count("check(") != len(expected_checks) or any(
        _normalize_sql(expression) not in normalized_table_sql for expression in expected_checks
    ):
        raise RuntimeError(
            f"Refusing to resume 0002 migration: existing table '{table_name}' "
            "has incompatible check constraints"
        )


def _validate_existing_automation_schema() -> None:
    """Validate any partial 0002 prefix before if_not_exists can skip DDL."""
    bind = op.get_bind()
    existing_tables = {
        str(row[0])
        for row in _pragma_rows(
            bind,
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ("
            + ", ".join(f"'{name}'" for name in _AUTOMATION_TABLE_CREATION_ORDER)
            + ")",
        )
    }
    if not existing_tables:
        return
    highest_index = max(_AUTOMATION_TABLE_CREATION_ORDER.index(name) for name in existing_tables)
    expected_prefix = set(_AUTOMATION_TABLE_CREATION_ORDER[: highest_index + 1])
    if existing_tables != expected_prefix:
        raise RuntimeError(
            "Refusing to resume 0002 migration: existing automation tables are not "
            "a complete migration prefix"
        )
    for table_name in _AUTOMATION_TABLE_CREATION_ORDER[: highest_index + 1]:
        _validate_existing_table_signature(bind, table_name)


def upgrade() -> None:
    """Create the v0.2 automation persistence boundary."""
    _validate_existing_automation_schema()
    op.create_table(
        "source_definitions",
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("source_type", sa.String(), nullable=False),
        sa.Column("seed_url", sa.String(), nullable=False),
        sa.Column("allowed_hosts", sa.Text(), nullable=False),
        sa.Column("timezone", sa.String(), nullable=False),
        sa.Column("schedule", sa.String(), nullable=False),
        sa.Column("robots_policy", sa.String(), nullable=False),
        sa.Column("max_response_bytes", sa.Integer(), nullable=False),
        sa.Column("redirect_policy", sa.String(), nullable=False),
        sa.Column("retention_policy", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.Column("policy_version", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("source_id"),
        sa.CheckConstraint(
            "source_type IN ('rss', 'atom', 'html', 'sitemap')",
            name="ck_source_type_valid",
        ),
        sa.CheckConstraint(
            "robots_policy IN ('fail_closed', 'require_allow')",
            name="ck_source_robots_policy_valid",
        ),
        sa.CheckConstraint(
            "redirect_policy IN ('same_host', 'same_origin')",
            name="ck_source_redirect_policy_valid",
        ),
        sa.CheckConstraint("max_response_bytes > 0", name="ck_source_max_response_bytes_positive"),
        if_not_exists=True,
    )

    op.create_table(
        "source_cursors",
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("etag", sa.String(), nullable=True),
        sa.Column("last_modified", sa.String(), nullable=True),
        sa.Column("last_success_at", sa.String(), nullable=True),
        sa.Column("last_attempt_at", sa.String(), nullable=True),
        sa.Column("last_content_hash", sa.String(), nullable=True),
        sa.Column("next_eligible_at", sa.String(), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("breaker_state", sa.String(), nullable=False),
        sa.Column("breaker_open_until", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["source_id"], ["source_definitions.source_id"]),
        sa.PrimaryKeyConstraint("source_id"),
        sa.CheckConstraint(
            "breaker_state IN ('closed', 'open', 'half_open')",
            name="ck_cursor_breaker_state_valid",
        ),
        sa.CheckConstraint(
            "(breaker_state = 'open' AND breaker_open_until IS NOT NULL) OR "
            "(breaker_state <> 'open' AND breaker_open_until IS NULL)",
            name="ck_cursor_breaker_window_consistent",
        ),
        sa.CheckConstraint(
            "last_success_at IS NULL OR (julianday(last_success_at) IS NOT NULL AND "
            "last_success_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_success_at))",
            name="ck_cursor_last_success_timestamp_valid",
        ),
        sa.CheckConstraint(
            "last_attempt_at IS NULL OR (julianday(last_attempt_at) IS NOT NULL AND "
            "last_attempt_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', last_attempt_at))",
            name="ck_cursor_last_attempt_timestamp_valid",
        ),
        sa.CheckConstraint(
            "next_eligible_at IS NULL OR (julianday(next_eligible_at) IS NOT NULL AND "
            "next_eligible_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', next_eligible_at))",
            name="ck_cursor_next_eligible_timestamp_valid",
        ),
        sa.CheckConstraint(
            "breaker_open_until IS NULL OR (julianday(breaker_open_until) IS NOT NULL AND "
            "breaker_open_until = strftime('%Y-%m-%dT%H:%M:%S+00:00', breaker_open_until))",
            name="ck_cursor_breaker_timestamp_valid",
        ),
        if_not_exists=True,
    )

    op.create_table(
        "automation_schedules",
        sa.Column("schedule_id", sa.String(), nullable=False),
        sa.Column("topic_id", sa.String(), nullable=False),
        sa.Column("trigger_rule", sa.String(), nullable=False),
        sa.Column("timezone", sa.String(), nullable=False),
        sa.Column("coalesce_policy", sa.String(), nullable=False),
        sa.Column("misfire_grace_seconds", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("schedule_id"),
        sa.CheckConstraint(
            "coalesce_policy IN ('latest', 'none')",
            name="ck_schedule_coalesce_policy_valid",
        ),
        sa.CheckConstraint(
            "mode IN ('shadow', 'automatic')",
            name="ck_schedule_mode_valid",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'paused')",
            name="ck_schedule_status_valid",
        ),
        sa.CheckConstraint("misfire_grace_seconds >= 0", name="ck_schedule_misfire_nonnegative"),
        sa.CheckConstraint("version >= 1", name="ck_schedule_version_positive"),
        if_not_exists=True,
    )

    op.create_table(
        "scheduled_windows",
        sa.Column("window_id", sa.String(), nullable=False),
        sa.Column("schedule_id", sa.String(), nullable=False),
        sa.Column("scheduled_for_utc", sa.String(), nullable=False),
        sa.Column("started_at", sa.String(), nullable=True),
        sa.Column("ended_at", sa.String(), nullable=True),
        sa.Column("trigger_source", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("coverage", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("policy_version", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["schedule_id"], ["automation_schedules.schedule_id"]),
        sa.PrimaryKeyConstraint("window_id"),
        sa.UniqueConstraint(
            "schedule_id",
            "scheduled_for_utc",
            "policy_version",
            name="uq_scheduled_window_identity",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_scheduled_window_idempotency"),
        sa.CheckConstraint(
            "trigger_source IN ('schedule', 'manual', 'recovery', 'catch_up')",
            name="ck_window_trigger_source_valid",
        ),
        sa.CheckConstraint(
            "status IN ('planned', 'running', 'completed', 'partial', 'failed', 'paused')",
            name="ck_window_status_valid",
        ),
        sa.CheckConstraint(
            "julianday(scheduled_for_utc) IS NOT NULL AND scheduled_for_utc = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', scheduled_for_utc)",
            name="ck_window_scheduled_timestamp_valid",
        ),
        sa.CheckConstraint(
            "started_at IS NULL OR (julianday(started_at) IS NOT NULL AND started_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', started_at))",
            name="ck_window_started_timestamp_valid",
        ),
        sa.CheckConstraint(
            "ended_at IS NULL OR (julianday(ended_at) IS NOT NULL AND ended_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', ended_at))",
            name="ck_window_ended_timestamp_valid",
        ),
        sa.CheckConstraint(
            "ended_at IS NULL OR started_at IS NOT NULL",
            name="ck_window_end_requires_start",
        ),
        sa.CheckConstraint(
            "started_at IS NULL OR ended_at IS NULL OR "
            "julianday(ended_at) >= julianday(started_at)",
            name="ck_window_time_order",
        ),
        sa.CheckConstraint(
            "status <> 'planned' OR (started_at IS NULL AND ended_at IS NULL)",
            name="ck_window_planned_timestamps",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR (started_at IS NOT NULL AND ended_at IS NULL)",
            name="ck_window_running_timestamps",
        ),
        sa.CheckConstraint(
            "status NOT IN ('completed', 'partial', 'failed') OR "
            "(started_at IS NOT NULL AND ended_at IS NOT NULL)",
            name="ck_window_terminal_timestamps",
        ),
        sa.CheckConstraint(
            "status <> 'paused' OR ended_at IS NULL",
            name="ck_window_paused_timestamps",
        ),
        if_not_exists=True,
    )
    op.create_index(
        "ix_scheduled_windows_schedule_time",
        "scheduled_windows",
        ["schedule_id", "scheduled_for_utc"],
        if_not_exists=True,
    )

    op.create_table(
        "fetch_tasks",
        sa.Column("task_id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("window_id", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("canonical_url", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("lease_owner", sa.String(), nullable=True),
        sa.Column("lease_until", sa.String(), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(["source_id"], ["source_definitions.source_id"]),
        sa.ForeignKeyConstraint(["window_id"], ["scheduled_windows.window_id"]),
        sa.PrimaryKeyConstraint("task_id"),
        sa.CheckConstraint(
            "state IN ('queued', 'leased', 'completed', 'deferred', 'failed', 'paused')",
            name="ck_fetch_task_state_valid",
        ),
        sa.CheckConstraint(
            "(state = 'leased' AND lease_owner IS NOT NULL AND lease_until IS NOT NULL) OR "
            "(state <> 'leased' AND lease_owner IS NULL AND lease_until IS NULL)",
            name="ck_fetch_task_lease_consistent",
        ),
        sa.CheckConstraint(
            "lease_until IS NULL OR (julianday(lease_until) IS NOT NULL AND lease_until = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', lease_until))",
            name="ck_fetch_task_lease_timestamp_valid",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="ck_fetch_task_attempt_nonnegative"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_fetch_tasks_queue_state", "fetch_tasks", ["state", "priority"], if_not_exists=True
    )
    op.create_index("ix_fetch_tasks_window", "fetch_tasks", ["window_id"], if_not_exists=True)

    op.create_table(
        "fetch_attempts",
        sa.Column("attempt_id", sa.String(), nullable=False),
        sa.Column("task_id", sa.String(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.String(), nullable=False),
        sa.Column("finished_at", sa.String(), nullable=True),
        sa.Column("result_class", sa.String(), nullable=False),
        sa.Column("http_summary", sa.Text(), nullable=False),
        sa.Column("artifact_hash", sa.String(), nullable=True),
        sa.Column("retry_at", sa.String(), nullable=True),
        sa.Column("permission_or_cost_status", sa.String(), nullable=False),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["task_id"], ["fetch_tasks.task_id"]),
        sa.PrimaryKeyConstraint("attempt_id"),
        sa.CheckConstraint(
            "result_class IN ('success', 'no_change', 'retryable', 'failed', 'rejected', "
            "'unknown_acceptance')",
            name="ck_fetch_attempt_result_class_valid",
        ),
        sa.CheckConstraint(
            "julianday(started_at) IS NOT NULL AND started_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', started_at)",
            name="ck_fetch_attempt_started_timestamp_valid",
        ),
        sa.CheckConstraint(
            "finished_at IS NULL OR (julianday(finished_at) IS NOT NULL AND finished_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', finished_at))",
            name="ck_fetch_attempt_finished_timestamp_valid",
        ),
        sa.CheckConstraint(
            "retry_at IS NULL OR (julianday(retry_at) IS NOT NULL AND retry_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', retry_at))",
            name="ck_fetch_attempt_retry_timestamp_valid",
        ),
        sa.CheckConstraint(
            "finished_at IS NULL OR julianday(finished_at) >= julianday(started_at)",
            name="ck_fetch_attempt_time_order",
        ),
        sa.CheckConstraint("attempt_no >= 1", name="ck_fetch_attempt_number_positive"),
        sa.UniqueConstraint("task_id", "attempt_no", name="uq_fetch_attempt_number"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_fetch_attempts_task", "fetch_attempts", ["task_id", "attempt_no"], if_not_exists=True
    )

    op.create_table(
        "ingestion_batches",
        sa.Column("batch_id", sa.String(), nullable=False),
        sa.Column("window_id", sa.String(), nullable=False),
        sa.Column("candidate_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("exact_duplicate_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("near_duplicate_group_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("success_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("partial_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("downstream_state", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["window_id"], ["scheduled_windows.window_id"]),
        sa.PrimaryKeyConstraint("batch_id"),
        sa.CheckConstraint("candidate_count >= 0", name="ck_batch_candidate_nonnegative"),
        sa.CheckConstraint(
            "exact_duplicate_count >= 0", name="ck_batch_exact_duplicate_nonnegative"
        ),
        sa.CheckConstraint(
            "near_duplicate_group_count >= 0", name="ck_batch_near_duplicate_nonnegative"
        ),
        sa.CheckConstraint("success_count >= 0", name="ck_batch_success_nonnegative"),
        sa.CheckConstraint("partial_count >= 0", name="ck_batch_partial_nonnegative"),
        sa.CheckConstraint("failed_count >= 0", name="ck_batch_failed_nonnegative"),
        sa.CheckConstraint(
            "candidate_count = success_count + partial_count + failed_count + "
            "exact_duplicate_count",
            name="ck_batch_counts_partitioned",
        ),
        sa.CheckConstraint(
            "near_duplicate_group_count <= candidate_count",
            name="ck_batch_near_duplicate_bounded",
        ),
        sa.UniqueConstraint("window_id", name="uq_ingestion_batch_window"),
        if_not_exists=True,
    )

    op.create_table(
        "automation_incidents",
        sa.Column("incident_id", sa.String(), nullable=False),
        sa.Column("taxonomy", sa.String(), nullable=False),
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=True),
        sa.Column("window_id", sa.String(), nullable=True),
        sa.Column("disposition", sa.String(), nullable=False),
        sa.Column("related_attempt_ids", sa.Text(), nullable=False),
        sa.Column("recovery_status", sa.String(), nullable=False),
        sa.Column("opened_at", sa.String(), nullable=False),
        sa.Column("resolved_at", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["source_id"], ["source_definitions.source_id"]),
        sa.ForeignKeyConstraint(["window_id"], ["scheduled_windows.window_id"]),
        sa.PrimaryKeyConstraint("incident_id"),
        sa.CheckConstraint(
            "disposition IN ('RETRY', 'DEGRADE', 'PAUSE', 'ESCALATE')",
            name="ck_incident_disposition_valid",
        ),
        sa.CheckConstraint(
            "recovery_status IN ('open', 'recovered', 'paused', 'unresolved')",
            name="ck_incident_recovery_status_valid",
        ),
        sa.CheckConstraint(
            "(recovery_status IN ('open', 'unresolved') AND resolved_at IS NULL) OR "
            "(recovery_status IN ('recovered', 'paused') AND resolved_at IS NOT NULL)",
            name="ck_incident_resolution_consistent",
        ),
        sa.CheckConstraint(
            "julianday(opened_at) IS NOT NULL AND opened_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', opened_at)",
            name="ck_incident_opened_timestamp_valid",
        ),
        sa.CheckConstraint(
            "resolved_at IS NULL OR (julianday(resolved_at) IS NOT NULL AND resolved_at = "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', resolved_at))",
            name="ck_incident_resolved_timestamp_valid",
        ),
        sa.CheckConstraint(
            "resolved_at IS NULL OR julianday(resolved_at) >= julianday(opened_at)",
            name="ck_incident_time_order",
        ),
        if_not_exists=True,
    )
    op.create_index(
        "ix_automation_incidents_status",
        "automation_incidents",
        ["recovery_status"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_automation_incidents_source", "automation_incidents", ["source_id"], if_not_exists=True
    )

    op.create_table(
        "notification_events",
        # payload_summary is a closed contract validated before repository
        # writes. SQLite checks below protect the top-level acknowledged_at;
        # timestamps nested inside this JSON summary cannot be checked safely
        # without coupling the database to the contract's JSON shape.
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("severity", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(), nullable=False),
        sa.Column("payload_summary", sa.Text(), nullable=False),
        sa.Column("channel", sa.String(), nullable=False),
        sa.Column("delivery_state", sa.String(), nullable=False),
        sa.Column("acknowledged_at", sa.String(), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("event_id"),
        sa.CheckConstraint(
            "severity IN ('info', 'warning', 'error', 'critical')",
            name="ck_notification_severity_valid",
        ),
        sa.CheckConstraint(
            "delivery_state IN ('pending', 'sent', 'failed', 'acknowledged')",
            name="ck_notification_delivery_state_valid",
        ),
        sa.CheckConstraint(
            "(delivery_state = 'acknowledged' AND acknowledged_at IS NOT NULL) OR "
            "(delivery_state <> 'acknowledged' AND acknowledged_at IS NULL)",
            name="ck_notification_ack_consistent",
        ),
        sa.CheckConstraint(
            "acknowledged_at IS NULL OR (julianday(acknowledged_at) IS NOT NULL AND "
            "acknowledged_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', acknowledged_at))",
            name="ck_notification_ack_timestamp_valid",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="ck_notification_attempt_nonnegative"),
        sa.UniqueConstraint("idempotency_key"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_notification_events_delivery",
        "notification_events",
        ["delivery_state"],
        if_not_exists=True,
    )

    op.create_table(
        "automation_metrics",
        sa.Column("metric_id", sa.String(), nullable=False),
        sa.Column("window_or_range", sa.String(), nullable=False),
        sa.Column("window_denominator", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("automatic_start_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("manual_start_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("source_coverage", sa.Text(), nullable=False),
        sa.Column("duplicate_suppression", sa.Text(), nullable=False),
        sa.Column("latency", sa.Text(), nullable=False),
        sa.Column("retry", sa.Text(), nullable=False),
        sa.Column("recovery", sa.Text(), nullable=False),
        sa.Column("omissions", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("metric_id"),
        sa.CheckConstraint("window_denominator >= 0", name="ck_metrics_denominator_nonnegative"),
        sa.CheckConstraint("automatic_start_count >= 0", name="ck_metrics_automatic_nonnegative"),
        sa.CheckConstraint("manual_start_count >= 0", name="ck_metrics_manual_nonnegative"),
        sa.CheckConstraint(
            "automatic_start_count + manual_start_count <= window_denominator",
            name="ck_metrics_start_counts_bounded",
        ),
        if_not_exists=True,
    )


_AUTOMATION_TABLES = (
    "automation_metrics",
    "notification_events",
    "automation_incidents",
    "ingestion_batches",
    "fetch_attempts",
    "fetch_tasks",
    "scheduled_windows",
    "automation_schedules",
    "source_cursors",
    "source_definitions",
)


def _assert_automation_tables_empty() -> None:
    """Refuse a lossy downgrade while preserving every automation record."""
    bind = op.get_bind()
    non_empty: list[str] = []
    for table_name in _AUTOMATION_TABLES:
        count = bind.execute(sa.text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar_one()
        if int(count) > 0:
            non_empty.append(table_name)
    if non_empty:
        joined = ", ".join(non_empty)
        raise RuntimeError(
            f"Refusing lossy downgrade of MVP v0.2 automation schema; non-empty tables: {joined}"
        )


def downgrade() -> None:
    """Drop only an entirely unused automation schema."""
    _assert_automation_tables_empty()
    op.drop_index("ix_notification_events_delivery", table_name="notification_events")
    op.drop_table("notification_events")
    op.drop_index("ix_automation_incidents_source", table_name="automation_incidents")
    op.drop_index("ix_automation_incidents_status", table_name="automation_incidents")
    op.drop_table("automation_incidents")
    op.drop_table("ingestion_batches")
    op.drop_index("ix_fetch_attempts_task", table_name="fetch_attempts")
    op.drop_table("fetch_attempts")
    op.drop_index("ix_fetch_tasks_window", table_name="fetch_tasks")
    op.drop_index("ix_fetch_tasks_queue_state", table_name="fetch_tasks")
    op.drop_table("fetch_tasks")
    op.drop_index("ix_scheduled_windows_schedule_time", table_name="scheduled_windows")
    op.drop_table("scheduled_windows")
    op.drop_table("automation_schedules")
    op.drop_table("source_cursors")
    op.drop_table("source_definitions")
    op.drop_table("automation_metrics")
