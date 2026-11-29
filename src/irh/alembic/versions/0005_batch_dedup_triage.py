"""Add the W4 batch, deduplication, provenance, and triage authority."""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0005_batch_dedup_triage"
down_revision: str | None = "0004_scheduler_lease"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TABLE_ORDER = (
    "batch_runs",
    "batch_items",
    "dedup_candidates",
    "provenance_groups",
    "triage_decisions",
)

_EXPECTED_COLUMNS: dict[str, tuple[tuple[str, str, int, int, str | None], ...]] = {
    "batch_runs": (
        ("batch_id", "VARCHAR", 1, 1, None),
        ("window_id", "VARCHAR", 1, 0, None),
        ("status", "VARCHAR", 1, 0, "empty"),
        ("max_url_count", "INTEGER", 1, 0, None),
        ("max_total_bytes", "INTEGER", 1, 0, None),
        ("max_active_seconds", "INTEGER", 1, 0, None),
        ("max_downstream_research_count", "INTEGER", 1, 0, None),
        ("dedup_policy_version", "VARCHAR", 1, 0, None),
        ("dedup_algorithm_version", "VARCHAR", 1, 0, None),
        ("dedup_threshold", "FLOAT", 1, 0, None),
        ("dedup_ngram_size", "INTEGER", 1, 0, None),
        ("dedup_score_composition", "VARCHAR", 1, 0, None),
        ("dedup_normalization_version", "VARCHAR", 1, 0, None),
        ("dedup_policy_digest", "VARCHAR", 1, 0, None),
        ("url_count", "INTEGER", 1, 0, "0"),
        ("total_bytes", "INTEGER", 1, 0, "0"),
        ("active_seconds", "INTEGER", 1, 0, "0"),
        ("downstream_research_count", "INTEGER", 1, 0, "0"),
        ("candidate_count", "INTEGER", 1, 0, "0"),
        ("exact_duplicate_count", "INTEGER", 1, 0, "0"),
        ("near_duplicate_group_count", "INTEGER", 1, 0, "0"),
        ("success_count", "INTEGER", 1, 0, "0"),
        ("failed_count", "INTEGER", 1, 0, "0"),
        ("deferred_count", "INTEGER", 1, 0, "0"),
        ("no_change_count", "INTEGER", 1, 0, "0"),
        ("independent_source_count", "INTEGER", 1, 0, "0"),
        ("created_at", "VARCHAR", 1, 0, None),
        ("updated_at", "VARCHAR", 1, 0, None),
    ),
    "batch_items": (
        ("item_id", "VARCHAR", 1, 1, None),
        ("batch_id", "VARCHAR", 1, 0, None),
        ("source_id", "VARCHAR", 1, 0, None),
        ("url", "VARCHAR", 1, 0, None),
        ("canonical_url", "VARCHAR", 1, 0, None),
        ("http_cache_identity", "VARCHAR", 1, 0, None),
        ("title", "VARCHAR", 1, 0, ""),
        ("locator", "VARCHAR", 1, 0, None),
        ("raw_sha256", "VARCHAR", 0, 0, None),
        ("extracted_sha256", "VARCHAR", 0, 0, None),
        ("raw_artifact_hash", "VARCHAR", 0, 0, None),
        ("extracted_artifact_hash", "VARCHAR", 0, 0, None),
        ("snapshot_id", "VARCHAR", 0, 0, None),
        ("observation_id", "VARCHAR", 0, 0, None),
        ("state", "VARCHAR", 1, 0, None),
        ("result_class", "VARCHAR", 1, 0, None),
        ("byte_size", "INTEGER", 1, 0, "0"),
        ("active_seconds", "INTEGER", 1, 0, "0"),
        ("dedup_representative", "BOOLEAN", 1, 0, "0"),
        ("deferred_reason", "VARCHAR", 0, 0, None),
        ("error_code", "VARCHAR", 0, 0, None),
        ("created_at", "VARCHAR", 1, 0, None),
        ("updated_at", "VARCHAR", 1, 0, None),
    ),
    "dedup_candidates": (
        ("candidate_id", "VARCHAR", 1, 1, None),
        ("batch_item_id", "VARCHAR", 1, 0, None),
        ("matched_item_id", "VARCHAR", 1, 0, None),
        ("relation", "VARCHAR", 1, 0, None),
        ("score", "FLOAT", 1, 0, None),
        ("threshold", "FLOAT", 1, 0, None),
        ("algorithm_version", "VARCHAR", 1, 0, None),
        ("candidate_group_id", "VARCHAR", 1, 0, None),
        ("same_fact_asserted", "BOOLEAN", 1, 0, "0"),
        ("same_event_asserted", "BOOLEAN", 1, 0, "0"),
        ("counts_as_independent_source", "BOOLEAN", 1, 0, "0"),
        ("created_at", "VARCHAR", 1, 0, None),
    ),
    "provenance_groups": (
        ("group_id", "VARCHAR", 1, 1, None),
        ("batch_item_id", "VARCHAR", 1, 0, None),
        ("source_id", "VARCHAR", 1, 0, None),
        ("relation", "VARCHAR", 1, 0, None),
        ("related_source_id", "VARCHAR", 0, 0, None),
        ("canonical_url", "VARCHAR", 1, 0, None),
        ("canonical_link", "VARCHAR", 0, 0, None),
        ("attribution_source_id", "VARCHAR", 0, 0, None),
        ("rationale", "VARCHAR", 1, 0, None),
        ("algorithm_version", "VARCHAR", 1, 0, None),
        ("created_at", "VARCHAR", 1, 0, None),
    ),
    "triage_decisions": (
        ("decision_id", "VARCHAR", 1, 1, None),
        ("batch_item_id", "VARCHAR", 1, 0, None),
        ("observation_id", "VARCHAR", 1, 0, None),
        ("action", "VARCHAR", 1, 0, None),
        ("rule_id", "VARCHAR", 1, 0, None),
        ("rule_version", "VARCHAR", 1, 0, None),
        ("input_digest", "VARCHAR", 1, 0, None),
        ("reason", "VARCHAR", 1, 0, None),
        ("dispatch_state", "VARCHAR", 1, 0, None),
        ("dispatch_key", "VARCHAR", 1, 0, None),
        ("dispatch_claim_token", "VARCHAR", 0, 0, None),
        ("dispatch_claimed_at", "VARCHAR", 0, 0, None),
        ("dispatch_lease_expires_at", "VARCHAR", 0, 0, None),
        ("downstream_run_id", "VARCHAR", 0, 0, None),
        ("created_at", "VARCHAR", 1, 0, None),
    ),
}

_EXPECTED_UNIQUE_COLUMNS: dict[str, tuple[tuple[str, ...], ...]] = {
    "batch_runs": (("window_id",),),
    "batch_items": (),
    "dedup_candidates": (("batch_item_id", "matched_item_id", "relation", "algorithm_version"),),
    "provenance_groups": (("batch_item_id",),),
    "triage_decisions": (("batch_item_id", "rule_version"), ("dispatch_key",)),
}

_EXPECTED_INDEXES: dict[str, tuple[tuple[str, bool, tuple[str, ...], bool], ...]] = {
    "batch_runs": (),
    "batch_items": (
        ("ix_w4_batch_items_batch", False, ("batch_id", "item_id"), False),
        ("ix_w4_batch_items_cache_identity", False, ("http_cache_identity",), False),
        ("ix_w4_batch_items_raw_sha", False, ("raw_sha256",), False),
        ("ix_w4_batch_items_extracted_sha", False, ("extracted_sha256",), False),
    ),
    "dedup_candidates": (("ix_w4_dedup_group", False, ("candidate_group_id",), False),),
    "provenance_groups": (("ix_w4_provenance_relation", False, ("relation",), False),),
    "triage_decisions": (),
}

_EXPECTED_FOREIGN_KEYS: dict[str, tuple[tuple[str, str, str, str, str, str], ...]] = {
    "batch_runs": (
        ("window_id", "scheduled_windows", "window_id", "NO ACTION", "NO ACTION", "NONE"),
    ),
    "batch_items": (
        ("batch_id", "batch_runs", "batch_id", "NO ACTION", "NO ACTION", "NONE"),
        ("source_id", "sources", "source_id", "NO ACTION", "NO ACTION", "NONE"),
        ("raw_artifact_hash", "artifacts", "sha256", "NO ACTION", "NO ACTION", "NONE"),
        ("extracted_artifact_hash", "artifacts", "sha256", "NO ACTION", "NO ACTION", "NONE"),
        ("snapshot_id", "source_snapshots", "snapshot_id", "NO ACTION", "NO ACTION", "NONE"),
        ("observation_id", "observations", "observation_id", "NO ACTION", "NO ACTION", "NONE"),
    ),
    "dedup_candidates": (
        ("batch_item_id", "batch_items", "item_id", "NO ACTION", "NO ACTION", "NONE"),
        ("matched_item_id", "batch_items", "item_id", "NO ACTION", "NO ACTION", "NONE"),
    ),
    "provenance_groups": (
        ("batch_item_id", "batch_items", "item_id", "NO ACTION", "NO ACTION", "NONE"),
    ),
    "triage_decisions": (
        ("batch_item_id", "batch_items", "item_id", "NO ACTION", "NO ACTION", "NONE"),
        ("observation_id", "observations", "observation_id", "NO ACTION", "NO ACTION", "NONE"),
    ),
}

_EXPECTED_CHECKS: dict[str, tuple[str, ...]] = {
    "batch_runs": (
        "status IN ('empty', 'no_change', 'completed', 'partial', 'failed')",
        "max_url_count > 0 AND max_total_bytes > 0 AND max_active_seconds > 0 AND max_downstream_research_count >= 0",
        "dedup_threshold >= 0 AND dedup_threshold <= 1 AND dedup_ngram_size > 0",
        "url_count >= 0 AND total_bytes >= 0 AND active_seconds >= 0 AND downstream_research_count >= 0",
        "url_count <= max_url_count AND total_bytes <= max_total_bytes AND active_seconds <= max_active_seconds AND downstream_research_count <= max_downstream_research_count",
        "candidate_count = success_count + failed_count + exact_duplicate_count + deferred_count + no_change_count",
        "candidate_count >= 0 AND exact_duplicate_count >= 0 AND near_duplicate_group_count >= 0 AND success_count >= 0 AND failed_count >= 0 AND deferred_count >= 0 AND no_change_count >= 0 AND independent_source_count >= 0",
    ),
    "batch_items": (
        "state IN ('queued', 'deferred', 'processed', 'exact_duplicate', 'no_change', 'failed', 'partial')",
        "result_class IN ('success', 'no_change', 'retryable', 'failed', 'rejected', 'unknown_acceptance')",
        "byte_size >= 0",
        "active_seconds >= 0",
        "dedup_representative IN (0, 1)",
    ),
    "dedup_candidates": (
        "relation IN ('exact_duplicate', 'near_duplicate')",
        "score >= 0 AND score <= 1",
        "threshold >= 0 AND threshold <= 1",
        "same_fact_asserted = 0 AND same_event_asserted = 0 AND counts_as_independent_source = 0",
    ),
    "provenance_groups": (
        "relation IN ('none', 'same_site_update', 'cross_site_repost', 'explicit_attribution', 'possible_syndication')",
    ),
    "triage_decisions": (
        "action IN ('ignore', 'record', 'analyze', 'research', 'defer')",
        "dispatch_state IN ('auto_terminal', 'pending_downstream', 'dispatching', 'pending_reconciliation', 'dispatched', 'rejected')",
        "dispatch_claimed_at IS NULL OR (julianday(dispatch_claimed_at) IS NOT NULL AND dispatch_claimed_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', dispatch_claimed_at))",
        "dispatch_lease_expires_at IS NULL OR (julianday(dispatch_lease_expires_at) IS NOT NULL AND dispatch_lease_expires_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', dispatch_lease_expires_at))",
        "(dispatch_state = 'dispatching' AND dispatch_claim_token IS NOT NULL AND dispatch_claimed_at IS NOT NULL AND dispatch_lease_expires_at IS NOT NULL) OR (dispatch_state <> 'dispatching' AND dispatch_claim_token IS NULL AND dispatch_claimed_at IS NULL AND dispatch_lease_expires_at IS NULL)",
    ),
}


def _normalize_type(value: object) -> str:
    return str(value or "").strip().upper()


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


def _unique_columns(bind: Any, table_name: str) -> list[tuple[str, ...]]:
    values: list[tuple[str, ...]] = []
    for row in bind.execute(sa.text(f'PRAGMA index_list("{table_name}")')).fetchall():
        if int(row[2]) != 1 or str(row[3]) == "pk":
            continue
        columns = tuple(
            str(info[2])
            for info in bind.execute(sa.text(f'PRAGMA index_info("{str(row[1])}")')).fetchall()
            if info[2] is not None
        )
        values.append(columns)
    return sorted(values)


def _foreign_key_signature(
    bind: Any, table_name: str
) -> tuple[tuple[str, str, str, str, str, str], ...]:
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
            for row in bind.execute(sa.text(f'PRAGMA foreign_key_list("{table_name}")')).fetchall()
        )
    )


def _index_signature(
    bind: Any, table_name: str, index_name: str
) -> tuple[bool, tuple[str, ...], bool] | None:
    matching = [
        row
        for row in bind.execute(sa.text(f'PRAGMA index_list("{table_name}")')).fetchall()
        if str(row[1]) == index_name
    ]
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


def _normalize_sql(value: str) -> str:
    return " ".join(value.upper().split())


def _check_expressions(bind: Any, table_name: str) -> set[str]:
    row = bind.execute(
        sa.text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :table_name"),
        {"table_name": table_name},
    ).fetchone()
    if row is None or row[0] is None:
        return set()
    sql = _normalize_sql(str(row[0]))
    return {
        _normalize_sql(expression)
        for expression in _EXPECTED_CHECKS[table_name]
        if _normalize_sql(f"CHECK ({expression})") in sql
    }


def _validate_existing_table(bind: Any, table_name: str, *, require_indexes: bool = True) -> None:
    actual = _column_signature(bind, table_name)
    expected = tuple(
        (
            name,
            _normalize_type(column_type),
            not_null,
            primary_key,
            _normalize_default(default),
        )
        for name, column_type, not_null, primary_key, default in _EXPECTED_COLUMNS[table_name]
    )
    if actual != expected:
        raise RuntimeError(
            f"{table_name} has incompatible schema signature: columns, types, nullability, "
            "defaults, or primary key"
        )
    if _unique_columns(bind, table_name) != sorted(_EXPECTED_UNIQUE_COLUMNS[table_name]):
        raise RuntimeError(f"{table_name} has incompatible schema signature: unique constraints")
    if _foreign_key_signature(bind, table_name) != tuple(
        sorted(_EXPECTED_FOREIGN_KEYS[table_name])
    ):
        raise RuntimeError(f"{table_name} has incompatible schema signature: foreign keys")
    if _check_expressions(bind, table_name) != {
        _normalize_sql(expression) for expression in _EXPECTED_CHECKS[table_name]
    }:
        raise RuntimeError(f"{table_name} has incompatible schema signature: check constraints")
    for index_name, unique, columns, partial in _EXPECTED_INDEXES[table_name]:
        signature = _index_signature(bind, table_name, index_name)
        if signature is None:
            if require_indexes:
                raise RuntimeError(
                    f"{table_name} has incompatible schema signature: missing index '{index_name}'"
                )
            continue
        if signature != (unique, columns, partial):
            raise RuntimeError(
                f"{table_name} has incompatible schema signature: index '{index_name}'"
            )


def _validate_existing_tables(bind: Any) -> None:
    existing = set(sa.inspect(bind).get_table_names())
    present = [table_name for table_name in _TABLE_ORDER if table_name in existing]
    if present != list(_TABLE_ORDER[: len(present)]):
        raise RuntimeError(
            "W4 tables have an incompatible partial migration state: tables must exist in order"
        )
    expected_index_names = {
        index_name for indexes in _EXPECTED_INDEXES.values() for index_name, *_ in indexes
    }
    for index_name in expected_index_names:
        owner = bind.execute(
            sa.text(
                "SELECT tbl_name FROM sqlite_master WHERE type = 'index' AND name = :index_name"
            ),
            {"index_name": index_name},
        ).fetchone()
        expected_table = next(
            table_name
            for table_name, indexes in _EXPECTED_INDEXES.items()
            if any(index[0] == index_name for index in indexes)
        )
        if owner is not None and str(owner[0]) != expected_table:
            raise RuntimeError(
                f"W4 has incompatible schema signature: index '{index_name}' "
                "belongs to another table"
            )
    for position, table_name in enumerate(present):
        # A complete existing W4 schema is never repaired silently.  During a
        # prefix-shaped interrupted migration, only the last existing table
        # may still be missing indexes that the retry will create.
        require_indexes = len(present) == len(_TABLE_ORDER) or position < len(present) - 1
        _validate_existing_table(bind, table_name, require_indexes=require_indexes)


def _ensure_indexes(bind: Any, table_names: Sequence[str] | None = None) -> None:
    """Create only missing W4 indexes after all table signatures are safe."""
    selected = table_names or _TABLE_ORDER
    for table_name in selected:
        indexes = _EXPECTED_INDEXES[table_name]
        for index_name, unique, columns, _partial in indexes:
            signature = _index_signature(bind, table_name, index_name)
            if signature is None:
                op.create_index(index_name, table_name, list(columns), unique=unique)


def upgrade() -> None:
    bind = op.get_bind()
    _validate_existing_tables(bind)

    op.create_table(
        "batch_runs",
        sa.Column("batch_id", sa.String(), nullable=False),
        sa.Column("window_id", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False, server_default="empty"),
        sa.Column("max_url_count", sa.Integer(), nullable=False),
        sa.Column("max_total_bytes", sa.Integer(), nullable=False),
        sa.Column("max_active_seconds", sa.Integer(), nullable=False),
        sa.Column("max_downstream_research_count", sa.Integer(), nullable=False),
        sa.Column("dedup_policy_version", sa.String(), nullable=False),
        sa.Column("dedup_algorithm_version", sa.String(), nullable=False),
        sa.Column("dedup_threshold", sa.Float(), nullable=False),
        sa.Column("dedup_ngram_size", sa.Integer(), nullable=False),
        sa.Column("dedup_score_composition", sa.String(), nullable=False),
        sa.Column("dedup_normalization_version", sa.String(), nullable=False),
        sa.Column("dedup_policy_digest", sa.String(), nullable=False),
        sa.Column("url_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("active_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("downstream_research_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("candidate_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("exact_duplicate_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("near_duplicate_group_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("success_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("deferred_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("no_change_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("independent_source_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["window_id"], ["scheduled_windows.window_id"]),
        sa.PrimaryKeyConstraint("batch_id"),
        sa.UniqueConstraint("window_id", name="uq_w4_batch_window"),
        sa.CheckConstraint(
            "status IN ('empty', 'no_change', 'completed', 'partial', 'failed')",
            name="ck_w4_batch_status_valid",
        ),
        sa.CheckConstraint(
            "max_url_count > 0 AND max_total_bytes > 0 AND max_active_seconds > 0 "
            "AND max_downstream_research_count >= 0",
            name="ck_w4_batch_limits_valid",
        ),
        sa.CheckConstraint(
            "dedup_threshold >= 0 AND dedup_threshold <= 1 AND dedup_ngram_size > 0",
            name="ck_w4_batch_dedup_policy_valid",
        ),
        sa.CheckConstraint(
            "url_count >= 0 AND total_bytes >= 0 AND active_seconds >= 0 "
            "AND downstream_research_count >= 0",
            name="ck_w4_batch_usage_nonnegative",
        ),
        sa.CheckConstraint(
            "url_count <= max_url_count AND total_bytes <= max_total_bytes "
            "AND active_seconds <= max_active_seconds "
            "AND downstream_research_count <= max_downstream_research_count",
            name="ck_w4_batch_usage_bounded",
        ),
        sa.CheckConstraint(
            "candidate_count = success_count + failed_count + exact_duplicate_count "
            "+ deferred_count + no_change_count",
            name="ck_w4_batch_counts_partitioned",
        ),
        sa.CheckConstraint(
            "candidate_count >= 0 AND exact_duplicate_count >= 0 "
            "AND near_duplicate_group_count >= 0 AND success_count >= 0 "
            "AND failed_count >= 0 AND deferred_count >= 0 AND no_change_count >= 0 "
            "AND independent_source_count >= 0",
            name="ck_w4_batch_counts_nonnegative",
        ),
        if_not_exists=True,
    )
    _ensure_indexes(bind, ("batch_runs",))
    op.create_table(
        "batch_items",
        sa.Column("item_id", sa.String(), nullable=False),
        sa.Column("batch_id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("canonical_url", sa.String(), nullable=False),
        sa.Column("http_cache_identity", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False, server_default=""),
        sa.Column("locator", sa.String(), nullable=False),
        sa.Column("raw_sha256", sa.String(), nullable=True),
        sa.Column("extracted_sha256", sa.String(), nullable=True),
        sa.Column("raw_artifact_hash", sa.String(), nullable=True),
        sa.Column("extracted_artifact_hash", sa.String(), nullable=True),
        sa.Column("snapshot_id", sa.String(), nullable=True),
        sa.Column("observation_id", sa.String(), nullable=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("result_class", sa.String(), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("active_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("dedup_representative", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("deferred_reason", sa.String(), nullable=True),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["batch_id"], ["batch_runs.batch_id"]),
        sa.ForeignKeyConstraint(["source_id"], ["sources.source_id"]),
        sa.ForeignKeyConstraint(["raw_artifact_hash"], ["artifacts.sha256"]),
        sa.ForeignKeyConstraint(["extracted_artifact_hash"], ["artifacts.sha256"]),
        sa.ForeignKeyConstraint(["snapshot_id"], ["source_snapshots.snapshot_id"]),
        sa.ForeignKeyConstraint(["observation_id"], ["observations.observation_id"]),
        sa.PrimaryKeyConstraint("item_id"),
        sa.CheckConstraint(
            "state IN ('queued', 'deferred', 'processed', 'exact_duplicate', 'no_change', "
            "'failed', 'partial')",
            name="ck_w4_batch_item_state_valid",
        ),
        sa.CheckConstraint(
            "result_class IN ('success', 'no_change', 'retryable', 'failed', 'rejected', "
            "'unknown_acceptance')",
            name="ck_w4_batch_item_result_valid",
        ),
        sa.CheckConstraint("byte_size >= 0", name="ck_w4_batch_item_bytes_nonnegative"),
        sa.CheckConstraint("active_seconds >= 0", name="ck_w4_batch_item_active_nonnegative"),
        sa.CheckConstraint(
            "dedup_representative IN (0, 1)", name="ck_w4_batch_item_representative_valid"
        ),
        if_not_exists=True,
    )
    _ensure_indexes(bind, ("batch_items",))
    op.create_table(
        "dedup_candidates",
        sa.Column("candidate_id", sa.String(), nullable=False),
        sa.Column("batch_item_id", sa.String(), nullable=False),
        sa.Column("matched_item_id", sa.String(), nullable=False),
        sa.Column("relation", sa.String(), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column("threshold", sa.Float(), nullable=False),
        sa.Column("algorithm_version", sa.String(), nullable=False),
        sa.Column("candidate_group_id", sa.String(), nullable=False),
        sa.Column("same_fact_asserted", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("same_event_asserted", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("counts_as_independent_source", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["batch_item_id"], ["batch_items.item_id"]),
        sa.ForeignKeyConstraint(["matched_item_id"], ["batch_items.item_id"]),
        sa.PrimaryKeyConstraint("candidate_id"),
        sa.UniqueConstraint(
            "batch_item_id",
            "matched_item_id",
            "relation",
            "algorithm_version",
            name="uq_w4_dedup_candidate_identity",
        ),
        sa.CheckConstraint(
            "relation IN ('exact_duplicate', 'near_duplicate')",
            name="ck_w4_dedup_relation_valid",
        ),
        sa.CheckConstraint("score >= 0 AND score <= 1", name="ck_w4_dedup_score_valid"),
        sa.CheckConstraint("threshold >= 0 AND threshold <= 1", name="ck_w4_dedup_threshold_valid"),
        sa.CheckConstraint(
            "same_fact_asserted = 0 AND same_event_asserted = 0 "
            "AND counts_as_independent_source = 0",
            name="ck_w4_dedup_no_semantic_assertions",
        ),
        if_not_exists=True,
    )
    _ensure_indexes(bind, ("dedup_candidates",))
    op.create_table(
        "provenance_groups",
        sa.Column("group_id", sa.String(), nullable=False),
        sa.Column("batch_item_id", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("relation", sa.String(), nullable=False),
        sa.Column("related_source_id", sa.String(), nullable=True),
        sa.Column("canonical_url", sa.String(), nullable=False),
        sa.Column("canonical_link", sa.String(), nullable=True),
        sa.Column("attribution_source_id", sa.String(), nullable=True),
        sa.Column("rationale", sa.String(), nullable=False),
        sa.Column("algorithm_version", sa.String(), nullable=False),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["batch_item_id"], ["batch_items.item_id"]),
        sa.PrimaryKeyConstraint("group_id"),
        sa.UniqueConstraint("batch_item_id", name="uq_w4_provenance_item"),
        sa.CheckConstraint(
            "relation IN ('none', 'same_site_update', 'cross_site_repost', "
            "'explicit_attribution', 'possible_syndication')",
            name="ck_w4_provenance_relation_valid",
        ),
        if_not_exists=True,
    )
    _ensure_indexes(bind, ("provenance_groups",))
    op.create_table(
        "triage_decisions",
        sa.Column("decision_id", sa.String(), nullable=False),
        sa.Column("batch_item_id", sa.String(), nullable=False),
        sa.Column("observation_id", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("rule_id", sa.String(), nullable=False),
        sa.Column("rule_version", sa.String(), nullable=False),
        sa.Column("input_digest", sa.String(), nullable=False),
        sa.Column("reason", sa.String(), nullable=False),
        sa.Column("dispatch_state", sa.String(), nullable=False),
        sa.Column("dispatch_key", sa.String(), nullable=False),
        sa.Column("dispatch_claim_token", sa.String(), nullable=True),
        sa.Column("dispatch_claimed_at", sa.String(), nullable=True),
        sa.Column("dispatch_lease_expires_at", sa.String(), nullable=True),
        sa.Column("downstream_run_id", sa.String(), nullable=True),
        sa.Column("created_at", sa.String(), nullable=False),
        sa.ForeignKeyConstraint(["batch_item_id"], ["batch_items.item_id"]),
        sa.ForeignKeyConstraint(["observation_id"], ["observations.observation_id"]),
        sa.PrimaryKeyConstraint("decision_id"),
        sa.UniqueConstraint("batch_item_id", "rule_version", name="uq_w4_triage_item_rule_version"),
        sa.UniqueConstraint("dispatch_key", name="uq_w4_triage_dispatch_key"),
        sa.CheckConstraint(
            "action IN ('ignore', 'record', 'analyze', 'research', 'defer')",
            name="ck_w4_triage_action_valid",
        ),
        sa.CheckConstraint(
            "dispatch_state IN ('auto_terminal', 'pending_downstream', 'dispatching', "
            "'pending_reconciliation', 'dispatched', 'rejected')",
            name="ck_w4_triage_dispatch_state_valid",
        ),
        sa.CheckConstraint(
            "dispatch_claimed_at IS NULL OR (julianday(dispatch_claimed_at) IS NOT NULL AND "
            "dispatch_claimed_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', dispatch_claimed_at))",
            name="ck_w4_triage_claimed_at_utc",
        ),
        sa.CheckConstraint(
            "dispatch_lease_expires_at IS NULL OR (julianday(dispatch_lease_expires_at) IS NOT NULL AND "
            "dispatch_lease_expires_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', dispatch_lease_expires_at))",
            name="ck_w4_triage_lease_expires_at_utc",
        ),
        sa.CheckConstraint(
            "(dispatch_state = 'dispatching' AND dispatch_claim_token IS NOT NULL "
            "AND dispatch_claimed_at IS NOT NULL AND dispatch_lease_expires_at IS NOT NULL) OR "
            "(dispatch_state <> 'dispatching' AND dispatch_claim_token IS NULL "
            "AND dispatch_claimed_at IS NULL AND dispatch_lease_expires_at IS NULL)",
            name="ck_w4_triage_dispatch_claim_consistent",
        ),
        if_not_exists=True,
    )
    _ensure_indexes(bind, ("triage_decisions",))


def downgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for table_name in reversed(_TABLE_ORDER):
        if table_name not in existing:
            continue
        count = int(bind.execute(sa.text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar_one())
        if count:
            raise RuntimeError(f"Refusing lossy downgrade of W4 state; {table_name} is non-empty")
    for table_name in reversed(_TABLE_ORDER):
        if table_name in existing:
            op.drop_table(table_name)
