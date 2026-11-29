"""Deterministic v0.2 engineering demo acceptance."""

from __future__ import annotations

from pathlib import Path

from irh.application.engineering_demo import run_engineering_demo


def test_engineering_demo_is_reproducible_and_restores_empty_target(tmp_path: Path) -> None:
    first = run_engineering_demo(tmp_path / "first")
    second = run_engineering_demo(tmp_path / "second")

    assert first.scenario == "mvp-0.2-engineering"
    assert first.report_build_count == 1
    assert first.state_version == 0
    assert first.migration_revision == "0007_source_request_budget"
    assert first.automation_status["windows"]["total"] == 3
    assert first.automation_status["daemons"]["total"] == 1
    assert first.automation_status["incidents"]["total"] >= 1
    assert first.automation_status["outbox"]["total"] >= 1
    assert first.automation_status["metrics"]["total"] == 3
    assert first.runtime_trace["runtime"]["serve"]["worker_run_count"] >= 1
    assert first.runtime_trace["crash_recovery"]["recovery"]["reused_artifact_count"] == 1
    assert Path(first.backup_path, "backup-manifest.json").is_file()
    assert Path(first.restored_path, "state.sqlite3").is_file()
    assert first.database_logical_sha256 == second.database_logical_sha256
    assert first.database_logical_sha256 == first.restored_database_logical_sha256
    assert first.artifact_tree_sha256 == second.artifact_tree_sha256
    assert first.artifact_tree_sha256 == first.restored_artifact_tree_sha256
    assert first.doctor["workspace"]["valid"] is True
    assert first.doctor["restored"]["valid"] is True
