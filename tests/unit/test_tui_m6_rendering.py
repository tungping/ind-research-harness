"""Unit tests for M-6 TUI rendering fixes in InteractiveShellSession / SlashCommandsMixin."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

import irh.application.shell.slash_commands as slash_mod
from irh.application.ask_workflow import AskWorkflowResult
from irh.application.shell.session import InteractiveShellSession
from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ConfidenceLevel,
    LinkRelation,
    ObjectKind,
)
from irh.contracts.diff import CommitDisposition, CreateRevisionOp, StateDiff
from irh.contracts.industry_graph import (
    IndustryGraphEdge,
    IndustryGraphResult,
    IndustryGraphSummary,
    IndustryGraphTargetStatus,
)
from irh.domain.common import WorkspaceMode


def _make_session(ws_path: Path) -> tuple[InteractiveShellSession, io.StringIO]:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=140)
    session = InteractiveShellSession(
        workspace_path=ws_path,
        console=console,
        lang="en",
        confirm_commit=False,
    )
    return session, buf


def test_render_ask_result_card_displays_proposed_thesis_statement(tmp_path: Path) -> None:
    ws_path = tmp_path / "ws_card"
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)
    session, buf = _make_session(ws_path)

    res = AskWorkflowResult(
        run_id="run-card-1",
        contract_id="con-card-1",
        question="What drives HBM demand?",
        question_type="factual",
        depth="quick",
        base_state_version=0,
        permitted_snapshots_count=1,
        executor_mode="fixture",
        executor_identity="fixture:pkg.json",
        reviewer_identity="fixture",
        proposed_claims_count=0,
        proposed_theses_count=1,
        proposed_claims=[],
        proposed_theses=[
            {
                "thesis_id": "ths-hbm-01",
                "confidence": "medium",
                "title": "HBM Tightness",
                "statement": "AI accelerator shipments drive multi-quarter HBM3E supply tightness.",
                "falsifiers": ["Hyperscaler capex cuts > 20%"],
            }
        ],
        review_verdict="APPROVE",
        lifecycle="COMPLETED",
        stage="COMMIT",
        resolution="COMMITTED",
        commit_disposition="committed",
        resulting_state_version=1,
        steps_completed=["1_CONTRACT_PLANNED", "5_STATE_COMMITTED"],
    )

    session._render_ask_result_card(res)
    rendered = buf.getvalue()
    assert "ths-hbm-01" in rendered
    assert "HBM Tightness" in rendered
    assert "AI accelerator shipments drive multi-quarter HBM3E supply tightness." in rendered


@pytest.mark.parametrize(
    ("review_verdict", "resolution", "expected_marker"),
    [
        (None, "REJECTED", "[5/5 Blocked]"),
        ("REJECT", "REJECTED", "[5/5 Blocked]"),
        (None, "DEFERRED_BY_USER", "[5/5 Deferred]"),
        ("APPROVE", "WAITING", "[5/5 Deferred]"),
    ],
)
def test_cmd_ask_renders_honest_verdict_and_resolution_when_not_committed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    review_verdict: str | None,
    resolution: str,
    expected_marker: str,
) -> None:
    ws_path = tmp_path / "ws_ask_honest"
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)
    session, buf = _make_session(ws_path)

    fake_res = AskWorkflowResult(
        run_id="run-[malicious]",
        contract_id="con-1",
        question="Test question",
        question_type="factual",
        depth="quick",
        base_state_version=0,
        permitted_snapshots_count=1,
        executor_mode="fixture",
        executor_identity="exec-[tag]",
        reviewer_identity="rev-[tag]" if review_verdict else None,
        proposed_claims_count=1,
        proposed_theses_count=0,
        proposed_claims=[],
        proposed_theses=[],
        review_verdict=review_verdict,
        lifecycle="COMPLETED" if resolution == "REJECTED" else "WAITING",
        stage="REVIEW",
        resolution=resolution,
        commit_disposition=None,
        resulting_state_version=0,
        steps_completed=["1_CONTRACT_PLANNED", "2_EXECUTOR_COMPLETED", "4_QA_GATE_EVALUATED"],
    )

    monkeypatch.setattr(slash_mod, "run_ask_workflow", lambda **kwargs: fake_res)
    session._cmd_ask(['"Test question"'])
    rendered = buf.getvalue()

    assert expected_marker in rendered
    assert "★ [5/5 Commit]" not in rendered
    if review_verdict is None:
        assert "Verdict: N/A" in rendered
        assert "Verdict: PASS" not in rendered
    else:
        assert f"Verdict: {review_verdict}" in rendered
        assert "Verdict: PASS" not in rendered
    assert "exec-[tag]" in rendered
    assert "run-[malicious]" in rendered


def test_history_graph_matrix_escape_rich_markup_brackets_literally(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_path = tmp_path / "ws_escape"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    auth = StateAuthority(ws_path)
    try:
        claim_rev = CanonicalRevision(
            object_id="clm-[BULL]-1",
            revision=1,
            kind=ObjectKind.CLAIM,
            topic_id="semiconductors-chips-memory",
            confidence=ConfidenceLevel.HIGH,
            payload=ClaimPayload(
                claim_type=ClaimType.FACT,
                subject="[Table 1]",
                statement="[BULL] CoWoS demand in [Table 1] rose 40% YoY.",
            ).model_dump(),
        )
        diff = StateDiff(
            diff_id="d-esc",
            topic_id="semiconductors-chips-memory",
            base_state_version=0,
            policy_version="mvp-0.1-offline",
            idempotency_key="idem-esc-1",
            operations=[CreateRevisionOp(revision=claim_rev)],
        )
        assert auth.submit_diff(diff).disposition == CommitDisposition.COMMITTED
    finally:
        auth.close()

    session, buf = _make_session(ws_path)

    # 1. /history with [BULL] and [Table 1]
    session._cmd_history(["clm-[BULL]-1"])
    history_out = buf.getvalue()
    assert "clm-[BULL]-1" in history_out
    assert "[BULL]" in history_out
    assert "[Table 1]" in history_out

    # 2. /graph with [BULL] and [Table 1]
    buf.seek(0)
    buf.truncate(0)
    fake_graph = IndustryGraphResult(
        status="ok",
        state_version=1,
        topic_id="semiconductors-chips-memory",
        summary=IndustryGraphSummary(
            node_count=2,
            edge_count=1,
            observed_path_count=1,
            unresolved_path_count=0,
            unresolved_edge_count=0,
            excluded_object_count=0,
        ),
        nodes=[],
        edges=[
            IndustryGraphEdge(
                owner_id="clm-[BULL]-1",
                owner_revision=1,
                target_id="ev-[Table 1]",
                target_revision=1,
                relation=LinkRelation.SUPPORTS,
                rationale="[BULL] grounded by [Table 1] capacity table",
                target_status=IndustryGraphTargetStatus.PRESENT,
            )
        ],
        evidence_paths=[],
        explanation="Test graph with bracketed identifiers.",
    )
    monkeypatch.setattr(slash_mod, "build_industry_graph", lambda ws: fake_graph)
    session._cmd_graph()
    graph_out = buf.getvalue()
    assert "clm-[BULL]-1" in graph_out
    assert "ev-[Table 1]" in graph_out
    assert "[BULL]" in graph_out
    assert "[Table 1]" in graph_out

    # 3. /matrix with [BULL] and [Table 1] in entity, metric, unit, period, value
    buf.seek(0)
    buf.truncate(0)
    fake_bundle: dict[str, Any] = {
        "workspace": {"current_state_version": 1},
        "version_snapshots": {
            "1": {
                "metric_matrix": {
                    "periods": ["[Table 1]-2026Q4"],
                    "rows": [
                        {
                            "entity": "TSMC [BULL]",
                            "metric": "CoWoS [Table 1]",
                            "unit": "[WSPM]",
                            "cells_by_period": {
                                "[Table 1]-2026Q4": {
                                    "value": "[75k]",
                                    "raw_period": "[FY26Q4]",
                                    "aligned_period": "[Table 1]-2026Q4",
                                }
                            },
                            "delta_pct": "12.5",
                        }
                    ],
                }
            }
        },
    }
    monkeypatch.setattr(slash_mod, "build_workspace_visualization_bundle", lambda ws: fake_bundle)
    session._cmd_matrix([])
    matrix_out = buf.getvalue()
    assert "TSMC [BULL]" in matrix_out
    assert "CoWoS [Table 1]" in matrix_out
    assert "[WSPM]" in matrix_out
    assert "[75k]" in matrix_out
    assert "[FY26Q4]" in matrix_out
    assert "[Table 1]-2026Q4" in matrix_out


def test_ask_workflow_deep_appends_second_hop_synthesis_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import irh.application.ask_workflow as ask_mod
    import irh.infrastructure.executors.call_ledger as call_ledger_mod
    from irh.application.ask_workflow import run_ask_workflow
    from irh.application.ingest import IngestResult, ingest_manifest
    from irh.application.quick_add import QuickAddResult
    from irh.contracts.research import QuestionType, ResearchDepth
    from irh.contracts.result import (
        Citation,
        Completeness,
        ExecutionUsage,
        ProposedClaim,
        ProposedThesis,
        ResultPackage,
    )
    from irh.infrastructure.executors.call_ledger import RealCallLedger

    ws_dir = tmp_path / "ws_deep_m6"
    init_workspace(ws_dir, mode=WorkspaceMode.FIXTURE)

    data_dir = tmp_path / "src_data_m6"
    data_dir.mkdir()
    quote = "CoWoS capacity reaches 75k WSPM in 2026 while substrate supply remains tight."
    (data_dir / "note.txt").write_text(quote, encoding="utf-8")
    (data_dir / "manifest.json").write_text(
        json.dumps(
            {
                "manifest_id": "m-deep-m6",
                "sources": [
                    {
                        "path": "note.txt",
                        "source_type": "txt",
                        "publisher": "FoundryNote",
                        "canonical_locator": "https://example.com/cowos-note-m6",
                        "identity_key": "fn:cowos:2026:m6",
                        "published_at": "2026-09-01",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    item = ingest_manifest(ws_dir, data_dir / "manifest.json").items[0]

    pkg = ResultPackage(
        contract_id="placeholder",
        contract_hash="placeholder",
        run_id="placeholder",
        executor_id="fixture-exec",
        completeness=Completeness.COMPLETE,
        requirement_manifest={"REQ-FACTUAL-01": "MET", "REQ-FACTUAL-02": "MET"},
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-cowos-m6",
                title="CoWoS 2026 Capacity",
                statement="CoWoS capacity reaches 75k WSPM in 2026.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote=quote,
                    )
                ],
            )
        ],
        proposed_theses=[
            ProposedThesis(
                thesis_id="ths-cowos-m6",
                title="CoWoS tightness persists through 2026",
                statement="CoWoS capacity expansion is gated by ABF substrate supply.",
                confidence=ConfidenceLevel.MEDIUM,
                falsifiers=["Major customer cancels CoWoS allocation in 2H26"],
            )
        ],
        usage=ExecutionUsage(),
        simulated=True,
    )
    fixture_path = tmp_path / "pkg_m6.json"
    fixture_path.write_text(pkg.model_dump_json(indent=2), encoding="utf-8")

    rev_path = tmp_path / "rev_m6.json"
    rev_path.write_text(
        json.dumps(
            {
                "verdict": "APPROVE",
                "items": [
                    {
                        "target_id": "clm-cowos-m6",
                        "verdict": "APPROVE",
                        "rule_id": "QA-REV-03",
                        "reason": "Verbatim quote verified.",
                        "citations": [quote],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def _fake_quick_search(workspace_path: Path, query: str, **kwargs: Any) -> QuickAddResult:
        return QuickAddResult(
            target_path=f"search:{query}",
            generated_manifest_path=str(workspace_path / "inbox" / "manifest.json"),
            manifest_id="m-hop-m6",
            total_files=1,
            successful_sources=1,
            failed_sources=0,
            total_observations=1,
            ingest_result=IngestResult(
                manifest_id="m-hop-m6",
                total_sources=1,
                successful_sources=1,
                failed_sources=0,
                total_observations=1,
                items=[],
            ),
            added_files=["inbox/hop.html"],
        )

    monkeypatch.setattr(ask_mod, "quick_search_and_ingest", _fake_quick_search)
    ledger = RealCallLedger(max_calls=4, storage_path=tmp_path / "ledger_m6.json")
    monkeypatch.setattr(call_ledger_mod, "_GLOBAL_CALL_LEDGER", ledger)

    res = run_ask_workflow(
        ws_dir,
        "What is the CoWoS capacity outlook?",
        question_type=QuestionType.FACTUAL,
        depth=ResearchDepth.DEEP,
        fixture=fixture_path,
        review_fixture=rev_path,
        auto_search=True,
    )
    assert "6_SECOND_HOP_INGESTED" in res.steps_completed
    assert "6_SECOND_HOP_SYNTHESIS_PENDING" in res.steps_completed
    assert res.steps_completed.index("6_SECOND_HOP_SYNTHESIS_PENDING") == (
        res.steps_completed.index("6_SECOND_HOP_INGESTED") + 1
    )
