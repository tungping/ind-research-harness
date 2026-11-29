"""Unit and negative tests for offline acceptance verification orchestrator (P1)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from irh.application.verifier import (
    OfflineVerificationRunner,
    VerificationStepResult,
    VerificationSummary,
)
from irh.cli.main import app
from irh.domain.common import ExitCode


@pytest.fixture
def isolated_out(tmp_path: Path) -> Path:
    p = tmp_path / "offline_verification_test"
    p.mkdir(parents=True, exist_ok=True)
    return p


def test_verifier_substep_failure_triggers_overall_fail(isolated_out: Path, tmp_path: Path) -> None:
    runner = OfflineVerificationRunner(repo_root=tmp_path, output_dir=isolated_out)

    # Mock _check_lockfile as PASS
    with (
        patch.object(
            runner,
            "_check_lockfile",
            return_value=VerificationStepResult(
                name="lockfile_integrity",
                command="check uv.lock",
                exit_code=0,
                status="PASS",
                duration_seconds=0.01,
            ),
        ),
        patch.object(
            runner,
            "_run_subprocess_step",
            return_value=VerificationStepResult(
                name="ruff_lint",
                command="uv run --locked ruff check .",
                exit_code=1,
                status="FAIL",
                duration_seconds=0.05,
                stderr_snippet="Found 2 lint errors.",
            ),
        ),
    ):
        summary = runner.run()

    assert summary.overall_status == "FAIL"
    assert summary.steps[0].status == "PASS"
    assert summary.steps[1].name == "ruff_lint"
    assert summary.steps[1].status == "FAIL"
    assert summary.steps[1].exit_code == 1

    # Remaining steps must be marked SKIPPED
    for remaining in summary.steps[2:]:
        assert remaining.status == "SKIPPED"
        assert remaining.exit_code == -1

    # Verify summary files generated
    assert (isolated_out / "verification-summary.json").is_file()
    assert (isolated_out / "verification-summary.md").is_file()


def test_verifier_missing_required_artifact_triggers_overall_fail(
    isolated_out: Path, tmp_path: Path
) -> None:
    runner = OfflineVerificationRunner(repo_root=tmp_path, output_dir=isolated_out)

    def fake_subprocess_step(
        name: str, cmd: list[str], extra_env: dict[str, str] | None = None
    ) -> VerificationStepResult:
        # Return PASS exit code 0, but do NOT create expected artifact evaluation-report.json
        stdout = "100 passed" if name == "pytest_offline" else ""
        return VerificationStepResult(
            name=name,
            command=" ".join(cmd),
            exit_code=0,
            status="PASS",
            duration_seconds=0.01,
            stdout_snippet=stdout,
        )

    with (
        patch.object(
            runner,
            "_check_lockfile",
            return_value=VerificationStepResult(
                name="lockfile_integrity",
                command="check uv.lock",
                exit_code=0,
                status="PASS",
                duration_seconds=0.01,
            ),
        ),
        patch.object(runner, "_run_subprocess_step", side_effect=fake_subprocess_step),
    ):
        summary = runner.run()

    # Step 7 (acceptance_eval_suite) should fail because evaluation-report.json is missing
    eval_step = next(s for s in summary.steps if s.name == "acceptance_eval_suite")
    assert eval_step.status == "FAIL"
    assert "Missing required artifact" in eval_step.stderr_snippet
    assert summary.overall_status == "FAIL"


def test_verifier_skipped_test_triggers_overall_fail(isolated_out: Path, tmp_path: Path) -> None:
    runner = OfflineVerificationRunner(repo_root=tmp_path, output_dir=isolated_out)

    def fake_subprocess_step(
        name: str, cmd: list[str], extra_env: dict[str, str] | None = None
    ) -> VerificationStepResult:
        if name == "pytest_offline":
            return VerificationStepResult(
                name=name,
                command=" ".join(cmd),
                exit_code=0,
                status="PASS",
                duration_seconds=0.1,
                stdout_snippet="152 passed, 1 skipped, 1 warning in 10.0s",
            )
        return VerificationStepResult(
            name=name, command=" ".join(cmd), exit_code=0, status="PASS", duration_seconds=0.01
        )

    with (
        patch.object(
            runner,
            "_check_lockfile",
            return_value=VerificationStepResult(
                name="lockfile_integrity",
                command="check uv.lock",
                exit_code=0,
                status="PASS",
                duration_seconds=0.01,
            ),
        ),
        patch.object(runner, "_run_subprocess_step", side_effect=fake_subprocess_step),
    ):
        summary = runner.run()

    pytest_step = next(s for s in summary.steps if s.name == "pytest_offline")
    assert pytest_step.status == "FAIL"
    assert summary.metrics["pytest_skipped_tests"] == 1
    assert "skipped test(s)" in pytest_step.stderr_snippet
    assert summary.overall_status == "FAIL"


def test_verifier_complete_success_generates_valid_report(
    isolated_out: Path, tmp_path: Path
) -> None:
    runner = OfflineVerificationRunner(repo_root=tmp_path, output_dir=isolated_out)

    def fake_step(
        name: str, cmd: list[str], extra_env: dict[str, str] | None = None
    ) -> VerificationStepResult:
        # Pre-create required artifacts for steps that check them
        if name == "acceptance_eval_suite":
            eval_dir = isolated_out / "eval_out"
            eval_dir.mkdir(parents=True, exist_ok=True)
            rep_data = {
                "total_cases": 20,
                "passed_cases": 20,
                "failed_cases": 0,
                "results": [{"case_id": f"A{i:02d}"} for i in range(1, 21)],
            }
            (eval_dir / "evaluation-report.json").write_text(json.dumps(rep_data), encoding="utf-8")
            (eval_dir / "evaluation-report.md").write_text("# Report", encoding="utf-8")
        elif name == "multi_day_demo":
            demo_dir = isolated_out / "demo"
            demo_dir.mkdir(parents=True, exist_ok=True)
            import sqlite3

            conn = sqlite3.connect(demo_dir / "state.sqlite3")
            conn.execute(
                "CREATE TABLE workspace_meta (workspace_id TEXT PRIMARY KEY, mode TEXT, state_version INTEGER, active_policy_id TEXT)"
            )
            conn.execute("INSERT INTO workspace_meta VALUES ('ws-1', 'offline', 4, 'v1')")
            conn.commit()
            conn.close()
        elif name == "backup_demo_workspace":
            backup_dir = isolated_out / "backup"
            backup_dir.mkdir(parents=True, exist_ok=True)
            (backup_dir / "backup-manifest.json").write_text(
                json.dumps({"artifacts": ["a", "b"]}), encoding="utf-8"
            )
        elif name == "restore_workspace":
            restored_dir = isolated_out / "restored"
            restored_dir.mkdir(parents=True, exist_ok=True)
            import sqlite3

            conn = sqlite3.connect(restored_dir / "state.sqlite3")
            conn.execute(
                "CREATE TABLE workspace_meta (workspace_id TEXT PRIMARY KEY, mode TEXT, state_version INTEGER, active_policy_id TEXT)"
            )
            conn.execute("INSERT INTO workspace_meta VALUES ('ws-1', 'offline', 4, 'v1')")
            conn.commit()
            conn.close()

        stdout = "190 passed, 1 warning in 1.0s" if name == "pytest_offline" else ""
        return VerificationStepResult(
            name=name,
            command=" ".join(cmd),
            exit_code=0,
            status="PASS",
            duration_seconds=0.01,
            stdout_snippet=stdout,
        )

    with (
        patch.object(
            runner,
            "_check_lockfile",
            return_value=VerificationStepResult(
                name="lockfile_integrity",
                command="check uv.lock",
                exit_code=0,
                status="PASS",
                duration_seconds=0.01,
            ),
        ),
        patch.object(runner, "_run_subprocess_step", side_effect=fake_step),
    ):
        summary = runner.run()

    assert summary.overall_status == "PASS"
    assert len(summary.steps) == 13
    assert all(s.status == "PASS" for s in summary.steps)
    assert summary.metrics["pytest_passed_tests"] == 190
    assert summary.metrics["eval_total_cases"] == 20
    assert summary.metrics["eval_passed_cases"] == 20
    assert summary.metrics["demo_state_version"] == 4
    assert summary.metrics["restored_state_version"] == 4
    assert summary.metrics["backup_artifact_count"] == 2

    md_content = (isolated_out / "verification-summary.md").read_text(encoding="utf-8")
    assert "IRH MVP v0.1 离线工程验收全量报告" in md_content
    assert "PASS" in md_content


def test_cli_verify_exit_codes(isolated_out: Path) -> None:
    runner = CliRunner()

    # When runner returns FAIL -> exit code 20 (REJECTED)
    fail_summary = VerificationSummary(
        python_version="3.12",
        sqlite_version="3.50",
        started_at="2026-09-06T00:00:00Z",
        finished_at="2026-09-06T00:00:01Z",
        duration_seconds=1.0,
        overall_status="FAIL",
        steps=[
            VerificationStepResult(
                name="step1",
                command="cmd",
                exit_code=1,
                status="FAIL",
                duration_seconds=1.0,
                stderr_snippet="error",
            )
        ],
        evidence_directory=str(isolated_out),
    )
    with patch.object(OfflineVerificationRunner, "run", return_value=fail_summary):
        res = runner.invoke(app, ["verify", "--out", str(isolated_out)])
        assert res.exit_code == ExitCode.REJECTED

    # When runner returns PASS -> exit code 0 (SUCCESS)
    pass_summary = VerificationSummary(
        python_version="3.12",
        sqlite_version="3.50",
        started_at="2026-09-06T00:00:00Z",
        finished_at="2026-09-06T00:00:01Z",
        duration_seconds=1.0,
        overall_status="PASS",
        steps=[
            VerificationStepResult(
                name="step1", command="cmd", exit_code=0, status="PASS", duration_seconds=1.0
            )
        ],
        evidence_directory=str(isolated_out),
    )
    with patch.object(OfflineVerificationRunner, "run", return_value=pass_summary):
        res = runner.invoke(app, ["verify", "--out", str(isolated_out)])
        assert res.exit_code == ExitCode.SUCCESS


def test_verifier_output_dir_sentinel_preserved_and_protected_path(tmp_path: Path) -> None:
    # 1. Output directory sentinel is preserved (no rmtree)
    out_dir = tmp_path / "existing_verifier_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    sentinel = out_dir / "KEEP.txt"
    sentinel.write_text("existing evidence", encoding="utf-8")

    runner = OfflineVerificationRunner(repo_root=tmp_path, output_dir=out_dir)

    def fake_step(
        name: str, cmd: list[str], extra_env: dict[str, str] | None = None
    ) -> VerificationStepResult:
        if name == "acceptance_eval_suite":
            d = out_dir / "eval_out"
            d.mkdir(parents=True, exist_ok=True)
            (d / "evaluation-report.json").write_text(
                '{"total_cases":0,"passed_cases":0,"failed_cases":0}'
            )
            (d / "evaluation-report.md").write_text("empty")
        return VerificationStepResult(
            name=name,
            command=" ".join(cmd),
            exit_code=0,
            status="PASS",
            duration_seconds=0.01,
            stdout_snippet="0 passed" if name == "pytest_offline" else "",
        )

    with (
        patch.object(
            runner,
            "_check_lockfile",
            return_value=VerificationStepResult(
                name="lockfile_integrity",
                command="check",
                exit_code=0,
                status="PASS",
                duration_seconds=0.01,
            ),
        ),
        patch.object(runner, "_run_subprocess_step", side_effect=fake_step),
    ):
        summary = runner.run()

    assert sentinel.exists()  # Sentinel must be preserved
    assert summary.overall_status == "FAIL"  # 0 pytest passed & 0 eval cases must fail

    # 2. Refuses protected repo root directory
    protected_runner = OfflineVerificationRunner(repo_root=tmp_path, output_dir=tmp_path)
    with pytest.raises(
        ValueError, match="Refusing to write verification artifacts into protected directory"
    ):
        protected_runner.run()


def test_verifier_corrupted_sqlite_and_manifest_triggers_fail(tmp_path: Path) -> None:
    out_dir = tmp_path / "corrupted_out"
    runner = OfflineVerificationRunner(repo_root=tmp_path, output_dir=out_dir)

    def fake_step_corrupt(
        name: str, cmd: list[str], extra_env: dict[str, str] | None = None
    ) -> VerificationStepResult:
        if name == "acceptance_eval_suite":
            d = out_dir / "eval_out"
            d.mkdir(parents=True, exist_ok=True)
            (d / "evaluation-report.json").write_text(
                '{"total_cases":20,"passed_cases":20,"failed_cases":0}'
            )
            (d / "evaluation-report.md").write_text("ok")
        if name in ("multi_day_demo", "restore_workspace"):
            d = out_dir / ("demo" if name == "multi_day_demo" else "restored")
            d.mkdir(parents=True, exist_ok=True)
            (d / "state.sqlite3").write_bytes(b"NOT_A_SQLITE_DATABASE")
        if name == "backup_demo_workspace":
            d = out_dir / "backup"
            d.mkdir(parents=True, exist_ok=True)
            (d / "backup-manifest.json").write_text("NOT_VALID_JSON{{{")
        return VerificationStepResult(
            name=name,
            command=" ".join(cmd),
            exit_code=0,
            status="PASS",
            duration_seconds=0.01,
            stdout_snippet="100 passed" if name == "pytest_offline" else "",
        )

    with (
        patch.object(
            runner,
            "_check_lockfile",
            return_value=VerificationStepResult(
                name="lockfile_integrity",
                command="check",
                exit_code=0,
                status="PASS",
                duration_seconds=0.01,
            ),
        ),
        patch.object(runner, "_run_subprocess_step", side_effect=fake_step_corrupt),
    ):
        summary = runner.run()

    assert summary.overall_status == "FAIL"
    demo_step = next(s for s in summary.steps if s.name == "multi_day_demo")
    assert demo_step.status == "FAIL"
    assert "Corrupted or invalid database" in demo_step.stderr_snippet
