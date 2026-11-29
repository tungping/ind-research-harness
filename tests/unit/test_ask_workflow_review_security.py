"""Security tests ensuring fixture compare reviews in OFFLINE workspaces cannot bypass QA-REV-06."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from irh.application.ask_workflow import _build_fixture_compare_review, run_ask_workflow
from irh.application.ingest import ingest_manifest
from irh.application.planner import ContractPlanner
from irh.application.qa import QAReport, QAVerdict
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ConfidenceLevel
from irh.contracts.research import QuestionType, ResearchDepth
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ResultPackage,
)
from irh.contracts.review import ReviewPhase, ReviewResult, ReviewVerdict
from irh.domain.common import WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import RunRecordModel
from irh.ports.clock import SimulatedClock


def _seed_offline_workspace(tmp_path: Path) -> tuple[Path, str, str, str]:
    ws_dir = tmp_path / "ws_offline"
    init_workspace(ws_dir, mode=WorkspaceMode.OFFLINE)

    data_dir = tmp_path / "src_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    quote = "Packaging capacity reached 70k WSPM in 2026."
    (data_dir / "note.txt").write_text(quote, encoding="utf-8")
    manifest = {
        "manifest_id": "m-offline-sec",
        "sources": [
            {
                "path": "note.txt",
                "source_type": "txt",
                "publisher": "FoundryPub",
                "canonical_locator": "https://example.com/capacity",
                "identity_key": "fp:cap:2026",
                "published_at": "2026-08-01",
            }
        ],
    }
    (data_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_dir, data_dir / "manifest.json")
    item = ingest_res.items[0]
    assert item.source_id is not None and item.snapshot_id is not None
    return ws_dir, item.source_id, item.snapshot_id, quote


def _make_package(
    *,
    contract_id: str,
    contract_hash: str,
    run_id: str,
    source_id: str,
    snapshot_id: str,
    quote: str,
    question_type: QuestionType = QuestionType.FACTUAL,
) -> ResultPackage:
    req_prefix = f"REQ-{question_type.value}"
    return ResultPackage(
        contract_id=contract_id,
        contract_hash=contract_hash,
        run_id=run_id,
        executor_id="fixture-exec",
        completeness=Completeness.COMPLETE,
        requirement_manifest={f"{req_prefix}-01": "MET", f"{req_prefix}-02": "MET"},
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-cap-1",
                title="Packaging Capacity",
                statement=quote,
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=source_id,
                        snapshot_id=snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote=quote,
                    )
                ],
            )
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )


def test_build_fixture_compare_review_forces_simulated_true_in_offline_workspace(
    tmp_path: Path,
) -> None:
    ws_dir, source_id, snapshot_id, quote = _seed_offline_workspace(tmp_path)
    clock = SimulatedClock("2026-09-01T00:00:00Z")

    planner = ContractPlanner(ws_dir, clock=clock)
    contract = planner.plan_contract(
        question="What is packaging capacity in 2026?",
        question_type=QuestionType.FACTUAL,
        depth=ResearchDepth.STANDARD,
    )
    planner.engine.dispose()

    pkg = _make_package(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        source_id=source_id,
        snapshot_id=snapshot_id,
        quote=quote,
    )

    # 1. No review_fixture_path
    blind_default, compare_default = _build_fixture_compare_review(
        ws_dir, contract, pkg, None, clock
    )
    assert blind_default is not None and blind_default.simulated is True
    assert compare_default.simulated is True

    # 2. Minimal review_fixture_path
    min_rev_path = tmp_path / "min_rev.json"
    min_rev_path.write_text(
        json.dumps(
            {
                "verdict": "APPROVE",
                "items": [
                    {
                        "target_id": "clm-cap-1",
                        "verdict": "APPROVE",
                        "rule_id": "QA-REV-03",
                        "reason": "Verified quote.",
                        "citations": [quote],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    blind_min, compare_min = _build_fixture_compare_review(
        ws_dir, contract, pkg, min_rev_path, clock
    )
    assert blind_min is not None and blind_min.simulated is True
    assert compare_min.simulated is True

    # 3. Full ReviewResult JSON attempting to spoof simulated=False
    full_rev_path = tmp_path / "full_rev.json"
    full_rev_path.write_text(
        json.dumps(
            {
                "result_id": "rr-spoof-nonsim",
                "task_id": "placeholder",
                "task_hash": "placeholder",
                "reviewer_id": "real-reviewer",
                "phase": "COMPARE",
                "verdict": "APPROVE",
                "items": [
                    {
                        "target_id": "clm-cap-1",
                        "verdict": "APPROVE",
                        "rule_id": "QA-REV-03",
                        "reason": "Spoofed non-simulated fixture.",
                        "citations": [quote],
                    }
                ],
                "material_access": "local_permitted_artifacts",
                "identified_gaps": [],
                "simulated": False,
                "created_at": clock.now_iso(),
            }
        ),
        encoding="utf-8",
    )
    blind_full, compare_full = _build_fixture_compare_review(
        ws_dir, contract, pkg, full_rev_path, clock
    )
    assert blind_full is not None and blind_full.simulated is True
    assert compare_full.simulated is True


def test_run_ask_workflow_rejects_fixture_review_in_offline_workspace_via_qa_rev06(
    tmp_path: Path,
) -> None:
    ws_dir, source_id, snapshot_id, quote = _seed_offline_workspace(tmp_path)
    clock = SimulatedClock("2026-09-01T00:00:00Z")

    pkg = _make_package(
        contract_id="placeholder",
        contract_hash="placeholder",
        run_id="placeholder",
        source_id=source_id,
        snapshot_id=snapshot_id,
        quote=quote,
        question_type=QuestionType.CAUSAL,
    )
    fixture_path = tmp_path / "pkg.json"
    fixture_path.write_text(pkg.model_dump_json(indent=2), encoding="utf-8")

    # Even if a review fixture claims simulated=False and reviewer_id='real-reviewer',
    # _build_fixture_compare_review forces simulated=True and QA-REV-06 rejects it in OFFLINE.
    review_fixture_path = tmp_path / "rev_spoof.json"
    review_fixture_path.write_text(
        json.dumps(
            {
                "result_id": "rr-spoof-ask",
                "task_id": "placeholder",
                "task_hash": "placeholder",
                "reviewer_id": "real-reviewer",
                "phase": ReviewPhase.COMPARE.value,
                "verdict": ReviewVerdict.APPROVE.value,
                "items": [
                    {
                        "target_id": "clm-cap-1",
                        "verdict": ReviewVerdict.APPROVE.value,
                        "rule_id": "QA-REV-03",
                        "reason": "Attempted bypass.",
                        "citations": [quote],
                    }
                ],
                "material_access": "local_permitted_artifacts",
                "identified_gaps": [],
                "simulated": False,
                "created_at": clock.now_iso(),
            }
        ),
        encoding="utf-8",
    )

    res = run_ask_workflow(
        ws_dir,
        "Why did packaging capacity reach 70k WSPM in 2026?",
        question_type=QuestionType.CAUSAL,
        depth=ResearchDepth.DEEP,
        fixture=fixture_path,
        review_fixture=review_fixture_path,
        auto_search=False,
        clock=clock,
    )

    assert res.resolution != "COMMITTED"
    assert "5_STATE_COMMITTED" not in res.steps_completed
    assert res.resulting_state_version == 0

    engine = create_sqlite_engine(ws_dir / "state.sqlite3")
    sf = get_session_factory(engine)
    try:
        with sf() as sess:
            rev_rec = (
                sess.execute(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == res.run_id,
                        RunRecordModel.record_kind == "compare_review_result",
                    )
                )
                .scalars()
                .first()
            )
            assert rev_rec is not None
            persisted_rev = ReviewResult.model_validate_json(rev_rec.payload_json)
            assert persisted_rev.simulated is True

            qa_rec = (
                sess.execute(
                    select(RunRecordModel).where(
                        RunRecordModel.run_id == res.run_id,
                        RunRecordModel.record_kind == "qa_report",
                    )
                )
                .scalars()
                .first()
            )
            assert qa_rec is not None
            qa_report = QAReport.model_validate_json(qa_rec.payload_json)
            assert qa_report.overall_verdict == QAVerdict.FAIL
            assert any(
                c.rule_id == "QA-REV-06" and c.verdict == QAVerdict.FAIL for c in qa_report.checks
            )
    finally:
        engine.dispose()
