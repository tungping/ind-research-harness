"""Unit tests for O3 CLI commands: run, relay, and qa."""

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.application.ingest import ingest_manifest
from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.domain.common import ExitCode, WorkspaceMode

runner = CliRunner()


def test_cli_o3_run_relay_qa_flow(temp_dir: Path) -> None:
    ws_path = temp_dir / "cli_o3_ws"
    init_workspace(ws_path, mode=WorkspaceMode.FIXTURE)

    # Ingest document
    data_dir = temp_dir / "data"
    data_dir.mkdir()
    (data_dir / "source.txt").write_text(
        "ComputeCo-A reports 3nm wafer tapeout completed.", encoding="utf-8"
    )
    manifest = {
        "manifest_id": "m-cli",
        "sources": [
            {
                "path": "source.txt",
                "source_type": "txt",
                "publisher": "ComputeCo-A",
                "canonical_locator": "https://example.com/3nm",
                "identity_key": "comp:3nm:tapeout",
                "published_at": "2026-08-01",
            }
        ],
    }
    (data_dir / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_manifest(ws_path, data_dir / "source-manifest.json")

    # 1. irh run create
    res_create = runner.invoke(
        app,
        [
            "-w",
            str(ws_path),
            "run",
            "create",
            "--question",
            "Has 3nm tapeout completed?",
            "--json",
        ],
    )
    assert res_create.exit_code == ExitCode.SUCCESS
    create_data = json.loads(res_create.stdout)
    run_id = create_data["run_id"]
    contract_id = create_data["contract_id"]

    # 2. irh run status
    res_status = runner.invoke(app, ["-w", str(ws_path), "run", "status", run_id, "--json"])
    assert res_status.exit_code == ExitCode.SUCCESS
    status_data = json.loads(res_status.stdout)
    assert status_data["lifecycle"] == "READY"

    # 3. irh relay export
    export_dir = temp_dir / "relay_export"
    res_export = runner.invoke(
        app,
        ["-w", str(ws_path), "relay", "export", run_id, "--out", str(export_dir), "--json"],
    )
    assert res_export.exit_code == ExitCode.SUCCESS
    assert (export_dir / "exchange-manifest.json").is_file()

    # 4. Prepare fixture result and run irh run execute
    from irh.contracts.research import ResearchContract

    contract_file = export_dir / "contract.json"
    contract_data = json.loads(contract_file.read_text(encoding="utf-8"))
    contract_obj = ResearchContract.model_validate(contract_data)

    result_payload = {
        "contract_id": contract_id,
        "contract_hash": contract_obj.compute_hash(),
        "run_id": run_id,
        "executor_id": "cli-fixture",
        "completeness": "COMPLETE",
        "requirement_manifest": dict.fromkeys(contract_data["requirement_ids"], "MET"),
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
        "usage": {"tokens_used": 10, "cost_usd": "0", "external_calls": 0},
        "simulated": True,
    }
    fixture_file = temp_dir / "fixture_result.json"
    fixture_file.write_text(json.dumps(result_payload), encoding="utf-8")

    res_exec = runner.invoke(
        app,
        [
            "-w",
            str(ws_path),
            "run",
            "execute",
            run_id,
            "--fixture",
            str(fixture_file),
            "--json",
        ],
    )
    assert res_exec.exit_code == ExitCode.SUCCESS
    exec_data = json.loads(res_exec.stdout)
    assert exec_data["lifecycle"] == "FINISHED"
    assert exec_data["resolution"] == "NO_CHANGE"  # Empty proposal -> NO_CHANGE

    # 5. irh qa run
    res_qa = runner.invoke(app, ["-w", str(ws_path), "qa", "run", run_id, "--json"])
    assert res_qa.exit_code == ExitCode.SUCCESS
    qa_data = json.loads(res_qa.stdout)
    assert qa_data["overall_verdict"] == "PASS"
