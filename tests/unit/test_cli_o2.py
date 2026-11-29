"""Tests for irh ingest, scan, and triage CLI commands."""

import json
from pathlib import Path

from typer.testing import CliRunner

from irh.application.workspace import init_workspace
from irh.cli.main import app
from irh.domain.common import ExitCode, WorkspaceMode

runner = CliRunner()


def test_cli_ingest_scan_triage_flow(temp_dir: Path) -> None:
    ws_path = temp_dir / "cli_o2_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)

    # 1. Ingest via CLI
    data_dir = temp_dir / "cli_data"
    data_dir.mkdir()
    doc_file = data_dir / "sample.txt"
    doc_file.write_text(
        "MemoryCo-B announces record DRAM operating income of $800M in Q2.", encoding="utf-8"
    )

    manifest = {
        "manifest_id": "cli-manifest",
        "sources": [
            {
                "path": "sample.txt",
                "source_type": "txt",
                "publisher": "MemoryCo-B",
                "canonical_locator": "https://example.com/dram",
                "identity_key": "mem:dram:q2",
                "published_at": "2026-08-01",
            }
        ],
    }
    m_path = data_dir / "source-manifest.json"
    m_path.write_text(json.dumps(manifest), encoding="utf-8")

    res_ingest = runner.invoke(app, ["-w", str(ws_path), "ingest", "--manifest", str(m_path)])
    assert res_ingest.exit_code == ExitCode.SUCCESS
    assert "Manifest Ingestion Summary" in res_ingest.output

    # 2. Put file in inbox and scan via CLI
    (ws_path / "inbox" / "article.txt").write_text(
        "TSMC expands CoWoS packaging capacity for AI accelerators.", encoding="utf-8"
    )
    res_scan = runner.invoke(app, ["-w", str(ws_path), "scan", "--json"])
    assert res_scan.exit_code == ExitCode.SUCCESS
    scan_json = json.loads(res_scan.output)
    assert scan_json["enumerated_count"] == 1
    assert scan_json["successful_count"] == 1

    # 3. Triage via CLI
    res_triage = runner.invoke(app, ["-w", str(ws_path), "triage", "--json"])
    assert res_triage.exit_code == ExitCode.SUCCESS
    triage_json = json.loads(res_triage.output)
    assert len(triage_json) >= 1
