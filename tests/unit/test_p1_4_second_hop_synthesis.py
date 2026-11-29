"""Unit tests for P1-4 second-hop synthesis loop, QA, budget enforcement, and CLI/TUI output."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

import irh.application.ask_workflow as ask_mod
import irh.application.shell.slash_commands as slash_mod
import irh.infrastructure.executors.call_ledger as call_ledger_mod
from irh.application.ask_workflow import AskWorkflowResult, run_ask_workflow
from irh.application.ingest import IngestResult, ingest_manifest
from irh.application.quick_add import QuickAddResult
from irh.application.shell.session import InteractiveShellSession
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ConfidenceLevel
from irh.contracts.research import QuestionType, ResearchDepth
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ProposedThesis,
    ResultPackage,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.call_ledger import RealCallLedger


def _ingest_text(ws_dir: Path, staging_dir: Path, filename: str, quote: str, identity: str) -> Any:
    staging_dir.mkdir(parents=True, exist_ok=True)
    (staging_dir / filename).write_text(quote, encoding="utf-8")
    manifest = {
        "manifest_id": f"m-{identity}",
        "sources": [
            {
                "path": filename,
                "source_type": "txt",
                "publisher": f"Pub-{identity}",
                "canonical_locator": f"https://example.com/{identity}",
                "identity_key": identity,
                "published_at": "2026-10-01",
            }
        ],
    }
    (staging_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return ingest_manifest(ws_dir, staging_dir / "manifest.json").items[0]


def _write_pkg_and_review(
    tmp_path: Path,
    prefix: str,
    *,
    claim_id: str,
    statement: str,
    quote: str,
    item: Any,
    falsifier: str = "Major customer cancels CoWoS allocation in 2H26",
    confidence: ConfidenceLevel = ConfidenceLevel.MEDIUM,
    citations_override: list[Citation] | None = None,
    review_verdict: str = "APPROVE",
) -> tuple[Path, Path]:
    citations = citations_override or [
        Citation(
            source_id=item.source_id,
            snapshot_id=item.snapshot_id,
            locator="p.1",
            text_hash="dummy",
            quote=quote,
        )
    ]
    pkg = ResultPackage(
        contract_id="placeholder",
        contract_hash="placeholder",
        run_id="placeholder",
        executor_id="fixture-exec",
        completeness=Completeness.COMPLETE,
        requirement_manifest={"REQ-FACTUAL-01": "MET", "REQ-FACTUAL-02": "MET"},
        proposed_claims=[
            ProposedClaim(
                claim_id=claim_id,
                title=f"Claim {claim_id}",
                statement=statement,
                confidence=confidence,
                citations=citations,
            )
        ],
        proposed_theses=[
            ProposedThesis(
                thesis_id=f"ths-{claim_id}",
                title=f"Thesis {claim_id}",
                statement=statement,
                confidence=confidence,
                falsifiers=[falsifier],
            )
        ],
        usage=ExecutionUsage(),
        simulated=True,
    )
    pkg_path = tmp_path / f"{prefix}_pkg.json"
    pkg_path.write_text(pkg.model_dump_json(indent=2), encoding="utf-8")

    rev_path = tmp_path / f"{prefix}_rev.json"
    rev_path.write_text(
        json.dumps(
            {
                "verdict": review_verdict,
                "items": [
                    {
                        "target_id": claim_id,
                        "verdict": review_verdict,
                        "rule_id": "QA-REV-03",
                        "reason": "Quote checked.",
                        "citations": [c.quote for c in citations],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return pkg_path, rev_path


def test_ask_workflow_deep_executes_second_hop_synthesis_and_commits_v2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_dir = tmp_path / "ws_hop2_commit"
    init_workspace(ws_dir, mode=WorkspaceMode.FIXTURE)

    q1 = "CoWoS capacity reaches 75k WSPM in 2026 while substrate supply remains tight."
    item1 = _ingest_text(ws_dir, tmp_path / "s1", "note1.txt", q1, "cowos-1")
    hop1_pkg, hop1_rev = _write_pkg_and_review(
        tmp_path,
        "hop1",
        claim_id="clm-cowos-1",
        statement="CoWoS capacity reaches 75k WSPM in 2026.",
        quote=q1,
        item=item1,
    )

    q2 = "No major CoWoS allocation cancellations occurred in 2H26 per foundry filing."
    # Prepare second-hop package after second source is ingested during mocked quick_search_and_ingest
    hop2_pkg_path = tmp_path / "hop2_pkg.json"
    hop2_rev_path = tmp_path / "hop2_rev.json"
    stages_seen: list[str] = []

    def _fake_quick_search(workspace_path: Path, query: str, **kwargs: Any) -> QuickAddResult:
        if not (tmp_path / "s2" / "note2.txt").exists():
            item2 = _ingest_text(workspace_path, tmp_path / "s2", "note2.txt", q2, "cowos-2")
            _write_pkg_and_review(
                tmp_path,
                "hop2",
                claim_id="clm-cowos-2",
                statement="Foundry filing confirms zero 2H26 CoWoS cancellations across major AI clients.",
                quote=q2,
                item=item2,
                confidence=ConfidenceLevel.MEDIUM,
                citations_override=[
                    Citation(
                        source_id=item1.source_id,
                        snapshot_id=item1.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote=q1,
                    ),
                    Citation(
                        source_id=item2.source_id,
                        snapshot_id=item2.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote=q2,
                    ),
                ],
            )
        return QuickAddResult(
            target_path=f"search:{query}",
            generated_manifest_path=str(workspace_path / "inbox" / "manifest.json"),
            manifest_id="m-hop2",
            total_files=1,
            successful_sources=1,
            failed_sources=0,
            total_observations=1,
            ingest_result=IngestResult(
                manifest_id="m-hop2",
                total_sources=1,
                successful_sources=1,
                failed_sources=0,
                total_observations=1,
                items=[],
            ),
            added_files=["inbox/hop2.txt"],
        )

    monkeypatch.setattr(ask_mod, "quick_search_and_ingest", _fake_quick_search)
    ledger = RealCallLedger(max_calls=8, storage_path=tmp_path / "ledger.json")
    monkeypatch.setattr(call_ledger_mod, "_GLOBAL_CALL_LEDGER", ledger)
    monkeypatch.setattr(ask_mod, "get_real_call_ledger", lambda **kwargs: ledger)

    res = run_ask_workflow(
        ws_dir,
        "What is the CoWoS capacity outlook?",
        question_type=QuestionType.FACTUAL,
        depth=ResearchDepth.DEEP,
        fixture=hop1_pkg,
        review_fixture=hop1_rev,
        second_hop_fixture=hop2_pkg_path,
        second_hop_review_fixture=hop2_rev_path,
        auto_search=True,
        on_stage=lambda stage, _: stages_seen.append(stage),
    )

    assert res.base_state_version == 0
    assert res.resulting_state_version == 2
    assert res.permitted_snapshots_count == 2
    assert res.second_hop_run_id is not None
    assert res.second_hop_run_id != res.run_id
    assert res.second_hop_resolution == "COMMITTED"
    assert res.second_hop_claims_count == 1
    assert "6_SECOND_HOP_INGESTED" in res.steps_completed
    assert "7_SECOND_HOP_SYNTHESIS_COMPLETED" in res.steps_completed
    assert "7_SECOND_HOP_COMMITTED" in res.steps_completed
    assert "7_SECOND_HOP_SYNTHESIS" in stages_seen


def test_ask_workflow_deep_preserves_hop1_commit_when_hop2_qa_rejects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_dir = tmp_path / "ws_hop2_reject"
    init_workspace(ws_dir, mode=WorkspaceMode.FIXTURE)

    q1 = "CoWoS capacity reaches 75k WSPM in 2026 while substrate supply remains tight."
    item1 = _ingest_text(ws_dir, tmp_path / "s1", "note1.txt", q1, "cowos-1")
    hop1_pkg, hop1_rev = _write_pkg_and_review(
        tmp_path,
        "hop1",
        claim_id="clm-cowos-1",
        statement="CoWoS capacity reaches 75k WSPM in 2026.",
        quote=q1,
        item=item1,
    )

    hop2_pkg_path = tmp_path / "hop2_bad_pkg.json"
    hop2_rev_path = tmp_path / "hop2_bad_rev.json"

    def _fake_quick_search(workspace_path: Path, query: str, **kwargs: Any) -> QuickAddResult:
        if not (tmp_path / "s2" / "note2.txt").exists():
            item2 = _ingest_text(
                workspace_path,
                tmp_path / "s2",
                "note2.txt",
                "Second source text for QA rejection case.",
                "cowos-2",
            )
            # Misquoted citation guarantees deterministic QA-SRC-05 rejection in Hop-2
            _write_pkg_and_review(
                tmp_path,
                "hop2_bad",
                claim_id="clm-cowos-bad",
                statement="Fabricated claim.",
                quote="This fabricated quote does not appear in source snapshot.",
                item=item2,
            )
        return QuickAddResult(
            target_path=f"search:{query}",
            generated_manifest_path=str(workspace_path / "inbox" / "manifest.json"),
            manifest_id="m-hop2-rej",
            total_files=1,
            successful_sources=1,
            failed_sources=0,
            total_observations=1,
            ingest_result=IngestResult(
                manifest_id="m-hop2-rej",
                total_sources=1,
                successful_sources=1,
                failed_sources=0,
                total_observations=1,
                items=[],
            ),
            added_files=["inbox/hop2.txt"],
        )

    monkeypatch.setattr(ask_mod, "quick_search_and_ingest", _fake_quick_search)
    ledger = RealCallLedger(max_calls=8, storage_path=tmp_path / "ledger.json")
    monkeypatch.setattr(ask_mod, "get_real_call_ledger", lambda **kwargs: ledger)

    res = run_ask_workflow(
        ws_dir,
        "What is the CoWoS capacity outlook?",
        question_type=QuestionType.FACTUAL,
        depth=ResearchDepth.DEEP,
        fixture=hop1_pkg,
        review_fixture=hop1_rev,
        second_hop_fixture=hop2_pkg_path,
        second_hop_review_fixture=hop2_rev_path,
        auto_search=True,
    )

    assert res.resulting_state_version == 1
    assert res.resolution == "COMMITTED"
    assert res.second_hop_run_id is not None
    assert res.second_hop_resolution == "REJECTED"
    assert "7_SECOND_HOP_SYNTHESIS_COMPLETED" in res.steps_completed
    assert "7_SECOND_HOP_REJECTED" in res.steps_completed


def test_ask_workflow_deep_handles_no_new_sources_and_synthesis_quota_exhausted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_dir = tmp_path / "ws_no_new"
    init_workspace(ws_dir, mode=WorkspaceMode.FIXTURE)

    q1 = "CoWoS capacity reaches 75k WSPM in 2026 while substrate supply remains tight."
    item1 = _ingest_text(ws_dir, tmp_path / "s1", "note1.txt", q1, "cowos-1")
    hop1_pkg, hop1_rev = _write_pkg_and_review(
        tmp_path,
        "hop1",
        claim_id="clm-cowos-1",
        statement="CoWoS capacity reaches 75k WSPM in 2026.",
        quote=q1,
        item=item1,
    )

    def _zero_sources_search(workspace_path: Path, query: str, **kwargs: Any) -> QuickAddResult:
        return QuickAddResult(
            target_path=f"search:{query}",
            generated_manifest_path=str(workspace_path / "inbox" / "manifest.json"),
            manifest_id="m-zero",
            total_files=0,
            successful_sources=0,
            failed_sources=0,
            total_observations=0,
            ingest_result=IngestResult(
                manifest_id="m-zero",
                total_sources=0,
                successful_sources=0,
                failed_sources=0,
                total_observations=0,
                items=[],
            ),
            added_files=[],
        )

    monkeypatch.setattr(ask_mod, "quick_search_and_ingest", _zero_sources_search)
    ledger = RealCallLedger(max_calls=8, storage_path=tmp_path / "ledger_zero.json")
    monkeypatch.setattr(ask_mod, "get_real_call_ledger", lambda **kwargs: ledger)

    res_zero = run_ask_workflow(
        ws_dir,
        "What is the CoWoS capacity outlook?",
        question_type=QuestionType.FACTUAL,
        depth=ResearchDepth.DEEP,
        fixture=hop1_pkg,
        review_fixture=hop1_rev,
        auto_search=True,
    )
    assert "6_SECOND_HOP_INGESTED" in res_zero.steps_completed
    assert "6_SECOND_HOP_NO_NEW_SOURCES" in res_zero.steps_completed
    assert res_zero.second_hop_run_id is None

    # Live-synthesis quota exhausted case (after Hop-2 ingests 1 source, only 1 call slot remains < 3)
    ws_dir2 = tmp_path / "ws_quota"
    init_workspace(ws_dir2, mode=WorkspaceMode.FIXTURE)
    item_q = _ingest_text(ws_dir2, tmp_path / "sq1", "note1.txt", q1, "cowos-q1")
    hq_pkg, hq_rev = _write_pkg_and_review(
        tmp_path,
        "hq1",
        claim_id="clm-cowos-q1",
        statement="CoWoS capacity reaches 75k WSPM in 2026.",
        quote=q1,
        item=item_q,
    )

    low_ledger = RealCallLedger(max_calls=1, storage_path=tmp_path / "ledger_low.json")

    def _one_source_search(workspace_path: Path, query: str, **kwargs: Any) -> QuickAddResult:
        return QuickAddResult(
            target_path=f"search:{query}",
            generated_manifest_path=str(workspace_path / "inbox" / "manifest.json"),
            manifest_id="m-one",
            total_files=1,
            successful_sources=1,
            failed_sources=0,
            total_observations=1,
            ingest_result=IngestResult(
                manifest_id="m-one",
                total_sources=1,
                successful_sources=1,
                failed_sources=0,
                total_observations=1,
                items=[],
            ),
            added_files=["inbox/hop.txt"],
        )

    monkeypatch.setattr(ask_mod, "quick_search_and_ingest", _one_source_search)
    monkeypatch.setattr(ask_mod, "get_real_call_ledger", lambda **kwargs: low_ledger)
    # Force non-fixture second_hop synthesis path via second_hop_synthesis=True & second_hop_fixture=None
    res_low = run_ask_workflow(
        ws_dir2,
        "What is the CoWoS capacity outlook?",
        question_type=QuestionType.FACTUAL,
        depth=ResearchDepth.DEEP,
        fixture=hq_pkg,
        review_fixture=hq_rev,
        second_hop_fixture=None,
        auto_search=True,
    )
    assert "6_SECOND_HOP_SYNTHESIS_PENDING" in res_low.steps_completed


def test_slash_commands_renders_second_hop_committed_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dir = tmp_path / "ws_tui_hop2"
    init_workspace(ws_dir, mode=WorkspaceMode.FIXTURE)
    buf = StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    handler = InteractiveShellSession(
        workspace_path=ws_dir, console=console, lang="zh", confirm_commit=False
    )
    fake_res = AskWorkflowResult(
        run_id="run-hop1",
        contract_id="ctr-hop1",
        question="Q",
        question_type="FACTUAL",
        depth="DEEP",
        base_state_version=0,
        permitted_snapshots_count=2,
        executor_mode="fixture",
        executor_identity="fixture:hop1.json",
        reviewer_identity="fixture-reviewer",
        proposed_claims_count=1,
        proposed_theses_count=1,
        second_hop_queries_used=["ABF substrate yield [bracket]"],
        second_hop_ingested_sources=1,
        second_hop_run_id="run-hop2",
        second_hop_resolution="COMMITTED",
        second_hop_commit_disposition="COMMITTED",
        second_hop_claims_count=1,
        second_hop_theses_count=1,
        review_verdict="PASS",
        lifecycle="COMPLETED",
        stage="DONE",
        resolution="COMMITTED",
        commit_disposition="COMMITTED",
        resulting_state_version=2,
        steps_completed=[
            "1_CONTRACT_PLANNED",
            "2_EXECUTOR_COMPLETED",
            "3_INDEPENDENT_REVIEW_COMPLETED",
            "4_QA_GATE_EVALUATED",
            "5_STATE_COMMITTED",
            "6_SECOND_HOP_INGESTED",
            "7_SECOND_HOP_SYNTHESIS_COMPLETED",
            "7_SECOND_HOP_COMMITTED",
        ],
    )
    monkeypatch.setattr(slash_mod, "run_ask_workflow", lambda *a, **k: fake_res)
    handler._cmd_ask(["--deep", "Q"])
    out = buf.getvalue()
    assert "6-7/7" in out
    assert "run-hop2" in out
