"""Unit tests for O4 CLI commands (state explain, report build, report view)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from irh.application.state_authority import StateAuthority
from irh.application.workspace import init_workspace
from irh.cli.main import app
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
)
from irh.contracts.diff import CreateRevisionOp, StateDiff
from irh.domain.common import WorkspaceMode

runner = CliRunner()


@pytest.fixture
def cli_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "cli_ws"
    init_workspace(ws, mode=WorkspaceMode.FIXTURE, topic_id="semiconductors-chips-memory")

    auth = StateAuthority(ws)
    ev_rev = CanonicalRevision(
        object_id="ev-100",
        revision=1,
        kind=ObjectKind.EVIDENCE,
        topic_id="semiconductors-chips-memory",
        payload=EvidencePayload(
            snapshot_id="snp-100",
            locator="doc#p=1",
            extracted_text="Memory capacity increased by 33% in next-generation packaging.",
        ).model_dump(),
    )
    clm_rev = CanonicalRevision(
        object_id="claim-100",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.HIGH,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="HBM Packaging",
            statement="Next-gen packaging yields 33% higher memory density.",
        ).model_dump(),
    )
    lnk_clm_ev = CanonicalLink(
        owner_id="claim-100",
        owner_revision=1,
        target_id="ev-100",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Packaging test report verifies density metric",
    )
    th_rev = CanonicalRevision(
        object_id="thesis-100",
        revision=1,
        kind=ObjectKind.THESIS,
        topic_id="semiconductors-chips-memory",
        confidence=ConfidenceLevel.HIGH,
        payload=ThesisPayload(
            statement="Density advances in advanced packaging drive sustained memory ASP premiums.",
            hypothesis="Higher packaging density translates to sustained pricing power.",
        ).model_dump(),
    )
    lnk_th_clm = CanonicalLink(
        owner_id="thesis-100",
        owner_revision=1,
        target_id="claim-100",
        target_revision=1,
        relation=LinkRelation.SUPPORTS,
        rationale="Density boost supports premium pricing",
    )

    diff = StateDiff(
        diff_id="diff-cli-1",
        topic_id="semiconductors-chips-memory",
        base_state_version=0,
        policy_version="mvp-0.1-offline",
        idempotency_key="diff-cli-1-key",
        operations=[
            CreateRevisionOp(revision=ev_rev),
            CreateRevisionOp(revision=clm_rev, links=[lnk_clm_ev]),
            CreateRevisionOp(revision=th_rev, links=[lnk_th_clm]),
        ],
        simulated=True,
    )
    auth.submit_diff(diff, run_id="run-cli-001")
    auth.close()
    return ws


def test_cli_state_explain(cli_workspace: Path) -> None:
    # 1. Plain text explain
    result = runner.invoke(
        app,
        ["--workspace", str(cli_workspace), "state", "explain", "thesis-100"],
    )
    assert result.exit_code == 0
    assert "thesis-100" in result.output
    assert "Epistemic Provenance" in result.output
    assert "claim-100" in result.output

    # 2. JSON explain
    json_result = runner.invoke(
        app,
        ["--workspace", str(cli_workspace), "--json", "state", "explain", "thesis-100"],
    )
    assert json_result.exit_code == 0
    data = json.loads(json_result.output)
    assert data["object_id"] == "thesis-100"
    assert data["revision"] == 1
    assert data["state_version"] == 1
    assert len(data["supporting_links"]) == 1
    assert data["supporting_links"][0]["target_id"] == "claim-100"


def test_cli_report_build_and_view(cli_workspace: Path) -> None:
    # 1. Build report via CLI
    build_res = runner.invoke(
        app,
        [
            "--workspace",
            str(cli_workspace),
            "--json",
            "report",
            "build",
            "--window",
            "2026-09-01/2026-09-05",
        ],
    )
    assert build_res.exit_code == 0
    build_data = json.loads(build_res.output)
    build_id = build_data["build_id"]
    assert build_data["status"] == "SUCCESS"
    assert build_data["state_version"] == 1

    # 2. View report via CLI
    view_res = runner.invoke(
        app,
        ["--workspace", str(cli_workspace), "report", "view", build_id],
    )
    assert view_res.exit_code == 0
    assert "# Industry Research Harness - Daily Pulse" in view_res.output
    assert "thesis-100" in view_res.output

    # 3. View report in JSON
    view_json_res = runner.invoke(
        app,
        ["--workspace", str(cli_workspace), "--json", "report", "view", build_id],
    )
    assert view_json_res.exit_code == 0
    view_json_data = json.loads(view_json_res.output)
    assert view_json_data["build_id"] == build_id
    assert view_json_data["has_corrections"] is False
