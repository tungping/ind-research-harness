"""Unit tests for domain common types, temporal values and numeric facts."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from irh.domain.common import (
    ExitCode,
    IdFactory,
    NumericFact,
    TemporalPrecision,
    TemporalValue,
    WorkspaceMode,
)


def test_exit_codes_match_mvp_specification() -> None:
    assert ExitCode.SUCCESS.value == 0
    assert ExitCode.USAGE_ERROR.value == 2
    assert ExitCode.WAITING.value == 10
    assert ExitCode.REJECTED.value == 20
    assert ExitCode.CONFLICT.value == 21
    assert ExitCode.WORKSPACE_BUSY.value == 22
    assert ExitCode.UNSUPPORTED.value == 23
    assert ExitCode.LIMIT_EXCEEDED.value == 24
    assert ExitCode.UNEXPECTED_ERROR.value == 1
    assert ExitCode.USER_INTERRUPT.value == 130


def test_numeric_fact_precision_and_forbid_extra() -> None:
    fact = NumericFact(
        raw_text="Operating income increased 42.5% to $1,250,000,000",
        value="1250000000.00",
        unit="USD",
        currency="USD",
        period="Q2-2026",
    )
    assert fact.as_decimal() == Decimal("1250000000.00")

    # Extra fields forbidden
    with pytest.raises(ValidationError):
        NumericFact(
            raw_text="val",
            value="100",
            unit="chips",
            unrecognized_field="forbidden",  # type: ignore[call-arg]
        )


def test_temporal_value_structure() -> None:
    tv = TemporalValue(
        raw_text="2026年第二季度",
        normalized_value="2026-Q2",
        precision=TemporalPrecision.QUARTER,
    )
    assert tv.precision == TemporalPrecision.QUARTER
    assert tv.timezone is None


def test_id_factory_deterministic_for_fixtures() -> None:
    id1 = IdFactory.make_id(WorkspaceMode.FIXTURE, seed="case-001")
    id2 = IdFactory.make_id(WorkspaceMode.FIXTURE, seed="case-001")
    id3 = IdFactory.make_id(WorkspaceMode.FIXTURE, seed="case-002")
    assert id1 == id2
    assert id1 != id3

    offline_id1 = IdFactory.make_id(WorkspaceMode.OFFLINE)
    offline_id2 = IdFactory.make_id(WorkspaceMode.OFFLINE)
    assert offline_id1 != offline_id2
