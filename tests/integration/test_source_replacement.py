"""Synthetic-only tests crossing the public replacement interface; sockets disabled."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import event

from irh.application.scheduler import AutomationSchedulerService
from irh.application.source_replacement import replace_source
from irh.application.workspace import init_workspace
from irh.contracts.automation import (
    AutomationDaemonRun,
    AutomationSchedule,
    FetchAttempt,
    FetchResultClass,
    FetchTask,
    FetchTaskState,
    ScheduledWindow,
    SourceCursor,
    SourceDefinition,
)
from irh.contracts.retrieval import RobotsSnapshot
from irh.contracts.source_replacement import source_policy_hash
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.automation_repository import SqlAlchemyAutomationRepository
from irh.infrastructure.persistence.lock import WorkspaceBusyError, workspace_owner_lock
from irh.ports.automation import (
    AutomationConflictError,
    AutomationRepositoryBusyError,
    AutomationSchemaError,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/source_replacement/new-source.json"
NOW = "2026-10-03T00:00:00+00:00"


def new_source() -> SourceDefinition:
    return SourceDefinition.model_validate_json(FIXTURE.read_text())


def source(source_id: str) -> SourceDefinition:
    return SourceDefinition(
        source_id=source_id,
        source_type="rss",
        seed_url=f"https://{source_id}.example.com/feed",
        allowed_hosts=[f"{source_id}.example.com"],
        schedule="manual",
    )


def tables(workspace: Path) -> dict[str, list[tuple[object, ...]]]:
    with sqlite3.connect((workspace / "state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        names = db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        return {
            name: sorted(db.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)
            for (name,) in names.fetchall()
        }


def tree(workspace: Path) -> dict[str, str]:
    return {
        str(p.relative_to(workspace)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in workspace.rglob("*")
        if p.is_file()
    }


def cli(workspace: Path, *args: str) -> tuple[int, dict[str, object]]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    # This child starts from the candidate src, with no inherited source route.
    launcher = (
        "import sys,runpy,pytest_socket;"
        "pytest_socket.disable_socket();"
        f"sys.path.insert(0,{str(ROOT / 'src')!r});"
        "sys.argv=['irh']+sys.argv[1:];runpy.run_module('irh',run_name='__main__')"
    )
    command = [
        sys.executable,
        "-c",
        launcher,
        "--workspace",
        str(workspace),
        "--json",
        "source",
        "replace",
        "old",
        "--manifest",
        str(FIXTURE),
        *args,
    ]
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
    print(
        json.dumps(
            {
                "kind": "public_cli",
                "args": command[3:],
                "exit": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "PYTHONPATH": "unset",
                "socket": "disabled",
            }
        )
    )
    return result.returncode, json.loads(result.stdout)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "synthetic"
    init_workspace(ws)
    repo = SqlAlchemyAutomationRepository(ws)
    try:
        for sid in ("old", "keep"):
            repo.create_source(source(sid))
        repo.create_schedule(
            AutomationSchedule(
                schedule_id="daily",
                topic_id="fixture-topic",
                trigger_rule="0 * * * *",
            )
        )
        repo.create_window(
            ScheduledWindow(
                window_id="history-window",
                schedule_id="daily",
                scheduled_for_utc=NOW,
                idempotency_key="history-window",
                policy_version="1",
            )
        )
        repo.create_fetch_task(
            FetchTask(
                task_id="history-task",
                source_id="old",
                window_id="history-window",
                url=source("old").seed_url,
                canonical_url=source("old").seed_url,
                state=FetchTaskState.PAUSED,
            )
        )
        repo.create_fetch_attempt(
            FetchAttempt(
                attempt_id="history-failure",
                task_id="history-task",
                attempt_no=1,
                started_at=NOW,
                finished_at=NOW,
                result_class=FetchResultClass.FAILED,
            )
        )
        repo.upsert_cursor(
            SourceCursor(
                source_id="old",
                etag='"old-validator"',
                last_success_at=NOW,
                last_content_hash="a" * 64,
                consecutive_failures=3,
            )
        )
        artifact = ArtifactStore(ws).store(b"User-agent: *\nDisallow: /\n", synthetic=True)
        repo.register_artifact(artifact)
        repo.upsert_robots_snapshot(
            RobotsSnapshot(
                source_id="old",
                artifact_hash=artifact.sha256,
                fetched_at=NOW,
                allowed=False,
            )
        )
        reservation = repo.reserve_source_request("old", now=NOW)
        repo.release_source_request(reservation.reservation_id, now=NOW)
    finally:
        repo.close()
    return ws


def test_public_preview_is_readonly_and_apply_preserves_every_other_table(workspace: Path) -> None:
    before_tree, before_tables = tree(workspace), tables(workspace)
    code, preview = cli(workspace)
    assert code == 0 and preview["status"] == "preview"
    assert preview["website_readability"] == "UNVERIFIED"
    assert preview["enabled_before"] == ["keep", "old"]
    assert preview["expected_old_policy_hash"] == source_policy_hash(source("old"))
    assert preview["new_policy_hash"] == source_policy_hash(new_source())
    assert preview["enabled_after"] == ["keep", "new"]
    assert "workspace-global" in preview["impact"]
    assert preview["schedules"][0]["schedule_id"] == "daily"
    assert tree(workspace) == before_tree
    code, applied = cli(
        workspace,
        "--apply",
        "--expected-old-policy-hash",
        preview["expected_old_policy_hash"],
    )
    assert code == 0 and applied["status"] == "applied"
    assert applied["old_source_after"]["enabled"] is False
    assert applied["old_policy_hash_after"] == source_policy_hash(
        source("old").model_copy(update={"enabled": False})
    )
    after_tables = tables(workspace)
    for name in before_tables:
        if name != "source_definitions":
            assert after_tables[name] == before_tables[name], name
    repo = SqlAlchemyAutomationRepository(workspace)
    try:
        assert repo.get_source("old") == source("old").model_copy(update={"enabled": False})
        assert repo.get_source("new") == new_source()
        assert repo.get_cursor("new") is None
        assert repo.get_robots_snapshot("new") is None
        assert {s.source_id for s in repo.list_sources(enabled_only=True)} == {"keep", "new"}
    finally:
        repo.close()
    print(
        json.dumps(
            {
                "kind": "readonly_and_transaction_reconciliation",
                "preview_tree_hashes": before_tree,
                "unchanged_tables": [
                    name for name in before_tables if name != "source_definitions"
                ],
                "source_rows_before": before_tables["source_definitions"],
                "source_rows_after": after_tables["source_definitions"],
            }
        )
    )
    before_retry = tree(workspace)
    code, result = cli(
        workspace,
        "--apply",
        "--expected-old-policy-hash",
        preview["expected_old_policy_hash"],
    )
    assert code != 0 and result["status"] == "conflict"
    assert tree(workspace) == before_retry


def test_paused_old_source_and_generic_next_fixture_window(workspace: Path) -> None:
    repo = SqlAlchemyAutomationRepository(workspace)
    repo.set_source_enabled("old", enabled=False, expected_enabled=True)
    repo.close()
    before = tables(workspace)
    preview = replace_source(workspace, "old", new_source())
    assert not preview.old_source.enabled
    replace_source(
        workspace,
        "old",
        new_source(),
        apply=True,
        expected_old_policy_hash=preview.expected_old_policy_hash,
    )
    repo = SqlAlchemyAutomationRepository(workspace)
    try:
        schedule_before = repo.get_schedule("daily")
        result = AutomationSchedulerService(repo).tick(
            at="2026-10-03T01:00:00+00:00",
            schedule_id="daily",
        )[0]
        assert {t.source_id for t in result.tasks} == {"keep", "new"}
        assert repo.get_schedule("daily") == schedule_before
        assert repo.get_fetch_task("history-task").state == FetchTaskState.PAUSED
        assert repo.get_cursor("old").etag == '"old-validator"'
        print(
            json.dumps(
                {
                    "kind": "synthetic_generic_next_window_NOT_real_callback",
                    "tasks": [t.model_dump(mode="json") for t in result.tasks],
                    "schedule": schedule_before.model_dump(mode="json"),
                }
            )
        )
    finally:
        repo.close()
    after = tables(workspace)
    for name in before:
        if name not in {"source_definitions", "scheduled_windows", "fetch_tasks"}:
            assert after[name] == before[name], name
    for row in before["scheduled_windows"]:
        assert row in after["scheduled_windows"]
    for row in before["fetch_tasks"]:
        assert row in after["fetch_tasks"]


@pytest.mark.parametrize("kind", ["hash_drift", "same_id", "duplicate_id", "missing_hash"])
def test_conflicts_have_no_partial_mutation(workspace: Path, kind: str) -> None:
    preview = replace_source(workspace, "old", new_source())
    candidate, expected = new_source(), preview.expected_old_policy_hash
    if kind == "same_id":
        candidate = source("old")
    elif kind == "duplicate_id":
        candidate = source("keep")
    elif kind == "missing_hash":
        expected = None
    elif kind == "hash_drift":
        # A separate repository transaction changes policy after preview.
        repo = SqlAlchemyAutomationRepository(workspace)
        repo.set_source_enabled("old", enabled=False, expected_enabled=True)
        repo.close()
    before = tables(workspace)
    with pytest.raises((AutomationConflictError, ValueError)):
        replace_source(workspace, "old", candidate, apply=True, expected_old_policy_hash=expected)
    assert tables(workspace) == before


def test_public_apply_blocked_is_explicit(workspace: Path) -> None:
    preview = replace_source(workspace, "old", new_source())
    repo = SqlAlchemyAutomationRepository(workspace)
    repo.create_daemon_run(
        AutomationDaemonRun(
            daemon_id="active-cli",
            owner="fixture",
            started_at=NOW,
        )
    )
    repo.close()
    before = tables(workspace)
    code, output = cli(
        workspace, "--apply", "--expected-old-policy-hash", preview.expected_old_policy_hash
    )
    assert code == 20 and output["status"] == "blocked"
    assert "daemon:active-cli" in output["message"]
    assert tables(workspace) == before


@pytest.mark.parametrize(
    "kind", ["daemon", "running_window", "leased_task", "queued_task", "source_lease", "owner_lock"]
)
def test_active_state_is_blocked_and_preserved(workspace: Path, kind: str) -> None:
    preview = replace_source(workspace, "old", new_source())
    repo = SqlAlchemyAutomationRepository(workspace)
    if kind == "daemon":
        repo.create_daemon_run(
            AutomationDaemonRun(
                daemon_id="active",
                owner="fixture",
                started_at=NOW,
            )
        )
    elif kind == "source_lease":
        repo.reserve_source_request("old", now=NOW)
    elif kind in {"leased_task", "queued_task"}:
        with sqlite3.connect(workspace / "state.sqlite3") as db:
            if kind == "leased_task":
                db.execute(
                    "UPDATE fetch_tasks SET state='leased',lease_owner='fixture',"
                    "lease_until='2026-10-03T00:05:00+00:00' WHERE task_id='history-task'"
                )
            else:
                db.execute("UPDATE fetch_tasks SET state='queued' WHERE task_id='history-task'")
    elif kind == "running_window":
        with sqlite3.connect(workspace / "state.sqlite3") as db:
            db.execute(
                "UPDATE scheduled_windows SET status='running',started_at=? "
                "WHERE window_id='history-window'",
                (NOW,),
            )
    repo.close()
    before = tables(workspace)
    if kind == "owner_lock":
        with workspace_owner_lock(workspace), pytest.raises(WorkspaceBusyError):
            replace_source(
                workspace,
                "old",
                new_source(),
                apply=True,
                expected_old_policy_hash=preview.expected_old_policy_hash,
            )
    else:
        blocked = replace_source(workspace, "old", new_source())
        assert blocked.blockers
        with pytest.raises(AutomationRepositoryBusyError, match="BLOCKED"):
            replace_source(
                workspace,
                "old",
                new_source(),
                apply=True,
                expected_old_policy_hash=preview.expected_old_policy_hash,
            )
    assert tables(workspace) == before


def test_one_mid_transaction_failure_rolls_back(workspace: Path) -> None:
    preview = replace_source(workspace, "old", new_source())
    before = tree(workspace)

    def fail_after_insert(mapper: object, connection: object, target: object) -> None:
        raise RuntimeError("synthetic failure after new INSERT before old disable")

    from irh.infrastructure.persistence.models import SourceDefinitionModel

    event.listen(SourceDefinitionModel, "after_insert", fail_after_insert)
    try:
        with pytest.raises(RuntimeError, match="synthetic failure"):
            replace_source(
                workspace,
                "old",
                new_source(),
                apply=True,
                expected_old_policy_hash=preview.expected_old_policy_hash,
            )
    finally:
        event.remove(SourceDefinitionModel, "after_insert", fail_after_insert)
    after = tree(workspace)
    assert all(after[p] == h for p, h in before.items())
    assert "new" not in {r[0] for r in tables(workspace)["source_definitions"]}
    print(
        json.dumps(
            {
                "kind": "rollback_after_insert",
                "before_hashes": before,
                "after_hashes": after,
                "original_files_equal": True,
            }
        )
    )


@pytest.mark.parametrize("kind", ["missing_db", "wrong_schema", "wrong_owner"])
def test_invalid_workspace_preview_does_not_create_or_modify(workspace: Path, kind: str) -> None:
    if kind == "missing_db":
        workspace = workspace.parent / "never-created"
    elif kind == "wrong_schema":
        with sqlite3.connect(workspace / "state.sqlite3") as db:
            db.execute("UPDATE alembic_version SET version_num='invalid'")
    else:
        with sqlite3.connect(workspace / "state.sqlite3") as db:
            db.execute("UPDATE workspace_meta SET workspace_id='another-owner'")
    before = tree(workspace)
    code, output = cli(workspace)
    assert code != 0 and output["status"] == "rejected"
    assert tree(workspace) == before


def test_invalid_policy_cli_rejects_before_db(workspace: Path, tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    data = new_source().model_dump(mode="json")
    data["seed_url"] = "http://new.example.com/feed"
    bad.write_text(json.dumps(data))
    # Last manifest option wins; this invokes the actual CLI validation.
    before = tree(workspace)
    code, output = cli(workspace, "--manifest", str(bad))
    assert code != 0 and output["status"] == "rejected"
    assert tree(workspace) == before


def test_preview_does_not_silently_reconfigure_wal(workspace: Path) -> None:
    with sqlite3.connect(workspace / "state.sqlite3") as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    db.close()
    before = tree(workspace)
    with pytest.raises(AutomationSchemaError, match="BLOCKED_WAL"):
        replace_source(workspace, "old", new_source())
    assert tree(workspace) == before


def test_preview_uses_only_read_transaction_and_no_default_factory(
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from irh.infrastructure.persistence import automation_repository

    trace: list[str] = []
    original = sqlite3.connect

    def connected(*args: object, **kwargs: object) -> sqlite3.Connection:
        assert "?mode=ro" in str(args[0])
        connection = original(*args, **kwargs)
        connection.set_trace_callback(trace.append)
        return connection

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("default mutating engine factory must not run")

    monkeypatch.setattr(automation_repository, "create_sqlite_engine", forbidden)
    monkeypatch.setattr(sqlite3, "connect", connected)
    replace_source(workspace, "old", new_source())
    assert not any(
        sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER"))
        for sql in trace
    )
    assert not any("journal_mode" in sql or "synchronous" in sql for sql in trace)
    print(json.dumps({"kind": "readonly_actual_SQL_trace", "sql": trace, "URI": "mode=ro"}))
