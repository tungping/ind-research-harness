"""Unit tests proving the fail-closed behavior of the acceptance evaluator."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from irh.application.evaluator import (
    AcceptanceEvaluator,
    AssertionType,
    CaseAssertion,
)


def test_evaluator_fails_on_empty_assertions(tmp_path: Path) -> None:
    """If a case has no assertions or expectations, evaluator must fail-closed."""
    case_dir = tmp_path / "EMPTY_CASE"
    case_dir.mkdir(parents=True)

    # case.toml with empty tested_gates
    (case_dir / "case.toml").write_text(
        'case_id = "EMPTY_CASE"\ntitle = "Empty Case"\ntested_gates = []\n',
        encoding="utf-8",
    )
    # expected-assertions with no assertions or expectations
    (case_dir / "expected-assertions.json").write_text(
        '{"case_id": "EMPTY_CASE", "assertions": []}',
        encoding="utf-8",
    )

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=tmp_path, output_dir=out_dir)
    res = evaluator._evaluate_single_case(case_dir, out_dir / "ws")

    assert res.status == "FAIL"
    assert any("Fail-closed" in r for r in res.failure_reasons)


def test_evaluator_fails_on_unexecuted_gate(tmp_path: Path) -> None:
    """If a declared tested_gate is not executed, evaluator must fail."""
    case_dir = tmp_path / "UNEXECUTED_GATE"
    case_dir.mkdir(parents=True)

    (case_dir / "case.toml").write_text(
        'case_id = "UNEXECUTED_GATE"\ntitle = "Unexecuted Gate Case"\ntested_gates = ["NON_EXISTENT_GATE_999"]\n',
        encoding="utf-8",
    )
    (case_dir / "expected-assertions.json").write_text(
        '{"case_id": "UNEXECUTED_GATE", "expected_lifecycle": "FINISHED", "expected_resolution": "COMMITTED"}',
        encoding="utf-8",
    )

    out_dir = tmp_path / "eval_out"
    evaluator = AcceptanceEvaluator(suite_dir=tmp_path, output_dir=out_dir)
    res = evaluator._evaluate_single_case(case_dir, out_dir / "ws")

    assert res.status == "FAIL"
    assert any("NON_EXISTENT_GATE_999" in r for r in res.failure_reasons)


def test_case_assertion_forbids_unknown_type() -> None:
    """CaseAssertion must reject unknown assertion types due to extra='forbid' and closed Enum."""
    with pytest.raises(ValidationError):
        CaseAssertion.model_validate({"type": "completely_unknown_type"})


def test_case_assertion_forbids_extra_fields() -> None:
    """CaseAssertion must reject unknown arbitrary extra fields."""
    with pytest.raises(ValidationError):
        CaseAssertion.model_validate(
            {
                "type": AssertionType.OBJECT_ACTIVE,
                "target_id": "clm-1",
                "malicious_extra_field": 123,
            }
        )
