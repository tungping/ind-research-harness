"""Integration tests for inbox scanning and observation triage."""

from pathlib import Path

from irh.application.scan import scan_inbox
from irh.application.triage import triage_observations
from irh.application.workspace import init_workspace
from irh.contracts.triage import TriageAction
from irh.domain.common import WorkspaceMode


def test_scan_inbox_and_triage(temp_dir: Path) -> None:
    ws_path = temp_dir / "scan_triage_ws"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    inbox_dir = ws_path / "inbox"

    # Put 3 files in inbox:
    # 1. Falsifier / correction notice -> should triage to RESEARCH
    (inbox_dir / "correction.txt").write_text(
        "ComputeCo-A issues correction: Q2 accelerator shipments experienced unexpected decline of 20% due to packaging bottleneck.",
        encoding="utf-8",
    )

    # 2. Financial disclosure -> should triage to ANALYZE
    (inbox_dir / "financials.txt").write_text(
        "MemoryCo-B reports record HBM revenue of $1.5 billion with 60% gross margin.",
        encoding="utf-8",
    )

    # 3. Peripheral/general news -> should triage to RECORD or DEFER
    (inbox_dir / "general.txt").write_text(
        "Semiconductor industry association holds annual conference in Singapore.",
        encoding="utf-8",
    )

    # 4. Unsupported file type
    (inbox_dir / "archive.zip").write_bytes(b"dummy zip bytes")

    # Run scan
    coverage = scan_inbox(ws_path)
    assert coverage.enumerated_count == 4
    assert coverage.successful_count == 3
    assert coverage.unsupported_count == 1
    assert coverage.observations_created >= 3

    # Run triage
    decisions = triage_observations(ws_path, scan_id=coverage.scan_id)
    assert len(decisions) >= 3

    actions = {d.action for d in decisions}
    assert TriageAction.RESEARCH in actions  # Falsifier keyword triggered
    assert TriageAction.ANALYZE in actions  # Numeric keyword triggered
