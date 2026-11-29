"""Unit tests for reporting application service and Daily Pulse renderer."""

from __future__ import annotations

from pathlib import Path

import pytest

from irh.application.reporting import ReportNotFoundError, ReportService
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
)
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import NumericFact, TemporalPrecision, TemporalValue, WorkspaceMode
from irh.ports.clock import SimulatedClock


@pytest.fixture
def workspace_for_reporting(tmp_path: Path) -> Path:
    ws = tmp_path / "ws_report"
    init_workspace(ws, mode=WorkspaceMode.FIXTURE, topic_id="semiconductors-chips-memory")
    auth = StateAuthority(ws)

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
        rationale="Financial table supports revenue figure",
    )
    thesis_rev = CanonicalRevision(
        object_id="thesis-001",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.HIGH,
        payload=ThesisPayload(
            statement="High accelerator demand transmits strong HBM requirements to memory suppliers.",
            hypothesis="Accelerator shipments directly drive HBM allocations.",
            falsifiers=["Server OEM cancellations of accelerator orders exceed 15%."],
        ).model_dump(),
    )
    lnk_th_clm = CanonicalLink(
        owner_id="thesis-001",
        owner_revision=1,
        target_id="claim-001",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Accelerator revenue growth underpins HBM demand growth",
    )

    diff = StateDiff(
        diff_id="diff-rep-1",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="diff-rep-1-key",
        operations=[
            CreateRevisionOp(revision=src_rev),
            CreateRevisionOp(revision=snp_rev),
            CreateRevisionOp(revision=ev_rev),
            CreateRevisionOp(revision=clm_rev, links=[lnk_clm_ev]),
            CreateRevisionOp(revision=thesis_rev, links=[lnk_th_clm]),
        ],
        simulated=True,
    )
    outcome = auth.submit_diff(diff, run_id="run-rep-001")
    assert outcome.disposition.value == "committed"
    auth.close()
    return ws


def test_build_pulse_report_and_idempotency(workspace_for_reporting: Path) -> None:
    clock = SimulatedClock("2026-09-05T00:00:00Z")
    service = ReportService(workspace_for_reporting, clock=clock)
    try:
        # Build report
        res1 = service.build_pulse_report(window="2026-09-01/2026-09-05")
        assert res1.status == "SUCCESS"
        assert res1.state_version == 1
        assert res1.reused_existing is False
        assert Path(res1.artifact_path).exists()

        # Read artifact file content
        content = Path(res1.artifact_path).read_text(encoding="utf-8")
        assert "# Industry Research Harness - Daily Pulse" in content
        assert "v1" in content
        assert "CHANGES_CONFIRMED" in content
        assert "【合成样本声明】" in content
        assert "【离线工程边界声明】" in content
        assert "行业事实与投资含义严格隔离" in content
        assert "未决 (UNRESOLVED)" in content
        assert "thesis-001" in content
        assert "claim-001" in content

        # Idempotency: second build with same parameters reuses artifact
        res2 = service.build_pulse_report(window="2026-09-01/2026-09-05")
        assert res2.reused_existing is True
        assert res2.build_id == res1.build_id
        assert res2.artifact_hash == res1.artifact_hash

        # Force rebuild
        res3 = service.build_pulse_report(window="2026-09-01/2026-09-05", force=True)
        assert res3.reused_existing is False
        assert res3.artifact_hash == res1.artifact_hash
    finally:
        service.close()


def test_run_scoped_pulse_report_binds_the_requested_commit(
    workspace_for_reporting: Path,
) -> None:
    """A report for an older run must not silently render the latest commit instead."""
    auth = StateAuthority(workspace_for_reporting)
    second_claim = CanonicalRevision(
        object_id="claim-002",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.MEDIUM,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="Second reporting cycle",
            statement="A distinct second-run claim must not appear in the first-run Pulse.",
        ).model_dump(),
    )
    outcome = auth.submit_diff(
        StateDiff(
            diff_id="diff-rep-2",
            topic_id="semiconductors-chips-memory",
            base_state_version=1,
            policy_version="mvp-0.1-offline",
            idempotency_key="diff-rep-2-key",
            operations=[CreateRevisionOp(revision=second_claim)],
            simulated=True,
        ),
        run_id="run-rep-002",
    )
    auth.close()
    assert outcome.disposition.value == "committed"

    service = ReportService(workspace_for_reporting)
    try:
        first = service.build_pulse_report(window="2026-09-05", run_id="run-rep-001")
        second = service.build_pulse_report(window="2026-09-05", run_id="run-rep-002")
        first_text = Path(first.artifact_path).read_text(encoding="utf-8")
        second_text = Path(second.artifact_path).read_text(encoding="utf-8")

        assert first.run_id == "run-rep-001"
        assert second.run_id == "run-rep-002"
        assert first.build_id != second.build_id
        assert "| `claim-001` (r1)" in first_text
        assert "| `claim-002` (r1)" not in first_text
        assert "| `claim-002` (r1)" in second_text
        assert "| `claim-001` (r1)" not in second_text
    finally:
        service.close()


def test_view_report_with_dynamic_correction_notice(workspace_for_reporting: Path) -> None:
    service = ReportService(workspace_for_reporting)
    try:
        # 1. Build initial report at state version 1
        build_res = service.build_pulse_report(window="2026-09-01/2026-09-05")
        build_id = build_res.build_id

        # 2. View immediately: no correction notice
        view_content_1, notice_1 = service.view_report(build_id)
        assert notice_1 is None
        assert "【历史报告更正警示】" not in view_content_1

        # 3. Retract claim-001, advancing state version to 2
        auth = StateAuthority(workspace_for_reporting)
        retract_diff = auth.compute_retraction_closure(
            target_object_id="claim-001",
            reason="Independent audit revealed incorrect segment allocation",
        )
        auth.submit_diff(retract_diff, run_id="run-retract-002")
        auth.close()

        # 4. View again: now dynamic correction alert banner is prepended!
        view_content_2, notice_2 = service.view_report(build_id)
        assert notice_2 is not None
        assert notice_2.build_state_version == 1
        assert notice_2.current_state_version == 2
        assert len(notice_2.retracted_objects) == 1
        assert notice_2.retracted_objects[0]["object_id"] == "claim-001"
        assert len(notice_2.needs_review_objects) == 1
        assert notice_2.needs_review_objects[0]["object_id"] == "thesis-001"

        # Check content has warning banner
        assert "【历史报告更正警示】" in view_content_2
        assert "claim-001" in view_content_2
        assert "thesis-001" in view_content_2

        # 5. Crucial requirement: the original file on disk is strictly IMMUTABLE
        raw_disk_content = Path(build_res.artifact_path).read_text(encoding="utf-8")
        assert "【历史报告更正警示】" not in raw_disk_content
    finally:
        service.close()


def test_view_nonexistent_report_raises(workspace_for_reporting: Path) -> None:
    service = ReportService(workspace_for_reporting)
    try:
        with pytest.raises(ReportNotFoundError):
            service.view_report("nonexistent-build-id")
    finally:
        service.close()


def test_pulse_report_renders_persistent_citations_without_links(tmp_path: Path) -> None:
    """When a run commits claims without canonical links, Pulse must render citations from executor result."""
    import json

    from irh.application.state_authority import StateAuthority
    from irh.application.workspace import init_workspace
    from irh.contracts.canonical import (
        CanonicalRevision,
        ClaimPayload,
        ClaimType,
        ConfidenceLevel,
        ObjectKind,
    )
    from irh.contracts.diff import CreateRevisionOp, StateDiff
    from irh.domain.common import WorkspaceMode
    from irh.infrastructure.persistence.models import RunRecordModel

    ws = tmp_path / "ws_pulse_cit"
    init_workspace(ws, mode=WorkspaceMode.FIXTURE, topic_id="semiconductors-chips-memory")
    auth = StateAuthority(ws)

    clm_id = "claim-persistent-001"
    clm_rev = CanonicalRevision(
        object_id=clm_id,
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.HIGH,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="TSMC N2",
            statement="TSMC N2 volume production expected in 2025.",
        ).model_dump(),
    )
    outcome = auth.submit_diff(
        StateDiff(
            diff_id="diff-pulse-cit-1",
            topic_id="semiconductors-chips-memory",
            base_state_version=0,
            policy_version="v1",
            idempotency_key="key-pulse-cit-1",
            operations=[CreateRevisionOp(revision=clm_rev, links=[])],
            simulated=False,
        ),
        run_id="run-cit-001",
    )
    assert outcome.disposition.value == "committed"
    auth.close()

    service = ReportService(ws)
    try:
        # Seed an executor_result record for the run with persistent citations
        exec_payload = {
            "run_id": "run-cit-001",
            "proposed_claims": [
                {
                    "claim_id": clm_id,
                    "title": "TSMC N2",
                    "statement": "TSMC N2 volume production expected in 2025.",
                    "citations": [
                        {
                            "source_id": "src-sec-20f",
                            "snapshot_id": "snp-sec-20f-001",
                            "locator": "Item 4. p.7",
                            "text_hash": "hash123",
                            "quote": "volume production is expected in 2025",
                        }
                    ],
                }
            ],
        }
        from irh.infrastructure.persistence.models import RunModel, RunRecordModel

        with service.session_factory() as session:
            session.add(
                RunModel(
                    run_id="run-cit-001",
                    kind="research",
                    topic_id="semiconductors-chips-memory",
                    lifecycle="FINISHED",
                    stage="COMMIT",
                )
            )
            session.add(
                RunRecordModel(
                    record_id="rec-cit-001",
                    run_id="run-cit-001",
                    record_kind="executor_result",
                    stage="NORMALIZE",
                    attempt_no=1,
                    input_digest="test-digest",
                    payload_json=json.dumps(exec_payload),
                    created_at="2026-09-08T00:00:00Z",
                )
            )
            session.commit()

        # Build Pulse report for this run
        res = service.build_pulse_report(window="2026-09-08", run_id="run-cit-001")
        assert res.status == "SUCCESS"
        content = Path(res.artifact_path).read_text(encoding="utf-8")

        # Assert citation location section renders source, snapshot, and locator
        assert "### 依据定位与证据出处" in content
        assert f"- **`{clm_id}`**:" in content
        assert "source: src-sec-20f" in content
        assert "snapshot: snp-sec-20f-001" in content
        assert "locator: Item 4. p.7" in content
    finally:
        service.close()
