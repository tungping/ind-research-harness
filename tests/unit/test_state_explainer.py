"""Unit tests for state explanation and epistemic audit trail."""

from __future__ import annotations

from pathlib import Path

import pytest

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
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import NumericFact, TemporalPrecision, TemporalValue, WorkspaceMode


@pytest.fixture
def populated_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws_explain"
    init_workspace(ws, mode=WorkspaceMode.FIXTURE, topic_id="semiconductors-chips-memory")
    auth = StateAuthority(ws)

    # 1. Source & Snapshot
    src_rev = CanonicalRevision(
        object_id="source-001",
        revision=1,
        kind=ObjectKind.SOURCE,
        topic_id="semiconductors-chips-memory",
        payload=SourcePayload(
            canonical_locator="https://example.com/sec/10k",
            publisher="SEC Edgar",
            source_type="regulatory_filing",
            identity_key="sec-edgar-10k-2026",
        ).model_dump(),
    )
    snp_rev = CanonicalRevision(
        object_id="snp-001",
        revision=1,
        kind=ObjectKind.SOURCE_SNAPSHOT,
        topic_id="semiconductors-chips-memory",
        payload=SnapshotPayload(
            source_id="source-001",
            raw_artifact_hash="raw111",
            normalized_artifact_hash="norm111",
            published_at=TemporalValue(
                raw_text="2026-02-28",
                normalized_value="2026-02-28",
                precision=TemporalPrecision.DAY,
            ),
            provenance="official_regulatory",
            synthetic=True,
        ).model_dump(),
    )

    # 2. Evidence
    ev_rev = CanonicalRevision(
        object_id="ev-001",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=EvidencePayload(
            snapshot_id="snp-001",
            locator="doc:norm111#p=3",
            extracted_text="Data Center revenue grew 112% year-over-year to $26.3 billion.",
            numeric_facts=[
                NumericFact(
                    raw_text="$26.3 billion",
                    value="26300000000",
                    unit="USD",
                    period="FY2026Q4",
                    basis="GAAP",
                    scale="1",
                    source_locator="doc:norm111#p=3",
                )
            ],
            temporal_facts=[
                TemporalValue(
                    raw_text="FY2026Q4",
                    normalized_value="2026-Q4",
                    precision=TemporalPrecision.QUARTER,
                )
            ],
        ).model_dump(),
    )

    # 3. Supporting Claim
    clm_rev = CanonicalRevision(
        object_id="claim-001",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.HIGH,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="Nvidia Data Center",
            statement="Data Center segment revenue reached $26.3B in FY26Q4.",
        ).model_dump(),
    )
    lnk_clm_ev = CanonicalLink(
        owner_id="claim-001",
        owner_revision=1,
        target_id="ev-001",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Filing financial table supports revenue statement",
    )

    # 4. Counter Claim
    cnt_rev = CanonicalRevision(
        object_id="claim-002",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.MEDIUM,
        payload=ClaimPayload(
            claim_type=ClaimType.INTERPRETATION,
            subject="Cloud Hyperscalers",
            statement="Cloud hyperscaler capex growth is slowing down in 2H2026.",
        ).model_dump(),
    )

    # 5. Core Thesis
    thesis_rev = CanonicalRevision(
        object_id="thesis-001",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.HIGH,
        payload=ThesisPayload(
            statement="High accelerator demand transmits strong HBM requirements to memory suppliers.",
            hypothesis="Accelerator shipments directly drive HBM memory allocations.",
            competing_hypotheses=["In-house ASIC adoption reduces high-end HBM intensity."],
            falsifiers=["Server OEM cancellations of accelerator orders exceed 15%."],
        ).model_dump(),
    )
    lnk_th_clm1 = CanonicalLink(
        owner_id="thesis-001",
        owner_revision=1,
        target_id="claim-001",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Robust accelerator revenue underpins HBM demand growth",
    )
    lnk_th_clm2 = CanonicalLink(
        owner_id="thesis-001",
        owner_revision=1,
        target_id="claim-002",
        target_revision=1,
        relation=LinkRelation.CONTRADICTS,
        rationale="Capex slowdown threatens projected memory procurement",
    )

    diff = StateDiff(
        diff_id="diff-v1",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="diff-v1-key",
        operations=[
            CreateRevisionOp(revision=src_rev),
            CreateRevisionOp(revision=snp_rev),
            CreateRevisionOp(revision=ev_rev),
            CreateRevisionOp(revision=clm_rev, links=[lnk_clm_ev]),
            CreateRevisionOp(revision=cnt_rev),
            CreateRevisionOp(revision=thesis_rev, links=[lnk_th_clm1, lnk_th_clm2]),
        ],
        simulated=True,
    )
    outcome = auth.submit_diff(diff, run_id="run-init-001")
    assert outcome.disposition.value == "committed"
    assert outcome.resulting_state_version == 1
    auth.close()
    return ws


def test_explain_thesis_provenance_and_counter_evidence(populated_workspace: Path) -> None:
    auth = StateAuthority(populated_workspace)
    try:
        node = auth.explain_object("thesis-001")

        assert node.object_id == "thesis-001"
        assert node.revision == 1
        assert node.kind == ObjectKind.THESIS
        assert node.validity == ValidityStatus.ACTIVE
        assert node.confidence == ConfidenceLevel.HIGH
        assert node.state_version == 1
        assert node.run_id == "run-init-001"

        # Check supporting link
        assert len(node.supporting_links) == 1
        assert node.supporting_links[0].target_id == "claim-001"
        assert node.supporting_links[0].relation == LinkRelation.SUPPORTS

        # Check counter evidence (CONTRADICTS)
        assert len(node.counter_links) == 1
        assert node.counter_links[0].target_id == "claim-002"
        assert node.counter_links[0].relation == LinkRelation.CONTRADICTS

        # Check evidence chain aggregation
        assert len(node.evidence_chain) == 1
        ev = node.evidence_chain[0]
        assert ev.evidence_id == "ev-001"
        assert ev.locator == "doc:norm111#p=3"
        assert ev.publisher == "SEC Edgar"
        assert ev.source_locator == "https://example.com/sec/10k"
        assert len(ev.numeric_facts) == 1
        assert ev.numeric_facts[0].value == "26300000000"

        # Check child dependencies
        assert len(node.dependencies) >= 1
        dep_ids = {d.object_id for d in node.dependencies}
        assert "claim-001" in dep_ids
    finally:
        auth.close()


def test_explain_after_retraction_cascade(populated_workspace: Path) -> None:
    auth = StateAuthority(populated_workspace)
    try:
        # Retract claim-001
        retract_diff = auth.compute_retraction_closure(
            target_object_id="claim-001",
            reason="Auditor restatement invalidated revenue table",
        )
        outcome = auth.submit_diff(retract_diff, run_id="run-retract-001")
        assert outcome.resulting_state_version == 2

        # Explain at v1 (historical snapshot)
        v1_node = auth.explain_object("thesis-001", as_of_version=1)
        assert v1_node.validity == ValidityStatus.ACTIVE
        assert v1_node.confidence == ConfidenceLevel.HIGH

        # Explain at latest (v2)
        v2_node = auth.explain_object("thesis-001")
        assert v2_node.validity == ValidityStatus.NEEDS_REVIEW
        assert v2_node.confidence == ConfidenceLevel.UNKNOWN
        assert v2_node.retraction_reason is not None
        assert "claim-001" in v2_node.retraction_reason

        # Explain retracted claim
        clm_node = auth.explain_object("claim-001")
        assert clm_node.validity == ValidityStatus.RETRACTED
        assert clm_node.retraction_reason == "Auditor restatement invalidated revenue table"
    finally:
        auth.close()
