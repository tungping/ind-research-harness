"""Integration tests for E3 Canonical State version comparison (state diff)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from irh.application import state_version_diff
from irh.application.review import build_blind_review_task, build_compare_review_task
from irh.application.runner import ControlledRunner
from irh.application.saved_content_ingest import ingest_saved_content
from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ConfidenceLevel,
    LinkRelation,
    ObjectKind,
    ValidityStatus,
)
from irh.contracts.diff import CreateRevisionOp, StateDiff, SupersedeOp
from irh.contracts.result import ResultPackage
from irh.contracts.review import ReviewPhase, ReviewResult, ReviewResultItem, ReviewVerdict
from irh.domain.common import WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore
from irh.ports.clock import SimulatedClock

ROOT = Path(__file__).resolve().parents[2]
QUOTE = "FixtureCo plans to expand memory capacity."
QUOTE_2 = "FixtureCo validates HBM3E yield improvements."


def tree(path: Path) -> dict[str, str]:
    return {
        str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(path.rglob("*"))
        if p.is_file()
    }


def tables(workspace: Path) -> dict[str, list[Any]]:
    with sqlite3.connect((workspace / "state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        names = [
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ]
        return {
            name: sorted(db.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)
            for name in names
        }


@pytest.fixture
def saved(tmp_path: Path) -> tuple[Path, str]:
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
    for res in (blind, review):
        (workspace / "review_results" / f"{res.result_id}.json").write_text(res.canonical_json())
        (workspace / "review_materials" / f"{res.result_id}.json").write_text(json.dumps(materials))
    return workspace, run_id


def run_cli(
    workspace: Path | None,
    *args: str,
    global_json: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env.pop("IRH_FAILPOINT", None)
    launcher = (
        "import sys,runpy;import pytest_socket;pytest_socket.disable_socket();"
        f"sys.path.insert(0,{str(ROOT / 'src')!r});runpy.run_module('irh',run_name='__main__')"
    )
    command = [sys.executable, "-c", launcher]
    if workspace is not None:
        command.extend(["-w", str(workspace)])
    if global_json:
        command.append("--json")
    command.extend(args)
    return subprocess.run(command, env=env, cwd=ROOT, capture_output=True, text=True, timeout=30)


def read_diff(
    workspace: Path | None,
    from_version: int,
    to_version: int,
    *extra: str,
    global_json: bool = True,
    exit_code: int = 0,
) -> Any:
    result = run_cli(
        workspace,
        "state",
        "diff",
        "--from-version",
        str(from_version),
        "--to-version",
        str(to_version),
        *extra,
        global_json=global_json,
    )
    assert result.returncode == exit_code, (result.returncode, result.stdout, result.stderr)
    return (
        json.loads(result.stdout)
        if (global_json or "--json" in extra) and result.stdout.strip()
        else result.stdout
    )


def _public_propose_and_commit(
    workspace: Path, run_id: str, review_path: Path | None = None
) -> dict[str, Any]:
    propose_args = ["state", "propose", run_id]
    if review_path is not None:
        propose_args.extend(["--review", str(review_path)])
    preview_res = run_cli(workspace, *propose_args)
    assert preview_res.returncode == 0, preview_res.stdout
    preview = json.loads(preview_res.stdout)
    apply_res = run_cli(
        workspace,
        *propose_args,
        "--apply",
        "--expected-preview-hash",
        preview["preview_hash"],
    )
    assert apply_res.returncode == 0, apply_res.stdout
    prepared = json.loads(apply_res.stdout)
    commit_res = run_cli(
        workspace,
        "state",
        "commit",
        prepared["proposal_id"],
        "--apply",
        "--expected-diff-hash",
        prepared["diff_hash"],
        "--expected-base-version",
        str(prepared["diff"]["base_state_version"]),
    )
    assert commit_res.returncode == 0, commit_res.stdout
    return cast(dict[str, Any], json.loads(commit_res.stdout))


def _add_second_controlled_run(workspace: Path, tmp_path: Path) -> str:
    clock = SimulatedClock("2030-01-02T00:00:00+00:00")
    raw = f"<html><article><h1>Yield report</h1><p>{QUOTE_2}</p></article></html>".encode()
    article2 = tmp_path / "article2.html"
    article2.write_bytes(raw)
    manifest2 = tmp_path / "manifest2.json"
    manifest2.write_text(
        json.dumps(
            {
                "schema": "irh.saved-content-ingestion.v1",
                "manifest_id": "state-fixture-2",
                "documents": [
                    {
                        "document_id": "synthetic-article-2",
                        "path": "article2.html",
                        "identity_key": "fixture:state:2",
                        "publisher": "FixtureCo",
                        "url": "https://example.invalid/state2",
                        "content_type": "text/html",
                        "document_role": "article",
                        "captured_at": "2026-10-04T00:00:00Z",
                        "expected_raw_sha256": hashlib.sha256(raw).hexdigest(),
                        "synthetic": True,
                    }
                ],
            }
        )
    )
    item = ingest_saved_content(workspace, manifest2)["items"][0]
    body = ArtifactStore(workspace).retrieve(item["body_hash"]).decode()
    runner = ControlledRunner(workspace, clock=clock)
    run_id, contract = runner.create_run(
        "How are HBM3E yields?",
        run_id="state-run-2",
        permitted_source_ids=[item["source_id"]],
        permitted_artifact_hashes=[item["body_hash"]],
    )
    citation = {
        "source_id": item["source_id"],
        "snapshot_id": item["snapshot_id"],
        "locator": "article",
        "text_hash": item["body_hash"],
        "quote": QUOTE_2,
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
                    "claim_id": "claim-2",
                    "title": "Yield",
                    "statement": QUOTE_2,
                    "claim_type": "source_statement",
                    "confidence": "medium",
                    "citations": [citation],
                }
            ],
            "proposed_evidence": [
                {
                    "evidence_id": "evidence-2",
                    "claim_id": "claim-2",
                    "snapshot_id": item["snapshot_id"],
                    "locator": "article",
                    "quote": QUOTE_2,
                    "quote_hash": hashlib.sha256(QUOTE_2.encode()).hexdigest(),
                }
            ],
            "proposed_theses": [],
            "proposed_links": [
                {"source_id": "claim-2", "target_id": "evidence-2", "relation": "supports"},
                {"source_id": "claim-2", "target_id": "claim-new", "relation": "supports"},
            ],
            "cited_sources": [citation],
            "identified_gaps": [],
        }
    )
    runner.execute_run(run_id, result_package=package, stop_at_review=True)
    runner.close()
    blind_task = build_blind_review_task(workspace, contract, clock=clock)
    blind = ReviewResult(
        result_id="blind-2",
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
                reason="Synthetic blind review fixture.",
                citations=[QUOTE_2],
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
        result_id="compare-2",
        task_id=compare_task.task_id,
        task_hash=compare_task.compute_hash(),
        reviewer_id="fixture-reviewer",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id="claim-2",
                verdict=ReviewVerdict.APPROVE,
                rule_id="FIXTURE-SEMANTIC",
                reason="Synthetic compare review fixture.",
                citations=[QUOTE_2],
            )
        ],
        simulated=True,
        created_at=clock.now_iso(),
    )
    materials = {
        item["source_id"]: {
            "snapshot_id": item["snapshot_id"],
            "artifact_hash": item["body_hash"],
            "text": body,
        }
    }
    for res in (blind, review):
        (workspace / "review_results" / f"{res.result_id}.json").write_text(res.canonical_json())
        (workspace / "review_materials" / f"{res.result_id}.json").write_text(json.dumps(materials))
    return run_id


def test_multi_version_lifecycle_and_cutoff_isolation(
    saved: tuple[Path, str], tmp_path: Path
) -> None:
    workspace, run_id = saved

    # Version 0: empty canonical state (uncommitted material & run already exist)
    before_v0 = tree(workspace)
    diff_0_0 = read_diff(workspace, 0, 0)
    assert diff_0_0["status"] == "COMPLETE_STATE_VERSION_COMPARISON"
    assert diff_0_0["change_status"] == "NO_CHANGE"
    assert diff_0_0["current_state_version"] == 0
    assert diff_0_0["from_state"]["commit"] is None
    assert diff_0_0["from_state"]["object_count"] == 0
    assert diff_0_0["summary"]["added_count"] == 0
    assert tree(workspace) == before_v0

    # Version 1: commit via public Item4 state propose + state commit
    applied_v1 = _public_propose_and_commit(workspace, run_id)
    v1_commit_id = applied_v1["outcome"]["commit_id"]

    diff_0_1_early = read_diff(workspace, 0, 1)
    assert diff_0_1_early["change_status"] == "CHANGED"
    assert diff_0_1_early["summary"] == {
        "commit_count_in_range": 1,
        "added_count": 3,
        "updated_count": 0,
        "validity_changed_count": 0,
        "retracted_count": 0,
        "superseded_count": 0,
        "unchanged_count": 0,
        "added_link_count": 2,
        "removed_link_count": 0,
        "target_state_changed_link_count": 0,
    }
    assert [o["object_id"] for o in diff_0_1_early["added_objects"]] == [
        "claim-new",
        "evidence-new",
        "thesis-new",
    ]
    assert diff_0_1_early["to_state"]["epistemic_breakdown"] == {
        "accepted_active_object_ids": ["claim-new", "evidence-new"],
        "unconfirmed_thesis_or_unknown_confidence_ids": ["thesis-new"],
        "invalidated_or_needs_review_object_ids": [],
    }
    assert diff_0_1_early["commits_in_range"][0]["commit_id"] == v1_commit_id
    assert diff_0_1_early["commits_in_range"][0]["run_id"] == run_id

    # Version 2: second public Item4 run adding claim-2 & evidence-2 linking to claim-new:r1
    run_id_2 = _add_second_controlled_run(workspace, tmp_path)
    # Before committing run_id_2, stage proposal only and verify state diff v0->v1 is unaffected
    preview_2 = json.loads(run_cli(workspace, "state", "propose", run_id_2).stdout)
    run_cli(
        workspace,
        "state",
        "propose",
        run_id_2,
        "--apply",
        "--expected-preview-hash",
        preview_2["preview_hash"],
    )
    assert read_diff(workspace, 0, 1) == diff_0_1_early

    applied_v2 = _public_propose_and_commit(workspace, run_id_2)
    v2_commit_id = applied_v2["outcome"]["commit_id"]
    diff_1_2_early = read_diff(workspace, 1, 2)
    assert diff_1_2_early["change_status"] == "CHANGED"
    assert [o["object_id"] for o in diff_1_2_early["added_objects"]] == ["claim-2", "evidence-2"]
    assert diff_1_2_early["unchanged_object_ids"] == ["claim-new", "evidence-new", "thesis-new"]
    assert diff_1_2_early["summary"]["added_link_count"] == 2
    assert diff_1_2_early["commits_in_range"][0]["commit_id"] == v2_commit_id

    # Version 3: public CLI state retract on evidence-new cascades NEEDS_REVIEW to dependents
    retract_res = run_cli(
        workspace, "state", "retract", "evidence-new", "--reason", "Source figure retracted"
    )
    assert retract_res.returncode == 0, retract_res.stdout
    diff_2_3 = read_diff(workspace, 2, 3)
    assert diff_2_3["change_status"] == "CHANGED"
    assert [o["object_id"] for o in diff_2_3["retracted_objects"]] == ["evidence-new"]
    assert sorted(o["object_id"] for o in diff_2_3["validity_changed_objects"]) == [
        "claim-2",
        "claim-new",
        "evidence-new",
        "thesis-new",
    ]
    assert diff_2_3["unchanged_object_ids"] == ["evidence-2"]
    # Link target state change: claim-new -> evidence-new:r1 now sees evidence-new at r2 (retracted)
    target_changes = diff_2_3["link_changes"]["target_state_changes"]
    assert any(
        tc["owner_id"] == "claim-new"
        and tc["target_id"] == "evidence-new"
        and tc["from_target_validity"] == "active"
        and tc["to_target_validity"] == "retracted"
        for tc in target_changes
    )

    # Version 4: StateAuthority update (claim-2:r3) + supersede (thesis-new:r3 -> thesis-v2:r1)
    auth = StateAuthority(workspace, clock=SimulatedClock("2030-01-03T00:00:00+00:00"))
    try:
        v4_diff = StateDiff(
            diff_id="diff-v4-update-supersede",
            topic_id="semiconductors-chips-memory",
            base_state_version=3,
            policy_version="mvp-0.1-offline",
            idempotency_key="idemp-v4-update-supersede",
            simulated=True,
            operations=[
                CreateRevisionOp(
                    revision=CanonicalRevision(
                        object_id="claim-2",
                        revision=3,
                        kind=ObjectKind.CLAIM,
                        topic_id="semiconductors-chips-memory",
                        validity=ValidityStatus.NEEDS_REVIEW,
                        confidence=ConfidenceLevel.HIGH,
                        payload={
                            "claim_type": "source_statement",
                            "subject": "Yield v2",
                            "statement": "Updated yield claim after audit",
                            "applicable_scope": "general",
                        },
                        search_text="Updated yield claim after audit",
                    ),
                    links=[
                        CanonicalLink(
                            owner_id="claim-2",
                            owner_revision=3,
                            target_id="evidence-2",
                            target_revision=1,
                            relation=LinkRelation.SUPPORTS,
                            rationale="Retains valid evidence-2 support",
                        )
                    ],
                ),
                CreateRevisionOp(
                    revision=CanonicalRevision(
                        object_id="thesis-v2",
                        revision=1,
                        kind=ObjectKind.THESIS,
                        topic_id="semiconductors-chips-memory",
                        validity=ValidityStatus.ACTIVE,
                        confidence=ConfidenceLevel.MEDIUM,
                        payload={
                            "statement": "Revised supply hypothesis",
                            "hypothesis": "Revised supply hypothesis",
                            "competing_hypotheses": [],
                            "falsifiers": ["Yield drops"],
                        },
                        search_text="Revised supply hypothesis",
                    ),
                    links=[
                        CanonicalLink(
                            owner_id="thesis-v2",
                            owner_revision=1,
                            target_id="claim-2",
                            target_revision=3,
                            relation=LinkRelation.DEPENDS_ON,
                            rationale="Depends on updated claim-2",
                        )
                    ],
                ),
                SupersedeOp(
                    object_id="thesis-new",
                    old_revision=2,
                    new_object_id="thesis-v2",
                    reason="Replaced by thesis-v2",
                ),
            ],
            reason="Update claim-2 and supersede thesis-new",
        )
        outcome_v4 = auth.submit_diff(v4_diff)
        assert outcome_v4.resulting_state_version == 4
    finally:
        auth.close()

    before_files = tree(workspace)
    before_tables = tables(workspace)

    diff_3_4 = read_diff(workspace, 3, 4, "--json", global_json=False)
    assert diff_3_4["change_status"] == "CHANGED"
    assert [o["object_id"] for o in diff_3_4["added_objects"]] == ["thesis-v2"]
    assert [o["object_id"] for o in diff_3_4["updated_objects"]] == ["claim-2"]
    assert [o["object_id"] for o in diff_3_4["superseded_objects"]] == ["thesis-new"]
    sup_entry = diff_3_4["superseded_objects"][0]
    assert sup_entry["to"]["superseded_by"] == "thesis-v2"
    assert sup_entry["field_changes"]["validity"] == {"from": "needs_review", "to": "superseded"}
    upd_entry = diff_3_4["updated_objects"][0]
    assert upd_entry["payload_diff"]["modified_keys"]["statement"] == {
        "from": QUOTE_2,
        "to": "Updated yield claim after audit",
    }
    assert "links_changed" in upd_entry["change_types"]
    assert len(diff_3_4["link_changes"]["removed_links"]) == 3
    assert len(diff_3_4["link_changes"]["added_links"]) == 2

    # Full span v0 -> v4 and same-version v4 -> v4
    diff_0_4 = read_diff(workspace, 0, 4)
    assert diff_0_4["summary"]["commit_count_in_range"] == 4
    claim2_span = next(o for o in diff_0_4["added_objects"] if o["object_id"] == "claim-2")
    assert [r["revision"] for r in claim2_span["revisions_in_range"]] == [1, 2, 3]

    diff_4_4 = read_diff(workspace, 4, 4)
    assert diff_4_4["change_status"] == "NO_CHANGE"
    assert diff_4_4["object_changes"] == []

    # Text mode output check
    text_out = read_diff(workspace, 3, 4, global_json=False)
    assert "state diff v3 -> v4\tCOMPLETE_STATE_VERSION_COMPARISON\tCHANGED" in text_out
    assert "thesis-new\tthesis\tsuperseded\tr2->r3\tsuperseded" in text_out

    # Historical cutoff isolation: v0->v1 and v1->v2 after v3/v4 must match early snapshots
    diff_0_1_late = read_diff(workspace, 0, 1)
    diff_1_2_late = read_diff(workspace, 1, 2)
    for early, late in ((diff_0_1_early, diff_0_1_late), (diff_1_2_early, diff_1_2_late)):
        late_copy = dict(late, current_state_version=early["current_state_version"])
        assert late_copy == early

    # Regression check on existing state show --as-of and state history
    show_v1 = json.loads(run_cli(workspace, "state", "show", "--as-of", "1").stdout)
    assert sorted(r["object_id"] for r in show_v1) == ["claim-new", "evidence-new", "thesis-new"]
    assert all(r["validity"] == "active" for r in show_v1)
    hist_claim2 = json.loads(run_cli(workspace, "state", "history", "claim-2").stdout)
    assert [r["revision"] for r in hist_claim2] == [1, 2, 3]

    # Zero mutation verification
    assert tree(workspace) == before_files
    assert tables(workspace) == before_tables


def test_boundary_and_lineage_rejections(saved: tuple[Path, str], tmp_path: Path) -> None:
    workspace, run_id = saved
    _public_propose_and_commit(workspace, run_id)
    before_files = tree(workspace)

    assert read_diff(workspace, -1, 0, exit_code=20)["error"] == "NEGATIVE_STATE_VERSION"
    assert read_diff(workspace, 1, 0, exit_code=20)["error"] == "INVALID_VERSION_ORDER"
    assert read_diff(workspace, 0, 2, exit_code=20)["error"] == "UNKNOWN_OR_FUTURE_STATE_VERSION"
    assert read_diff(None, 0, 0, exit_code=20)["error"] == "EXPLICIT_EXISTING_WORKSPACE_REQUIRED"
    absent = tmp_path / "absent-workspace"
    assert read_diff(absent, 0, 0, exit_code=20)["error"] == "WORKSPACE_NOT_FOUND"
    assert not absent.exists()
    assert run_cli(workspace, "state", "diff", "--from-version", "0").returncode == 2
    assert tree(workspace) == before_files


@pytest.mark.parametrize(
    ("corruption", "expected_error"),
    [
        ("parent_version", "BROKEN_COMMIT_LINEAGE"),
        ("proposal_base", "COMMIT_PROPOSAL_LINEAGE_MISMATCH"),
        ("outcome_version", "COMMIT_OUTCOME_LINEAGE_MISMATCH"),
        ("revision_gap", "BROKEN_REVISION_SEQUENCE"),
        ("bad_payload", "INVALID_REVISION_PAYLOAD_JSON"),
        ("future_link_target", "LINK_TARGET_AFTER_OWNER_COMMIT"),
    ],
)
def test_corrupt_lineage_fails_closed(
    saved: tuple[Path, str],
    tmp_path: Path,
    corruption: str,
    expected_error: str,
) -> None:
    workspace, run_id = saved
    _public_propose_and_commit(workspace, run_id)
    run_id_2 = _add_second_controlled_run(workspace, tmp_path)
    _public_propose_and_commit(workspace, run_id_2)

    db_path = workspace / "state.sqlite3"
    with sqlite3.connect(db_path) as conn:
        if corruption == "parent_version":
            conn.execute("UPDATE commits SET parent_version=9 WHERE state_version=2")
        elif corruption == "proposal_base":
            conn.execute("UPDATE proposals SET base_state_version=9 WHERE base_state_version=1")
        elif corruption == "outcome_version":
            conn.execute(
                "UPDATE commit_outcomes SET resulting_state_version=9 WHERE resulting_state_version=2"
            )
        elif corruption == "revision_gap":
            conn.execute(
                "UPDATE canonical_revisions SET revision=2 WHERE object_id='claim-new' AND revision=1"
            )
        elif corruption == "bad_payload":
            conn.execute(
                "UPDATE canonical_revisions SET payload_json='{bad' WHERE object_id='claim-new'"
            )
        elif corruption == "future_link_target":
            conn.execute(
                "INSERT INTO canonical_links "
                "(owner_id,owner_revision,target_id,target_revision,relation,rationale,qa_record_id) "
                "VALUES ('claim-new',1,'evidence-2',1,'supports','future leak',NULL)"
            )

    before_files = tree(workspace)
    err = read_diff(workspace, 0, 2, exit_code=20)
    assert expected_error in err["error"]
    assert tree(workspace) == before_files


@pytest.mark.parametrize("sidecar", ["wal-mode", "-wal", "-shm", "-journal"])
def test_single_readonly_transaction_and_preconnect_guards(
    saved: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    sidecar: str,
) -> None:
    workspace, run_id = saved
    _public_propose_and_commit(workspace, run_id)

    connect = sqlite3.connect
    traces: list[str] = []
    connections: list[str] = []

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connections.append(args[0])
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(traces.append)
        return cast(sqlite3.Connection, connection)

    monkeypatch.setattr(sqlite3, "connect", traced)
    before = tree(workspace)
    result = state_version_diff.diff_state_versions(workspace, from_version=0, to_version=1)
    assert result["status"] == "COMPLETE_STATE_VERSION_COMPARISON"
    assert tree(workspace) == before
    assert len(connections) == 1 and connections[0].endswith("?mode=ro")
    assert traces.count("BEGIN") == 1 and traces[-1] == "ROLLBACK"
    assert all(sql.split()[0] in {"BEGIN", "SELECT", "PRAGMA", "ROLLBACK"} for sql in traces)

    if sidecar == "wal-mode":
        with connect(workspace / "state.sqlite3") as connection:
            connection.execute("PRAGMA journal_mode=WAL")
    else:
        Path(str(workspace / "state.sqlite3") + sidecar).write_bytes(b"synthetic sidecar")

    connections.clear()
    before = tree(workspace)
    with pytest.raises(ValueError, match="BLOCKED_"):
        state_version_diff.diff_state_versions(workspace, from_version=0, to_version=1)
    assert not connections and tree(workspace) == before
    read_diff(workspace, 0, 1, exit_code=20)
