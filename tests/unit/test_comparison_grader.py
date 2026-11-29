import json
from pathlib import Path
from unittest.mock import patch

import pytest

from irh.application.comparison_grader import grade_answer
from irh.infrastructure.executors.subscribed_reviewer import SubscribedReviewer


def test_correct_refutation_not_reclassified_by_keywords(tmp_path: Path) -> None:
    source = "TSMC uses GAA."
    answer = "TSMC has not cancelled GAA; the cancellation allegation is false."
    response = '{"status":"EVALUATED","errors":[],"falsifiers":[],"confidence_errors":[],"reason":"Answer refutes the false allegation."}'
    with patch.object(SubscribedReviewer, "_invoke_cli", return_value=response) as call:
        result = grade_answer(
            SubscribedReviewer(),
            "Which architecture?",
            {"source": source},
            {"statements": [answer]},
            tmp_path,
        )
    assert result.status == "EVALUATED"
    assert result.errors == []
    assert answer in call.call_args.args[0]
    assert "expected_disposition" not in call.call_args.args[0]
    assert len(list(tmp_path.glob("*.raw.txt"))) == 1


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        '{"status":"MAYBE","reason":"Unknown"}',
        '{"status":"EVALUATED","reason":"Bad evidence","errors":[{"answer_quote":"invented","source_quote":"GAA","reason":"error"}]}',
    ],
)
def test_invalid_or_unanchored_grades_are_unavailable(tmp_path: Path, raw: str) -> None:
    with patch.object(SubscribedReviewer, "_invoke_cli", return_value=raw):
        result = grade_answer(
            SubscribedReviewer(), "Architecture?", {"s": "GAA"}, {"statements": ["GAA"]}, tmp_path
        )
    assert result.status == "NOT_EVALUATED"


def test_missing_answer_does_not_call_grader_or_earn_credit(tmp_path: Path) -> None:
    with patch.object(SubscribedReviewer, "_invoke_cli") as call:
        result = grade_answer(
            SubscribedReviewer(), "Architecture?", {"s": "GAA"}, {"statements": []}, tmp_path
        )
    call.assert_not_called()
    assert result.status == "NOT_EVALUATED"


def test_grounding_accepts_presentation_equivalent_source_and_confidence_anchor(
    tmp_path: Path,
) -> None:
    """HTML entities and structured confidence fields remain valid anchors."""
    source = "Micron's 1&#945; and 1&#223; nodes are disclosed."
    answer = {
        "statements": ["Micron's 1α and 1β nodes are disclosed."],
        "confidence": ["HIGH"],
    }
    response = json.dumps(
        {
            "status": "EVALUATED",
            "errors": [],
            "falsifiers": [
                {
                    "answer_quote": "1α and 1β nodes are disclosed",
                    "source_quote": "1&#945; and 1&#223; nodes are disclosed",
                    "reason": "The source supports the reported node markers.",
                }
            ],
            "confidence_errors": [
                {
                    "answer_quote": "HIGH",
                    "source_quote": "Micron's 1&#945; and 1&#223; nodes are disclosed.",
                    "reason": "The confidence field is explicitly present in the answer.",
                }
            ],
            "reason": "Grounded with presentation-equivalent source text.",
        }
    )
    with patch.object(SubscribedReviewer, "_invoke_cli", return_value=response):
        result = grade_answer(
            SubscribedReviewer(),
            "Which nodes are disclosed?",
            {"source": source},
            answer,
            tmp_path,
        )

    assert result.status == "EVALUATED"
    assert len(result.falsifiers) == 1
    assert len(result.confidence_errors) == 1


def test_resume_reuses_only_a_completed_grade(tmp_path: Path) -> None:
    """A durable EVALUATED grade is reusable; provider failures remain retryable."""
    response = json.dumps(
        {
            "status": "EVALUATED",
            "errors": [],
            "falsifiers": [],
            "confidence_errors": [],
            "reason": "The answer is grounded.",
        }
    )
    reviewer = SubscribedReviewer()
    with patch.object(SubscribedReviewer, "_invoke_cli", return_value=response) as call:
        first = grade_answer(
            reviewer,
            "Architecture?",
            {"source": "GAA"},
            {"statements": ["GAA"]},
            tmp_path,
        )
    assert first.status == "EVALUATED"

    with patch.object(
        SubscribedReviewer, "_invoke_cli", side_effect=AssertionError("provider must not run")
    ) as retry:
        second = grade_answer(
            reviewer,
            "Architecture?",
            {"source": "GAA"},
            {"statements": ["GAA"]},
            tmp_path,
            reuse_existing=True,
        )
    assert second.status == "EVALUATED"
    retry.assert_not_called()
    assert call.call_count == 1
