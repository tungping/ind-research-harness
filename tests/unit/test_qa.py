"""Unit tests for the Deterministic QA Engine and 5 quality gates."""

import hashlib
import json
from pathlib import Path

import pytest

from irh.application.ingest import ingest_manifest
from irh.application.planner import ContractPlanner
from irh.application.qa import QAEngine, QAVerdict, extract_clean_subset
from irh.application.review import build_blind_review_task, build_compare_review_task
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ConfidenceLevel, LinkRelation
from irh.contracts.research import QuestionType, ResearchDepth
from irh.contracts.result import (
    Citation,
    Completeness,
    ExecutionUsage,
    ProposedClaim,
    ProposedLink,
    ResultPackage,
)
from irh.contracts.review import (
    ReviewPhase,
    ReviewResult,
    ReviewResultItem,
    ReviewVerdict,
)
from irh.domain.common import WorkspaceMode
from irh.infrastructure.executors import capabilities as capabilities_mod
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import SourceSnapshotModel


def test_qa_engine_five_stages_pass(temp_dir: Path) -> None:
    ws_path = temp_dir / "qa_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # Ingest source
    data_dir = temp_dir / "data"
    data_dir.mkdir()
    (data_dir / "source.txt").write_text(
        "Packaging yield achieved 88% in test run.", encoding="utf-8"
    )
    manifest = {
        "manifest_id": "m-qa",
        "sources": [
            {
                "path": "source.txt",
                "source_type": "txt",
                "publisher": "ComputeCo-A",
                "canonical_locator": "https://example.com/yield",
                "identity_key": "comp:yield:1",
                "published_at": "2026-08-01",
            }
        ],
    }
    (data_dir / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "source-manifest.json")
    item_res = ingest_res.items[0]
    assert item_res.source_id is not None
    assert item_res.snapshot_id is not None

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What was the packaging yield?",
        question_type=QuestionType.FACTUAL,
    )

    # Build valid result package
    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-yield",
                title="Yield Result",
                statement="Packaging yield achieved 88%",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=item_res.source_id,
                        snapshot_id=item_res.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Packaging yield achieved 88%",
                    )
                ],
            )
        ],
        usage=ExecutionUsage(tokens_used=50, cost_usd="0", external_calls=0),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()

    assert report.overall_verdict == QAVerdict.PASS
    assert len(report.checks) >= 5


def test_qa_rejects_missing_quote_and_confidence_ceiling(temp_dir: Path) -> None:
    ws_path = temp_dir / "qa_ws_fail"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What was the yield?",
        question_type=QuestionType.FACTUAL,
    )

    # 1. Self-referential link
    # 2. Single source claiming HIGH confidence
    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-1",
                title="Bad Claim",
                statement="Unverified assertion",
                confidence=ConfidenceLevel.HIGH,  # Ceiling violation (single source)
                citations=[
                    Citation(
                        source_id="non-permitted-src",
                        snapshot_id="non-existent-snap",
                        locator="p.99",
                        text_hash="xyz",
                        quote="Non-existent quote",
                    )
                ],
            )
        ],
        proposed_links=[
            ProposedLink(
                source_id="clm-1",
                target_id="clm-1",  # Self link violation
                relation=LinkRelation.SUPPORTS,
            )
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()

    assert report.overall_verdict == QAVerdict.FAIL
    rule_ids = {c.rule_id for c in report.checks if c.verdict == QAVerdict.FAIL}
    assert "QA-SRC-02" in rule_ids  # Non-permitted source
    assert "QA-DIF-01" in rule_ids  # Self link
    assert "QA-DIF-02" in rule_ids  # Confidence ceiling violation


def test_extract_clean_subset_filtering() -> None:
    pkg = ResultPackage(
        contract_id="c1",
        contract_hash="hash",
        run_id="r1",
        executor_id="e1",
        completeness=Completeness.PARTIAL,
        requirement_manifest={"REQ-1": "MET"},
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-good",
                title="Good Claim",
                statement="Verified",
                confidence=ConfidenceLevel.MEDIUM,
            ),
            ProposedClaim(
                claim_id="clm-bad",
                title="Bad Claim",
                statement="Unverified",
                confidence=ConfidenceLevel.LOW,
            ),
        ],
        proposed_links=[
            ProposedLink(
                source_id="clm-good",
                target_id="clm-bad",
                relation=LinkRelation.SUPPORTS,
            )
        ],
    )

    clean, reasons = extract_clean_subset(pkg, failed_target_ids={"clm-bad"})
    assert len(clean.proposed_claims) == 1
    assert clean.proposed_claims[0].claim_id == "clm-good"
    assert len(clean.proposed_links) == 0  # Link to bad claim dropped
    assert "clm-bad" in reasons


def test_qa_dif02_treats_reprints_of_one_origin_as_one_source(temp_dir: Path) -> None:
    """Two carriers quoting the same underlying report are one independent source."""
    ws_path = temp_dir / "qa_ws_dif02"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What did the TrendForce contract-price report say?",
        question_type=QuestionType.FACTUAL,
    )

    def _citation(source_id: str, reported_origin: str | None) -> Citation:
        return Citation(
            source_id=source_id,
            snapshot_id=f"snap-{source_id}",
            locator="p.1",
            text_hash="dummy",
            quote="Contract prices rose 12% quarter over quarter.",
            reported_origin=reported_origin,
        )

    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-reprint",
                title="Reprinted Report",
                statement="Contract prices rose 12% QoQ.",
                confidence=ConfidenceLevel.HIGH,
                citations=[
                    _citation("src-carrier-a", "TrendForce 2026-10 DRAM contract price report"),
                    _citation("src-carrier-b", " trendforce 2026-10 dram contract price report "),
                ],
            ),
            ProposedClaim(
                claim_id="clm-whitespace-origin",
                title="Whitespace Origin",
                statement="Contract prices rose 12% QoQ.",
                confidence=ConfidenceLevel.HIGH,
                citations=[
                    _citation("src-carrier-a", "   "),
                    _citation("src-carrier-b", None),
                ],
            ),
            ProposedClaim(
                claim_id="clm-independent",
                title="Independent Confirmation",
                statement="Contract prices rose 12% QoQ.",
                confidence=ConfidenceLevel.HIGH,
                citations=[
                    _citation("src-carrier-a", "TrendForce 2026-10 DRAM contract price report"),
                    _citation("src-exchange-filing", None),
                ],
            ),
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()

    dif_checks = {c.target_id: c for c in report.checks if c.rule_id == "QA-DIF-02"}
    assert dif_checks["clm-reprint"].verdict == QAVerdict.FAIL
    assert "distinct reported origins: 1" in dif_checks["clm-reprint"].reason
    assert dif_checks["clm-independent"].verdict == QAVerdict.PASS
    assert dif_checks["clm-whitespace-origin"].verdict == QAVerdict.PASS


def test_qa_dif02_does_not_count_snippet_only_snapshots_as_independent(
    temp_dir: Path,
) -> None:
    """Discovery summaries cannot establish independent verification for HIGH."""
    ws_path = temp_dir / "qa_ws_snippet_only"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    texts = [
        "[Web search snippet only] Contract prices rose 12% QoQ.",
        "[Web search snippet only] DRAM contract prices climbed 12% QoQ.",
    ]
    data_dir = temp_dir / "snippet_data"
    data_dir.mkdir()
    for index, text in enumerate(texts):
        (data_dir / f"carrier-{index}.txt").write_text(text, encoding="utf-8")
    manifest = {
        "manifest_id": "m-snippets",
        "sources": [
            {
                "path": f"carrier-{index}.txt",
                "source_type": "txt",
                "publisher": f"Carrier {index}",
                "canonical_locator": f"https://example.com/carrier-{index}",
                "identity_key": f"snippet:carrier-{index}",
                "published_at": "2026-10-18",
                "provenance": "irh_web_search_snippet_only",
            }
            for index in range(len(texts))
        ],
    }
    (data_dir / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "source-manifest.json")
    assert len(ingest_res.items) == 2

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What happened to DRAM contract prices?",
        question_type=QuestionType.FACTUAL,
    )

    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-snippet-high",
                title="Snippet Agreement",
                statement="DRAM contract prices rose 12% QoQ.",
                confidence=ConfidenceLevel.HIGH,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote=texts[index],
                    )
                    for index, item in enumerate(ingest_res.items)
                ],
            )
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()

    dif_checks = {c.target_id: c for c in report.checks if c.rule_id == "QA-DIF-02"}
    assert dif_checks["clm-snippet-high"].verdict == QAVerdict.FAIL
    assert "distinct reported origins: 0" in dif_checks["clm-snippet-high"].reason


def test_qa_rev10_multi_source_approve_quotes_and_fabricated_quote_rejection(
    temp_dir: Path,
) -> None:
    """QA-REV-10 passes when each APPROVE quote matches at least one verified CAS source."""
    ws_path = temp_dir / "qa_ws_rev10"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    texts = [
        "Alpha packaging yield reached 91% in Q3.",
        "Beta substrate capacity expanded by 15% in Q3.",
    ]
    data_dir = temp_dir / "rev10_data"
    data_dir.mkdir()
    for idx, text in enumerate(texts):
        (data_dir / f"src-{idx}.txt").write_text(text, encoding="utf-8")
    manifest = {
        "manifest_id": "m-rev10",
        "sources": [
            {
                "path": f"src-{idx}.txt",
                "source_type": "txt",
                "publisher": f"Pub-{idx}",
                "canonical_locator": f"https://example.com/rev10-{idx}",
                "identity_key": f"rev10:{idx}",
                "published_at": "2026-08-01",
            }
            for idx in range(len(texts))
        ],
    }
    (data_dir / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "source-manifest.json")
    assert len(ingest_res.items) == 2

    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    sf = get_session_factory(engine)
    materials: dict[str, dict[str, str]] = {}
    snap_hashes: dict[str, str] = {}
    try:
        with sf() as sess:
            for idx, item in enumerate(ingest_res.items):
                assert item.source_id is not None and item.snapshot_id is not None
                snap = sess.get(SourceSnapshotModel, item.snapshot_id)
                assert snap is not None
                art_hash = hashlib.sha256(texts[idx].encode("utf-8")).hexdigest()
                assert art_hash in {snap.raw_hash, snap.normalized_hash}
                snap_hashes[item.source_id] = art_hash
                materials[item.source_id] = {
                    "snapshot_id": item.snapshot_id,
                    "artifact_hash": art_hash,
                    "text": texts[idx],
                }
    finally:
        engine.dispose()

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="Why did yield and capacity change in Q3?",
        question_type=QuestionType.CAUSAL,
        depth=ResearchDepth.DEEP,
    )
    planner.engine.dispose()

    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-alpha",
                title="Alpha Yield",
                statement="Alpha packaging yield reached 91% in Q3.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=ingest_res.items[0].source_id or "",
                        snapshot_id=ingest_res.items[0].snapshot_id or "",
                        locator="p.1",
                        text_hash=snap_hashes[ingest_res.items[0].source_id or ""],
                        quote=texts[0],
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-beta",
                title="Beta Capacity",
                statement="Beta substrate capacity expanded by 15% in Q3.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=ingest_res.items[1].source_id or "",
                        snapshot_id=ingest_res.items[1].snapshot_id or "",
                        locator="p.1",
                        text_hash=snap_hashes[ingest_res.items[1].source_id or ""],
                        quote=texts[1],
                    )
                ],
            ),
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    blind_task = build_blind_review_task(ws_path, contract)
    blind_res = ReviewResult(
        result_id="rr-blind-rev10",
        task_id=blind_task.task_id,
        task_hash=blind_task.compute_hash(),
        reviewer_id="real-reviewer",
        phase=ReviewPhase.BLIND,
        verdict=ReviewVerdict.APPROVE,
        items=[],
        material_access="local_permitted_artifacts",
        simulated=False,
        created_at="2026-09-01T10:00:00Z",
    )
    compare_task = build_compare_review_task(
        ws_path, contract, pkg, blind_review_hash=blind_res.compute_hash()
    )
    compare_res = ReviewResult(
        result_id="rr-compare-rev10",
        task_id=compare_task.task_id,
        task_hash=compare_task.compute_hash(),
        reviewer_id="real-reviewer",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id="clm-alpha",
                verdict=ReviewVerdict.APPROVE,
                rule_id="QA-REV-03",
                reason="Verified against source 0.",
                citations=[texts[0]],
            ),
            ReviewResultItem(
                target_id="clm-beta",
                verdict=ReviewVerdict.APPROVE,
                rule_id="QA-REV-03",
                reason="Verified against source 1.",
                citations=[texts[1]],
            ),
        ],
        material_access="local_permitted_artifacts",
        simulated=False,
        created_at="2026-09-01T10:05:00Z",
    )
    (ws_path / "review_materials").mkdir(parents=True, exist_ok=True)
    (ws_path / "review_materials" / f"{compare_res.result_id}.json").write_text(
        json.dumps(materials), encoding="utf-8"
    )

    qa = QAEngine(ws_path)
    pass_report = qa.evaluate(contract, pkg, compare_res, require_independent_review=True)
    assert pass_report.overall_verdict == QAVerdict.PASS
    assert not any(
        c.rule_id == "QA-REV-10" and c.verdict == QAVerdict.FAIL for c in pass_report.checks
    )

    # Now fail when a cited quote is absent from all verified sources
    compare_res.items[1].citations = ["Quote not present in any verified source."]
    fail_report = qa.evaluate(contract, pkg, compare_res, require_independent_review=True)
    qa.close()

    assert fail_report.overall_verdict == QAVerdict.FAIL
    rev10_fails = [
        c for c in fail_report.checks if c.rule_id == "QA-REV-10" and c.verdict == QAVerdict.FAIL
    ]
    assert len(rev10_fails) == 1
    assert "not an exact substring of CAS material" in rev10_fails[0].reason


def test_qa_dif02_rejects_single_source_id_spoofing_multiple_origins(temp_dir: Path) -> None:
    """Single source_id with two different reported_origin citations cannot claim HIGH."""
    ws_path = temp_dir / "qa_ws_dif02_spoof"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What happened to wafer starts?",
        question_type=QuestionType.FACTUAL,
    )
    planner.engine.dispose()

    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-origin-spoof",
                title="Origin Spoof",
                statement="Wafer starts rose 10%.",
                confidence=ConfidenceLevel.HIGH,
                citations=[
                    Citation(
                        source_id="src-single",
                        snapshot_id="snap-single",
                        locator="p.1",
                        text_hash="dummy",
                        quote="Wafer starts rose 10%.",
                        reported_origin="Origin Alpha",
                    ),
                    Citation(
                        source_id="src-single",
                        snapshot_id="snap-single",
                        locator="p.2",
                        text_hash="dummy",
                        quote="Wafer starts rose 10%.",
                        reported_origin="Origin Beta",
                    ),
                ],
            )
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()

    dif_checks = {c.target_id: c for c in report.checks if c.rule_id == "QA-DIF-02"}
    assert dif_checks["clm-origin-spoof"].verdict == QAVerdict.FAIL
    assert "distinct source_ids: 1" in dif_checks["clm-origin-spoof"].reason


def test_qa_src09_blocks_snippet_only_snapshots_for_medium_and_low_claims(
    temp_dir: Path,
) -> None:
    """QA-SRC-09 fails MEDIUM and LOW claims citing irh_web_search_snippet_only snapshots."""
    ws_path = temp_dir / "qa_ws_src09"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    snippet_text = "[Web search snippet only] HBM4 sampling begins in 2026."
    data_dir = temp_dir / "src09_data"
    data_dir.mkdir()
    (data_dir / "snippet.txt").write_text(snippet_text, encoding="utf-8")
    manifest = {
        "manifest_id": "m-src09",
        "sources": [
            {
                "path": "snippet.txt",
                "source_type": "txt",
                "publisher": "SearchSnippet",
                "canonical_locator": "https://example.com/snippet-hbm4",
                "identity_key": "snippet:hbm4",
                "published_at": "2026-08-01",
                "provenance": "irh_web_search_snippet_only",
            }
        ],
    }
    (data_dir / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "source-manifest.json")
    item = ingest_res.items[0]
    assert item.source_id is not None and item.snapshot_id is not None

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="When does HBM4 sampling begin?",
        question_type=QuestionType.FACTUAL,
    )
    planner.engine.dispose()

    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-snippet-med",
                title="HBM4 Medium",
                statement="HBM4 sampling begins in 2026.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote=snippet_text,
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-snippet-low",
                title="HBM4 Low",
                statement="HBM4 sampling begins in 2026.",
                confidence=ConfidenceLevel.LOW,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote=snippet_text,
                    )
                ],
            ),
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()

    assert report.overall_verdict == QAVerdict.FAIL
    src09_targets = {
        c.target_id
        for c in report.checks
        if c.rule_id == "QA-SRC-09" and c.verdict == QAVerdict.FAIL
    }
    assert src09_targets == {"clm-snippet-med", "clm-snippet-low"}


def test_qa_rev08_dynamic_live_model_accepted_and_fixture_reviewer_rejected_in_offline(
    temp_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """QA-REV-08 accepts live-discovered models and rejects fixture reviewers in OFFLINE mode."""
    ws_path = temp_dir / "qa_ws_rev08"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    data_dir = temp_dir / "rev08_data"
    data_dir.mkdir()
    quote = "Wafer equipment orders increased 18%."
    (data_dir / "source.txt").write_text(quote, encoding="utf-8")
    manifest = {
        "manifest_id": "m-rev08",
        "sources": [
            {
                "path": "source.txt",
                "source_type": "txt",
                "publisher": "EquipPub",
                "canonical_locator": "https://example.com/equip",
                "identity_key": "equip:1",
                "published_at": "2026-08-01",
            }
        ],
    }
    (data_dir / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "source-manifest.json")
    item = ingest_res.items[0]
    assert item.source_id is not None and item.snapshot_id is not None

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="Why did wafer equipment orders increase?",
        question_type=QuestionType.CAUSAL,
        depth=ResearchDepth.DEEP,
    )
    planner.engine.dispose()

    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-equip",
                title="Equipment Orders",
                statement=quote,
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
        usage=ExecutionUsage(),
        simulated=False,
    )

    blind_task = build_blind_review_task(ws_path, contract)
    blind_res = ReviewResult(
        result_id="rr-blind-rev08",
        task_id=blind_task.task_id,
        task_hash=blind_task.compute_hash(),
        reviewer_id="opencode-live-discovered-model-v9",
        phase=ReviewPhase.BLIND,
        verdict=ReviewVerdict.APPROVE,
        items=[],
        material_access="local_permitted_artifacts",
        simulated=False,
        created_at="2026-09-01T10:00:00Z",
    )
    compare_task = build_compare_review_task(
        ws_path, contract, pkg, blind_review_hash=blind_res.compute_hash()
    )

    monkeypatch.setattr(
        capabilities_mod,
        "discover_live_provider_models",
        lambda prov, include_cli_probe=False, force_refresh=False: (
            ["live-discovered-model-v9"] if prov == "opencode" else []
        ),
    )

    live_review = ReviewResult(
        result_id="rr-compare-live-rev08",
        task_id=compare_task.task_id,
        task_hash=compare_task.compute_hash(),
        reviewer_id="opencode-live-discovered-model-v9",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id="clm-equip",
                verdict=ReviewVerdict.APPROVE,
                rule_id="QA-REV-03",
                reason="Verified quote.",
                citations=[quote],
            )
        ],
        material_access="local_permitted_artifacts",
        simulated=False,
        created_at="2026-09-01T10:05:00Z",
    )

    qa = QAEngine(ws_path)
    live_report = qa.evaluate(contract, pkg, live_review)
    assert live_report.overall_verdict == QAVerdict.PASS
    assert not any(
        c.rule_id == "QA-REV-08" and c.verdict == QAVerdict.FAIL for c in live_report.checks
    )

    fixture_review = live_review.model_copy(
        update={"result_id": "rr-compare-fix-rev08", "reviewer_id": "fixture-reviewer"}
    )
    fix_report = qa.evaluate(contract, pkg, fixture_review)
    qa.close()

    assert fix_report.overall_verdict == QAVerdict.FAIL
    rev08_fails = [
        c for c in fix_report.checks if c.rule_id == "QA-REV-08" and c.verdict == QAVerdict.FAIL
    ]
    assert len(rev08_fails) == 1
    assert "Fixture reviewer identity 'fixture-reviewer'" in rev08_fails[0].reason
