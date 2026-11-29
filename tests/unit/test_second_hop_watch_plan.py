"""Unit tests for P1-4 F2 watch_plan + ask_workflow 2-hop targeted retrieval closed loop."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import irh.application.ask_workflow as ask_mod
import irh.infrastructure.executors.call_ledger as call_ledger_mod
from irh.application.ask_workflow import run_ask_workflow
from irh.application.ingest import IngestResult, ingest_manifest
from irh.application.quick_add import QuickAddResult
from irh.application.watch_plan import select_second_hop_work_items
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ConfidenceLevel, ObjectKind
from irh.contracts.research import QuestionType, ResearchDepth
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ProposedThesis,
    ResultPackage,
)
from irh.contracts.watch import WatchPlanResult, WatchQueryReason, WatchResearchMode, WatchWorkItem
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors.call_ledger import RealCallLedger


def test_select_second_hop_work_items_filters_and_caps_top_two() -> None:
    items = [
        WatchWorkItem(
            work_item_id="watch-item-" + ("1" * 24),
            query="Question item",
            reason=WatchQueryReason.UNRESOLVED_QUESTION,
            source_object_type=ObjectKind.QUESTION,
            source_object_id="q-1",
            priority=1,
            sort_key="01|question|q-1",
            research_mode=WatchResearchMode.FACT_VERIFICATION,
            verification_steps=["s1"],
            completion_evidence=["e1"],
        ),
        WatchWorkItem(
            work_item_id="watch-item-" + ("2" * 24),
            query="Falsifier B",
            reason=WatchQueryReason.THESIS_FALSIFIER,
            source_object_type=ObjectKind.THESIS,
            source_object_id="ths-1",
            priority=3,
            sort_key="03|thesis|ths-1|b",
            research_mode=WatchResearchMode.FALSIFIER_SEARCH,
            verification_steps=["s2"],
            completion_evidence=["e2"],
        ),
        WatchWorkItem(
            work_item_id="watch-item-" + ("3" * 24),
            query="Gap A",
            reason=WatchQueryReason.EVIDENCE_GAP,
            source_object_type=ObjectKind.THESIS,
            source_object_id="ths-1",
            priority=2,
            sort_key="02|thesis|ths-1|a",
            research_mode=WatchResearchMode.EVIDENCE_COMPLETION,
            verification_steps=["s3"],
            completion_evidence=["e3"],
        ),
        WatchWorkItem(
            work_item_id="watch-item-" + ("4" * 24),
            query="Falsifier C",
            reason=WatchQueryReason.THESIS_FALSIFIER,
            source_object_type=ObjectKind.THESIS,
            source_object_id="ths-1",
            priority=4,
            sort_key="04|thesis|ths-1|c",
            research_mode=WatchResearchMode.FALSIFIER_SEARCH,
            verification_steps=["s4"],
            completion_evidence=["e4"],
        ),
    ]
    plan = WatchPlanResult(
        status="ok",
        topic_id="semiconductors-chips-memory",
        state_version=1,
        work_items=items,
        explanation="test",
    )
    selected = select_second_hop_work_items(plan, max_items=2)
    assert [i.query for i in selected] == ["Gap A", "Falsifier B"]


def _seed_workspace_and_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    ws_dir = tmp_path / "ws_deep"
    init_workspace(ws_dir, mode=WorkspaceMode.FIXTURE)

    data_dir = tmp_path / "src_data"
    data_dir.mkdir()
    quote = "CoWoS capacity reaches 75k WSPM in 2026 while substrate supply remains tight."
    (data_dir / "note.txt").write_text(quote, encoding="utf-8")
    manifest = {
        "manifest_id": "m-deep",
        "sources": [
            {
                "path": "note.txt",
                "source_type": "txt",
                "publisher": "FoundryNote",
                "canonical_locator": "https://example.com/cowos-note",
                "identity_key": "fn:cowos:2026",
                "published_at": "2026-09-01",
            }
        ],
    }
    (data_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_dir, data_dir / "manifest.json")
    item = ingest_res.items[0]

    pkg = ResultPackage(
        contract_id="placeholder",
        contract_hash="placeholder",
        run_id="placeholder",
        executor_id="fixture-exec",
        completeness=Completeness.COMPLETE,
        requirement_manifest={"REQ-FACTUAL-01": "MET", "REQ-FACTUAL-02": "MET"},
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-cowos-1",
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
                thesis_id="ths-cowos-tight",
                title="CoWoS tightness persists through 2026",
                statement="CoWoS capacity expansion is gated by ABF substrate supply.",
                confidence=ConfidenceLevel.MEDIUM,
                falsifiers=[
                    "Major customer cancels CoWoS allocation in 2H26",
                    "ABF substrate yield exceeds 95% across all tier-1 suppliers",
                ],
            )
        ],
        usage=ExecutionUsage(),
        simulated=True,
    )
    fixture_path = tmp_path / "pkg.json"
    fixture_path.write_text(pkg.model_dump_json(indent=2), encoding="utf-8")

    review_fixture_path = tmp_path / "rev.json"
    review_fixture_path.write_text(
        json.dumps(
            {
                "verdict": "APPROVE",
                "items": [
                    {
                        "target_id": "clm-cowos-1",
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
    return ws_dir, fixture_path, review_fixture_path


def test_ask_workflow_deep_executes_second_hop_and_respects_quota(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_dir, fixture_path, review_fixture_path = _seed_workspace_and_fixture(tmp_path)

    recorded_queries: list[str] = []

    def _fake_quick_search(
        workspace_path: Path,
        query: str,
        **kwargs: Any,
    ) -> QuickAddResult:
        recorded_queries.append(query)
        return QuickAddResult(
            target_path=f"search:{query}",
            generated_manifest_path=str(workspace_path / "inbox" / "manifest.json"),
            manifest_id="m-hop",
            total_files=1,
            successful_sources=1,
            failed_sources=0,
            total_observations=1,
            ingest_result=IngestResult(
                manifest_id="m-hop",
                total_sources=1,
                successful_sources=1,
                failed_sources=0,
                total_observations=1,
                items=[],
            ),
            added_files=["inbox/hop.html"],
        )

    monkeypatch.setattr(ask_mod, "quick_search_and_ingest", _fake_quick_search)
    ledger = RealCallLedger(max_calls=4, storage_path=tmp_path / "ledger.json")
    monkeypatch.setattr(call_ledger_mod, "_GLOBAL_CALL_LEDGER", ledger)

    res = run_ask_workflow(
        ws_dir,
        "What is the CoWoS capacity outlook?",
        question_type=QuestionType.FACTUAL,
        depth=ResearchDepth.DEEP,
        fixture=fixture_path,
        review_fixture=review_fixture_path,
        auto_search=True,
    )
    assert "5_STATE_COMMITTED" in res.steps_completed
    assert "6_SECOND_HOP_INGESTED" in res.steps_completed
    assert len(res.second_hop_queries_used) == 2
    assert res.second_hop_ingested_sources == 2
    assert any("ABF substrate yield" in q for q in res.second_hop_queries_used)
    assert any("cancels CoWoS allocation" in q for q in res.second_hop_queries_used)

    # Now test quota exhaustion: when ledger has 0 remaining calls, 2nd hop is skipped
    ws_dir2, fixture_path2, review_fixture_path2 = _seed_workspace_and_fixture(
        tmp_path / "exhausted"
    )
    exhausted_ledger = RealCallLedger(max_calls=1, workspace_path=ws_dir2)
    exhausted_ledger.acquire_call_slot(
        phase="RESEARCH", provider="codex", model="gpt-5.6-sol", bypass_opt_in_check=True
    )
    assert exhausted_ledger.remaining_calls == 0
    monkeypatch.setattr(call_ledger_mod, "_GLOBAL_CALL_LEDGER", exhausted_ledger)
    recorded_queries.clear()
    res2 = run_ask_workflow(
        ws_dir2,
        "What is the CoWoS capacity outlook?",
        question_type=QuestionType.FACTUAL,
        depth=ResearchDepth.DEEP,
        fixture=fixture_path2,
        review_fixture=review_fixture_path2,
        auto_search=True,
    )
    assert "6_SECOND_HOP_QUOTA_EXHAUSTED" in res2.steps_completed
    assert res2.second_hop_queries_used == []
