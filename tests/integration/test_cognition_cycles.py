"""Integration tests for 3-cycle continuous cognition, retraction cascade, and reporting.

Covers:
- Cycle 1: Independent new evidence & thesis establishment (COMMITTED)
- Cycle 2a: Evidence accepted but Thesis unchanged (COMMITTED, not NO_CHANGE) - A16
- Cycle 2b: Duplicate input / confirmed no-change (NO_CHANGE) - distinguished from NO_NEW_MATERIALS
- Cycle 3: Counter-evidence, retraction cascade to NEEDS_REVIEW (A07, A08), state explanation,
  and dynamic post-publication correction alerts on historical reports (A20).
"""

from __future__ import annotations

from pathlib import Path

from irh.application.reporting import ReportService
from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.contracts.canonical import (
    CanonicalLink,
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ConfidenceLevel,
    EvidencePayload,
    LinkRelation,
    ObjectKind,
    SnapshotPayload,
    SourcePayload,
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.diff import CommitDisposition, CreateRevisionOp, StateDiff
from irh.domain.common import NumericFact, TemporalPrecision, TemporalValue, WorkspaceMode


def test_three_cycle_continuous_cognition_and_retraction(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws_cycles"
    init_workspace(ws_dir, mode=WorkspaceMode.FIXTURE, topic_id="semiconductors-chips-memory")

    auth = StateAuthority(ws_dir)
    report_svc = ReportService(ws_dir)

    # =========================================================================
    # CYCLE 1: Establish Initial Thesis and Supporting Evidence (State v0 -> v1)
    # =========================================================================
    src_1 = CanonicalRevision(
        object_id="source-001",
        revision=1,
        kind=ObjectKind.SOURCE,
        topic_id="semiconductors-chips-memory",
        payload=SourcePayload(
            canonical_locator="https://sec.gov/filing-001",
            publisher="SEC",
            source_type="filing",
            identity_key="sec-nvda-10k",
        ).model_dump(),
    )
    snp_1 = CanonicalRevision(
        object_id="snp-001",
        revision=1,
        kind=ObjectKind.SOURCE_SNAPSHOT,
        topic_id="semiconductors-chips-memory",
        payload=SnapshotPayload(
            source_id="source-001",
            raw_artifact_hash="raw_hash_1",
            normalized_artifact_hash="norm_hash_1",
            published_at=TemporalValue(
                raw_text="2026-02-28",
                normalized_value="2026-02-28",
                precision=TemporalPrecision.DAY,
            ),
            provenance="regulatory",
            synthetic=True,
        ).model_dump(),
    )
    ev_1 = CanonicalRevision(
        object_id="ev-001",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=EvidencePayload(
            snapshot_id="snp-001",
            locator="filing#sec=datacenter",
            extracted_text="Accelerator revenue grew to $26B.",
            numeric_facts=[
                NumericFact(
                    raw_text="$26B",
                    value="26000000000",
                    unit="USD",
                    period="FY2026",
                    basis="GAAP",
                    scale="1",
                    source_locator="filing#sec=datacenter",
                )
            ],
        ).model_dump(),
    )
    clm_1 = CanonicalRevision(
        object_id="claim-001",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.HIGH,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="Datacenter Accelerators",
            statement="Accelerator segment revenue reached $26B in FY26.",
        ).model_dump(),
    )
    lnk_clm1_ev1 = CanonicalLink(
        owner_id="claim-001",
        owner_revision=1,
        target_id="ev-001",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="10-K financial table directly states segment revenue",
    )
    th_1 = CanonicalRevision(
        object_id="thesis-001",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.HIGH,
        payload=ThesisPayload(
            statement="Accelerator demand surge accelerates HBM memory content growth.",
            hypothesis="Hyperscaler accelerator deployment drives high-bandwidth memory allocations.",
            falsifiers=["Accelerator unit orders drop > 20%."],
        ).model_dump(),
    )
    lnk_th1_clm1 = CanonicalLink(
        owner_id="thesis-001",
        owner_revision=1,
        target_id="claim-001",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Revenue surge corroborates strong accelerator market absorption",
    )

    diff_c1 = StateDiff(
        diff_id="diff-cycle-1",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="cycle-1-key",
        operations=[
            CreateRevisionOp(revision=src_1),
            CreateRevisionOp(revision=snp_1),
            CreateRevisionOp(revision=ev_1),
            CreateRevisionOp(revision=clm_1, links=[lnk_clm1_ev1]),
            CreateRevisionOp(revision=th_1, links=[lnk_th1_clm1]),
        ],
        simulated=True,
    )
    out_1 = auth.submit_diff(diff_c1, run_id="run-cycle-1")
    assert out_1.disposition == CommitDisposition.COMMITTED
    assert out_1.resulting_state_version == 1

    # Build Report for Cycle 1
    rep_1 = report_svc.build_pulse_report(window="2026-09-01", run_id="run-cycle-1")
    assert rep_1.status == "SUCCESS"
    assert rep_1.state_version == 1

    # Verify Report 1 content
    rep1_text, _ = report_svc.view_report(rep_1.build_id)
    assert "thesis-001" in rep1_text
    assert "claim-001" in rep1_text
    assert "CHANGES_CONFIRMED" in rep1_text
    assert "行业事实与投资含义严格隔离" in rep1_text
    assert "未决 (UNRESOLVED)" in rep1_text

    # =========================================================================
    # CYCLE 2a: New Evidence Added but Thesis Remains Unchanged (State v1 -> v2)
    # Verifies A16: Must be COMMITTED, not NO_CHANGE!
    # =========================================================================
    ev_2 = CanonicalRevision(
        object_id="ev-002",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=EvidencePayload(
            snapshot_id="snp-001",
            locator="filing#sec=memory_procurement",
            extracted_text="Memory component purchase commitments increased 45%.",
        ).model_dump(),
    )
    clm_2 = CanonicalRevision(
        object_id="claim-002",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.HIGH,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="Memory Procurement",
            statement="Accelerator manufacturer expanded memory purchase commitments by 45%.",
        ).model_dump(),
    )
    lnk_clm2_ev2 = CanonicalLink(
        owner_id="claim-002",
        owner_revision=1,
        target_id="ev-002",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Purchase commitment note supports supply order expansion",
    )

    diff_c2a = StateDiff(
        diff_id="diff-cycle-2a",
        topic_id="semiconductors-chips-memory",
        base_state_version=1,
        policy_version="mvp-0.1-offline",
        idempotency_key="cycle-2a-key",
        operations=[
            CreateRevisionOp(revision=ev_2),
            CreateRevisionOp(revision=clm_2, links=[lnk_clm2_ev2]),
        ],
        simulated=True,
    )
    out_2a = auth.submit_diff(diff_c2a, run_id="run-cycle-2a")
    # MUST be COMMITTED because new evidence/claim entered canonical state
    assert out_2a.disposition == CommitDisposition.COMMITTED
    assert out_2a.resulting_state_version == 2

    # =========================================================================
    # CYCLE 2b: Duplicate Ingest / Re-scan with No Changes
    # Verifies NO_CHANGE outcome, distinct from missing materials
    # =========================================================================
    empty_diff = StateDiff(
        diff_id="diff-cycle-2b",
        topic_id="semiconductors-chips-memory",
        base_state_version=2,
        policy_version="mvp-0.1-offline",
        idempotency_key="cycle-2b-key",
        operations=[],
        reason="Duplicate materials re-scanned, no new claims or revisions needed",
        simulated=True,
    )
    out_2b = auth.submit_diff(empty_diff, run_id="run-cycle-2b")
    assert out_2b.disposition == CommitDisposition.NO_CHANGE
    assert out_2b.resulting_state_version == 2  # State version does not advance!

    # =========================================================================
    # CYCLE 3: Retraction Cascade & Dynamic Post-Publication Correction (State v2 -> v3)
    # Verifies A07, A08, A20
    # =========================================================================
    # An investigation discovers that claim-001 was based on an accounting error.
    # Compute retraction closure for claim-001:
    retract_diff = auth.compute_retraction_closure(
        target_object_id="claim-001",
        reason="Filing restatement eliminated the $26B segment line item",
    )
    # The retraction closure MUST automatically include thesis-001 as NEEDS_REVIEW!
    affected_ids = [
        op.revision.object_id for op in retract_diff.operations if hasattr(op, "revision")
    ]
    assert "thesis-001" in affected_ids

    out_3 = auth.submit_diff(retract_diff, run_id="run-cycle-3")
    assert out_3.disposition == CommitDisposition.COMMITTED
    assert out_3.resulting_state_version == 3

    # 1. Verify explain on thesis-001 shows retraction cascade and degraded confidence
    explain_node = auth.explain_object("thesis-001")
    assert explain_node.validity == ValidityStatus.NEEDS_REVIEW
    assert explain_node.confidence == ConfidenceLevel.UNKNOWN
    assert explain_node.retraction_reason is not None
    assert "claim-001" in explain_node.retraction_reason

    # 2. Build Report 3 (reflects current state v3)
    rep_3 = report_svc.build_pulse_report(window="2026-09-03", run_id="run-cycle-3")
    assert rep_3.state_version == 3
    rep3_text, _ = report_svc.view_report(rep_3.build_id)
    assert "RETRACTED" in rep3_text
    assert "NEEDS_REVIEW" in rep3_text

    # 3. View historical Report 1 (built at state v1):
    # The file on disk MUST remain immutable
    rep1_disk = Path(rep_1.artifact_path).read_text(encoding="utf-8")
    assert "【历史报告更正警示】" not in rep1_disk

    # But view_report dynamically detects that claim-001 and thesis-001 were invalidated!
    rep1_view, notice = report_svc.view_report(rep_1.build_id)
    assert notice is not None
    assert notice.build_state_version == 1
    assert notice.current_state_version == 3
    assert any(r["object_id"] == "claim-001" for r in notice.retracted_objects)
    assert any(nr["object_id"] == "thesis-001" for nr in notice.needs_review_objects)

    # Prominent warning banner is present in rendered output
    assert "> [!WARNING]" in rep1_view
    assert "【历史报告更正警示】" in rep1_view
    assert "claim-001" in rep1_view
    assert "thesis-001" in rep1_view

    auth.close()
    report_svc.close()
