"""Forecast Ledger contracts keep scoreable forecasts distinct and complete."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from irh.contracts.canonical import (
    CanonicalRevision,
    ClaimPayload,
    ClaimType,
    ObjectKind,
)
from irh.contracts.forecast import (
    ForecastEventKind,
    ForecastLedgerData,
    ForecastScoreability,
    ForecastStatus,
    ForecastTerms,
)


def _terms(**overrides: object) -> ForecastTerms:
    values: dict[str, object] = {
        "variable": "quarterly DRAM contract price",
        "unit": "percent change",
        "direction": "up",
        "lower_bound": None,
        "upper_bound": None,
        "probability": Decimal("0.7"),
        "horizon_start": datetime(2026, 10, 1, tzinfo=UTC),
        "horizon_end": datetime(2026, 12, 31, 23, 59, tzinfo=UTC),
        "resolution_source": "supplier-published quarterly contract-price report",
        "resolution_rule": "Use the first published Q4 2026 quarter-over-quarter index.",
        "invalidation_conditions": ["The publisher withdraws the Q4 index."],
        "as_of_cutoff": datetime(2026, 9, 23, 3, 0, tzinfo=UTC),
    }
    values.update(overrides)
    return ForecastTerms.model_validate(values)


def _ledger_data(**overrides: object) -> ForecastLedgerData:
    values: dict[str, object] = {
        "terms": _terms(),
        "research_run_id": "run-research-123",
        "policy_id": "mvp-0.1-offline",
        "policy_version": "1.0",
        "status": ForecastStatus.OPEN,
        "event_kind": ForecastEventKind.RECORDED,
        "event_at": datetime(2026, 9, 23, 3, 1, tzinfo=UTC),
        "event_reason": None,
        "supersedes_forecast_id": None,
        "idempotency_key": "forecast-record-123",
        "request_sha256": "a" * 64,
    }
    values.update(overrides)
    return ForecastLedgerData.model_validate(values)


def test_scoreable_forecast_requires_direction_or_complete_numeric_range() -> None:
    with pytest.raises(ValidationError, match="direction or both numeric bounds"):
        _terms(direction=None)

    with pytest.raises(ValidationError, match="both numeric bounds"):
        _terms(direction=None, lower_bound=Decimal("1.0"))

    with pytest.raises(ValidationError, match="lower_bound must not exceed upper_bound"):
        _terms(
            direction=None,
            lower_bound=Decimal("5"),
            upper_bound=Decimal("2"),
        )


def test_scoreable_forecast_requires_aware_ordered_times_and_resolution_basis() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        _terms(as_of_cutoff=datetime(2026, 9, 23, 3, 0))

    with pytest.raises(ValidationError, match="horizon_end must be after horizon_start"):
        _terms(
            horizon_end=datetime(2026, 9, 30, tzinfo=UTC),
        )

    with pytest.raises(ValidationError, match="resolution_source"):
        _terms(resolution_source=" ")


def test_canonical_forecast_claim_preserves_typed_ledger_data() -> None:
    payload = ClaimPayload(
        claim_type=ClaimType.FORECAST,
        subject="Memory suppliers",
        statement="Quarterly DRAM contract prices will rise in Q4 2026.",
    ).model_dump()
    payload["forecast_ledger"] = _ledger_data().model_dump(mode="json")

    revision = CanonicalRevision(
        object_id="forecast-q4-dram-price",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=payload,
    )

    assert revision.payload["claim_type"] == "forecast"
    assert revision.payload["forecast_ledger"]["terms"]["variable"] == (
        "quarterly DRAM contract price"
    )
    assert revision.payload["forecast_ledger"]["status"] == "open"


def test_scenario_is_not_a_scoreable_forecast() -> None:
    scenario = ClaimPayload(
        claim_type=ClaimType.SCENARIO,
        subject="Memory suppliers",
        statement="A supply disruption could delay packaging output.",
    )
    revision = CanonicalRevision(
        object_id="scenario-memory-supply",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=scenario.model_dump(),
    )

    assert revision.payload["claim_type"] == "scenario"
    assert "forecast_ledger" not in revision.payload


def test_legacy_forecast_claim_is_explicitly_unscored() -> None:
    legacy = CanonicalRevision(
        object_id="legacy-forecast-001",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=ClaimPayload(
            claim_type=ClaimType.FORECAST,
            subject="Memory suppliers",
            statement="A legacy forecast without frozen resolution criteria.",
        ).model_dump(),
    )
    scoreable_payload = ClaimPayload(
        claim_type=ClaimType.FORECAST,
        subject="Memory suppliers",
        statement="Quarterly DRAM contract prices will rise in Q4 2026.",
    ).model_dump()
    scoreable_payload["forecast_ledger"] = _ledger_data().model_dump(mode="json")
    scoreable = CanonicalRevision(
        object_id="scoreable-forecast-001",
        revision=1,
        kind=ObjectKind.CLAIM,
        topic_id="semiconductors-chips-memory",
        payload=scoreable_payload,
    )

    assert legacy.forecast_scoreability == ForecastScoreability.LEGACY_UNSCORED
    assert scoreable.forecast_scoreability == ForecastScoreability.SCOREABLE


def test_source_statement_remains_distinct_from_fact_and_forecast() -> None:
    source_statement = ClaimPayload(
        claim_type=ClaimType.SOURCE_STATEMENT,
        subject="Memory supplier",
        statement="The company expects to ramp production in the second half of 2027.",
    )

    assert source_statement.claim_type == ClaimType.SOURCE_STATEMENT
    assert source_statement.claim_type != ClaimType.FACT
    assert source_statement.claim_type != ClaimType.FORECAST


def test_only_forecast_claims_may_carry_scoreable_forecast_details() -> None:
    payload = ClaimPayload(
        claim_type=ClaimType.FACT,
        subject="Memory suppliers",
        statement="A source reports a capacity expansion.",
    ).model_dump()
    payload["forecast_ledger"] = _ledger_data().model_dump(mode="json")

    with pytest.raises(ValidationError, match="only valid on a forecast Claim"):
        CanonicalRevision(
            object_id="fact-with-forecast-terms",
            revision=1,
            kind=ObjectKind.CLAIM,
            topic_id="semiconductors-chips-memory",
            payload=payload,
        )


def test_forecast_ledger_data_requires_matching_event_status() -> None:
    with pytest.raises(ValidationError, match="event kind and status must agree"):
        _ledger_data(
            status=ForecastStatus.DUE,
            event_kind=ForecastEventKind.RECORDED,
            event_at=datetime(2026, 9, 23, 3, 2, tzinfo=UTC),
        )


def test_forecast_ledger_data_requires_revision_link_for_revisions() -> None:
    with pytest.raises(ValidationError, match="supersedes_forecast_id"):
        _ledger_data(
            event_kind=ForecastEventKind.REVISED,
            event_reason="Updated after new evidence.",
            event_at=datetime(2026, 9, 23, 3, 2, tzinfo=UTC),
        )


def test_forecast_public_schemas_export_and_check(tmp_path: Path) -> None:
    from irh.application.schema_service import SCHEMAS, check_schemas, export_schemas

    forecast_schemas = {
        "forecast-basis-reference.schema.json",
        "forecast-terms.schema.json",
        "forecast-ledger-data.schema.json",
        "forecast-record-request.schema.json",
    }
    assert forecast_schemas <= SCHEMAS.keys()
    export_schemas(tmp_path)
    assert check_schemas(tmp_path)["matched"] is True
    checked_in = check_schemas(Path("schemas"))
    assert all(checked_in["results"][name] for name in forecast_schemas)
