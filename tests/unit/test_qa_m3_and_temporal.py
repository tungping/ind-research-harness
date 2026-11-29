"""Unit tests for M-5A mixed-timezone cutoffs and M-3 QA rule tightenings."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from irh.application.ingest import ingest_manifest
from irh.application.planner import (
    ContractPlanner,
    is_timestamp_after,
    is_timestamp_on_or_before,
    parse_iso_to_utc,
)
from irh.application.qa import QAEngine, QAVerdict
from irh.application.review import build_blind_review_task, build_compare_review_task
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
from irh.contracts.review import (
    ReviewPhase,
    ReviewResult,
    ReviewResultItem,
    ReviewVerdict,
)
from irh.domain.common import NumericFact, WorkspaceMode
from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
from irh.infrastructure.persistence.models import SourceSnapshotModel


def _ingest_single_source(
    ws_path: Path,
    tmp_dir: Path,
    *,
    name: str,
    text: str,
    published_at: str,
    publisher: str = "TestPub",
) -> tuple[str, str, str]:
    data_dir = tmp_dir / f"data_{name}"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / f"{name}.txt").write_text(text, encoding="utf-8")
    manifest = {
        "manifest_id": f"m-{name}",
        "sources": [
            {
                "path": f"{name}.txt",
                "source_type": "txt",
                "publisher": publisher,
                "canonical_locator": f"https://example.com/{name}",
                "identity_key": f"test:{name}",
                "published_at": published_at,
            }
        ],
    }
    manifest_path = data_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    res = ingest_manifest(ws_path, manifest_path)
    item = res.items[0]
    assert item.source_id is not None and item.snapshot_id is not None
    engine = create_sqlite_engine(ws_path / "state.sqlite3")
    try:
        sf = get_session_factory(engine)
        with sf() as sess:
            snap = sess.get(SourceSnapshotModel, item.snapshot_id)
            assert snap is not None
            return item.source_id, item.snapshot_id, snap.normalized_hash
    finally:
        engine.dispose()


def test_parse_iso_to_utc_and_mixed_timezone_helpers() -> None:
    assert parse_iso_to_utc("2026-10-21") == datetime(2026, 10, 21, 0, 0, 0, tzinfo=UTC)
    assert parse_iso_to_utc("2026-10-21", end_of_day_for_date_only=True) == datetime(
        2026, 10, 21, 23, 59, 59, 999999, tzinfo=UTC
    )
    assert parse_iso_to_utc("2026-10-21T01:00:00+08:00") == datetime(
        2026, 10, 20, 17, 0, 0, tzinfo=UTC
    )
    assert parse_iso_to_utc("2026-10-20T18:00:00Z") == datetime(2026, 10, 20, 18, 0, 0, tzinfo=UTC)
    assert parse_iso_to_utc("2026-10-20T18:00:00") == datetime(2026, 10, 20, 18, 0, 0, tzinfo=UTC)
    assert parse_iso_to_utc("not-a-timestamp") is None

    # 2026-10-21T01:00:00+08:00 == 2026-10-20T17:00:00Z <= 2026-10-20T18:00:00+00:00
    assert is_timestamp_on_or_before("2026-10-21T01:00:00+08:00", "2026-10-20T18:00:00+00:00")
    assert not is_timestamp_after("2026-10-21T01:00:00+08:00", "2026-10-20T18:00:00+00:00")

    # 2026-10-21T01:00:00+00:00 > 2026-10-21T02:00:00+08:00 (which is 2026-10-20T18:00:00Z)
    assert is_timestamp_after("2026-10-21T01:00:00+00:00", "2026-10-21T02:00:00+08:00")
    assert not is_timestamp_on_or_before("2026-10-21T01:00:00+00:00", "2026-10-21T02:00:00+08:00")


def test_m5a_mixed_timezone_cutoffs_in_planner_and_qa(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_tz"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # Snapshot A: 2026-10-21T01:00:00+08:00 == 2026-10-20T17:00:00Z (BEFORE 18:00Z cutoff)
    src_a, snap_a, _ = _ingest_single_source(
        ws_path,
        temp_dir,
        name="snap_a",
        text="Alpha yield reached 90% in test run.",
        published_at="2026-10-21T01:00:00+08:00",
    )
    # Snapshot B: 2026-10-20T19:00:00-05:00 == 2026-10-21T00:00:00Z (AFTER 18:00Z cutoff)
    src_b, snap_b, _ = _ingest_single_source(
        ws_path,
        temp_dir,
        name="snap_b",
        text="Beta yield reached 92% in test run.",
        published_at="2026-10-20T19:00:00-05:00",
    )

    planner = ContractPlanner(ws_path)
    contract_utc = planner.plan_contract(
        question="What was the yield?",
        question_type=QuestionType.FACTUAL,
        cutoff_iso="2026-10-20T18:00:00+00:00",
    )
    planner.engine.dispose()

    assert src_a in contract_utc.permitted_source_ids
    assert src_b not in contract_utc.permitted_source_ids

    # Now test QAEngine mixed-timezone valid_from vs knowledge_cutoff:
    # Claim 1 has valid_from="2026-10-21T01:00:00+08:00" (17:00Z <= 18:00Z) -> PASS
    # Claim 2 has valid_from="2026-10-21T01:00:00+00:00" against cutoff "2026-10-21T02:00:00+08:00" (18:00Z) -> FAIL QA-SRC-02
    planner2 = ContractPlanner(ws_path)
    contract_plus8 = planner2.plan_contract(
        question="What was Alpha yield?",
        question_type=QuestionType.FACTUAL,
        cutoff_iso="2026-10-21T02:00:00+08:00",  # == 2026-10-20T18:00:00Z
    )
    planner2.engine.dispose()

    pkg = ResultPackage(
        contract_id=contract_plus8.contract_id,
        contract_hash=contract_plus8.compute_hash(),
        run_id=contract_plus8.run_id,
        executor_id="exec-tz",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract_plus8.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-tz-ok",
                title="Pre-cutoff Claim (+08:00)",
                statement="Alpha yield reached 90% in test run.",
                confidence=ConfidenceLevel.MEDIUM,
                valid_from="2026-10-21T01:00:00+08:00",  # 2026-10-20T17:00:00Z <= 18:00Z
                citations=[
                    Citation(
                        source_id=src_a,
                        snapshot_id=snap_a,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Alpha yield reached 90% in test run.",
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-tz-leak",
                title="Post-cutoff Claim (+00:00)",
                statement="Alpha yield reached 90% in test run.",
                confidence=ConfidenceLevel.MEDIUM,
                valid_from="2026-10-21T01:00:00+00:00",  # 2026-10-21T01:00:00Z > 2026-10-20T18:00:00Z
                citations=[
                    Citation(
                        source_id=src_a,
                        snapshot_id=snap_a,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Alpha yield reached 90% in test run.",
                    )
                ],
            ),
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract_plus8, pkg, persist=False)
    qa.close()

    assert report.overall_verdict == QAVerdict.FAIL
    src02_fails = {
        c.target_id
        for c in report.checks
        if c.rule_id == "QA-SRC-02" and c.verdict == QAVerdict.FAIL
    }
    assert "clm-tz-leak" in src02_fails
    assert "clm-tz-ok" not in src02_fails
    assert snap_b  # keep snap_b referenced cleanly


def test_m3_qa_src05_rejects_whitespace_only_quote(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_src05"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # Even when source text itself contains spaces, whitespace-only quote must fail QA-SRC-05.
    src_id, snap_id, _ = _ingest_single_source(
        ws_path,
        temp_dir,
        name="src05",
        text="Alpha   Beta yield reached 88%.",
        published_at="2026-08-01",
    )
    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(question="Yield?", question_type=QuestionType.FACTUAL)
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
                claim_id="clm-ws-quote",
                title="Whitespace Quote",
                statement="Alpha Beta yield reached 88%.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="   ",
                    )
                ],
            )
        ],
        usage=ExecutionUsage(),
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg, persist=False)
    qa.close()

    assert report.overall_verdict == QAVerdict.FAIL
    src05_fails = [
        c for c in report.checks if c.rule_id == "QA-SRC-05" and c.verdict == QAVerdict.FAIL
    ]
    assert len(src05_fails) == 1
    assert "whitespace-only" in src05_fails[0].reason.lower()


def test_m3_qa_src08_fails_missing_valid_from_in_patent_prior_art(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_patent_missing_vf"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE, domain="patent-tech-dd")

    src_id, snap_id, _ = _ingest_single_source(
        ws_path,
        temp_dir,
        name="pat_d1",
        text="Prior art reference D1 discloses a 1500 nm optical waveguide.",
        published_at="2023-11-20",
        publisher="USPTO",
    )
    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="Does D1 anticipate Claim 1?",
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
                claim_id="clm-missing-priority",
                title="Prior art D1 anticipates Claim 1",
                statement="Prior art reference D1 discloses a 1500 nm optical waveguide.",
                confidence=ConfidenceLevel.MEDIUM,
                valid_from=None,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Prior art reference D1 discloses a 1500 nm optical waveguide.",
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-non-prior-art",
                title="Waveguide Dimension Summary",
                statement="Reference D1 discloses a 1500 nm optical waveguide.",
                confidence=ConfidenceLevel.MEDIUM,
                valid_from=None,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Prior art reference D1 discloses a 1500 nm optical waveguide.",
                    )
                ],
            ),
        ],
        usage=ExecutionUsage(),
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg, persist=False)
    qa.close()

    assert report.overall_verdict == QAVerdict.FAIL
    src08_fails = [
        c for c in report.checks if c.rule_id == "QA-SRC-08" and c.verdict == QAVerdict.FAIL
    ]
    assert len(src08_fails) == 1
    assert src08_fails[0].target_id == "clm-missing-priority"
    assert src08_fails[0].stage == "SOURCE_AND_QUOTE_VALIDATION"
    assert "valid_from" in src08_fails[0].reason


def test_m3_qa_num01_bare_basis_bypass_rejected_and_multimetric_guard_passes(
    temp_dir: Path,
) -> None:
    ws_path = temp_dir / "ws_num01"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    src_id, snap_id, _ = _ingest_single_source(
        ws_path,
        temp_dir,
        name="num01_src",
        text="Micron reported 15 kWSPM capacity and 18% market share in 2025Q3.",
        published_at="2025-11-01",
        publisher="Micron",
    )
    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="Capacity and share?", question_type=QuestionType.FACTUAL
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
                claim_id="clm-bare-extrapolated",
                title="Bare extrapolated basis",
                statement="Projected Q4 capacity is 20 kWSPM.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="15 kWSPM",
                        numeric_fact=NumericFact(
                            raw_text="15 kWSPM", value="15", unit="kWSPM", period="2025Q3"
                        ),
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="20 kWSPM",
                        value="20",
                        unit="kWSPM",
                        period="2025Q4",
                        basis="extrapolated:",
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-bare-conversion",
                title="Bare conversion basis",
                statement="Capacity is 20 USD.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="15 kWSPM",
                        numeric_fact=NumericFact(
                            raw_text="15 kWSPM", value="15", unit="kWSPM", period="2025Q3"
                        ),
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="20 USD",
                        value="20",
                        unit="USD",
                        period="2025Q3",
                        basis="conversion: ---",
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-multimetric-ok",
                title="Multi-metric Capacity and Share",
                statement="Micron reported 15000 WSPM capacity and 18% share in 2025Q3.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="15 kWSPM",
                        numeric_fact=NumericFact(
                            raw_text="15 kWSPM", value="15", unit="kWSPM", period="2025Q3"
                        ),
                    ),
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="18%",
                        numeric_fact=NumericFact(
                            raw_text="18%", value="18", unit="%", period="2025Q3"
                        ),
                    ),
                ],
                numeric_facts=[
                    NumericFact(raw_text="15000 WSPM", value="15000", unit="WSPM", period="2025Q3"),
                    NumericFact(raw_text="18%", value="18", unit="%", period="2025Q3"),
                ],
            ),
        ],
        usage=ExecutionUsage(),
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg, persist=False)
    qa.close()

    num01 = {c.target_id: c for c in report.checks if c.rule_id == "QA-NUM-01"}
    assert num01["clm-bare-extrapolated"].verdict == QAVerdict.FAIL
    assert num01["clm-bare-conversion"].verdict == QAVerdict.FAIL
    assert num01["clm-multimetric-ok"].verdict == QAVerdict.PASS


def test_m3_qa_num02_distinct_segments_and_same_entity_dedup(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_num02"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    src_id, snap_id, _ = _ingest_single_source(
        ws_path,
        temp_dir,
        name="num02_src",
        text=(
            "SK Hynix HBM market share reached 60% in 2025Q4. "
            "TSMC foundry market share reached 65% in 2025Q4, while another estimate said 64%."
        ),
        published_at="2026-01-10",
    )
    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(question="Segment shares?", question_type=QuestionType.FACTUAL)
    planner.engine.dispose()

    # Separate segments (HBM 60% + Foundry 65%) AND duplicate TSMC foundry across two claims (65% vs 64%) -> PASS
    pkg_pass = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-hbm-60",
                title="SK Hynix HBM Market Share",
                statement="SK Hynix HBM market share reached 60% in 2025Q4.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="SK Hynix HBM market share reached 60% in 2025Q4.",
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="SK Hynix HBM market share 60%",
                        value="60",
                        unit="%",
                        period="2025Q4",
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-foundry-65",
                title="TSMC Foundry Market Share",
                statement="TSMC foundry market share reached 65% in 2025Q4.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="TSMC foundry market share reached 65% in 2025Q4",
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="TSMC foundry market share 65%",
                        value="65",
                        unit="%",
                        period="2025Q4",
                    )
                ],
            ),
            ProposedClaim(
                claim_id="clm-foundry-64",
                title="TSMC Foundry Market Share (Alt)",
                statement="TSMC foundry market share was 64% in 2025Q4.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="another estimate said 64%.",
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="TSMC foundry market share 64%",
                        value="64",
                        unit="%",
                        period="2025Q4",
                    )
                ],
            ),
        ],
        usage=ExecutionUsage(),
    )

    # Same segment exceeding 100.5% (HBM 60% + Samsung HBM 45% = 105%) -> FAIL
    pkg_fail = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            pkg_pass.proposed_claims[0],
            ProposedClaim(
                claim_id="clm-hbm-45",
                title="Samsung HBM Market Share",
                statement="Samsung HBM market share reached 45% in 2025Q4.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="SK Hynix HBM market share reached 60% in 2025Q4.",
                    )
                ],
                numeric_facts=[
                    NumericFact(
                        raw_text="Samsung HBM market share 45%",
                        value="45",
                        unit="%",
                        period="2025Q4",
                    )
                ],
            ),
        ],
        usage=ExecutionUsage(),
    )

    qa = QAEngine(ws_path)
    pass_report = qa.evaluate(contract, pkg_pass, persist=False)
    fail_report = qa.evaluate(contract, pkg_fail, persist=False)
    qa.close()

    assert pass_report.overall_verdict == QAVerdict.PASS
    assert not any(
        c.rule_id == "QA-NUM-02" and c.verdict == QAVerdict.FAIL for c in pass_report.checks
    )

    assert fail_report.overall_verdict == QAVerdict.FAIL
    num02_fails = [
        c for c in fail_report.checks if c.rule_id == "QA-NUM-02" and c.verdict == QAVerdict.FAIL
    ]
    assert len(num02_fails) == 2
    assert "sum to 105% (> 100.5%)" in num02_fails[0].reason


def test_m3_qa_rev03_isolated_from_stage2_failure(temp_dir: Path) -> None:
    ws_path = temp_dir / "ws_rev03"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    src_id, snap_id, _ = _ingest_single_source(
        ws_path,
        temp_dir,
        name="rev03_src",
        text="Actual verified sentence in source.",
        published_at="2026-08-01",
    )
    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="Why did it happen?",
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
                claim_id="clm-bad-quote",
                title="Bad Quote Claim",
                statement="Actual verified sentence in source.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=src_id,
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote="Non-matching quote triggers Stage 2 QA-SRC-05 FAIL",
                    )
                ],
            )
        ],
        usage=ExecutionUsage(),
    )

    blind_task = build_blind_review_task(ws_path, contract)
    blind_res = ReviewResult(
        result_id="rr-blind-rev03",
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
        result_id="rr-compare-rev03",
        task_id=compare_task.task_id,
        task_hash=compare_task.compute_hash(),
        reviewer_id="real-reviewer",
        phase=ReviewPhase.COMPARE,
        verdict=ReviewVerdict.APPROVE,
        items=[
            ReviewResultItem(
                target_id="clm-bad-quote",
                verdict=ReviewVerdict.APPROVE,
                rule_id="QA-REV-03",
                reason="Semantically coherent.",
                citations=["Actual verified sentence in source."],
            )
        ],
        material_access="local_permitted_artifacts",
        simulated=False,
        created_at="2026-09-01T10:05:00Z",
    )

    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg, compare_res, persist=False)
    qa.close()

    assert report.overall_verdict == QAVerdict.FAIL
    assert any(c.rule_id == "QA-SRC-05" and c.verdict == QAVerdict.FAIL for c in report.checks)
    rev03_checks = [c for c in report.checks if c.rule_id == "QA-REV-03"]
    assert len(rev03_checks) == 1
    assert rev03_checks[0].verdict == QAVerdict.PASS
