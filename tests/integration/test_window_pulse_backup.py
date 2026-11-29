"""Forced incremental report history survives the existing backup/restore API."""

from irh.application.backup import backup_workspace
from irh.application.reporting import ReportService
from irh.application.restore import restore_workspace
from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.ports.clock import SimulatedClock


def test_forced_report_history_backup_restore(tmp_path):
    ws = tmp_path / "original"
    init_workspace(ws, mode=WorkspaceMode.FIXTURE)
    service = ReportService(ws, clock=SimulatedClock("2026-10-04T00:00:00+00:00"))
    try:
        first = service.build_pulse_report("2026-10-03", incremental=True)
        second = service.build_pulse_report("2026-10-03", incremental=True, force=True)
        first_text, _ = service.view_report(first.build_id)
        second_text, _ = service.view_report(second.build_id)
        assert first.artifact_hash != second.artifact_hash
        assert first.input_hash == second.input_hash
    finally:
        service.close()
    backup = tmp_path / "backup"
    manifest = backup_workspace(ws, backup)
    assert len(manifest.artifacts) == 2
    restored = tmp_path / "restored"
    restore_workspace(backup, restored)
    service = ReportService(restored)
    try:
        assert service.view_report(first.build_id)[0] == first_text
        assert service.view_report(second.build_id)[0] == second_text
    finally:
        service.close()
