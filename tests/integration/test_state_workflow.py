"""Synthetic public two-stage confirmation; no provider or real workspace."""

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

from irh.application import state_workflow
from irh.application.review import build_blind_review_task, build_compare_review_task
from irh.application.runner import ControlledRunner
from irh.application.saved_content_ingest import ingest_saved_content
from irh.application.workspace import init_workspace
from irh.contracts.result import ResultPackage
from irh.contracts.review import ReviewPhase, ReviewResult, ReviewResultItem, ReviewVerdict
from irh.domain.common import WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.infrastructure.persistence.lock import workspace_lock, workspace_owner_lock
from irh.ports.clock import SimulatedClock

ROOT = Path(__file__).resolve().parents[2]
QUOTE = "FixtureCo plans to expand memory capacity."


def tree(path):
    return {
        str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(path.rglob("*"))
        if p.is_file()
    }


def tables(workspace):
    with sqlite3.connect((workspace / "state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        names = [
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ]
        return {
            name: sorted(db.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)
            for name in names
        }


def cli(workspace, *args, failpoint=None):
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env.pop("IRH_FAILPOINT", None)
    if failpoint:
        env["IRH_FAILPOINT"] = failpoint
    launcher = (
        "import sys,runpy;import pytest_socket;pytest_socket.disable_socket();"
        f"sys.path.insert(0,{str(ROOT / 'src')!r});runpy.run_module('irh',run_name='__main__')"
    )
    command = [sys.executable, "-c", launcher, "-w", str(workspace), "--json", "state", *args]
    result = subprocess.run(command, env=env, cwd=ROOT, capture_output=True, text=True, timeout=30)
    print(
        "STATE_PUBLIC "
        + json.dumps(
            {
                "command": command,
                "exit": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }
        )
    )
    return result, json.loads(result.stdout) if result.stdout else None


@pytest.fixture
def saved(tmp_path):
    workspace = tmp_path / "workspace"
    clock = SimulatedClock("2030-01-01T00:00:00+00:00")
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE, clock=clock)
    raw = f"<html><article><h1>Synthetic report</h1><p>{QUOTE}</p></article></html>".encode()
    article = tmp_path / "article.html"
    article.write_bytes(raw)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "irh.saved-content-ingestion.v1",
                "manifest_id": "state-fixture",
                "documents": [
                    {
                        "document_id": "synthetic-article",
                        "path": "article.html",
                        "identity_key": "fixture:state",
                        "publisher": "FixtureCo",
                        "url": "https://example.invalid/state",
                        "content_type": "text/html",
                        "document_role": "article",
                        "captured_at": "2026-10-03T00:00:00Z",
                        "expected_raw_sha256": hashlib.sha256(raw).hexdigest(),
                        "synthetic": True,
                    }
                ],
            }
        )
    )
    item = ingest_saved_content(workspace, manifest)["items"][0]
    body = ArtifactStore(workspace).retrieve(item["body_hash"]).decode()
    runner = ControlledRunner(workspace, clock=clock)
    run_id, contract = runner.create_run(
        "What does FixtureCo plan?",
        run_id="state-run",
        permitted_source_ids=[item["source_id"]],
        permitted_artifact_hashes=[item["body_hash"]],
    )
    citation = {
        "source_id": item["source_id"],
        "snapshot_id": item["snapshot_id"],
        "locator": "article",
        "text_hash": item["body_hash"],
        "quote": QUOTE,
    }
    package = ResultPackage.model_validate(
        {
            "contract_id": contract.contract_id,
            "contract_hash": contract.compute_hash(),
            "run_id": run_id,
            "executor_id": "fixture",
            "completeness": "COMPLETE",
            "simulated": True,
            "requirement_manifest": dict.fromkeys(contract.requirement_ids, "MET"),
            "proposed_claims": [
                {
                    "claim_id": "claim-new",
                    "title": "Capacity",
                    "statement": QUOTE,
                    "claim_type": "source_statement",
                    "confidence": "medium",
                    "citations": [citation],
                }
            ],
            "proposed_evidence": [
                {
                    "evidence_id": "evidence-new",
                    "claim_id": "claim-new",
                    "snapshot_id": item["snapshot_id"],
                    "locator": "article",
                    "quote": QUOTE,
                    "quote_hash": hashlib.sha256(QUOTE.encode()).hexdigest(),
                }
            ],
            "proposed_theses": [
                {
                    "thesis_id": "thesis-new",
                    "title": "Hypothesis",
                    "statement": "Expansion may affect supply.",
                    "confidence": "low",
                    "falsifiers": ["No expansion occurs."],
                }
            ],
            "proposed_links": [
                {"source_id": "claim-new", "target_id": "evidence-new", "relation": "supports"},
                {"source_id": "thesis-new", "target_id": "claim-new", "relation": "depends_on"},
            ],
            "cited_sources": [citation],
            "identified_gaps": ["Publication date UNKNOWN"],
        }
    )
    runner.execute_run(run_id, result_package=package, stop_at_review=True)
    runner.close()
    blind_task = build_blind_review_task(workspace, contract, clock=clock)
    blind = ReviewResult(
        result_id="blind",
        task_id=blind_task.task_id,
        task_hash=blind_task.compute_hash(),
        reviewer_id="fixture-reviewer",
        phase=ReviewPhase.BLIND,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id=req,
                verdict=ReviewVerdict.APPROVE,
                rule_id="FIXTURE-SEMANTIC",
                reason="Explicit synthetic protocol fixture, not an actual independent provider judgment.",
                citations=[QUOTE],
            )
            for req in contract.requirement_ids
        ],
        simulated=True,
        created_at=clock.now_iso(),
    )
    compare_task = build_compare_review_task(
        workspace, contract, package, blind.compute_hash(), clock=clock
    )
    review = ReviewResult(
        result_id="compare",
        task_id=compare_task.task_id,
        task_hash=compare_task.compute_hash(),
        reviewer_id="fixture-reviewer",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id="claim-new",
                verdict=ReviewVerdict.APPROVE,
                rule_id="FIXTURE-SEMANTIC",
                reason="Explicit synthetic review fixture only.",
                citations=[QUOTE],
            )
        ],
        simulated=True,
        created_at=clock.now_iso(),
    )
    for directory in ("review_results", "review_materials"):
        (workspace / directory).mkdir(exist_ok=True)
    materials = {
        item["source_id"]: {
            "snapshot_id": item["snapshot_id"],
            "artifact_hash": item["body_hash"],
            "text": body,
        }
    }
    for result in (blind, review):
        (workspace / "review_results" / f"{result.result_id}.json").write_text(
            result.canonical_json()
        )
        (workspace / "review_materials" / f"{result.result_id}.json").write_text(
            json.dumps(materials)
        )
    return workspace, run_id, contract, package, review


def prepare(saved):
    workspace, run_id, *_ = saved
    preview = state_workflow.propose_state(workspace, run_id)
    return state_workflow.propose_state(
        workspace, run_id, apply=True, expected_preview_hash=preview["preview_hash"]
    )


def commit(workspace, prepared):
    return state_workflow.commit_state(
        workspace,
        prepared["proposal_id"],
        apply=True,
        expected_diff_hash=prepared["diff_hash"],
        expected_base_version=prepared["diff"]["base_state_version"],
    )


def test_public_roundtrip_preserves_canonical_until_final_confirmation(saved):
    workspace, run_id, *_ = saved
    before_tree, before = tree(workspace), tables(workspace)
    command, preview = cli(workspace, "propose", run_id)
    assert command.returncode == 0, command.stdout
    assert tree(workspace) == before_tree and tables(workspace) == before
    assert preview["can_apply"] and preview["unresolved"]["gaps"] == ["Publication date UNKNOWN"]
    command, prepared = cli(
        workspace, "propose", run_id, "--apply", "--expected-preview-hash", preview["preview_hash"]
    )
    assert command.returncode == 0, command.stdout
    assert prepared["status"] == "prepared"
    after_prepare = tables(workspace)
    changed = {name for name in before if before[name] != after_prepare[name]}
    assert changed == {"runs", "run_records", "proposals"}
    assert after_prepare["canonical_revisions"] == before["canonical_revisions"]
    first = tree(workspace)
    command, view = cli(workspace, "commit", prepared["proposal_id"])
    assert command.returncode == 0 and tree(workspace) == first
    command, applied = cli(
        workspace,
        "commit",
        prepared["proposal_id"],
        "--apply",
        "--expected-diff-hash",
        view["diff_hash"],
        "--expected-base-version",
        "0",
    )
    assert command.returncode == 0, command.stdout
    assert applied["outcome"]["disposition"] == "committed"
    final = tables(workspace)
    assert len(final["commits"]) == 1 and len(final["canonical_revisions"]) == 3
    assert {(row[0], row[2]) for row in final["canonical_links"]} == {
        ("claim-new", "evidence-new"),
        ("thesis-new", "claim-new"),
    }
    command, repeated = cli(
        workspace,
        "commit",
        prepared["proposal_id"],
        "--apply",
        "--expected-diff-hash",
        view["diff_hash"],
        "--expected-base-version",
        "0",
    )
    assert command.returncode == 0 and repeated["outcome"] == applied["outcome"]
    assert tables(workspace) == final
    print(
        "STATE_RECONCILIATION "
        + json.dumps(
            {
                "before": before,
                "after_prepare": after_prepare,
                "after_commit": final,
                "changed_prepare_tables": sorted(changed),
            }
        )
    )


@pytest.mark.parametrize("kind", ["package", "contract", "review", "policy", "version"])
def test_proposal_preview_guards_drift(saved, kind):
    workspace, run_id, *_ = saved
    preview = state_workflow.propose_state(workspace, run_id)
    if kind == "review":
        path = workspace / "review_results/compare.json"
        payload = json.loads(path.read_text())
        payload["identified_gaps"] = ["changed"]
        path.write_text(json.dumps(payload))
    else:
        with sqlite3.connect(workspace / "state.sqlite3") as db:
            if kind in {"package", "contract"}:
                record_kind = "executor_result" if kind == "package" else "research_contract"
                payload = json.loads(
                    db.execute(
                        "SELECT payload_json FROM run_records WHERE record_kind=?", (record_kind,)
                    ).fetchone()[0]
                )
                payload["notes" if kind == "package" else "purpose"] = "changed"
                db.execute(
                    "UPDATE run_records SET payload_json=? WHERE record_kind=?",
                    (json.dumps(payload), record_kind),
                )
            elif kind == "policy":
                db.execute("UPDATE policy_versions SET payload_json='{}'")
            else:
                db.execute("UPDATE workspace_meta SET state_version=1")
    before = tables(workspace)
    with pytest.raises(ValueError):
        state_workflow.propose_state(
            workspace, run_id, apply=True, expected_preview_hash=preview["preview_hash"]
        )
    assert tables(workspace) == before


@pytest.mark.parametrize(
    "kind",
    [
        "missing_review",
        "REJECT",
        "REVISE",
        "NEEDS_REVIEW",
        "wrong_phase",
        "wrong_task",
        "wrong_material",
        "wrong_quote",
        "missing_target",
        "reverse_link",
        "PARTIAL",
        "OFFLINE",
    ],
)
def test_strict_rejections_do_not_write(saved, kind):
    workspace, run_id, *_ = saved
    if kind == "missing_review":
        (workspace / "review_results/compare.json").unlink()
    elif kind in {"REJECT", "REVISE", "NEEDS_REVIEW", "wrong_phase", "wrong_task"}:
        path = workspace / "review_results/compare.json"
        data = json.loads(path.read_text())
        if kind == "wrong_phase":
            data["phase"] = "BLIND"
        elif kind == "wrong_task":
            data["task_hash"] = "0" * 64
        else:
            data["verdict"] = kind
            data["items"][0]["verdict"] = kind
        path.write_text(json.dumps(data))
    elif kind == "wrong_material":
        path = workspace / "review_materials/compare.json"
        data = json.loads(path.read_text())
        next(iter(data.values()))["text"] = "wrong"
        path.write_text(json.dumps(data))
    elif kind == "OFFLINE":
        path = workspace / "workspace.toml"
        path.write_text(path.read_text().replace('mode = "fixture"', 'mode = "offline"'))
        with sqlite3.connect(workspace / "state.sqlite3") as db:
            db.execute("UPDATE workspace_meta SET mode='offline'")
    else:
        with sqlite3.connect(workspace / "state.sqlite3") as db:
            data = json.loads(
                db.execute(
                    "SELECT payload_json FROM run_records WHERE record_kind='executor_result'"
                ).fetchone()[0]
            )
            if kind == "wrong_quote":
                data["proposed_evidence"][0]["quote_hash"] = "0" * 64
            elif kind == "missing_target":
                data["proposed_links"][1]["target_id"] = "nonexistent"
            elif kind == "reverse_link":
                data["proposed_links"][0].update(source_id="evidence-new", target_id="claim-new")
            else:
                data["completeness"] = "PARTIAL"
            package = ResultPackage.model_validate(data)
            db.execute(
                "UPDATE run_records SET payload_json=?,input_digest=? WHERE record_kind='executor_result'",
                (package.canonical_json(), package.compute_hash()),
            )
    before = tree(workspace)
    print(
        "STATE_REJECTION_INPUT "
        + json.dumps(
            {
                "case": kind,
                "tree": before,
                "tables": tables(workspace),
                "review_files": {
                    str(path.relative_to(workspace)): path.read_text()
                    for directory in ("review_tasks", "review_results", "review_materials")
                    for path in sorted((workspace / directory).glob("*.json"))
                },
            }
        )
    )
    result, _ = cli(workspace, "propose", run_id)
    assert result.returncode == 20, result.stdout
    assert tree(workspace) == before
    print(
        "STATE_REJECTION_OUTPUT "
        + json.dumps({"case": kind, "tree": tree(workspace), "tables": tables(workspace)})
    )


@pytest.mark.parametrize("lock", [workspace_lock, workspace_owner_lock])
def test_both_locks_block_apply_not_preview(saved, lock):
    workspace, run_id, *_ = saved
    preview = state_workflow.propose_state(workspace, run_id)
    with lock(workspace):
        first = tree(workspace)
        preview2 = state_workflow.propose_state(workspace, run_id)
        assert preview2["preview_hash"] == preview["preview_hash"] and tree(workspace) == first
        result, output = cli(
            workspace,
            "propose",
            run_id,
            "--apply",
            "--expected-preview-hash",
            preview["preview_hash"],
        )
        assert result.returncode == 20 and output["status"] == "blocked"


@pytest.mark.parametrize(
    "failpoint", ["state_proposal_before_commit", "before_commit", "after_commit_before_response"]
)
def test_real_subprocess_crash_and_durable_recovery(saved, failpoint):
    workspace, run_id, *_ = saved
    if failpoint == "state_proposal_before_commit":
        preview = state_workflow.propose_state(workspace, run_id)
        before = tables(workspace)
        result, _ = cli(
            workspace,
            "propose",
            run_id,
            "--apply",
            "--expected-preview-hash",
            preview["preview_hash"],
            failpoint=failpoint,
        )
        assert result.returncode == 99 and tables(workspace) == before
        return
    prepared = prepare(saved)
    before = tables(workspace)
    args = (
        "commit",
        prepared["proposal_id"],
        "--apply",
        "--expected-diff-hash",
        prepared["diff_hash"],
        "--expected-base-version",
        "0",
    )
    result, _ = cli(workspace, *args, failpoint=failpoint)
    assert result.returncode == 99
    after = tables(workspace)
    if failpoint == "before_commit":
        assert after == before
    else:
        assert len(after["commits"]) == 1 and len(after["commit_outcomes"]) == 1
        assert after["runs"] == before["runs"]
    result, recovered = cli(workspace, *args)
    assert result.returncode == 0, result.stdout
    assert recovered["outcome"]["disposition"] == "committed"
    final = tables(workspace)
    assert len(final["commits"]) == 1
    print(
        "STATE_RECOVERY "
        + json.dumps(
            {
                "failpoint": failpoint,
                "before": before,
                "after_crash": after,
                "after_recovery": final,
            }
        )
    )


def test_wal_preview_rejected_before_sidecars(saved):
    workspace, run_id, *_ = saved
    with sqlite3.connect(workspace / "state.sqlite3") as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = tree(workspace)
    result, output = cli(workspace, "propose", run_id)
    assert result.returncode == 20 and "BLOCKED_WAL" in output["message"]
    assert tree(workspace) == before


def test_unknown_workspace_and_ids_never_initialize(saved, tmp_path):
    workspace, *_ = saved
    for target, action, identifier in [
        (tmp_path / "missing", "propose", "none"),
        (workspace, "propose", "unknown"),
        (workspace, "commit", "unknown"),
    ]:
        before = tree(target)
        result, _ = cli(target, action, identifier)
        assert result.returncode == 20 and tree(target) == before


def test_preview_sql_trace_is_readonly(saved, monkeypatch):
    workspace, run_id, *_ = saved
    statements = []
    create = state_workflow.create_engine

    def observed(*args, **kwargs):
        engine = create(*args, **kwargs)
        event.listen(
            engine,
            "before_cursor_execute",
            lambda conn, cursor, statement, params, context, many: statements.append(statement),
        )
        return engine

    monkeypatch.setattr(state_workflow, "create_engine", observed)
    before = tree(workspace)
    state_workflow.propose_state(workspace, run_id)
    assert tree(workspace) == before
    assert not any(
        s.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER"}
        for s in statements
    )
    assert not any("journal_mode" in s.lower() or "synchronous" in s.lower() for s in statements)
    print("STATE_SQL_TRACE " + json.dumps(statements))


def test_no_change_keeps_unknown_and_does_not_advance_version(saved):
    workspace, run_id, contract, package, review = saved
    package.proposed_claims, package.proposed_evidence = [], []
    package.proposed_theses, package.proposed_links = [], []
    with sqlite3.connect(workspace / "state.sqlite3") as db:
        db.execute(
            "UPDATE run_records SET payload_json=?,input_digest=? WHERE record_kind='executor_result'",
            (package.canonical_json(), package.compute_hash()),
        )
    old_task = json.loads((workspace / "review_tasks" / f"{review.task_id}.json").read_text())
    task = build_compare_review_task(
        workspace,
        contract,
        package,
        old_task["blind_review_hash"],
        clock=SimulatedClock("2030-01-01T00:00:00Z"),
    )
    review.task_id, review.task_hash = task.task_id, task.compute_hash()
    review.items[0].target_id = contract.requirement_ids[0]
    (workspace / "review_results/compare.json").write_text(review.canonical_json())
    prepared = prepare(saved)
    before = tables(workspace)
    applied = commit(workspace, prepared)
    assert applied["outcome"]["disposition"] == "no_change"
    assert applied["unresolved"]["gaps"] == ["Publication date UNKNOWN"]
    after = tables(workspace)
    assert after["workspace_meta"] == before["workspace_meta"]
    assert after["canonical_revisions"] == before["canonical_revisions"] == []
    assert after["commits"] == before["commits"] == []
    assert commit(workspace, prepared)["outcome"] == applied["outcome"]
    assert tables(workspace) == after


def test_propose_apply_idempotent_and_terminal_runs_do_not_reopen(saved):
    workspace, run_id, *_ = saved
    preview = state_workflow.propose_state(workspace, run_id)
    prepared = prepare(saved)
    before = tables(workspace)
    again = state_workflow.propose_state(
        workspace, run_id, apply=True, expected_preview_hash=preview["preview_hash"]
    )
    assert again["proposal_id"] == prepared["proposal_id"]
    assert tables(workspace) == before
    commit(workspace, prepared)
    before = tables(workspace)
    again = state_workflow.propose_state(workspace, run_id)
    assert again["outcome"]["disposition"] == "committed"
    assert tables(workspace) == before


@pytest.mark.parametrize("field", ["diff", "binding", "qa", "policy", "version"])
def test_saved_commit_binding_drift_rejected(saved, field):
    workspace, *_ = saved
    prepared = prepare(saved)
    with sqlite3.connect(workspace / "state.sqlite3") as db:
        if field == "diff":
            payload = json.loads(db.execute("SELECT payload_json FROM proposals").fetchone()[0])
            payload["reason"] = "modified"
            db.execute("UPDATE proposals SET payload_json=?", (json.dumps(payload),))
        elif field in {"binding", "qa"}:
            kind = "controlled_state_binding" if field == "binding" else "qa_report"
            db.execute(
                "UPDATE run_records SET input_digest='tampered' WHERE record_kind=?", (kind,)
            )
        elif field == "policy":
            db.execute("UPDATE workspace_meta SET active_policy_id='other'")
        else:
            db.execute("UPDATE workspace_meta SET state_version=1")
    before = tables(workspace)
    with pytest.raises(ValueError):
        commit(workspace, prepared)
    assert tables(workspace) == before


def test_authority_transaction_rechecks_after_unlocked_preview(saved, monkeypatch):
    workspace, *_ = saved
    prepared = prepare(saved)
    original = state_workflow.StateAuthority.submit_diff
    observed = []

    def invoke(authority, diff, run_id=None, *, precondition=None):
        assert precondition is not None

        def checked(session, existing):
            assert session.in_transaction()
            assert session.connection().get_execution_options()["irh_immediate_transaction"] is True
            observed.append(True)
            proposal = session.get(state_workflow.ProposalModel, diff.diff_id)
            proposal.diff_hash = "tampered"
            session.flush()
            precondition(session, existing)

        return original(authority, diff, run_id, precondition=checked)

    monkeypatch.setattr(state_workflow.StateAuthority, "submit_diff", invoke)
    before = tables(workspace)
    with pytest.raises(ValueError):
        commit(workspace, prepared)
    assert observed == [True] and tables(workspace) == before


@pytest.mark.parametrize(
    "kind",
    [
        "ambiguous_contract",
        "ambiguous_result",
        "FINISHED",
        "CANCELLED",
        "REJECTED",
        "wrong_owner",
        "wrong_schema",
    ],
)
def test_ambiguity_lifecycle_identity_and_schema_reject_readonly(saved, kind):
    workspace, run_id, *_ = saved
    with sqlite3.connect(workspace / "state.sqlite3") as db:
        if kind.startswith("ambiguous"):
            record_kind = "research_contract" if kind.endswith("contract") else "executor_result"
            row = list(
                db.execute(
                    "SELECT * FROM run_records WHERE record_kind=?", (record_kind,)
                ).fetchone()
            )
            row[0] = "duplicate"
            db.execute("INSERT INTO run_records VALUES (?,?,?,?,?,?,?,?,?)", row)
        elif kind == "wrong_owner":
            db.execute("UPDATE workspace_meta SET workspace_id='different'")
        elif kind == "wrong_schema":
            db.execute("UPDATE alembic_version SET version_num='unknown'")
        else:
            db.execute("UPDATE runs SET lifecycle=?", (kind,))
    before = tree(workspace)
    result, _ = cli(workspace, "propose", run_id)
    assert result.returncode == 20 and tree(workspace) == before


def test_explicit_review_selection_guards_and_no_arbitrary_diff(saved):
    workspace, run_id, *_ = saved
    duplicate = workspace / "review_results/duplicate.json"
    duplicate.write_bytes((workspace / "review_results/compare.json").read_bytes())
    before = tree(workspace)
    with pytest.raises(ValueError):
        state_workflow.propose_state(workspace, run_id)
    assert tree(workspace) == before
    review_path = workspace / "review_results/compare.json"
    preview = state_workflow.propose_state(workspace, run_id, review_path=review_path)
    prepared = state_workflow.propose_state(
        workspace,
        run_id,
        review_path=review_path,
        apply=True,
        expected_preview_hash=preview["preview_hash"],
    )
    before = tables(workspace)
    result, _ = cli(workspace, "commit", prepared["proposal_id"], "--apply")
    assert result.returncode == 20
    result, _ = cli(
        workspace,
        "commit",
        prepared["proposal_id"],
        "--apply",
        "--expected-diff-hash",
        "0" * 64,
        "--expected-base-version",
        "0",
    )
    assert result.returncode == 21
    assert tables(workspace) == before


@pytest.mark.parametrize("kind", ["research_contract", "executor_result"])
def test_missing_decision_input_rejects_without_files(saved, kind):
    workspace, run_id, *_ = saved
    with sqlite3.connect(workspace / "state.sqlite3") as db:
        db.execute("DELETE FROM run_records WHERE record_kind=?", (kind,))
    before = tree(workspace)
    result, _ = cli(workspace, "propose", run_id)
    assert result.returncode == 20 and tree(workspace) == before


@pytest.mark.parametrize("lock", [workspace_owner_lock, workspace_lock])
def test_commit_lock_conflict_has_no_canonical_changes(saved, lock):
    workspace, *_ = saved
    prepared = prepare(saved)
    with lock(workspace):
        before = tables(workspace)
        result, output = cli(
            workspace,
            "commit",
            prepared["proposal_id"],
            "--apply",
            "--expected-diff-hash",
            prepared["diff_hash"],
            "--expected-base-version",
            "0",
        )
        assert result.returncode == 20 and output["status"] == "blocked"
        assert tables(workspace) == before


def test_cancelled_checkpoint_is_not_reopened_after_durable_commit(saved, monkeypatch):
    workspace, *_ = saved
    prepared = prepare(saved)
    original = state_workflow.StateAuthority.submit_diff

    def invoke(authority, diff, run_id=None, *, precondition=None):
        outcome = original(authority, diff, run_id, precondition=precondition)
        with sqlite3.connect(workspace / "state.sqlite3") as db:
            db.execute("UPDATE runs SET lifecycle='CANCELLED' WHERE run_id=?", (run_id,))
        return outcome

    monkeypatch.setattr(state_workflow.StateAuthority, "submit_diff", invoke)
    with pytest.raises(ValueError, match="checkpoint"):
        commit(workspace, prepared)
    after = tables(workspace)
    assert len(after["commits"]) == len(after["commit_outcomes"]) == 1
    assert after["runs"][0][3] == "CANCELLED"
