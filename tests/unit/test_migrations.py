"""Unit tests for Alembic database migration subsystem."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, cast

import pytest
from alembic.operations import Operations

from irh.application.workspace import init_workspace
from irh.infrastructure.persistence.database import (
    downgrade_migrations,
    get_current_revision,
    get_head_revision,
    run_migrations,
)

EXPECTED_TABLES = {
    "alembic_version",
    "workspace_meta",
    "policy_versions",
    "artifacts",
    "sources",
    "source_snapshots",
    "observations",
    "runs",
    "run_records",
    "contracts",
    "proposals",
    "commit_outcomes",
    "commits",
    "canonical_revisions",
    "canonical_links",
    "budget_ledger",
    "report_builds",
    "source_definitions",
    "source_robots",
    "source_cursors",
    "automation_schedules",
    "scheduled_windows",
    "fetch_tasks",
    "fetch_attempts",
    "ingestion_batches",
    "batch_runs",
    "batch_items",
    "dedup_candidates",
    "provenance_groups",
    "triage_decisions",
    "automation_incidents",
    "notification_events",
    "automation_metrics",
    "automation_daemon_runs",
}

W4_TABLES = (
    "triage_decisions",
    "provenance_groups",
    "dedup_candidates",
    "batch_items",
    "batch_runs",
)


def _reset_w4_revision(db_file: Path) -> None:
    with sqlite3.connect(db_file) as connection:
        connection.execute("UPDATE alembic_version SET version_num = '0004_scheduler_lease'")


def _drop_w4_tables(db_file: Path) -> None:
    with sqlite3.connect(db_file) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        for table_name in W4_TABLES:
            connection.execute(f'DROP TABLE IF EXISTS "{table_name}"')


def _make_batch_runs_variant(db_file: Path, *, remove_fk: bool, wrong_check: bool) -> None:
    source_db = db_file.with_name("valid-w4.sqlite3")
    run_migrations(db_path=source_db, target="head")
    with sqlite3.connect(source_db) as source:
        ddl = source.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'batch_runs'"
        ).fetchone()[0]
    if remove_fk:
        ddl = ddl.replace("FOREIGN KEY(window_id) REFERENCES scheduled_windows (window_id),", "")
    if wrong_check:
        ddl = ddl.replace(
            "CHECK (status IN ('empty', 'no_change', 'completed', 'partial', 'failed'))",
            "CHECK (status IN ('empty', 'no_change'))",
        )
    run_migrations(db_path=db_file, target="0004_scheduler_lease")
    _drop_w4_tables(db_file)
    with sqlite3.connect(db_file) as connection:
        connection.execute(ddl)
    _reset_w4_revision(db_file)


def test_head_revision_matches() -> None:
    head = get_head_revision()
    assert head == "0007_source_request_budget"


def test_run_migrations_upgrade_and_downgrade(tmp_path: Path) -> None:
    db_file = tmp_path / "test_mig.sqlite3"

    # Initially no tables
    assert not db_file.exists()

    # Upgrade to head
    run_migrations(db_path=db_file, target="head")
    assert db_file.exists()

    curr = get_current_revision(db_path=db_file)
    assert curr == "0007_source_request_budget"

    # Repeating the same upgrade is a no-op.
    run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0007_source_request_budget"

    # Verify all expected tables exist
    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
    tables = {row[0] for row in cursor.fetchall()}
    conn.close()

    assert EXPECTED_TABLES.issubset(tables)

    # Downgrade to base
    run_migrations(db_path=db_file, target="base")
    curr_after_down = get_current_revision(db_path=db_file)
    assert curr_after_down is None

    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
    tables_after = {row[0] for row in cursor.fetchall()}
    conn.close()

    # Domain tables should be removed
    for tbl in EXPECTED_TABLES - {"alembic_version"}:
        assert tbl not in tables_after

    # Upgrade back to head
    run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0007_source_request_budget"


def test_init_workspace_creates_migrated_db(tmp_path: Path) -> None:
    ws_dir = tmp_path / "workspace_test"
    init_workspace(ws_dir)

    db_file = ws_dir / "state.sqlite3"
    assert db_file.exists()

    curr = get_current_revision(db_path=db_file)
    assert curr == get_head_revision()


def test_retrieval_policy_column_is_present_and_default_denied(tmp_path: Path) -> None:
    db_file = tmp_path / "policy.sqlite3"
    run_migrations(db_path=db_file, target="head")

    conn = sqlite3.connect(db_file)
    column = conn.execute(
        "SELECT name, \"notnull\", dflt_value FROM pragma_table_info('source_definitions') "
        "WHERE name = 'allow_loopback_http_for_tests'"
    ).fetchone()
    conn.close()

    assert column == ("allow_loopback_http_for_tests", 1, "0")


def test_robots_cache_table_has_bounded_metadata_columns(tmp_path: Path) -> None:
    db_file = tmp_path / "robots.sqlite3"
    run_migrations(db_path=db_file, target="head")

    conn = sqlite3.connect(db_file)
    columns = {
        row[1]: (row[2], row[3], row[4]) for row in conn.execute("PRAGMA table_info(source_robots)")
    }
    conn.close()

    assert set(columns) == {
        "source_id",
        "artifact_hash",
        "fetched_at",
        "etag",
        "last_modified",
        "allowed",
        "crawl_delay_seconds",
        "request_rate_requests",
        "request_rate_seconds",
        "parser_version",
    }
    assert columns["source_id"][1] == 1
    assert columns["artifact_hash"][1] == 1


def test_existing_v01_database_upgrade_is_additive(tmp_path: Path) -> None:
    db_file = tmp_path / "v01.sqlite3"
    run_migrations(db_path=db_file, target="0001_initial_schema")

    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO workspace_meta(workspace_id, mode, state_version, active_policy_id) "
        "VALUES (?, ?, ?, ?)",
        ("ws-1", "offline", 7, "policy"),
    )
    conn.execute(
        "INSERT INTO report_builds(build_id, run_id, topic_id, window, state_version, "
        "input_hash, template_version, artifact_hash, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("report-1", None, "topic", "day", 7, "input", "1.0", "artifact", "ok"),
    )
    conn.execute(
        "INSERT INTO artifacts(sha256, relative_path, byte_size, media_type, synthetic, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("artifact-sha", "artifacts/sha256/artifact-sha", 7, "text/plain", 0, "2026-09-13"),
    )
    conn.execute(
        "INSERT INTO commits(commit_id, state_version, parent_version, proposal_id, run_id, "
        "policy_id, committed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("commit-1", 7, 6, None, None, "policy", "2026-09-13"),
    )
    conn.execute(
        "INSERT INTO canonical_revisions(object_id, revision, kind, topic_id, commit_id, "
        "validity, assessment_status, confidence, superseded_by, retraction_reason, payload_json, "
        "search_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "object-1",
            1,
            "claim",
            "topic",
            "commit-1",
            "valid",
            "unassessed",
            "medium",
            None,
            None,
            "{}",
            "claim",
        ),
    )
    conn.commit()
    conn.close()

    run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0007_source_request_budget"

    conn = sqlite3.connect(db_file)
    state_version = conn.execute(
        "SELECT state_version FROM workspace_meta WHERE workspace_id = 'ws-1'"
    ).fetchone()[0]
    report_count = conn.execute("SELECT COUNT(*) FROM report_builds").fetchone()[0]
    artifact = conn.execute(
        "SELECT sha256, byte_size FROM artifacts WHERE sha256 = 'artifact-sha'"
    ).fetchone()
    canonical = conn.execute(
        "SELECT object_id, revision, commit_id, payload_json FROM canonical_revisions "
        "WHERE object_id = 'object-1'"
    ).fetchone()
    automation_count = conn.execute("SELECT COUNT(*) FROM source_definitions").fetchone()[0]
    conn.close()

    assert state_version == 7
    assert report_count == 1
    assert artifact == ("artifact-sha", 7)
    assert canonical == ("object-1", 1, "commit-1", "{}")
    assert automation_count == 0


def test_v01_backup_restore_then_automation_upgrade_is_additive(tmp_path: Path) -> None:
    v01_workspace = tmp_path / "v01-workspace"
    init_workspace(v01_workspace)
    downgrade_migrations(db_path=v01_workspace / "state.sqlite3", target="0001_initial_schema")

    conn = sqlite3.connect(v01_workspace / "state.sqlite3")
    conn.execute(
        "INSERT INTO report_builds(build_id, run_id, topic_id, window, state_version, "
        "input_hash, template_version, artifact_hash, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("report-before-backup", None, "topic", "day", 3, "input", "1.0", "artifact", "ok"),
    )
    conn.commit()
    conn.close()

    backup_dir = tmp_path / "v01-backup"
    from irh.application.backup import backup_workspace
    from irh.application.restore import restore_workspace

    backup_workspace(v01_workspace, backup_dir)
    restored = tmp_path / "v01-restored"
    assert restore_workspace(backup_dir, restored).status == "ok"
    assert get_current_revision(db_path=restored / "state.sqlite3") == "0001_initial_schema"

    run_migrations(db_path=restored / "state.sqlite3", target="head")
    assert get_current_revision(db_path=restored / "state.sqlite3") == "0007_source_request_budget"

    conn = sqlite3.connect(restored / "state.sqlite3")
    report = conn.execute(
        "SELECT build_id, state_version FROM report_builds WHERE build_id = ?",
        ("report-before-backup",),
    ).fetchone()
    automation_count = conn.execute("SELECT COUNT(*) FROM source_definitions").fetchone()[0]
    conn.close()

    assert report == ("report-before-backup", 3)
    assert automation_count == 0


def test_automation_downgrade_refuses_non_empty_tables(tmp_path: Path) -> None:
    db_file = tmp_path / "non_empty.sqlite3"
    run_migrations(db_path=db_file, target="head")
    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO source_definitions(source_id, source_type, seed_url, allowed_hosts, "
        "timezone, schedule, robots_policy, max_response_bytes, redirect_policy, "
        "retention_policy, enabled, policy_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "source-1",
            "rss",
            "https://example.com/feed",
            '["example.com"]',
            "UTC",
            "0 * * * *",
            "fail_closed",
            1000,
            "same_host",
            "default",
            1,
            "1.0",
        ),
    )
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="Refusing lossy downgrade"):
        downgrade_migrations(db_path=db_file, target="0001_initial_schema")

    assert get_current_revision(db_path=db_file) == "0003_retrieval_policy"


def test_interrupted_automation_upgrade_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "interrupted.sqlite3"
    run_migrations(db_path=db_file, target="0001_initial_schema")

    original_create_table = Operations.create_table

    def fail_on_window(self: Operations, table_name: str, *args: object, **kwargs: object) -> None:
        if table_name == "scheduled_windows":
            raise RuntimeError("simulated interrupted W1 migration")
        cast(Any, original_create_table)(self, table_name, *args, **kwargs)

    monkeypatch.setattr(Operations, "create_table", fail_on_window)
    with pytest.raises(RuntimeError, match="simulated interrupted"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0001_initial_schema"
    conn = sqlite3.connect(db_file)
    w1_table_names = {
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
    }
    automation_tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if row[0] in w1_table_names
    }
    conn.close()
    assert automation_tables == {"source_definitions", "source_cursors", "automation_schedules"}

    monkeypatch.setattr(Operations, "create_table", original_create_table)
    run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0007_source_request_budget"


def test_malformed_partial_automation_table_is_rejected_before_stamping(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "malformed.sqlite3"
    run_migrations(db_path=db_file, target="0001_initial_schema")

    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE source_definitions (source_id VARCHAR PRIMARY KEY)")
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0001_initial_schema"
    conn = sqlite3.connect(db_file)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(source_definitions)")]
    conn.close()
    assert columns == ["source_id"]


def test_malformed_scheduler_lease_column_is_rejected_before_stamping(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "malformed-lease-column.sqlite3"
    run_migrations(db_path=db_file, target="0003_retrieval_policy")

    conn = sqlite3.connect(db_file)
    conn.execute("ALTER TABLE fetch_tasks ADD COLUMN lease_version TEXT DEFAULT NULL")
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0003_retrieval_policy"
    conn = sqlite3.connect(db_file)
    lease_column = conn.execute(
        "SELECT type, \"notnull\", dflt_value FROM pragma_table_info('fetch_tasks') "
        "WHERE name = 'lease_version'"
    ).fetchone()
    conn.close()
    assert lease_column == ("TEXT", 0, "NULL")


def test_malformed_scheduler_lease_index_is_rejected_before_stamping(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "malformed-lease-index.sqlite3"
    run_migrations(db_path=db_file, target="0003_retrieval_policy")

    conn = sqlite3.connect(db_file)
    conn.execute("CREATE INDEX uq_fetch_task_window_source ON fetch_tasks (source_id)")
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0003_retrieval_policy"
    conn = sqlite3.connect(db_file)
    index = conn.execute(
        "SELECT \"unique\" FROM pragma_index_list('fetch_tasks') "
        "WHERE name = 'uq_fetch_task_window_source'"
    ).fetchone()
    columns = [
        row[2]
        for row in conn.execute(
            "SELECT * FROM pragma_index_info('uq_fetch_task_window_source') ORDER BY seqno"
        )
    ]
    lease_column = conn.execute(
        "SELECT name FROM pragma_table_info('fetch_tasks') WHERE name = 'lease_version'"
    ).fetchone()
    conn.close()
    assert index == (0,)
    assert columns == ["source_id"]
    assert lease_column is None


def test_scheduler_lease_migration_retries_after_index_creation_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "interrupted-lease.sqlite3"
    run_migrations(db_path=db_file, target="0003_retrieval_policy")

    original_create_index = Operations.create_index

    def fail_on_scheduler_index(
        self: Operations, index_name: str, *args: object, **kwargs: object
    ) -> None:
        if index_name == "uq_fetch_task_window_source":
            raise RuntimeError("simulated interrupted W3 migration")
        cast(Any, original_create_index)(self, index_name, *args, **kwargs)

    monkeypatch.setattr(Operations, "create_index", fail_on_scheduler_index)
    with pytest.raises(RuntimeError, match="simulated interrupted"):
        run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0003_retrieval_policy"

    monkeypatch.setattr(Operations, "create_index", original_create_index)
    run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0007_source_request_budget"

    conn = sqlite3.connect(db_file)
    lease_column = conn.execute(
        "SELECT type, \"notnull\", dflt_value FROM pragma_table_info('fetch_tasks') "
        "WHERE name = 'lease_version'"
    ).fetchone()
    index = conn.execute(
        "SELECT \"unique\" FROM pragma_index_list('fetch_tasks') "
        "WHERE name = 'uq_fetch_task_window_source'"
    ).fetchone()
    columns = [
        row[2]
        for row in conn.execute(
            "SELECT * FROM pragma_index_info('uq_fetch_task_window_source') ORDER BY seqno"
        )
    ]
    conn.close()
    assert lease_column == ("INTEGER", 1, "'0'")
    assert index == (1,)
    assert columns == ["window_id", "source_id"]


def test_w4_migration_rejects_malformed_partial_table_before_stamping(tmp_path: Path) -> None:
    db_file = tmp_path / "malformed-w4.sqlite3"
    run_migrations(db_path=db_file, target="0004_scheduler_lease")

    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE batch_runs (batch_id VARCHAR PRIMARY KEY)")
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0004_scheduler_lease"


def test_w4_migration_retries_after_create_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "interrupted-w4.sqlite3"
    run_migrations(db_path=db_file, target="0004_scheduler_lease")
    original_create_table = Operations.create_table

    def fail_after_batch_runs(
        self: Operations, table_name: str, *args: object, **kwargs: object
    ) -> None:
        cast(Any, original_create_table)(self, table_name, *args, **kwargs)
        if table_name == "batch_runs":
            raise RuntimeError("simulated interrupted W4 migration")

    monkeypatch.setattr(Operations, "create_table", fail_after_batch_runs)
    with pytest.raises(RuntimeError, match="simulated interrupted W4 migration"):
        run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0004_scheduler_lease"

    monkeypatch.setattr(Operations, "create_table", original_create_table)
    run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0007_source_request_budget"


def test_w4_downgrade_refuses_non_empty_batch_state(tmp_path: Path) -> None:
    db_file = tmp_path / "non-empty-w4.sqlite3"
    run_migrations(db_path=db_file, target="head")
    conn = sqlite3.connect(db_file)
    conn.execute(
        "INSERT INTO batch_runs(batch_id, window_id, max_url_count, max_total_bytes, "
        "max_active_seconds, max_downstream_research_count, dedup_policy_version, "
        "dedup_algorithm_version, dedup_threshold, dedup_ngram_size, "
        "dedup_score_composition, dedup_normalization_version, dedup_policy_digest, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "batch-1",
            "window-1",
            1,
            1,
            1,
            0,
            "w4-dedup-policy-v2",
            "char-ngram-simhash-jaccard-v1",
            0.82,
            3,
            "mean(jaccard,simhash_hamming_similarity)",
            "nfkc-casefold-whitespace-v1",
            "policy-digest",
            "2026-09-13T00:00:00+00:00",
            "2026-09-13T00:00:00+00:00",
        ),
    )
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="Refusing lossy downgrade"):
        downgrade_migrations(db_path=db_file, target="0004_scheduler_lease")
    # 0007 has already downgraded cleanly; 0006 refuses the lossy batch-state
    # downgrade and therefore remains the stamped revision.
    assert get_current_revision(db_path=db_file) == "0006_recovery_incident_outbox"


@pytest.mark.parametrize("variant", ["missing_fk", "wrong_check"])
def test_w4_migration_rejects_missing_fk_or_wrong_check_before_stamping(
    tmp_path: Path, variant: str
) -> None:
    db_file = tmp_path / f"malformed-{variant}.sqlite3"
    _make_batch_runs_variant(
        db_file,
        remove_fk=variant == "missing_fk",
        wrong_check=variant == "wrong_check",
    )

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0004_scheduler_lease"


@pytest.mark.parametrize("index_mode", ["missing", "wrong"])
def test_w4_migration_rejects_malformed_full_index_before_stamping(
    tmp_path: Path, index_mode: str
) -> None:
    db_file = tmp_path / f"malformed-index-{index_mode}.sqlite3"
    run_migrations(db_path=db_file, target="head")
    with sqlite3.connect(db_file) as connection:
        connection.execute("DROP INDEX ix_w4_batch_items_raw_sha")
        if index_mode == "wrong":
            connection.execute("CREATE INDEX ix_w4_batch_items_raw_sha ON batch_items (title)")
    _reset_w4_revision(db_file)

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0004_scheduler_lease"


def test_w4_migration_rejects_expected_index_owned_by_another_table(tmp_path: Path) -> None:
    db_file = tmp_path / "malformed-index-owner.sqlite3"
    run_migrations(db_path=db_file, target="head")
    with sqlite3.connect(db_file) as connection:
        connection.execute("DROP INDEX ix_w4_batch_items_raw_sha")
        connection.execute("CREATE TABLE unrelated_w4_owner (id INTEGER PRIMARY KEY, value TEXT)")
        connection.execute("CREATE INDEX ix_w4_batch_items_raw_sha ON unrelated_w4_owner (value)")
    _reset_w4_revision(db_file)

    with pytest.raises(RuntimeError, match="belongs to another table"):
        run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0004_scheduler_lease"


def test_w4_migration_accepts_full_prebuilt_schema_without_recreating_it(tmp_path: Path) -> None:
    db_file = tmp_path / "prebuilt-w4.sqlite3"
    run_migrations(db_path=db_file, target="head")
    with sqlite3.connect(db_file) as connection:
        before = connection.execute(
            "SELECT name, type, sql FROM sqlite_master "
            "WHERE name IN ('batch_runs', 'ix_w4_batch_items_raw_sha') ORDER BY name"
        ).fetchall()
    _reset_w4_revision(db_file)
    run_migrations(db_path=db_file, target="head")
    with sqlite3.connect(db_file) as connection:
        after = connection.execute(
            "SELECT name, type, sql FROM sqlite_master "
            "WHERE name IN ('batch_runs', 'ix_w4_batch_items_raw_sha') ORDER BY name"
        ).fetchall()
    assert get_current_revision(db_path=db_file) == "0007_source_request_budget"
    assert after == before


def test_w4_migration_rejects_missing_dispatch_claim_schema_before_stamping(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "malformed-dispatch-claim.sqlite3"
    run_migrations(db_path=db_file, target="head")
    with sqlite3.connect(db_file) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("DROP TABLE triage_decisions")
        connection.execute(
            """
            CREATE TABLE triage_decisions (
                decision_id VARCHAR NOT NULL,
                batch_item_id VARCHAR NOT NULL,
                observation_id VARCHAR NOT NULL,
                action VARCHAR NOT NULL,
                rule_id VARCHAR NOT NULL,
                rule_version VARCHAR NOT NULL,
                input_digest VARCHAR NOT NULL,
                reason VARCHAR NOT NULL,
                dispatch_state VARCHAR NOT NULL,
                dispatch_key VARCHAR NOT NULL,
                downstream_run_id VARCHAR,
                created_at VARCHAR NOT NULL,
                PRIMARY KEY (decision_id),
                FOREIGN KEY(batch_item_id) REFERENCES batch_items (item_id),
                FOREIGN KEY(observation_id) REFERENCES observations (observation_id),
                CONSTRAINT uq_w4_triage_item_rule_version UNIQUE (batch_item_id, rule_version),
                CONSTRAINT uq_w4_triage_dispatch_key UNIQUE (dispatch_key)
            )
            """
        )
        connection.execute("UPDATE alembic_version SET version_num = '0004_scheduler_lease'")
        connection.execute("PRAGMA foreign_keys = ON")

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0004_scheduler_lease"


def test_w4_migration_retries_after_index_creation_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "interrupted-w4-index.sqlite3"
    run_migrations(db_path=db_file, target="0004_scheduler_lease")
    original_create_index = Operations.create_index
    failed = {"value": False}

    def fail_on_w4_index(
        self: Operations, index_name: str, *args: object, **kwargs: object
    ) -> None:
        cast(Any, original_create_index)(self, index_name, *args, **kwargs)
        if index_name == "ix_w4_batch_items_raw_sha" and not failed["value"]:
            failed["value"] = True
            raise RuntimeError("simulated interrupted W4 index migration")

    monkeypatch.setattr(Operations, "create_index", fail_on_w4_index)
    with pytest.raises(RuntimeError, match="simulated interrupted W4 index migration"):
        run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0004_scheduler_lease"
    with sqlite3.connect(db_file) as connection:
        partial_tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if row[0] in {"batch_runs", "batch_items", "dedup_candidates"}
        }
        partial_indexes = {row[1] for row in connection.execute("PRAGMA index_list('batch_items')")}
    assert partial_tables == {"batch_runs", "batch_items"}
    assert "ix_w4_batch_items_cache_identity" in partial_indexes
    assert "ix_w4_batch_items_raw_sha" in partial_indexes

    monkeypatch.setattr(Operations, "create_index", original_create_index)
    run_migrations(db_path=db_file, target="head")
    assert get_current_revision(db_path=db_file) == "0007_source_request_budget"


def test_w5_migration_rejects_wrong_type_before_any_additive_ddl(tmp_path: Path) -> None:
    db_file = tmp_path / "malformed-w5-column.sqlite3"
    run_migrations(db_path=db_file, target="0005_batch_dedup_triage")
    with sqlite3.connect(db_file) as connection:
        connection.execute("ALTER TABLE source_cursors ADD COLUMN breaker_probe_until INTEGER")

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0005_batch_dedup_triage"
    with sqlite3.connect(db_file) as connection:
        source_columns = [row[1] for row in connection.execute("PRAGMA table_info(source_cursors)")]
        daemon = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'automation_daemon_runs'"
        ).fetchone()
    assert source_columns[-1] == "breaker_probe_until"
    assert daemon is None


def test_w5_migration_rejects_partial_daemon_before_w5_columns_are_added(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "malformed-w5-daemon.sqlite3"
    run_migrations(db_path=db_file, target="0005_batch_dedup_triage")
    with sqlite3.connect(db_file) as connection:
        connection.execute(
            "CREATE TABLE automation_daemon_runs (daemon_id VARCHAR NOT NULL PRIMARY KEY)"
        )

    with pytest.raises(RuntimeError, match="incompatible schema signature"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0005_batch_dedup_triage"
    with sqlite3.connect(db_file) as connection:
        source_columns = {row[1] for row in connection.execute("PRAGMA table_info(source_cursors)")}
        daemon_columns = [
            row[1] for row in connection.execute("PRAGMA table_info(automation_daemon_runs)")
        ]
    assert "breaker_probe_until" not in source_columns
    assert daemon_columns == ["daemon_id"]


def test_w5_migration_rejects_daemon_index_owned_by_another_table(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "malformed-w5-index-owner.sqlite3"
    run_migrations(db_path=db_file, target="0005_batch_dedup_triage")
    with sqlite3.connect(db_file) as connection:
        connection.execute("CREATE TABLE unrelated_w5_owner (value VARCHAR)")
        connection.execute("CREATE INDEX ix_daemon_runs_state ON unrelated_w5_owner (value)")

    with pytest.raises(RuntimeError, match="belongs to another table"):
        run_migrations(db_path=db_file, target="head")

    assert get_current_revision(db_path=db_file) == "0005_batch_dedup_triage"
    with sqlite3.connect(db_file) as connection:
        source_columns = {row[1] for row in connection.execute("PRAGMA table_info(source_cursors)")}
    assert "breaker_probe_until" not in source_columns
