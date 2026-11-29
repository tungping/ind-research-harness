"""Test running the full acceptance evaluation suite against a read-only fixture directory."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

from irh.application.evaluator import AcceptanceEvaluator


def _make_readonly(path: Path) -> None:
    for root, dirs, files in os.walk(path):
        for f in files:
            os.chmod(os.path.join(root, f), stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        for d in dirs:
            os.chmod(
                os.path.join(root, d),
                stat.S_IRUSR
                | stat.S_IXUSR
                | stat.S_IRGRP
                | stat.S_IXGRP
                | stat.S_IROTH
                | stat.S_IXOTH,
            )
    os.chmod(
        path,
        stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH,
    )


def _make_writable(path: Path) -> None:
    if not path.exists():
        return
    for root, dirs, files in os.walk(path):
        for f in files:
            try:
                os.chmod(os.path.join(root, f), stat.S_IWUSR | stat.S_IRUSR)
            except OSError:
                pass
        for d in dirs:
            try:
                os.chmod(os.path.join(root, d), stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)
            except OSError:
                pass
    try:
        os.chmod(path, stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)
    except OSError:
        pass


def test_eval_suite_on_readonly_filesystem(tmp_path: Path) -> None:
    src_suite = Path("tests/fixtures/acceptance").resolve()
    ro_suite = tmp_path / "readonly_acceptance_suite"
    shutil.copytree(src_suite, ro_suite)

    # Compute snapshot of file paths before locking down permissions
    before_files = sorted(p.relative_to(ro_suite) for p in ro_suite.rglob("*"))

    _make_readonly(ro_suite)

    out_dir = tmp_path / "eval_out"
    try:
        evaluator = AcceptanceEvaluator(suite_dir=ro_suite, output_dir=out_dir)
        report = evaluator.run_suite()

        assert report.total_cases == 20
        assert report.passed_cases == 20
        assert report.failed_cases == 0

        # Verify zero writes occurred in ro_suite
        after_files = sorted(p.relative_to(ro_suite) for p in ro_suite.rglob("*"))
        assert before_files == after_files
    finally:
        _make_writable(ro_suite)
