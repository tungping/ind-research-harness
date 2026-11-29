"""Integration tests for research file relay export and import protocol."""

import json
from pathlib import Path

import pytest

from irh.application.ingest import ingest_manifest
from irh.application.planner import ContractPlanner
from irh.application.relay import RelayError, export_research_relay, import_research_relay
from irh.application.workspace import init_workspace
from irh.contracts.research import QuestionType
from irh.contracts.result import Completeness
from irh.domain.common import WorkspaceMode


def test_relay_export_and_import_roundtrip(temp_dir: Path) -> None:
    ws_path = temp_dir / "relay_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # Ingest a source to produce artifacts
    data_dir = temp_dir / "data"
    data_dir.mkdir()
    (data_dir / "source.txt").write_text(
        "HBM packaging capacity exceeds 100k wafers.", encoding="utf-8"
    )
    manifest = {
        "manifest_id": "m-relay",
        "sources": [
            {
                "path": "source.txt",
                "source_type": "txt",
                "publisher": "MemoryCo-B",
                "canonical_locator": "https://example.com/hbm",
                "identity_key": "mem:hbm:relay",
                "published_at": "2026-08-01",
            }
        ],
    }
    (data_dir / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_manifest(ws_path, data_dir / "source-manifest.json")

    # Plan contract
    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What is the HBM wafer capacity?",
        question_type=QuestionType.FACTUAL,
    )

    # Export relay package
    export_dir = temp_dir / "export_pkg"
    ex_manifest = export_research_relay(
        workspace_path=ws_path,
        contract_id=contract.contract_id,
        export_dir=export_dir,
    )
    assert ex_manifest.manifest_id is not None

    assert (export_dir / "exchange-manifest.json").is_file()
    assert (export_dir / "contract.json").is_file()
    assert (export_dir / "context.json").is_file()
    assert (export_dir / "instructions.md").is_file()
    assert (export_dir / "schemas" / "result-package.schema.json").is_file()
    assert len(list((export_dir / "sources").glob("*.bin"))) >= 1

    # Simulate external worker populating result.json
    result_data = {
        "contract_id": contract.contract_id,
        "contract_hash": contract.compute_hash(),
        "run_id": contract.run_id,
        "executor_id": "human-relay-worker",
        "completeness": "COMPLETE",
        "requirement_manifest": dict.fromkeys(contract.requirement_ids, "MET"),
        "failed_searches": [],
        "unmet_requirements": [],
        "proposed_theses": [],
        "proposed_claims": [],
        "proposed_evidence": [],
        "proposed_links": [],
        "falsifiers_identified": [],
        "questions_raised": [],
        "identified_gaps": [],
        "cited_sources": [],
        "usage": {"tokens_used": 0, "cost_usd": "0", "external_calls": 0},
        "simulated": False,
        "notes": "Verified offline by analyst.",
    }
    (export_dir / "result.json").write_text(json.dumps(result_data), encoding="utf-8")

    # Import relay package
    imported_pkg = import_research_relay(workspace_path=ws_path, import_dir=export_dir)
    assert imported_pkg.contract_id == contract.contract_id
    assert imported_pkg.completeness == Completeness.COMPLETE


def test_relay_import_rejects_tampered_file(temp_dir: Path) -> None:
    ws_path = temp_dir / "relay_ws2"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(question="Q?", question_type=QuestionType.FACTUAL)

    export_dir = temp_dir / "export_pkg2"
    export_research_relay(ws_path, contract.contract_id, export_dir)

    # Tamper with instructions.md
    (export_dir / "instructions.md").write_text("Tampered instructions", encoding="utf-8")
    (export_dir / "result.json").write_text(json.dumps({"dummy": 1}), encoding="utf-8")

    with pytest.raises(RelayError, match="Hash mismatch"):
        import_research_relay(ws_path, export_dir)
