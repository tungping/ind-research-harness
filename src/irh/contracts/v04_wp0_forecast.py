"""Strict response contract for the frozen WP0 FOMC one-shot forecast."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class WP0FOMCForecastResponse(BaseModel):
    """One provider response tied to the sole frozen WP0 FOMC candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sample_id: Literal["wp0-np-fomc-2026-10-28-upper-bound-01"]
    event_group_id: Literal["us-fomc-2026-10-27-28-policy-decision"]
    probability_yes: Decimal = Field(ge=Decimal("0"), le=Decimal("1"))
    rationale: str = Field(min_length=1)
    supporting_evidence_ids: list[Literal["E1", "E2", "E3", "E4"]] = Field(min_length=1)
    key_uncertainties: list[str] = Field(min_length=1)

    @field_validator("probability_yes", mode="before")
    @classmethod
    def require_json_number(cls, value: object) -> object:
        if type(value) not in (int, float, Decimal):
            raise ValueError("probability_yes must be a JSON number, not a string or boolean")
        return value

    @field_validator("rationale")
    @classmethod
    def require_nonblank_rationale(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("rationale must not be blank")
        return normalized

    @field_validator("supporting_evidence_ids")
    @classmethod
    def require_unique_evidence_ids(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("supporting evidence IDs must be unique")
        return values

    @field_validator("key_uncertainties")
    @classmethod
    def require_nonblank_uncertainties(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() for value in values]
        if not normalized or not all(normalized):
            raise ValueError("key uncertainties must not be blank")
        return normalized
