"""Acceptance test running the full offline evaluation suite (A01-A20)."""

from __future__ import annotations

from pathlib import Path

from irh.application.evaluator import AcceptanceEvaluator


def test_eval_suite_end_to_end(tmp_path: Path) -> None:
    suite_dir = Path("tests/fixtures/acceptance")
    out_dir = tmp_path / "eval_out"

    evaluator = AcceptanceEvaluator(suite_dir=suite_dir, output_dir=out_dir)
    report = evaluator.run_suite()

    assert report.total_cases == 20
    assert report.passed_cases == 20
    assert report.failed_cases == 0
    assert len(report.unrun_external_gates) == 5
    assert "G-REAL-01" in report.unrun_external_gates
    assert "G-REAL-05" in report.unrun_external_gates

    # Verify generated artifact files
    assert (out_dir / "evaluation-report.json").is_file()
    assert (out_dir / "evaluation-report.md").is_file()

    md_content = (out_dir / "evaluation-report.md").read_text(encoding="utf-8")
    assert "Acceptance Evaluation Report" in md_content
    assert "A01" in md_content
    assert "A20" in md_content
    assert "100.0%" in md_content
