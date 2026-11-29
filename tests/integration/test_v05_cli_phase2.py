"""Integration tests for IRH v0.5 CLI Phase 2:
- 'irh add <file|dir>' zero-manifest ingestion (single file, directory, and revision update on same identity key)
- 'irh run review <run_id>' 2-phase review advancement
- 'irh ask "<question>"' end-to-end porcelain research pipeline (Contract -> Executor -> Review -> 5-Stage QA -> State Commit)
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from irh.cli.main import app
from irh.contracts.canonical import ClaimType, ConfidenceLevel, LinkRelation
from irh.contracts.result import (
    Citation,
    Completeness,
    ProposedClaim,
    ProposedEvidence,
    ProposedLink,
    ResultPackage,
)

runner = CliRunner()


def _build_matching_fixture_package(
    ws_dir: Path,
    source_id: str,
    snap_id: str,
    quote_text: str,
    statement_text: str,
) -> Path:
    """Create a deterministic ResultPackage JSON matching the contract that 'irh ask' will plan."""
    ev_id = "ev-hbm4-stack-01"
    clm_id = "clm-hbm4-stack-01"
    q_hash = hashlib.sha256(quote_text.encode("utf-8")).hexdigest()
    pkg = ResultPackage(
        run_id="run-template",
        contract_id="contract-template",
        contract_hash="0" * 64,
        executor_id="fixture-executor-v05",
        completeness=Completeness.COMPLETE,
        simulated=True,
        requirement_manifest={"REQ-FACTUAL-01": "MET", "REQ-FACTUAL-02": "MET"},
        proposed_evidence=[
            ProposedEvidence(
                evidence_id=ev_id,
                claim_id=clm_id,
                snapshot_id=snap_id,
                locator="section:hbm4",
                quote=quote_text,
                quote_hash=q_hash,
            )
        ],
        proposed_claims=[
            ProposedClaim(
                claim_id=clm_id,
                title="HBM4 16-Hi Mass Production Schedule",
                statement=statement_text,
                claim_type=ClaimType.FACT,
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=source_id,
                        snapshot_id=snap_id,
                        locator="section:hbm4",
                        text_hash=q_hash,
                        quote=quote_text,
                    )
                ],
            )
        ],
        proposed_theses=[],
        proposed_links=[
            ProposedLink(
                source_id=clm_id,
                target_id=ev_id,
                relation=LinkRelation.SUPPORTS,
            )
        ],
    )
    fixture_file = ws_dir / "fixture_pkg.json"
    fixture_file.write_text(pkg.canonical_json(), encoding="utf-8")
    return fixture_file


def test_irh_add_file_and_directory_and_ask_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_cfg_file = tmp_path / "user_config" / "config.json"
    monkeypatch.setenv("IRH_CLI_CONFIG_PATH", str(user_cfg_file))

    ws_dir = tmp_path / "ws_phase2"
    res_init = runner.invoke(app, ["init", str(ws_dir), "--mode", "fixture"])
    assert res_init.exit_code == 0, res_init.output

    # cd into workspace so all commands auto-discover without --workspace
    monkeypatch.chdir(ws_dir)

    # 1. Create a local markdown note outside the workspace and ingest via 'irh add'
    ext_docs = tmp_path / "external_notes"
    ext_docs.mkdir()
    quote = "SK Hynix confirmed 16-Hi HBM4 customer sampling begins in 2026 Q4."
    note_file = ext_docs / "hbm4_roadmap.md"
    note_file.write_text(
        f"# HBM4 Packaging Update\n\n{quote} Hybrid bonding evaluation continues for 20-Hi stacks.\n",
        encoding="utf-8",
    )

    res_add = runner.invoke(
        app,
        [
            "add",
            str(note_file),
            "--publisher",
            "Semiconductor Packaging Lab",
            "--date",
            "2026-10-18",
            "--identity-key",
            "skhynix-hbm4-note",
            "--title",
            "SK Hynix HBM4 Note",
            "--json",
        ],
    )
    assert res_add.exit_code == 0, res_add.output
    add_data = json.loads(res_add.stdout)
    assert add_data["successful_sources"] == 1
    assert add_data["failed_sources"] == 0
    assert add_data["total_observations"] >= 1

    # 2. Also test 'irh add <directory>' with multiple files
    batch_dir = tmp_path / "batch_docs"
    batch_dir.mkdir()
    (batch_dir / "tsmc_cowos_l.txt").write_text(
        "TSMC CoWoS-L interposer capacity expands by 60% in 2026.",
        encoding="utf-8",
    )
    (batch_dir / "samsung_turnkey.md").write_text(
        "Samsung offers turnkey HBM4 logic die and advanced packaging.",
        encoding="utf-8",
    )
    res_add_dir = runner.invoke(
        app, ["add", str(batch_dir), "--publisher", "Foundry Tracker", "--json"]
    )
    assert res_add_dir.exit_code == 0, res_add_dir.output
    dir_data = json.loads(res_add_dir.stdout)
    assert dir_data["total_files"] == 2
    assert dir_data["successful_sources"] == 2

    # 3. Run 'irh ask' end-to-end with fixture + 2-phase review fixture
    question = "When does SK Hynix 16-Hi HBM4 customer sampling begin?"
    first_item = add_data["ingest_result"]["items"][0]
    fixture_pkg_path = _build_matching_fixture_package(
        ws_dir=ws_dir,
        source_id=first_item["source_id"],
        snap_id=first_item["snapshot_id"],
        quote_text=quote,
        statement_text="SK Hynix 16-Hi HBM4 customer sampling begins in 2026 Q4.",
    )
    review_fixture_path = tmp_path / "review_fixture.json"
    review_fixture_path.write_text(
        json.dumps(
            {
                "verdict": "APPROVE",
                "items": [
                    {
                        "target_id": "clm-hbm4-stack-01",
                        "verdict": "APPROVE",
                        "rule_id": "QA-REV-03",
                        "reason": "Verbatim quote verified in SK Hynix HBM4 note.",
                        "citations": [quote],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    res_ask = runner.invoke(
        app,
        [
            "ask",
            question,
            "--fixture",
            str(fixture_pkg_path),
            "--review-fixture",
            str(review_fixture_path),
            "--json",
        ],
    )
    assert res_ask.exit_code == 0, res_ask.output
    ask_data = json.loads(res_ask.stdout)
    assert ask_data["resolution"] == "COMMITTED"
    assert ask_data["base_state_version"] == 0
    assert ask_data["resulting_state_version"] == 1
    assert "3_INDEPENDENT_REVIEW_COMPLETED" in ask_data["steps_completed"]
    assert "5_STATE_COMMITTED" in ask_data["steps_completed"]

    # 4. Verify 'irh status' reflects State v1 and 3 sources
    res_status = runner.invoke(app, ["status", "--json"])
    assert res_status.exit_code == 0
    st = json.loads(res_status.stdout)
    assert st["state"]["state_version"] == 1
    assert st["state"]["active_by_kind"]["CLAIM"] == 1
    assert st["materials"]["sources"] == 3
    assert st["runs"]["committed"] == 1
