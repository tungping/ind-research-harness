"""Single-command offline acceptance verification orchestrator (P1)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class VerificationStepResult(BaseModel):
    """Execution result for an individual verification step."""

    model_config = ConfigDict(extra="forbid")

    name: str
    command: str
    exit_code: int
    status: str = Field(description="PASS, FAIL, or SKIPPED")
    duration_seconds: float
    stdout_snippet: str = ""
    stderr_snippet: str = ""
    artifact_paths: list[str] = Field(default_factory=list)


class VerificationSummary(BaseModel):
    """Complete summary of the single-command offline verification pipeline."""

    model_config = ConfigDict(extra="forbid")

    git_commit: str | None = None
    git_dirty: bool = False
    uv_lock_sha256: str | None = None
    python_version: str
    uv_version: str | None = None
    sqlite_version: str
    started_at: str
    finished_at: str
    duration_seconds: float
    overall_status: str = Field(description="PASS or FAIL")
    steps: list[VerificationStepResult]
    metrics: dict[str, Any] = Field(default_factory=dict)
    evidence_directory: str

    def canonical_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), indent=2, sort_keys=True)

    def render_markdown(self) -> str:
        lines = [
            "# IRH MVP v0.1 离线工程验收全量报告 (Offline Verification Report)",
            "",
            f"- **总体结论**: **`{self.overall_status}`**",
            f"- **执行时间**: `{self.started_at}` 至 `{self.finished_at}` ({self.duration_seconds:.2f}s)",
            f"- **Git Commit**: `{self.git_commit}` (Dirty: `{self.git_dirty}`)",
            f"- **uv.lock SHA-256**: `{self.uv_lock_sha256}`",
            f"- **运行环境**: Python `{self.python_version}`, SQLite `{self.sqlite_version}`, uv `{self.uv_version}`",
            f"- **证据目录**: `{self.evidence_directory}`",
            "",
            "## 1. 验证步骤执行清单",
            "",
            "| 步骤 | 名称 | 命令 | 退出码 | 状态 | 耗时 |",
            "|---|---|---|---|---|---|",
        ]
        for s in self.steps:
            status_badge = (
                "✅ PASS"
                if s.status == "PASS"
                else ("❌ FAIL" if s.status == "FAIL" else "⏭️ SKIPPED")
            )
            cmd_escaped = s.command.replace("|", "\\|")
            lines.append(
                f"| {s.name} | `{s.name}` | `{cmd_escaped}` | {s.exit_code} | {status_badge} | {s.duration_seconds:.2f}s |"
            )

        lines.extend(
            [
                "",
                "## 2. 关键机器度量指标 (Machine Metrics)",
                "",
            ]
        )
        for k, v in self.metrics.items():
            lines.append(f"- **{k}**: `{v}`")

        failed_steps = [s for s in self.steps if s.status in ("FAIL", "SKIPPED")]
        if failed_steps:
            lines.extend(
                [
                    "",
                    "## 3. 异常/未通过步骤诊断输出",
                    "",
                ]
            )
            for fs in failed_steps:
                lines.extend(
                    [
                        f"### 步骤 `{fs.name}` (Status: {fs.status}, Exit Code {fs.exit_code})",
                        "```text",
                        fs.stderr_snippet or fs.stdout_snippet or "(No output recorded)",
                        "```",
                    ]
                )

        return "\n".join(lines) + "\n"


class OfflineVerificationRunner:
    """Orchestrates all offline engineering verification checks in an isolated directory."""

    def __init__(
        self,
        repo_root: Path | None = None,
        output_dir: Path | None = None,
    ) -> None:
        self.repo_root = (
            repo_root or Path(__file__).resolve().parent.parent.parent.parent
        ).resolve()
        self.output_dir = (
            output_dir or (self.repo_root / "build" / "offline_verification")
        ).resolve()

    def run(self) -> VerificationSummary:
        """Run the complete offline acceptance verification pipeline."""
        started_dt = datetime.now(UTC)
        started_at = started_dt.isoformat()
        t0 = time.time()

        # Safely prepare output directory (guard against protected paths and NEVER rmtree user directories)
        resolved_out = self.output_dir.resolve()
        if resolved_out == self.repo_root or resolved_out in (
            Path("/"),
            Path.home(),
            self.repo_root.parent,
        ):
            raise ValueError(
                f"Refusing to write verification artifacts into protected directory: {self.output_dir}"
            )

        # Output directory isolation guard: refuse to reuse non-empty output directory
        if self.output_dir.is_dir() and any(self.output_dir.iterdir()):
            isolation_step = VerificationStepResult(
                name="output_dir_isolation",
                command="check_output_dir",
                exit_code=1,
                status="FAIL",
                duration_seconds=0.0,
                stderr_snippet=(
                    f"Output directory '{self.output_dir}' is non-empty. "
                    "Refusing to reuse existing artifacts or directory."
                ),
            )
            return VerificationSummary(
                overall_status="FAIL",
                started_at=started_at,
                finished_at=datetime.now(UTC).isoformat(),
                duration_seconds=time.time() - t0,
                git_commit=self._get_git_commit(),
                git_dirty=self._get_git_dirty(),
                uv_lock_sha256=self._get_uv_lock_hash(),
                uv_version=self._get_uv_version(),
                python_version=sys.version.split()[0],
                sqlite_version=sqlite3.sqlite_version,
                evidence_directory=str(self.output_dir),
                steps=[isolation_step],
                metrics={
                    "eval_total_cases": 0,
                    "pytest_total_tests": 0,
                },
            )

        self.output_dir.mkdir(parents=True, exist_ok=True)

        steps: list[VerificationStepResult] = []
        metrics: dict[str, Any] = {}

        # Capture environment versions and git metadata
        git_commit = self._get_git_commit()
        git_dirty = self._get_git_dirty()
        uv_lock_sha = self._get_uv_lock_hash()
        py_ver = sys.version.split()[0]
        sqlite_ver = sqlite3.sqlite_version
        uv_ver = self._get_uv_version()

        # Step 1: Lockfile & pyproject check
        s1 = self._check_lockfile(uv_lock_sha)
        steps.append(s1)

        # Step 2: Ruff check
        if s1.status == "PASS":
            s2 = self._run_subprocess_step(
                "ruff_lint", ["uv", "run", "--locked", "ruff", "check", "."]
            )
            steps.append(s2)
        else:
            steps.append(self._make_skipped_step("ruff_lint"))

        # Step 3: Ruff format check
        if steps[-1].status == "PASS":
            s3 = self._run_subprocess_step(
                "ruff_format", ["uv", "run", "--locked", "ruff", "format", "--check", "."]
            )
            steps.append(s3)
        else:
            steps.append(self._make_skipped_step("ruff_format"))

        # Step 4: Mypy check
        if steps[-1].status == "PASS":
            s4 = self._run_subprocess_step(
                "mypy", ["uv", "run", "--locked", "mypy", "src", "tests"]
            )
            steps.append(s4)
        else:
            steps.append(self._make_skipped_step("mypy"))

        # Step 5: Schema check
        if steps[-1].status == "PASS":
            s5 = self._run_subprocess_step(
                "schema_check", ["uv", "run", "--locked", "python", "-m", "irh", "schema", "check"]
            )
            steps.append(s5)
        else:
            steps.append(self._make_skipped_step("schema_check"))

        static_passed = all(s.status == "PASS" for s in steps)

        # Step 6: Pytest offline test suite
        if static_passed:
            s6 = self._run_subprocess_step(
                "pytest_offline",
                [
                    "uv",
                    "run",
                    "--locked",
                    "pytest",
                    "--disable-socket",
                    "--ignore=tests/integration/test_subscribed_real_run.py",
                    "--ignore=tests/integration/test_subscribed_review_real_run.py",
                    "--ignore=tests/integration/test_baseline_comparison_real_run.py",
                ],
                extra_env={"UV_OFFLINE": "1"},
            )
            self._parse_pytest_metrics(s6, metrics)
            steps.append(s6)
        else:
            steps.append(self._make_skipped_step("pytest_offline"))

        # Step 7: Acceptance evaluation suite
        eval_out = self.output_dir / "eval_out"
        if static_passed:
            s7 = self._run_subprocess_step(
                "acceptance_eval_suite",
                [
                    "uv",
                    "run",
                    "--locked",
                    "irh",
                    "eval",
                    "run",
                    "--suite",
                    "tests/fixtures/acceptance",
                    "--out",
                    str(eval_out),
                    "--json",
                ],
            )
            eval_report_file = eval_out / "evaluation-report.json"
            eval_md_file = eval_out / "evaluation-report.md"
            if not eval_report_file.is_file() or not eval_md_file.is_file():
                s7.status = "FAIL"
                s7.exit_code = 1 if s7.exit_code == 0 else s7.exit_code
                s7.stderr_snippet += "\nMissing required artifact: evaluation-report.{json,md}"
            else:
                s7.artifact_paths.extend([str(eval_report_file), str(eval_md_file)])
                try:
                    rep_data = json.loads(eval_report_file.read_text(encoding="utf-8"))
                    tot = rep_data.get("total_cases", 0)
                    passed_cnt = rep_data.get("passed_cases", 0)
                    failed_cnt = rep_data.get("failed_cases", 0)
                    results_list = rep_data.get("results", [])
                    metrics["eval_total_cases"] = tot
                    metrics["eval_passed_cases"] = passed_cnt
                    metrics["eval_failed_cases"] = failed_cnt
                    metrics["eval_pass_rate_pct"] = (passed_cnt / tot * 100) if tot else 0
                    metrics["unrun_external_gates"] = rep_data.get("unrun_external_gates", [])

                    suite_dir = self.repo_root / "tests" / "fixtures" / "acceptance"
                    expected_case_ids = (
                        {
                            d.name
                            for d in suite_dir.iterdir()
                            if d.is_dir() and (d / "case.toml").is_file()
                        }
                        if suite_dir.is_dir()
                        else set()
                    )
                    actual_case_ids = [
                        r.get("case_id") for r in results_list if isinstance(r, dict)
                    ]
                    actual_case_set = set(actual_case_ids)
                    actual_passed = sum(
                        1
                        for r in results_list
                        if isinstance(r, dict)
                        and r.get("status") in ("PASS", "passed", None)
                        and r.get("failed_assertions", 0) == 0
                    )

                    has_failed_items = any(
                        not isinstance(r, dict)
                        or r.get("status") in ("FAIL", "failed")
                        or r.get("failed_assertions", 0) > 0
                        for r in results_list
                    )
                    has_duplicates = len(actual_case_ids) != len(actual_case_set)
                    set_mismatch = bool(expected_case_ids and actual_case_set != expected_case_ids)
                    summary_detail_mismatch = actual_passed != passed_cnt or tot != len(
                        results_list
                    )

                    if (
                        has_duplicates
                        or set_mismatch
                        or has_failed_items
                        or summary_detail_mismatch
                        or failed_cnt > 0
                        or not results_list
                    ):
                        s7.status = "FAIL"
                        s7.exit_code = 1 if s7.exit_code == 0 else s7.exit_code
                        s7.stderr_snippet += (
                            f"\nEvaluation suite detailed verification failed: "
                            f"{actual_passed}/{tot} passed in details, {len(actual_case_set)} unique case IDs, "
                            f"failed_cases={failed_cnt}, duplicate_ids={has_duplicates}, "
                            f"set_mismatch={set_mismatch}, failed_items={has_failed_items}."
                        )
                except Exception as exc:
                    s7.status = "FAIL"
                    s7.exit_code = 1 if s7.exit_code == 0 else s7.exit_code
                    s7.stderr_snippet += f"\nFailed to parse evaluation-report.json: {exc}"
            steps.append(s7)
        else:
            steps.append(self._make_skipped_step("acceptance_eval_suite"))

        # Step 8: Multi-Day Cognition Demo
        demo_dir = self.output_dir / "demo"
        if static_passed:
            s8 = self._run_subprocess_step(
                "multi_day_demo",
                [
                    "uv",
                    "run",
                    "--locked",
                    "irh",
                    "demo",
                    "--scenario",
                    "chips-memory",
                    "--out",
                    str(demo_dir),
                ],
                extra_env={"UV_OFFLINE": "1"},
            )
            demo_db = demo_dir / "state.sqlite3"
            if not demo_db.is_file() or demo_db.stat().st_size == 0:
                s8.status = "FAIL"
                s8.exit_code = 1 if s8.exit_code == 0 else s8.exit_code
                s8.stderr_snippet += "\nMissing required artifact: demo/state.sqlite3"
            else:
                s8.artifact_paths.append(str(demo_db))
                try:
                    conn = sqlite3.connect(demo_db)
                    cur = conn.cursor()
                    cur.execute("SELECT state_version FROM workspace_meta")
                    row = cur.fetchone()
                    if row:
                        metrics["demo_state_version"] = int(row[0])
                    else:
                        s8.status = "FAIL"
                        s8.exit_code = 1 if s8.exit_code == 0 else s8.exit_code
                        s8.stderr_snippet += (
                            "\nMissing state_version in demo/state.sqlite3 workspace_meta table."
                        )
                    conn.close()
                except Exception as exc:
                    s8.status = "FAIL"
                    s8.exit_code = 1 if s8.exit_code == 0 else s8.exit_code
                    s8.stderr_snippet += (
                        f"\nCorrupted or invalid database demo/state.sqlite3: {exc}"
                    )
            steps.append(s8)
        else:
            steps.append(self._make_skipped_step("multi_day_demo"))

        # Step 9: Doctor on demo workspace
        if static_passed:
            s9 = self._run_subprocess_step(
                "doctor_demo_workspace",
                ["uv", "run", "--locked", "irh", "--workspace", str(demo_dir), "doctor", "--json"],
                extra_env={"UV_OFFLINE": "1"},
            )
            steps.append(s9)
        else:
            steps.append(self._make_skipped_step("doctor_demo_workspace"))

        # Step 10: Atomic Backup of demo workspace
        backup_dir = self.output_dir / "backup"
        if static_passed:
            s10 = self._run_subprocess_step(
                "backup_demo_workspace",
                [
                    "uv",
                    "run",
                    "--locked",
                    "irh",
                    "--workspace",
                    str(demo_dir),
                    "backup",
                    "--out",
                    str(backup_dir),
                ],
                extra_env={"UV_OFFLINE": "1"},
            )
            backup_manifest = backup_dir / "backup-manifest.json"
            if not backup_manifest.is_file() or backup_manifest.stat().st_size == 0:
                s10.status = "FAIL"
                s10.exit_code = 1 if s10.exit_code == 0 else s10.exit_code
                s10.stderr_snippet += "\nMissing required artifact: backup/backup-manifest.json"
            else:
                s10.artifact_paths.append(str(backup_manifest))
                try:
                    b_data = json.loads(backup_manifest.read_text(encoding="utf-8"))
                    if not isinstance(b_data, dict) or "artifacts" not in b_data:
                        s10.status = "FAIL"
                        s10.exit_code = 1 if s10.exit_code == 0 else s10.exit_code
                        s10.stderr_snippet += "\nInvalid backup manifest schema: missing artifacts."
                    metrics["backup_artifact_count"] = len(b_data.get("artifacts", []))
                except Exception as exc:
                    s10.status = "FAIL"
                    s10.exit_code = 1 if s10.exit_code == 0 else s10.exit_code
                    s10.stderr_snippet += f"\nFailed to parse backup-manifest.json: {exc}"
            steps.append(s10)
        else:
            steps.append(self._make_skipped_step("backup_demo_workspace"))

        # Step 11: Restore to fresh workspace
        restored_dir = self.output_dir / "restored"
        if static_passed:
            s11 = self._run_subprocess_step(
                "restore_workspace",
                [
                    "uv",
                    "run",
                    "--locked",
                    "irh",
                    "--workspace",
                    str(restored_dir),
                    "restore",
                    "--from",
                    str(backup_dir),
                ],
                extra_env={"UV_OFFLINE": "1"},
            )
            restored_db = restored_dir / "state.sqlite3"
            if not restored_db.is_file() or restored_db.stat().st_size == 0:
                s11.status = "FAIL"
                s11.exit_code = 1 if s11.exit_code == 0 else s11.exit_code
                s11.stderr_snippet += "\nMissing required artifact: restored/state.sqlite3"
            else:
                s11.artifact_paths.append(str(restored_db))
                try:
                    conn = sqlite3.connect(restored_db)
                    cur = conn.cursor()
                    cur.execute("SELECT state_version FROM workspace_meta")
                    row = cur.fetchone()
                    if row:
                        metrics["restored_state_version"] = int(row[0])
                    else:
                        s11.status = "FAIL"
                        s11.exit_code = 1 if s11.exit_code == 0 else s11.exit_code
                        s11.stderr_snippet += "\nMissing state_version in restored/state.sqlite3 workspace_meta table."
                    conn.close()
                except Exception as exc:
                    s11.status = "FAIL"
                    s11.exit_code = 1 if s11.exit_code == 0 else s11.exit_code
                    s11.stderr_snippet += (
                        f"\nCorrupted or invalid database restored/state.sqlite3: {exc}"
                    )
            steps.append(s11)
        else:
            steps.append(self._make_skipped_step("restore_workspace"))

        # Step 12: Doctor on restored workspace
        if static_passed:
            s12 = self._run_subprocess_step(
                "doctor_restored_workspace",
                [
                    "uv",
                    "run",
                    "--locked",
                    "irh",
                    "--workspace",
                    str(restored_dir),
                    "doctor",
                    "--json",
                ],
                extra_env={"UV_OFFLINE": "1"},
            )
            steps.append(s12)
        else:
            steps.append(self._make_skipped_step("doctor_restored_workspace"))

        # Step 13: Git whitespace check
        if static_passed:
            s13 = self._run_subprocess_step("git_diff_whitespace_check", ["git", "diff", "--check"])
            steps.append(s13)
        else:
            steps.append(self._make_skipped_step("git_diff_whitespace_check"))

        # Overall status calculation
        any_failed = any(s.status == "FAIL" for s in steps)
        any_skipped = any(s.status == "SKIPPED" for s in steps)
        overall_status = "PASS" if (not any_failed and not any_skipped) else "FAIL"

        duration_sec = time.time() - t0
        finished_at = datetime.now(UTC).isoformat()

        summary = VerificationSummary(
            git_commit=git_commit,
            git_dirty=git_dirty,
            uv_lock_sha256=uv_lock_sha,
            python_version=py_ver,
            uv_version=uv_ver,
            sqlite_version=sqlite_ver,
            started_at=started_at,
            finished_at=finished_at,
            duration_seconds=duration_sec,
            overall_status=overall_status,
            steps=steps,
            metrics=metrics,
            evidence_directory=str(self.output_dir),
        )

        # Write summary JSON and Markdown
        (self.output_dir / "verification-summary.json").write_text(
            summary.canonical_json(), encoding="utf-8"
        )
        (self.output_dir / "verification-summary.md").write_text(
            summary.render_markdown(), encoding="utf-8"
        )

        return summary

    def _run_subprocess_step(
        self,
        name: str,
        cmd: list[str],
        extra_env: dict[str, str] | None = None,
    ) -> VerificationStepResult:
        t0 = time.time()
        env = os.environ.copy()
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        if extra_env:
            env.update(extra_env)

        try:
            res = subprocess.run(
                cmd,
                cwd=self.repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            duration = time.time() - t0
            status = "PASS" if res.returncode == 0 else "FAIL"
            return VerificationStepResult(
                name=name,
                command=" ".join(cmd),
                exit_code=res.returncode,
                status=status,
                duration_seconds=duration,
                stdout_snippet=res.stdout[-2000:] if res.stdout else "",
                stderr_snippet=res.stderr[-2000:] if res.stderr else "",
            )
        except Exception as exc:
            duration = time.time() - t0
            return VerificationStepResult(
                name=name,
                command=" ".join(cmd),
                exit_code=1,
                status="FAIL",
                duration_seconds=duration,
                stderr_snippet=f"Failed to execute command: {exc}",
            )

    def _make_skipped_step(self, name: str) -> VerificationStepResult:
        return VerificationStepResult(
            name=name,
            command="(skipped due to earlier failure)",
            exit_code=-1,
            status="SKIPPED",
            duration_seconds=0.0,
        )

    def _check_lockfile(self, lock_hash: str | None) -> VerificationStepResult:
        t0 = time.time()
        lock_file = self.repo_root / "uv.lock"
        pyproject_file = self.repo_root / "pyproject.toml"

        if not lock_file.is_file():
            return VerificationStepResult(
                name="lockfile_integrity",
                command="check uv.lock",
                exit_code=1,
                status="FAIL",
                duration_seconds=time.time() - t0,
                stderr_snippet="uv.lock missing in repo root.",
            )

        if not pyproject_file.is_file():
            return VerificationStepResult(
                name="lockfile_integrity",
                command="check pyproject.toml",
                exit_code=1,
                status="FAIL",
                duration_seconds=time.time() - t0,
                stderr_snippet="pyproject.toml missing in repo root.",
            )

        return VerificationStepResult(
            name="lockfile_integrity",
            command="check uv.lock & pyproject.toml",
            exit_code=0,
            status="PASS",
            duration_seconds=time.time() - t0,
            stdout_snippet=f"uv.lock SHA-256: {lock_hash}",
            artifact_paths=[str(lock_file), str(pyproject_file)],
        )

    def _get_git_commit(self) -> str | None:
        try:
            env = os.environ.copy()
            env["GIT_CONFIG_GLOBAL"] = "/dev/null"
            res = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            return res.stdout.strip() if res.returncode == 0 else None
        except Exception:
            return None

    def _get_git_dirty(self) -> bool:
        try:
            env = os.environ.copy()
            env["GIT_CONFIG_GLOBAL"] = "/dev/null"
            res = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=self.repo_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            return bool(res.stdout.strip()) if res.returncode == 0 else False
        except Exception:
            return False

    def _get_uv_lock_hash(self) -> str | None:
        p = self.repo_root / "uv.lock"
        if p.is_file():
            return hashlib.sha256(p.read_bytes()).hexdigest()
        return None

    def _get_uv_version(self) -> str | None:
        try:
            res = subprocess.run(["uv", "--version"], capture_output=True, text=True, check=False)
            return res.stdout.strip() if res.returncode == 0 else None
        except Exception:
            return None

    def _parse_pytest_metrics(self, step: VerificationStepResult, metrics: dict[str, Any]) -> None:
        output = step.stdout_snippet + "\n" + step.stderr_snippet
        match = re.search(r"(\d+)\s+passed", output)
        passed = int(match.group(1)) if match else 0
        metrics["pytest_passed_tests"] = passed

        match_fail = re.search(r"(\d+)\s+failed", output)
        failed = int(match_fail.group(1)) if match_fail else 0
        metrics["pytest_failed_tests"] = failed

        match_skipped = re.search(r"(\d+)\s+skipped", output)
        skipped = int(match_skipped.group(1)) if match_skipped else 0
        metrics["pytest_skipped_tests"] = skipped

        total = passed + failed + skipped
        metrics["pytest_total_tests"] = total

        if total < 190 or passed < 190:
            step.status = "FAIL"
            step.exit_code = 1 if step.exit_code == 0 else step.exit_code
            step.stderr_snippet += f"\nPytest reported {passed} passed tests (expected at least 190 passed tests for offline acceptance)."
        if failed > 0:
            step.status = "FAIL"
            step.stderr_snippet += f"\nPytest reported {failed} failed test(s)."
        if skipped > 0:
            step.status = "FAIL"
            step.stderr_snippet += f"\nPytest reported {skipped} skipped test(s) (zero skipped allowed in offline acceptance)."
