"""Acceptance test verifying the 7-day multi-day semiconductor cognition demo flow."""

from __future__ import annotations

from pathlib import Path

from irh.application.demo import run_multi_day_demo
from irh.application.reporting import ReportService
from irh.application.state_authority import StateAuthority
from irh.application.state_version_diff import diff_state_versions
from irh.contracts.canonical import ValidityStatus
from irh.ports.clock import SimulatedClock


def test_multi_day_demo_full_lifecycle(tmp_path: Path) -> None:
    demo_ws = tmp_path / "demo_test_ws"

    result = run_multi_day_demo(out_dir=demo_ws, scenario="chips-memory")

    assert result.total_days == 7
    assert len(result.steps) == 7
    assert result.final_state_version == 4

    # Verify report artifacts on disk
    reports_dir = demo_ws / "reports"
    assert reports_dir.is_dir()
    md_reports = list(reports_dir.glob("*.md"))
    assert len(md_reports) >= 6

    # Verify Day 1 report contains dynamic correction alert for thesis retraction
    clock = SimulatedClock("2026-09-07T12:00:00Z")
    rep_svc = ReportService(demo_ws, clock=clock)
    # The first report build
    build_rec = result.steps[0].report_path
    assert build_rec is not None
    # Search builds in database
    from sqlalchemy import select

    from irh.infrastructure.persistence.database import create_sqlite_engine, get_session_factory
    from irh.infrastructure.persistence.models import ReportBuildModel

    engine = create_sqlite_engine(demo_ws / "state.sqlite3")
    session_factory = get_session_factory(engine)
    with session_factory() as session:
        first_b = (
            session.execute(select(ReportBuildModel).where(ReportBuildModel.window == "2026-09-01"))
            .scalars()
            .first()
        )
        assert first_b is not None
        v1_text, notice = rep_svc.view_report(first_b.build_id)
        # Should contain retraction correction notice because ths-hbm-lead was retracted on Day 5
        assert notice is not None
        assert len(notice.retracted_objects) > 0
        assert any(o["object_id"] == "ths-hbm-lead" for o in notice.retracted_objects)
    engine.dispose()
    rep_svc.close()

    # Verify state authority active objects
    auth = StateAuthority(demo_ws, clock=clock)
    active = auth.get_current_state()
    active_ids = {o.object_id for o in active if o.validity == ValidityStatus.ACTIVE}
    # ths-hbm-lead is retracted
    assert "ths-hbm-lead" not in active_ids
    # clm-pricing-up remains active
    assert "clm-pricing-up" in active_ids
    auth.close()

    # Verify E3 state version diff works cleanly across all demo versions
    diff_1_2 = diff_state_versions(demo_ws, from_version=1, to_version=2)
    assert diff_1_2["status"] == "COMPLETE_STATE_VERSION_COMPARISON"
    assert diff_1_2["summary"]["added_count"] == 2
    assert diff_1_2["summary"]["updated_count"] == 1
    diff_2_3 = diff_state_versions(demo_ws, from_version=2, to_version=3)
    assert diff_2_3["status"] == "COMPLETE_STATE_VERSION_COMPARISON"
    assert diff_2_3["summary"]["added_count"] == 1
    assert diff_2_3["summary"]["updated_count"] == 1
    diff_3_4 = diff_state_versions(demo_ws, from_version=3, to_version=4)
    assert diff_3_4["status"] == "COMPLETE_STATE_VERSION_COMPARISON"
    assert diff_3_4["summary"]["retracted_count"] == 1


def test_run_create_from_saved_snapshot_to_state_commit_and_diff(tmp_path: Path) -> None:
    import hashlib
    import json
    import subprocess
    import sys

    ws = tmp_path / "ws"
    root = Path(__file__).resolve().parents[2]

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "irh.cli.main", "--workspace", str(ws), *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=True,
        )

    subprocess.run(
        [
            sys.executable,
            "-m",
            "irh.cli.main",
            "init",
            str(ws),
            "--mode",
            "fixture",
            "--topic",
            "semiconductors-chips-memory",
        ],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
    )

    quote = "Updated MR-MUF yield reached 74% after tuning."
    raw_html = (
        "<html><head><title>HBM3E v2</title>"
        '<meta property="article:published_time" content="2026-10-16T08:00:00Z"/>'
        f"</head><body><article><h1>HBM3E v2</h1><p>{quote}</p></article></body></html>"
    ).encode()
    (tmp_path / "v2.html").write_bytes(raw_html)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema": "irh.saved-content-ingestion.v1",
                "manifest_id": "m-saved",
                "documents": [
                    {
                        "document_id": "doc-v2",
                        "path": "v2.html",
                        "identity_key": "url:https://example.invalid/hbm",
                        "publisher": "SemiPub",
                        "url": "https://example.invalid/hbm",
                        "content_type": "text/html",
                        "document_role": "article",
                        "captured_at": "2026-10-16T09:00:00Z",
                        "expected_raw_sha256": hashlib.sha256(raw_html).hexdigest(),
                        "synthetic": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    ingested = json.loads(
        cli("--json", "ingest", "--manifest", str(manifest_path), "--saved-content").stdout
    )
    snapshot_id = ingested["items"][0]["snapshot_id"]

    staged = json.loads(
        cli(
            "--json",
            "run",
            "create",
            "--question",
            "What is the updated MR-MUF yield?",
            "--snapshot-id",
            snapshot_id,
            "--claim-id",
            "clm-yield-74",
            "--claim-title",
            "MR-MUF Yield 74%",
            "--quote",
            quote,
            "--thesis-id",
            "ths-yield-outlook",
            "--thesis-title",
            "Yield Outlook",
            "--thesis-statement",
            "MR-MUF yield improvement supports Q1 ramp.",
        ).stdout
    )
    run_id = staged["run_id"]

    preview = json.loads(cli("--json", "state", "propose", run_id).stdout)
    prepared = json.loads(
        cli(
            "--json",
            "state",
            "propose",
            run_id,
            "--apply",
            "--expected-preview-hash",
            preview["preview_hash"],
        ).stdout
    )
    committed = json.loads(
        cli(
            "--json",
            "state",
            "commit",
            prepared["proposal_id"],
            "--apply",
            "--expected-diff-hash",
            prepared["diff_hash"],
            "--expected-base-version",
            "0",
        ).stdout
    )
    assert committed["outcome"]["disposition"] == "committed"
    assert committed["outcome"]["resulting_state_version"] == 1

    diff_0_1 = json.loads(
        cli("--json", "state", "diff", "--from-version", "0", "--to-version", "1").stdout
    )
    assert diff_0_1["status"] == "COMPLETE_STATE_VERSION_COMPARISON"
    assert diff_0_1["summary"]["added_count"] == 3
