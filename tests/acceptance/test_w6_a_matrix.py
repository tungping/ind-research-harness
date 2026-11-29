"""One public acceptance node per A01-A20 case for the W6 matrix."""

from __future__ import annotations

from pathlib import Path

import pytest

from irh.application.evaluator import AcceptanceEvaluator

A_CASE_IDS = tuple(f"A{index:02d}" for index in range(1, 21))


@pytest.mark.parametrize("case_id", A_CASE_IDS, ids=A_CASE_IDS)
def test_a_case(case_id: str, tmp_path: Path) -> None:
    """Execute each A case through the same evaluator seam used by the CLI."""
    evaluator = AcceptanceEvaluator(
        suite_dir=Path("tests/fixtures/acceptance"), output_dir=tmp_path / "evaluator-output"
    )
    result = evaluator.evaluate_case(case_id, tmp_path / "workspace")

    assert result.case_id == case_id
    assert result.status == "PASS", result.failure_reasons
    assert result.failed_assertions == 0
    assert result.evidence_path
