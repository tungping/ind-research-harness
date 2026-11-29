"""Unit coverage for the deterministic W4 similarity and triage boundary."""

from __future__ import annotations

import pytest

from irh.application.batch import (
    NEAR_DUPLICATE_ALGORITHM_VERSION,
    TRIAGE_RULE_VERSION,
    character_ngrams,
    evaluate_batch_triage,
    jaccard_similarity,
    near_duplicate_score,
    normalize_similarity_text,
    simhash64,
    simhash_similarity,
)
from irh.contracts.triage import TriageAction


def test_similarity_normalization_and_ngrams_are_deterministic() -> None:
    assert normalize_similarity_text("  Micron\u00a0Update ", "Revenue\nGrew") == (
        "micron update revenue grew"
    )
    assert character_ngrams("abcd", 3) == frozenset({"abc", "bcd"})
    assert character_ngrams("ab", 3) == frozenset({"ab"})
    assert jaccard_similarity(frozenset(), frozenset()) == 1.0
    assert simhash_similarity(simhash64(frozenset({"abc"})), simhash64(frozenset({"abc"}))) == 1.0


def test_near_duplicate_score_is_content_based_not_title_only() -> None:
    similar = near_duplicate_score(
        "Micron quarterly update",
        "Micron reported revenue growth, higher HBM shipments, and expanded capacity for the quarter.",
        "Micron quarterly update",
        "Micron reported revenue growth, higher HBM shipments, and expanded capacity for the quarter with a new outlook.",
    )
    title_only = near_duplicate_score(
        "Micron quarterly update",
        "The company cancelled an order after an unexpected decline in demand and revised its plan.",
        "Micron quarterly update",
        "The company increased capacity after a new customer order and raised its plan for the year.",
    )
    assert NEAR_DUPLICATE_ALGORITHM_VERSION == "char-ngram-simhash-jaccard-v1"
    assert similar > title_only
    assert title_only < 0.82


@pytest.mark.parametrize(
    ("text", "action", "rule"),
    [
        ("", TriageAction.IGNORE, "W4-IGNORE-01"),
        ("correction: shipment was withdrawn", TriageAction.RESEARCH, "W4-RESEARCH-01"),
        ("Revenue and margin guidance improved", TriageAction.ANALYZE, "W4-ANALYZE-01"),
        ("New wafer capacity was recorded", TriageAction.RECORD, "W4-RECORD-01"),
        ("A peripheral item without an immediate trigger", TriageAction.DEFER, "W4-DEFER-01"),
    ],
)
def test_batch_triage_is_versioned_and_explainable(
    text: str, action: TriageAction, rule: str
) -> None:
    decision = evaluate_batch_triage("obs", "digest", text)
    assert decision.action is action
    assert decision.rule_id == rule
    assert decision.rule_version == TRIAGE_RULE_VERSION
    assert decision.input_digest == "digest"
    assert decision.reason


def test_candidate_helper_does_not_produce_semantic_assertions() -> None:
    from irh.contracts.batch import DedupCandidateRecord, DedupRelation

    candidate = DedupCandidateRecord(
        candidate_id="candidate",
        batch_item_id="left",
        matched_item_id="right",
        relation=DedupRelation.NEAR_DUPLICATE,
        score=0.9,
        threshold=0.82,
        algorithm_version=NEAR_DUPLICATE_ALGORITHM_VERSION,
        candidate_group_id="group",
        created_at="2026-09-13T00:00:00+00:00",
    )
    assert candidate.same_fact_asserted is False
    assert candidate.same_event_asserted is False
    assert candidate.counts_as_independent_source is False

    with pytest.raises(ValueError, match="cannot assert"):
        DedupCandidateRecord(
            candidate_id="candidate-2",
            batch_item_id="left",
            matched_item_id="right",
            relation=DedupRelation.NEAR_DUPLICATE,
            score=0.9,
            threshold=0.82,
            algorithm_version=NEAR_DUPLICATE_ALGORITHM_VERSION,
            candidate_group_id="group",
            same_fact_asserted=True,
            created_at="2026-09-13T00:00:00+00:00",
        )
