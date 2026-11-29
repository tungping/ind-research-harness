"""Unit tests for research run lifecycle, cancellation, resumption and contract expiration."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from irh.application.budget import BudgetService
from irh.application.ingest import ingest_manifest
from irh.application.runner import ControlledRunner
from irh.application.workspace import init_workspace
from irh.contracts.canonical import ConfidenceLevel, LinkRelation
from irh.contracts.research import QuestionType
from irh.contracts.result import (
    ProposedClaim,
    ProposedLink,
    ProposedThesis,
    ResultPackage,
)
from irh.domain.common import WorkspaceMode
from irh.ports.clock import SimulatedClock


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[Path, str]:
    ws_dir = tmp_path / "lifecycle_ws"
    clock = SimulatedClock("2026-09-01T09:00:00Z")
    init_workspace(ws_dir, mode=WorkspaceMode.OFFLINE, clock=clock)

    # Ingest a source document
    doc_file = tmp_path / "hbm_spec.txt"
    doc_file.write_text(
        "SK Hynix started mass production of HBM3E with 12-layer stack in September 2024.",
        encoding="utf-8",
    )
    manifest_data = {
        "manifest_id": "man-lifecycle-01",
        "sources": [
            {
                "path": "hbm_spec.txt",
                "source_type": "txt",
                "publisher": "Industry Press",
                "canonical_locator": "https://example.com/hbm3e-spec",
                "identity_key": "industry:hbm3e:2024-09",
                "published_at": "2024-09-01",
                "synthetic": True,
            }
        ],
    }
    manifest_file = tmp_path / "source-manifest.json"
    manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")

    report = ingest_manifest(ws_dir, manifest_file, clock=clock)
    snap_id = report.items[0].snapshot_id
    assert snap_id is not None
    return ws_dir, snap_id


def test_cancel_run_and_release_reservations(workspace: tuple[Path, str]) -> None:
    ws_dir, _ = workspace
    clock = SimulatedClock("2026-09-01T10:00:00Z")
    runner = ControlledRunner(ws_dir, clock=clock)

    run_id, _ = runner.create_run(
        question="What is the current HBM3E status?",
        question_type=QuestionType.FACTUAL,
    )

    # Make reservation
    budget_svc = BudgetService(ws_dir, clock=clock)
    budget_svc.reserve(
        run_id=run_id,
        kind="external_api_call",
        amount="0",
        unit="calls",
        attempt_key=f"att-{run_id}",
    )
    budget_svc.close()

    # Cancel run
    cancelled_run = runner.cancel_run(run_id, reason="User requested test cancellation")
    assert cancelled_run.lifecycle == "CANCELLED"
    assert cancelled_run.stage == "ABORT"
    assert cancelled_run.resolution == "CANCELLED"
    assert cancelled_run.wait_reason == "User requested test cancellation"

    # Verify reservation released
    budget_svc2 = BudgetService(ws_dir, clock=clock)
    usage = budget_svc2.get_run_usage(run_id)
    assert len(usage) == 1
    assert usage[0].status == "CANCELLED"
    budget_svc2.close()

    # Cancelling an already cancelled run is a no-op
    repeat_cancel = runner.cancel_run(run_id)
    assert repeat_cancel.lifecycle == "CANCELLED"

    runner.close()


def test_resume_run_contract_expiration(workspace: tuple[Path, str]) -> None:
    ws_dir, _ = workspace
    clock_create = SimulatedClock("2026-09-01T10:00:00Z")
    runner = ControlledRunner(ws_dir, clock=clock_create)

    run_id, _ = runner.create_run(
        question="What is the current HBM3E status?",
        question_type=QuestionType.FACTUAL,
    )
    runner.close()

    # Advance clock beyond wait_expiry_hours (168 hours = 7 days) -> 8 days later
    clock_later = SimulatedClock("2026-09-09T11:00:00Z")
    runner2 = ControlledRunner(ws_dir, clock=clock_later)

    resumed_run = runner2.resume_run(run_id)
    assert resumed_run.lifecycle == "FINISHED"
    assert resumed_run.stage == "ABORT"
    assert resumed_run.wait_reason == "CONTRACT_EXPIRED"
    assert resumed_run.resolution == "UNRESOLVED"
    assert resumed_run.completeness == "TIMEOUT"

    runner2.close()


def test_resume_run_waiting_when_no_package(workspace: tuple[Path, str]) -> None:
    ws_dir, _ = workspace
    clock = SimulatedClock("2026-09-01T10:00:00Z")
    runner = ControlledRunner(ws_dir, clock=clock)

    run_id, _ = runner.create_run(
        question="What is the current HBM3E status?",
        question_type=QuestionType.FACTUAL,
    )

    # Resume when nothing is imported yet
    run = runner.resume_run(run_id)
    assert run.lifecycle == "WAITING"
    assert run.stage == "NORMALIZE"
    assert run.wait_reason == "HUMAN_RELAY"

    runner.close()


def test_resume_run_with_imported_package_commits(workspace: tuple[Path, str]) -> None:
    ws_dir, snap_id = workspace
    clock = SimulatedClock("2026-09-01T10:00:00Z")
    runner = ControlledRunner(ws_dir, clock=clock)

    run_id, contract = runner.create_run(
        question="What is the current HBM3E status?",
        question_type=QuestionType.FACTUAL,
    )

    # Stage an imported result package in exchanges/import/<run_id>/result.json
    import_dir = ws_dir / "exchanges" / "import" / run_id
    import_dir.mkdir(parents=True, exist_ok=True)

    from irh.contracts.result import Citation, Completeness

    quote_text = "SK Hynix started mass production of HBM3E with 12-layer stack in September 2024."
    result_pkg = ResultPackage(
        run_id=run_id,
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        executor_id="exec-offline",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        simulated=False,
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-hbm3e-vol",
                title="HBM3E Mass Production",
                statement=quote_text,
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=contract.permitted_source_ids[0]
                        if contract.permitted_source_ids
                        else "src-1",
                        snapshot_id=snap_id,
                        locator="p.1",
                        text_hash="dummy",
                        quote=quote_text,
                    )
                ],
            )
        ],
        proposed_theses=[
            ProposedThesis(
                thesis_id="ths-hbm3e-lead",
                title="HBM3E Production Leadership",
                statement="SK Hynix maintains volume delivery leadership in HBM3E 12-high.",
                confidence=ConfidenceLevel.MEDIUM,
                falsifiers=["Competitor ships higher volume 12-high earlier"],
            )
        ],
        proposed_links=[
            ProposedLink(
                source_id="ths-hbm3e-lead",
                target_id="clm-hbm3e-vol",
                relation=LinkRelation.SUPPORTS,
            )
        ],
        failed_searches=[],
        unmet_requirements=[],
    )

    (import_dir / "result.json").write_text(result_pkg.canonical_json(), encoding="utf-8")

    # Resume run: should pick up result.json, pass QA and commit
    run = runner.resume_run(run_id)
    assert run.lifecycle == "FINISHED"
    assert run.stage == "COMMIT"
    assert run.resolution == "COMMITTED"
    assert run.commit_disposition == "committed"
    assert run.checkpoint_version >= 1

    runner.close()
