"""End-to-end multi-process CLI pipeline acceptance test."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from irh.domain.common import ExitCode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import (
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
    timeout: float = 20.0,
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


def test_full_cli_lifecycle_pipeline(tmp_path: Path) -> None:
    """Exercise complete multi-process CLI workflow from init to ingest, execute, report, cycle 2 retraction, backup, and restore."""
    ws_path = tmp_path / "pipeline_ws"
    backup_path = tmp_path / "backup_dir"
    restored_path = tmp_path / "restored_ws"

    # 1. init
    res_init = _run_cli(
        ["init", str(ws_path), "--mode", "fixture", "--topic", "semiconductors-chips-memory"]
    )
    assert res_init.returncode == ExitCode.SUCCESS, f"init failed: {res_init.stderr}"

    # 2. doctor
    res_doc = _run_cli(["--workspace", str(ws_path), "--json", "doctor"])
    assert res_doc.returncode == ExitCode.SUCCESS
    doc_data = json.loads(res_doc.stdout)
    assert doc_data["status"] == "ok"
    assert doc_data["checks"]["workspace"]["valid"] is True
    assert doc_data["checks"]["workspace"]["config"]["state_version"] == 0
    assert doc_data["checks"]["sqlite"]["foreign_keys"] is True

    # 3. ingest
    inbox_dir = ws_path / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    article_file = inbox_dir / "hbm4_capacity.txt"
    article_text = "HBM4 tape-out completed with volume packaging scheduled for Q3 2026."
    article_file.write_text(article_text, encoding="utf-8")
    manifest_file = inbox_dir / "manifest.json"
    manifest_file.write_text(
        json.dumps(
            {
                "manifest_id": "man-pipe-01",
                "sources": [
                    {
                        "path": "hbm4_capacity.txt",
                        "source_type": "txt",
                        "publisher": "SemiconductorWire",
                        "canonical_locator": "https://example.com/hbm4-2026",
                        "identity_key": "tech:hbm4:2026",
                        "published_at": "2026-09-01",
                        "synthetic": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    res_ingest = _run_cli(
        ["--workspace", str(ws_path), "--json", "ingest", "--manifest", str(manifest_file)]
    )
    assert res_ingest.returncode == ExitCode.SUCCESS

    # Query snapshot details for deterministic fixture creation
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    sf = get_session_factory(engine)
    with sf() as session:
        snap = session.query(SourceSnapshotModel).first()
        assert snap is not None
        actual_snap_id = snap.snapshot_id
        actual_source_id = snap.source_id
    engine.dispose()

    # 4. run create
    res_create = _run_cli(
        [
            "--workspace",
            str(ws_path),
            "--json",
            "run",
            "create",
            "--question",
            "When will HBM4 volume packaging occur?",
        ]
    )
    assert res_create.returncode == ExitCode.SUCCESS
    create_data = json.loads(res_create.stdout)
    run_id = create_data["run_id"]
    contract_id = create_data["contract_id"]

    # 5. prepare fixture and run execute
    import hashlib

    q_hash = hashlib.sha256(article_text.encode("utf-8")).hexdigest()
    pkg_data = {
        "contract_id": contract_id,
        "contract_hash": "placeholder",
        "run_id": run_id,
        "executor_id": "exec-pipe-01",
        "completeness": "COMPLETE",
        "requirement_manifest": {
            "REQ-FACTUAL-01": "addressed",
            "REQ-FACTUAL-02": "addressed",
        },
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_claims": [
            {
                "claim_id": "clm-hbm4-01",
                "title": "HBM4 Volume Packaging",
                "statement": article_text,
                "confidence": "medium",
                "citations": [
                    {
                        "source_id": actual_source_id,
                        "snapshot_id": actual_snap_id,
                        "locator": "p.1",
                        "text_hash": q_hash,
                        "quote": article_text,
                    }
                ],
                "numeric_facts": [],
            }
        ],
        "proposed_theses": [
            {
                "thesis_id": "ths-hbm4-01",
                "title": "HBM4 Production Timeline",
                "statement": f"Thesis: {article_text}",
                "confidence": "medium",
                "falsifiers": [],
            }
        ],
        "proposed_links": [
            {
                "source_id": "ths-hbm4-01",
                "target_id": "clm-hbm4-01",
                "relation": "supports",
                "weight": "1.0",
            }
        ],
        "proposed_evidence": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 20, "cost_usd": "0", "external_calls": 0},
        "simulated": False,
        "notes": "Pipeline test fixture",
    }
    fixture_file = tmp_path / "pipe_result.json"
    fixture_file.write_text(json.dumps(pkg_data, indent=2), encoding="utf-8")

    res_exec = _run_cli(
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
    assert res_exec.returncode == ExitCode.SUCCESS, f"execute failed: {res_exec.stderr}"
    exec_data = json.loads(res_exec.stdout)
    assert exec_data["lifecycle"] == "FINISHED"
    assert exec_data["resolution"] == "COMMITTED"
    assert exec_data["checkpoint_version"] == 1

    # 6. run status
    res_status = _run_cli(["--workspace", str(ws_path), "--json", "run", "status", run_id])
    assert res_status.returncode == ExitCode.SUCCESS
    status_data = json.loads(res_status.stdout)
    assert status_data["lifecycle"] == "FINISHED"
    assert len(status_data["records"]) >= 2

    # 7. state show (process A)
    res_state = _run_cli(["--workspace", str(ws_path), "--json", "state", "show"])
    assert res_state.returncode == ExitCode.SUCCESS
    state_data = json.loads(res_state.stdout)
    assert isinstance(state_data, list)
    assert len(state_data) >= 1
    assert any(obj["kind"] == "claim" and obj["object_id"] == "clm-hbm4-01" for obj in state_data)

    # 8. report build (process B)
    res_rep = _run_cli(
        [
            "--workspace",
            str(ws_path),
            "--json",
            "report",
            "build",
            "--window",
            "2026-09-01/2026-09-05",
            "--topic",
            "semiconductors-chips-memory",
        ]
    )
    assert res_rep.returncode == ExitCode.SUCCESS, f"report build failed: {res_rep.stderr}"
    rep_data = json.loads(res_rep.stdout)
    build_id = rep_data["build_id"]
    report_artifact_path = Path(rep_data["artifact_path"])
    assert report_artifact_path.is_file(), f"Report file {report_artifact_path} was not created"

    # 9. report view (process C)
    res_view = _run_cli(["--workspace", str(ws_path), "--json", "report", "view", build_id])
    assert res_view.returncode == ExitCode.SUCCESS, f"report view failed: {res_view.stderr}"
    view_data = json.loads(res_view.stdout)
    assert "HBM4" in view_data["content"]
    assert view_data["has_corrections"] is False

    # 10. Process exit & clean persistence check (process D)
    res_doc_p4 = _run_cli(["--workspace", str(ws_path), "--json", "doctor"])
    assert res_doc_p4.returncode == ExitCode.SUCCESS
    doc_p4 = json.loads(res_doc_p4.stdout)
    assert doc_p4["checks"]["workspace"]["config"]["state_version"] == 1

    # 11. Next Cycle (Cycle 2): Retraction executed from independent process E
    res_retract = _run_cli(
        [
            "--workspace",
            str(ws_path),
            "--json",
            "state",
            "retract",
            "clm-hbm4-01",
            "--reason",
            "Supplier canceled HBM4 volume packaging schedule",
        ]
    )
    assert res_retract.returncode == ExitCode.SUCCESS, f"state retract failed: {res_retract.stderr}"
    retract_data = json.loads(res_retract.stdout)
    assert retract_data["disposition"] == "committed"
    assert retract_data["resulting_state_version"] == 2

    # Verify database state after Cycle 2
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    sf = get_session_factory(engine)
    with sf() as session:
        meta = session.get(
            WorkspaceMetaModel, doc_data["checks"]["workspace"]["config"]["workspace_id"]
        )
        assert meta is not None
        assert meta.state_version == 2

        commits_count = session.query(CommitModel).count()
        assert commits_count == 2

        outcomes_count = session.query(CommitOutcomeModel).count()
        assert outcomes_count == 2
    engine.dispose()

    # 12. View historical report again (process F) - must dynamically show correction notice!
    res_view_corrected = _run_cli(
        ["--workspace", str(ws_path), "--json", "report", "view", build_id]
    )
    assert res_view_corrected.returncode == ExitCode.SUCCESS
    view_corr_data = json.loads(res_view_corrected.stdout)
    assert view_corr_data["has_corrections"] is True
    assert view_corr_data["correction_notice"] is not None
    assert "clm-hbm4-01" in str(view_corr_data["correction_notice"])
    assert "Supplier canceled HBM4" in str(view_corr_data["correction_notice"])

    # 13. backup (process G)
    res_backup = _run_cli(
        ["--workspace", str(ws_path), "--json", "backup", "--out", str(backup_path)]
    )
    assert res_backup.returncode == ExitCode.SUCCESS
    backup_manifest = json.loads(res_backup.stdout)
    assert backup_manifest["workspace_id"] is not None
    assert (backup_path / "state.sqlite3").is_file()

    # 14. restore (process H)
    res_restore = _run_cli(
        ["--workspace", str(restored_path), "restore", "--from", str(backup_path)]
    )
    assert res_restore.returncode == ExitCode.SUCCESS

    # 15. verify restored workspace (process I)
    res_rest_doc = _run_cli(["--workspace", str(restored_path), "--json", "doctor"])
    assert res_rest_doc.returncode == ExitCode.SUCCESS
    rest_doc_data = json.loads(res_rest_doc.stdout)
    assert rest_doc_data["status"] == "ok"
    assert rest_doc_data["checks"]["workspace"]["valid"] is True
    assert rest_doc_data["checks"]["workspace"]["config"]["state_version"] == 2
    assert rest_doc_data["checks"]["sqlite"]["foreign_keys"] is True

    # Check restored report view still provides dynamic correction notice
    res_rest_view = _run_cli(
        ["--workspace", str(restored_path), "--json", "report", "view", build_id]
    )
    assert res_rest_view.returncode == ExitCode.SUCCESS
    rest_view_data = json.loads(res_rest_view.stdout)
    assert rest_view_data["has_corrections"] is True
    assert "clm-hbm4-01" in str(rest_view_data["correction_notice"])
