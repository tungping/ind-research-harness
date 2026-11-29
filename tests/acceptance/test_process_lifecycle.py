"""Process concurrency, lock contention, and crash atomicity acceptance tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from irh.application.workspace import init_workspace, load_workspace_config
from irh.domain.common import ExitCode, WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
    CanonicalRevisionModel,
    CommitModel,
    CommitOutcomeModel,
    SourceSnapshotModel,
    WorkspaceMetaModel,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"


def _run_cli(
    args: list[str],
    env_override: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC_DIR)
    if env_override:
        env.update(env_override)
    cmd = [sys.executable, "-m", "irh.cli.main"] + args
    return subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(REPO_ROOT),
    )


def test_process_lock_contention(tmp_path: Path) -> None:
    """A second process attempting exclusive operations on a locked workspace exits with WORKSPACE_BUSY."""
    ws_path = tmp_path / "lock_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # Launch process A that holds the workspace lock for 4 seconds
    lock_script = f"""
import sys
sys.path.insert(0, r'{SRC_DIR}')
import time
from pathlib import Path
from irh.infrastructure.persistence.lock import workspace_lock

ws = Path(r'{ws_path}')
with workspace_lock(ws):
    print("LOCKED", flush=True)
    time.sleep(4)
"""
    env_a = os.environ.copy()
    env_a["PYTHONPATH"] = str(SRC_DIR)
    proc_a = subprocess.Popen(
        [sys.executable, "-c", lock_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env_a,
        cwd=str(REPO_ROOT),
    )

    try:
        # Wait until process A confirms lock acquired
        assert proc_a.stdout is not None
        line = proc_a.stdout.readline().strip()
        assert line == "LOCKED"

        # Now launch process B attempting an exclusive CLI operation (run create requires lock)
        res_b = _run_cli(
            [
                "--workspace",
                str(ws_path),
                "run",
                "create",
                "--question",
                "Will process B fail on lock?",
            ],
            timeout=10,
        )

        # Process B must exit with WORKSPACE_BUSY (22)
        assert res_b.returncode == ExitCode.WORKSPACE_BUSY

    finally:
        proc_a.terminate()
        proc_a.wait(timeout=5)


def test_process_kill_lock_release(tmp_path: Path) -> None:
    """When a lock-holding process is terminated by SIGKILL, kernel releases the lock and next process succeeds."""
    ws_path = tmp_path / "kill_lock_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    lock_script = f"""
import sys
sys.path.insert(0, r'{SRC_DIR}')
import time
from pathlib import Path
from irh.infrastructure.persistence.lock import workspace_lock

ws = Path(r'{ws_path}')
with workspace_lock(ws):
    print("LOCKED", flush=True)
    time.sleep(30)
"""
    env_a = os.environ.copy()
    env_a["PYTHONPATH"] = str(SRC_DIR)
    proc_a = subprocess.Popen(
        [sys.executable, "-c", lock_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env_a,
        cwd=str(REPO_ROOT),
    )

    try:
        assert proc_a.stdout is not None
        line = proc_a.stdout.readline().strip()
        assert line == "LOCKED"

        # Kill process A violently with SIGKILL
        proc_a.kill()
        proc_a.wait(timeout=5)

        # Now process B should immediately succeed in acquiring writer lock and executing write command
        res_b = _run_cli(
            [
                "--workspace",
                str(ws_path),
                "--json",
                "run",
                "create",
                "--question",
                "Write command acquiring lock after SIGKILL",
            ]
        )
        assert res_b.returncode == ExitCode.SUCCESS
        create_data = json.loads(res_b.stdout)
        assert create_data["run_id"] is not None
        assert create_data["contract_id"] is not None

    finally:
        if proc_a.poll() is None:
            proc_a.kill()


def test_crash_atomicity_before_commit(tmp_path: Path) -> None:
    """Crashing right before commit leaves database completely untainted, allowing subsequent clean run."""
    ws_path = tmp_path / "crash_ws"
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)

    # Prepare input source and manifest
    inbox_dir = ws_path / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    src_file = inbox_dir / "article.txt"
    src_text = "DRAM supply capacity expansion expected in 2027."
    src_file.write_text(src_text, encoding="utf-8")
    manifest_file = inbox_dir / "manifest.json"
    manifest_file.write_text(
        """{
            "manifest_id": "man-crash",
            "sources": [{
                "path": "article.txt",
                "source_type": "txt",
                "publisher": "TechAnalyst",
                "canonical_locator": "https://example.com/dram2027",
                "identity_key": "tech:dram:2027",
                "published_at": "2026-09-01",
                "synthetic": true
            }]
        }""",
        encoding="utf-8",
    )

    # Ingest document
    res_ingest = _run_cli(["--workspace", str(ws_path), "ingest", "--manifest", str(manifest_file)])
    assert res_ingest.returncode == ExitCode.SUCCESS

    # Create run
    res_create = _run_cli(
        [
            "--workspace",
            str(ws_path),
            "--json",
            "run",
            "create",
            "--question",
            "What is the DRAM capacity projection for 2027?",
        ]
    )
    assert res_create.returncode == ExitCode.SUCCESS
    create_data = json.loads(res_create.stdout)
    run_id = create_data["run_id"]

    # Query the ingested snapshot ID from the database
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    sf = get_session_factory(engine)
    with sf() as session:
        snap = session.query(SourceSnapshotModel).first()
        assert snap is not None
        actual_snap_id = snap.snapshot_id
        actual_source_id = snap.source_id
    engine.dispose()

    # Prepare fixture execution package
    fixture_dir = tmp_path / "crash_fixture"
    fixture_dir.mkdir(parents=True, exist_ok=True)
    import hashlib

    q_hash = hashlib.sha256(src_text.encode("utf-8")).hexdigest()
    pkg_data = {
        "contract_id": create_data["contract_id"],
        "contract_hash": "placeholder",
        "run_id": run_id,
        "executor_id": "exec-crash-test",
        "completeness": "COMPLETE",
        "requirement_manifest": {
            "REQ-FACTUAL-01": "addressed",
            "REQ-FACTUAL-02": "addressed",
        },
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_claims": [
            {
                "claim_id": "clm-crash-01",
                "title": "DRAM Projection",
                "statement": src_text,
                "confidence": "medium",
                "citations": [
                    {
                        "source_id": actual_source_id,
                        "snapshot_id": actual_snap_id,
                        "locator": "p.1",
                        "text_hash": q_hash,
                        "quote": src_text,
                    }
                ],
                "numeric_facts": [],
            }
        ],
        "proposed_theses": [
            {
                "thesis_id": "ths-crash-01",
                "title": "DRAM Growth",
                "statement": f"Thesis: {src_text}",
                "confidence": "medium",
                "falsifiers": [],
            }
        ],
        "proposed_links": [
            {
                "source_id": "ths-crash-01",
                "target_id": "clm-crash-01",
                "relation": "supports",
                "weight": "1.0",
            }
        ],
        "proposed_evidence": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 10, "cost_usd": "0", "external_calls": 0},
        "simulated": False,
        "notes": "Crash atomicity fixture",
    }
    (fixture_dir / "result.json").write_text(json.dumps(pkg_data, indent=2), encoding="utf-8")

    # Run execute with crash failpoint before_commit
    res_crash = _run_cli(
        [
            "--workspace",
            str(ws_path),
            "run",
            "execute",
            run_id,
            "--fixture",
            str(fixture_dir / "result.json"),
        ],
        env_override={"IRH_FAILPOINT": "before_commit"},
    )

    # Process terminated with exit code 99
    assert res_crash.returncode == 99
    assert "Triggered crash point: before_commit" in res_crash.stderr

    # Verify database state integrity: 0 commits, state version 0
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    sf = get_session_factory(engine)
    with sf() as session:
        cfg = load_workspace_config(ws_path)
        meta = session.get(WorkspaceMetaModel, cfg.workspace_id)
        assert meta is not None
        assert meta.state_version == 0

        commits_count = session.query(CommitModel).count()
        assert commits_count == 0
    engine.dispose()

    # Doctor check must pass
    res_doc = _run_cli(["--workspace", str(ws_path), "doctor"])
    assert res_doc.returncode == ExitCode.SUCCESS

    # Run execute without failpoint should succeed cleanly and commit to state version 1
    res_clean = _run_cli(
        [
            "--workspace",
            str(ws_path),
            "run",
            "execute",
            run_id,
            "--fixture",
            str(fixture_dir / "result.json"),
        ]
    )
    assert res_clean.returncode == ExitCode.SUCCESS

    # Verify state version is now 1
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    sf = get_session_factory(engine)
    with sf() as session:
        cfg = load_workspace_config(ws_path)
        meta = session.get(WorkspaceMetaModel, cfg.workspace_id)
        assert meta is not None
        assert meta.state_version == 1
    engine.dispose()


def test_crash_atomicity_after_commit_before_response(tmp_path: Path) -> None:
    """Crashing after commit but before response leaves commit committed, and recovery is strictly idempotent."""
    ws_path = tmp_path / "crash_after_ws"
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)

    # 1. Prepare input source and manifest
    inbox_dir = ws_path / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    src_file = inbox_dir / "article.txt"
    src_text = "NAND flash layer counts reach 400 layers in pilot lines."
    src_file.write_text(src_text, encoding="utf-8")
    manifest_file = inbox_dir / "manifest.json"
    manifest_file.write_text(
        """{
            "manifest_id": "man-crash-after",
            "sources": [{
                "path": "article.txt",
                "source_type": "txt",
                "publisher": "FlashAnalyst",
                "canonical_locator": "https://example.com/nand400",
                "identity_key": "tech:nand:400",
                "published_at": "2026-09-01",
                "synthetic": true
            }]
        }""",
        encoding="utf-8",
    )

    res_ingest = _run_cli(["--workspace", str(ws_path), "ingest", "--manifest", str(manifest_file)])
    assert res_ingest.returncode == ExitCode.SUCCESS

    # 2. Create run
    res_create = _run_cli(
        [
            "--workspace",
            str(ws_path),
            "--json",
            "run",
            "create",
            "--question",
            "What is the NAND layer count in pilot lines?",
        ]
    )
    assert res_create.returncode == ExitCode.SUCCESS
    create_data = json.loads(res_create.stdout)
    run_id = create_data["run_id"]

    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    sf = get_session_factory(engine)
    with sf() as session:
        snap = session.query(SourceSnapshotModel).first()
        assert snap is not None
        actual_snap_id = snap.snapshot_id
        actual_source_id = snap.source_id
    engine.dispose()

    # 3. Prepare fixture execution package
    fixture_dir = tmp_path / "crash_after_fixture"
    fixture_dir.mkdir(parents=True, exist_ok=True)
    import hashlib

    q_hash = hashlib.sha256(src_text.encode("utf-8")).hexdigest()
    pkg_data = {
        "contract_id": create_data["contract_id"],
        "contract_hash": "placeholder",
        "run_id": run_id,
        "executor_id": "exec-crash-after-test",
        "completeness": "COMPLETE",
        "requirement_manifest": {
            "REQ-FACTUAL-01": "addressed",
            "REQ-FACTUAL-02": "addressed",
        },
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_claims": [
            {
                "claim_id": "clm-nand-01",
                "title": "NAND Layer Count",
                "statement": src_text,
                "confidence": "medium",
                "citations": [
                    {
                        "source_id": actual_source_id,
                        "snapshot_id": actual_snap_id,
                        "locator": "p.1",
                        "text_hash": q_hash,
                        "quote": src_text,
                    }
                ],
                "numeric_facts": [],
            }
        ],
        "proposed_theses": [
            {
                "thesis_id": "ths-nand-01",
                "title": "NAND Scaling",
                "statement": f"Thesis: {src_text}",
                "confidence": "medium",
                "falsifiers": [],
            }
        ],
        "proposed_links": [
            {
                "source_id": "ths-nand-01",
                "target_id": "clm-nand-01",
                "relation": "supports",
                "weight": "1.0",
            }
        ],
        "proposed_evidence": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 10, "cost_usd": "0", "external_calls": 0},
        "simulated": False,
        "notes": "Crash after commit fixture",
    }
    fixture_file = fixture_dir / "result.json"
    fixture_file.write_text(json.dumps(pkg_data, indent=2), encoding="utf-8")

    # 4. Run execute with failpoint after_commit_before_response
    res_crash = _run_cli(
        [
            "--workspace",
            str(ws_path),
            "run",
            "execute",
            run_id,
            "--fixture",
            str(fixture_file),
        ],
        env_override={"IRH_FAILPOINT": "after_commit_before_response"},
    )

    # Process terminated with exit code 99
    assert res_crash.returncode == 99
    assert "Triggered crash point: after_commit_before_response" in res_crash.stderr

    # 5. Verify database state right after crash: exactly 1 commit and outcome, version 1
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    sf = get_session_factory(engine)
    with sf() as session:
        cfg = load_workspace_config(ws_path)
        meta = session.get(WorkspaceMetaModel, cfg.workspace_id)
        assert meta is not None
        assert meta.state_version == 1

        commits = session.query(CommitModel).all()
        assert len(commits) == 1
        committed_id = commits[0].commit_id

        outcomes = session.query(CommitOutcomeModel).all()
        assert len(outcomes) == 1
        assert outcomes[0].disposition == "committed"
        assert outcomes[0].commit_id == committed_id

        revisions_count = session.query(CanonicalRevisionModel).count()
        assert revisions_count >= 2
    engine.dispose()

    # 6. Doctor check must pass
    res_doc = _run_cli(["--workspace", str(ws_path), "doctor"])
    assert res_doc.returncode == ExitCode.SUCCESS

    # 7. Recovery: New CLI process re-runs execute on the same run_id / contract
    res_recovery = _run_cli(
        [
            "--workspace",
            str(ws_path),
            "--json",
            "run",
            "execute",
            run_id,
            "--fixture",
            str(fixture_file),
        ]
    )
    assert res_recovery.returncode == ExitCode.SUCCESS, f"Recovery failed: {res_recovery.stderr}"
    recov_data = json.loads(res_recovery.stdout)
    assert recov_data["lifecycle"] == "FINISHED"
    assert recov_data["resolution"] == "COMMITTED"
    assert recov_data["checkpoint_version"] == 1

    # 8. Verify database invariants: NO duplicate commit, NO duplicate outcome, state version unchanged
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    sf = get_session_factory(engine)
    with sf() as session:
        cfg = load_workspace_config(ws_path)
        meta = session.get(WorkspaceMetaModel, cfg.workspace_id)
        assert meta is not None
        assert meta.state_version == 1, (
            f"State version advanced to {meta.state_version} on idempotent replay!"
        )

        commits_after = session.query(CommitModel).all()
        assert len(commits_after) == 1, (
            f"Duplicate commit created! Found {len(commits_after)} commits."
        )
        assert commits_after[0].commit_id == committed_id

        outcomes_after = session.query(CommitOutcomeModel).all()
        assert len(outcomes_after) == 1, (
            f"Duplicate outcome created! Found {len(outcomes_after)} outcomes."
        )

        revisions_after = session.query(CanonicalRevisionModel).count()
        assert revisions_after == revisions_count, "Duplicate revisions created on replay!"
    engine.dispose()
