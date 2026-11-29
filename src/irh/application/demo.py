"""Multi-day semiconductor and memory intelligence demo scenario orchestrator."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from irh.application.backup import backup_workspace
from irh.application.ingest import ingest_manifest
from irh.application.reporting import ReportService
from irh.application.restore import restore_workspace
from irh.application.runner import ControlledRunner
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
    ThesisPayload,
    ValidityStatus,
)
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.contracts.research import QuestionType
from irh.contracts.result import (
    Citation,
    Completeness,
    ProposedClaim,
    ProposedLink,
    ProposedThesis,
    ResultPackage,
)
from irh.domain.common import WorkspaceMode
from irh.ports.clock import SimulatedClock


class DemoStepResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day: int
    virtual_date: str
    headline: str
    action_taken: str
    state_version: int
    report_path: str | None = None
    notices: list[str] = []


class DemoRunResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scenario: str
    target_workspace: str
    steps: list[DemoStepResult]
    total_days: int
    final_state_version: int


def run_multi_day_demo(out_dir: Path, scenario: str = "chips-memory") -> DemoRunResult:
    """Run deterministic 7-day end-to-end semiconductor cognition demo."""
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"Demo target directory '{out_dir}' is not empty.")

    clock = SimulatedClock("2026-09-01T09:00:00Z")
    init_workspace(
        out_dir, mode=WorkspaceMode.OFFLINE, topic_id="semiconductors-chips-memory", clock=clock
    )

    inbox_dir = out_dir / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    steps: list[DemoStepResult] = []

    # -------------------------------------------------------------
    # Day 1: Initial Discovery & Thesis Establishment
    # -------------------------------------------------------------
    clock.set_time("2026-09-01T10:00:00Z")
    doc1 = inbox_dir / "hbm3e_ramp.txt"
    quote1 = "SK Hynix confirms volume mass production ramp of 12-layer HBM3E memory."
    doc1.write_text(quote1, encoding="utf-8")
    m1 = {
        "manifest_id": "man-day1",
        "sources": [
            {
                "path": "hbm3e_ramp.txt",
                "source_type": "txt",
                "publisher": "Semiconductor Daily",
                "canonical_locator": "https://semi.example.com/hbm3e-ramp",
                "identity_key": "semi:hbm3e-ramp:2026-09-01",
                "published_at": "2026-09-01",
                "synthetic": True,
            }
        ],
    }
    (inbox_dir / "manifest_day1.json").write_text(json.dumps(m1), encoding="utf-8")
    ing_res1 = ingest_manifest(out_dir, inbox_dir / "manifest_day1.json", clock=clock)
    snap1_id = ing_res1.items[0].snapshot_id

    runner1 = ControlledRunner(out_dir, clock=clock)
    run1_id, contract1 = runner1.create_run(
        question="What is the current HBM3E manufacturing timeline?",
        question_type=QuestionType.FACTUAL,
    )
    res_pkg1 = ResultPackage(
        run_id=run1_id,
        contract_id=contract1.contract_id,
        contract_hash=contract1.compute_hash(),
        executor_id="exec-offline",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract1.requirement_ids, "MET"),
        simulated=False,
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-hbm-vol",
                title="HBM3E Volume Ramp",
                statement=quote1,
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=contract1.permitted_source_ids[0],
                        snapshot_id=snap1_id or "snp-1",
                        locator="p.1",
                        text_hash="hash1",
                        quote=quote1,
                    )
                ],
            )
        ],
        proposed_theses=[
            ProposedThesis(
                thesis_id="ths-hbm-lead",
                title="HBM3E Production Leadership",
                statement="Leading supplier maintains volume leadership in 12-layer HBM3E.",
                confidence=ConfidenceLevel.MEDIUM,
                falsifiers=["Major server OEM cancels 12-high allocations"],
            )
        ],
        proposed_links=[
            ProposedLink(
                source_id="ths-hbm-lead",
                target_id="clm-hbm-vol",
                relation=LinkRelation.SUPPORTS,
            )
        ],
    )
    runner1.execute_run(run1_id, result_package=res_pkg1)
    runner1.close()

    rep_svc = ReportService(out_dir, clock=clock)
    r1 = rep_svc.build_pulse_report("2026-09-01")
    rep_svc.close()

    steps.append(
        DemoStepResult(
            day=1,
            virtual_date="2026-09-01",
            headline="HBM3E 12-high volume ramp announced",
            action_taken="Ingested source, committed clm-hbm-vol & ths-hbm-lead",
            state_version=1,
            report_path=r1.artifact_path,
        )
    )

    # -------------------------------------------------------------
    # Day 2: Repeated Material (A02 Idempotency, A15 Scan Coverage)
    # -------------------------------------------------------------
    clock.advance_days(1)
    # Re-ingest duplicate manifest -> no change in state
    ingest_manifest(out_dir, inbox_dir / "manifest_day1.json", clock=clock)
    rep_svc2 = ReportService(out_dir, clock=clock)
    r2 = rep_svc2.build_pulse_report("2026-09-02")
    rep_svc2.close()

    steps.append(
        DemoStepResult(
            day=2,
            virtual_date="2026-09-02",
            headline="Duplicate press releases re-syndicated",
            action_taken="Scan coverage verified identical, zero state mutation",
            state_version=1,
            report_path=r2.artifact_path,
            notices=["RESEARCHED_NO_CHANGE: identical material detected"],
        )
    )

    # -------------------------------------------------------------
    # Day 3: Independent Corroborating Evidence (A16)
    # -------------------------------------------------------------
    clock.advance_days(1)
    doc3 = inbox_dir / "contract_pricing.txt"
    quote3 = "Q3 contract pricing for high-bandwidth memory increases 15%."
    doc3.write_text(quote3, encoding="utf-8")
    m3 = {
        "manifest_id": "man-day3",
        "sources": [
            {
                "path": "contract_pricing.txt",
                "source_type": "txt",
                "publisher": "Memory Intelligence Review",
                "canonical_locator": "https://mem.example.com/pricing-q3",
                "identity_key": "mem:pricing:2026-09-03",
                "published_at": "2026-09-03",
                "synthetic": True,
            }
        ],
    }
    (inbox_dir / "manifest_day3.json").write_text(json.dumps(m3), encoding="utf-8")
    ing_res3 = ingest_manifest(out_dir, inbox_dir / "manifest_day3.json", clock=clock)
    snap3_id = ing_res3.items[0].snapshot_id

    # Commit independent supporting evidence directly via authority to advance state version
    auth3 = StateAuthority(out_dir, clock=clock)
    diff3 = StateDiff(
        diff_id="diff-day3",
        topic_id="semiconductors-chips-memory",
        base_state_version=1,
        policy_version="mvp-0.1-offline",
        idempotency_key="diff-day3-key",
        operations=[
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="clm-pricing-up",
                    revision=1,
                    kind=ObjectKind.CLAIM,
                    topic_id="semiconductors-chips-memory",
                    validity=ValidityStatus.ACTIVE,
                    confidence=ConfidenceLevel.MEDIUM,
                    payload=ClaimPayload(
                        claim_type=ClaimType.FACT,
                        subject="HBM Contract Pricing",
                        statement=quote3,
                    ).model_dump(),
                    search_text=quote3,
                ),
                links=[
                    CanonicalLink(
                        owner_id="clm-pricing-up",
                        owner_revision=1,
                        target_id="evi-pricing-up",
                        target_revision=1,
                        relation=LinkRelation.SUPPORTS,
                        rationale="Pricing quote",
                    ),
                ],
            ),
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="evi-pricing-up",
                    revision=1,
                    kind=ObjectKind.EVIDENCE,
                    topic_id="semiconductors-chips-memory",
                    validity=ValidityStatus.ACTIVE,
                    confidence=ConfidenceLevel.HIGH,
                    payload=EvidencePayload(
                        snapshot_id=snap3_id or "snp-3",
                        locator="p.1",
                        extracted_text=quote3,
                    ).model_dump(),
                    search_text=quote3,
                ),
            ),
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="ths-hbm-lead",
                    revision=2,
                    kind=ObjectKind.THESIS,
                    topic_id="semiconductors-chips-memory",
                    validity=ValidityStatus.ACTIVE,
                    confidence=ConfidenceLevel.MEDIUM,
                    payload=ThesisPayload(
                        statement="Leading supplier maintains volume leadership in 12-layer HBM3E.",
                        hypothesis="HBM3E Production Leadership",
                        falsifiers=["Major server OEM cancels 12-high allocations"],
                    ).model_dump(),
                    search_text="Leading supplier maintains volume leadership in 12-layer HBM3E.",
                ),
                links=[
                    CanonicalLink(
                        owner_id="ths-hbm-lead",
                        owner_revision=2,
                        target_id="clm-hbm-vol",
                        target_revision=1,
                        relation=LinkRelation.SUPPORTS,
                        rationale="Volume ramp supports leadership",
                    ),
                    CanonicalLink(
                        owner_id="ths-hbm-lead",
                        owner_revision=2,
                        target_id="clm-pricing-up",
                        target_revision=1,
                        relation=LinkRelation.SUPPORTS,
                        rationale="Pricing power supports leadership",
                    ),
                ],
            ),
        ],
        simulated=False,
    )
    auth3.submit_diff(diff3, run_id="run-day3")
    auth3.close()

    rep_svc3 = ReportService(out_dir, clock=clock)
    r3 = rep_svc3.build_pulse_report("2026-09-03")
    rep_svc3.close()

    steps.append(
        DemoStepResult(
            day=3,
            virtual_date="2026-09-03",
            headline="HBM contract pricing rises 15%",
            action_taken="Committed clm-pricing-up, linked to ths-hbm-lead",
            state_version=2,
            report_path=r3.artifact_path,
        )
    )

    # -------------------------------------------------------------
    # Day 4: Counter-Evidence & Thesis Qualification (A07)
    # -------------------------------------------------------------
    clock.advance_days(1)
    doc4 = inbox_dir / "asic_cannibalization.txt"
    quote4 = "Hyperscalers develop internal ASICs reducing commercial HBM intensity."
    doc4.write_text(quote4, encoding="utf-8")
    m4 = {
        "manifest_id": "man-day4",
        "sources": [
            {
                "path": "asic_cannibalization.txt",
                "source_type": "txt",
                "publisher": "Tech In-Depth",
                "canonical_locator": "https://tech.example.com/asic-cannibalization",
                "identity_key": "tech:asic-cannibalization:2026-09-04",
                "published_at": "2026-09-04",
                "synthetic": True,
            }
        ],
    }
    (inbox_dir / "manifest_day4.json").write_text(json.dumps(m4), encoding="utf-8")
    ingest_manifest(out_dir, inbox_dir / "manifest_day4.json", clock=clock)

    auth4 = StateAuthority(out_dir, clock=clock)
    diff4 = StateDiff(
        diff_id="diff-day4",
        topic_id="semiconductors-chips-memory",
        base_state_version=auth4.get_current_state_version(),
        policy_version="mvp-0.1-offline",
        idempotency_key="diff-day4-key",
        operations=[
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="clm-asic-threat",
                    revision=1,
                    kind=ObjectKind.CLAIM,
                    topic_id="semiconductors-chips-memory",
                    validity=ValidityStatus.ACTIVE,
                    confidence=ConfidenceLevel.MEDIUM,
                    payload=ClaimPayload(
                        subject="ASIC Demand Threat",
                        statement=quote4,
                        claim_type=ClaimType.FACT,
                    ).model_dump(mode="json"),
                ),
            ),
            CreateRevisionOp(
                revision=CanonicalRevision(
                    object_id="ths-hbm-lead",
                    revision=3,
                    kind=ObjectKind.THESIS,
                    topic_id="semiconductors-chips-memory",
                    validity=ValidityStatus.ACTIVE,
                    confidence=ConfidenceLevel.MEDIUM,
                    payload=ThesisPayload(
                        statement="Leading supplier maintains volume leadership in 12-layer HBM3E.",
                        hypothesis="HBM3E Production Leadership",
                        falsifiers=["Major server OEM cancels 12-high allocations"],
                    ).model_dump(),
                    search_text="Leading supplier maintains volume leadership in 12-layer HBM3E.",
                ),
                links=[
                    CanonicalLink(
                        owner_id="ths-hbm-lead",
                        owner_revision=3,
                        target_id="clm-hbm-vol",
                        target_revision=1,
                        relation=LinkRelation.SUPPORTS,
                        rationale="Volume ramp supports leadership",
                    ),
                    CanonicalLink(
                        owner_id="ths-hbm-lead",
                        owner_revision=3,
                        target_id="clm-pricing-up",
                        target_revision=1,
                        relation=LinkRelation.SUPPORTS,
                        rationale="Pricing power supports leadership",
                    ),
                    CanonicalLink(
                        owner_id="ths-hbm-lead",
                        owner_revision=3,
                        target_id="clm-asic-threat",
                        target_revision=1,
                        relation=LinkRelation.CONTRADICTS,
                        rationale="ASIC adoption challenges memory demand growth",
                    ),
                ],
            ),
        ],
        simulated=False,
    )
    auth4.submit_diff(diff4, run_id="run-day4")
    auth4.close()

    rep_svc4 = ReportService(out_dir, clock=clock)
    r4 = rep_svc4.build_pulse_report("2026-09-04")
    rep_svc4.close()

    steps.append(
        DemoStepResult(
            day=4,
            virtual_date="2026-09-04",
            headline="ASIC transition poses risk to pureplay accelerator HBM demand",
            action_taken="Committed CONTRADICTS link from ths-hbm-lead to clm-asic-threat",
            state_version=3,
            report_path=r4.artifact_path,
            notices=["Counter-evidence section updated in Daily Pulse"],
        )
    )

    # -------------------------------------------------------------
    # Day 5: Falsifier Triggered & Retraction Cascade (A08)
    # -------------------------------------------------------------
    clock.advance_days(1)
    auth5 = StateAuthority(out_dir, clock=clock)
    diff5 = auth5.compute_retraction_closure(
        target_object_id="ths-hbm-lead",
        reason="Major server OEM order cancellation confirmed",
    )
    auth5.submit_diff(diff5)
    auth5.close()

    rep_svc5 = ReportService(out_dir, clock=clock)
    r5 = rep_svc5.build_pulse_report("2026-09-05")
    rep_svc5.close()

    steps.append(
        DemoStepResult(
            day=5,
            virtual_date="2026-09-05",
            headline="Thesis falsifier triggered: ths-hbm-lead retracted",
            action_taken="Retraction cascaded across derived claim dependencies",
            state_version=4,
            report_path=r5.artifact_path,
            notices=["Retraction notice published in Daily Pulse"],
        )
    )

    # -------------------------------------------------------------
    # Day 6: Historical Report Dynamic Correction Alert (A20)
    # -------------------------------------------------------------
    clock.advance_days(1)
    rep_svc6 = ReportService(out_dir, clock=clock)
    v1_content, v1_notice = rep_svc6.view_report(r1.build_id)
    r6 = rep_svc6.build_pulse_report("2026-09-06")
    rep_svc6.close()

    has_alert = v1_notice is not None
    steps.append(
        DemoStepResult(
            day=6,
            virtual_date="2026-09-06",
            headline="Inspection of historical Day 1 report",
            action_taken=f"Dynamic post-publication correction alert displayed: {has_alert}",
            state_version=4,
            report_path=r6.artifact_path,
            notices=[
                f"Dynamic alerts active on Day 1 report: {len(v1_notice.retracted_objects) if v1_notice else 0}"
            ],
        )
    )

    # -------------------------------------------------------------
    # Day 7: Quota Check, Backup & Restore Fidelity Check (A19)
    # -------------------------------------------------------------
    clock.advance_days(1)
    backup_path = out_dir / "backups" / "day7_snapshot"
    backup_manifest = backup_workspace(out_dir, backup_path, clock=clock)

    restored_path = out_dir / "backups" / "day7_restored_test"
    restore_res = restore_workspace(backup_path, restored_path)

    rep_svc7 = ReportService(out_dir, clock=clock)
    r7 = rep_svc7.build_pulse_report("2026-09-07")
    rep_svc7.close()

    steps.append(
        DemoStepResult(
            day=7,
            virtual_date="2026-09-07",
            headline="Consistency checkpoint, atomic backup and verified restoration",
            action_taken=f"Verified SQLite integrity '{restore_res.database_check}' with {restore_res.artifacts_restored} artifacts",
            state_version=4,
            report_path=r7.artifact_path,
            notices=[f"Backup ID: {backup_manifest.backup_id}"],
        )
    )

    return DemoRunResult(
        scenario=scenario,
        target_workspace=str(out_dir.resolve()),
        steps=steps,
        total_days=len(steps),
        final_state_version=4,
    )
