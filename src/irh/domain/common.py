"""Common domain types, enums, values and identification factories."""

from __future__ import annotations

import uuid
from decimal import Decimal
from enum import IntEnum, StrEnum

from pydantic import BaseModel, ConfigDict, Field


class ExitCode(IntEnum):
    """CLI exit codes specified by MVP-0.1 Section 11.2."""

    SUCCESS = 0
    USAGE_ERROR = 2
    WAITING = 10
    REJECTED = 20
    CONFLICT = 21
    WORKSPACE_BUSY = 22
    UNSUPPORTED = 23
    LIMIT_EXCEEDED = 24
    UNEXPECTED_ERROR = 1
    USER_INTERRUPT = 130


class WorkspaceMode(StrEnum):
    """Workspace execution mode."""

    OFFLINE = "offline"
    FIXTURE = "fixture"


class TemporalPrecision(StrEnum):
    """Precision of temporal data."""

    INSTANT = "instant"
    DAY = "day"
    MONTH = "month"
    QUARTER = "quarter"
    YEAR = "year"
    UNKNOWN = "unknown"


class TemporalValue(BaseModel):
    """Structured temporal observation as defined in MVP-0.1 Section 6.2."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    raw_text: str
    normalized_value: str
    precision: TemporalPrecision
    timezone: str | None = None
    basis: str | None = None


class NumericFact(BaseModel):
    """Structured numeric fact preserving currency, unit, and period."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    raw_text: str
    value: str = Field(description="Decimal string representation, NaN/Infinity forbidden")
    unit: str
    currency: str | None = None
    period: str | None = None
    basis: str | None = None
    scale: str | None = None
    source_locator: str | None = None

    def as_decimal(self) -> Decimal:
        return Decimal(self.value)


class IdFactory:
    """Factory for generating unique IDs, with deterministic UUID5 for fixtures."""

    FIXTURE_NAMESPACE: uuid.UUID = uuid.UUID("3fa85f64-5717-4562-b3fc-2c963f66afa6")

    @classmethod
    def make_id(cls, mode: WorkspaceMode = WorkspaceMode.OFFLINE, seed: str | None = None) -> str:
        if seed is not None:
            return str(uuid.uuid5(cls.FIXTURE_NAMESPACE, seed))
        return str(uuid.uuid4())
