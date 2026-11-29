"""Tests for deterministic anomaly research candidate detection."""

from __future__ import annotations

import pytest

from irh.application.anomaly_candidates import compile_anomaly_candidates
from irh.contracts.canonical import (
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    EvidencePayload,
    ObjectKind,
)
from irh.domain.common import NumericFact

TOPIC = "semiconductors-chips-memory"


def _evidence(
    object_id: str,
    revision: int,
    value: str | None,
    *,
    extracted_text: str | None = None,
) -> CanonicalRevision:
    facts = []
    if value is not None:
        facts.append(
            NumericFact(
                raw_text=f"{value} units",
                value=value,
                unit="units",
                period=f"2026-Q{revision}",
                basis="reported",
            )
        )
    return CanonicalRevision(
        object_id=object_id,
        revision=revision,
        kind=ObjectKind.EVIDENCE,
        topic_id=TOPIC,
        payload=EvidencePayload(
            snapshot_id="snapshot-f5",
            locator="filing#capacity",
            extracted_text=extracted_text or f"Capacity {value or 'not reported'}.",
            numeric_facts=facts,
        ).model_dump(),
    )


def _claim(object_id: str, revision: int, statement: str) -> CanonicalRevision:
    return CanonicalRevision(
        object_id=object_id,
        revision=revision,
        kind=ObjectKind.CLAIM,
        topic_id=TOPIC,
        payload=ClaimPayload(
            claim_type=ClaimType.FACT,
            subject="Memory capacity",
            statement=statement,
        ).model_dump(),
    )


def test_material_change_preserves_exact_prior_comparison_and_is_stable() -> None:
    previous = _evidence("evidence-f5", 1, "100")
    current = _evidence("evidence-f5", 2, "125")

    result = compile_anomaly_candidates(
        [current],
        {current.object_id: [previous, current]},
        topic_id=TOPIC,
        state_version=2,
    )
    repeated = compile_anomaly_candidates(
        [current],
        {current.object_id: [previous, current]},
        topic_id=TOPIC,
        state_version=2,
    )

    assert result.status == "ok"
    assert result.threshold.threshold_version == "semiconductor-v0.3.0"
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.trigger_object_id == "evidence-f5"
    assert candidate.trigger_revision == 2
    assert candidate.prior_comparison.revision == 1
    assert candidate.prior_comparison.measurement.value == "100"
    assert candidate.detected_change.current_value == "125"
    assert candidate.detected_change.absolute_delta == "25"
    assert candidate.detected_change.relative_change == "0.25"
    assert candidate.detected_change.direction == "increase"
    assert candidate.threshold.minimum_relative_change == "0.10"
    assert candidate.required_evidence
    assert result.model_dump(mode="json") == repeated.model_dump(mode="json")


def test_empty_results_distinguish_below_threshold_from_unchanged() -> None:
    previous = _evidence("evidence-f5", 1, "100")
    below = _evidence("evidence-f5", 2, "105")
    unchanged = _evidence("evidence-f5", 2, "100", extracted_text="Wording changed.")

    below_result = compile_anomaly_candidates(
        [below],
        {below.object_id: [previous, below]},
        topic_id=TOPIC,
        state_version=2,
    )
    unchanged_result = compile_anomaly_candidates(
        [unchanged],
        {unchanged.object_id: [previous, unchanged]},
        topic_id=TOPIC,
        state_version=2,
    )

    assert below_result.status == "empty"
    assert [item.code for item in below_result.diagnostics] == ["below_threshold"]
    assert unchanged_result.status == "empty"
    assert [item.code for item in unchanged_result.diagnostics] == ["no_change"]


def test_insufficient_results_distinguish_missing_history_and_measurement() -> None:
    no_history = _evidence("evidence-no-history", 1, "100")
    missing_measurement_previous = _evidence("evidence-no-measurement", 1, None)
    missing_measurement_current = _evidence("evidence-no-measurement", 2, None)

    no_history_result = compile_anomaly_candidates(
        [no_history],
        {no_history.object_id: [no_history]},
        topic_id=TOPIC,
        state_version=1,
    )
    missing_measurement_result = compile_anomaly_candidates(
        [missing_measurement_current],
        {
            missing_measurement_current.object_id: [
                missing_measurement_previous,
                missing_measurement_current,
            ]
        },
        topic_id=TOPIC,
        state_version=2,
    )

    assert no_history_result.status == "insufficient"
    assert [item.code for item in no_history_result.diagnostics] == ["missing_history"]
    assert missing_measurement_result.status == "insufficient"
    assert [item.code for item in missing_measurement_result.diagnostics] == ["missing_measurement"]


def test_changed_claim_without_measurement_is_not_treated_as_anomaly() -> None:
    previous = _claim("claim-f5", 1, "Capacity remains stable.")
    current = _claim("claim-f5", 2, "Capacity increased.")

    result = compile_anomaly_candidates(
        [current],
        {current.object_id: [previous, current]},
        topic_id=TOPIC,
        state_version=2,
    )

    assert result.status == "insufficient"
    assert result.candidates == []
    assert result.diagnostics[0].code == "missing_measurement"
    assert result.model_json_schema()["additionalProperties"] is False


def test_same_units_with_different_metric_labels_fail_closed() -> None:
    previous = _evidence("evidence-f5", 1, "100", extracted_text="Capacity was reported.")
    current = _evidence("evidence-f5", 2, "125", extracted_text="Capacity was reported.")
    previous.payload["numeric_facts"][0]["raw_text"] = "100 units shipped"
    current.payload["numeric_facts"][0]["raw_text"] = "125 units of capacity"

    result = compile_anomaly_candidates(
        [current],
        {current.object_id: [previous, current]},
        topic_id=TOPIC,
        state_version=2,
    )

    assert result.status == "insufficient"
    assert result.candidates == []
    assert result.diagnostics[0].code == "missing_measurement"


@pytest.mark.parametrize(
    ("prior_value", "current_value"),
    [("100", "NaN"), ("100", "Infinity"), ("-Infinity", "125")],
    ids=["current-nan", "current-infinity", "prior-negative-infinity"],
)
def test_non_finite_numeric_facts_fail_closed(prior_value: str, current_value: str) -> None:
    previous = _evidence("evidence-f5", 1, prior_value)
    current = _evidence("evidence-f5", 2, current_value)

    result = compile_anomaly_candidates(
        [current],
        {current.object_id: [previous, current]},
        topic_id=TOPIC,
        state_version=2,
    )

    assert result.status == "insufficient"
    assert result.candidates == []
    assert [item.code for item in result.diagnostics] == ["invalid_measurement"]
    assert (
        str(prior_value) in result.diagnostics[0].explanation
        or str(current_value) in result.diagnostics[0].explanation
    )
