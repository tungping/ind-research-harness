"""ResearchContract definition and related models."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from irh.contracts.context import ContextSlice

RESEARCH_CONTRACT_SCHEMA_VERSION = "1.0"


class QuestionType(StrEnum):
    FACTUAL = "FACTUAL"
    CAUSAL = "CAUSAL"
    FORECAST = "FORECAST"
    FALSIFICATION = "FALSIFICATION"
    METRIC_CHECK = "METRIC_CHECK"


class ResearchDepth(StrEnum):
    SHALLOW = "SHALLOW"
    STANDARD = "STANDARD"
    DEEP = "DEEP"


class CapabilityRequirements(BaseModel):
    model_config = ConfigDict(extra="forbid")

    simulated: bool = False
    tools: list[str] = Field(default_factory=list)


class BudgetRequirements(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_tokens: int | None = None
    max_cost_usd: str | None = "0"
    cost_status: Literal["KNOWN_LIMIT", "UNKNOWN_ACCEPTED"] = "KNOWN_LIMIT"
    max_external_calls: int = 0

    @model_validator(mode="after")
    def validate_cost_disclosure(self) -> BudgetRequirements:
        if self.cost_status == "UNKNOWN_ACCEPTED":
            if self.max_cost_usd is not None:
                raise ValueError(
                    "unknown accepted provider cost must not be represented as a number"
                )
            return self

        if self.max_cost_usd is None:
            raise ValueError("a known cost limit requires a numeric max_cost_usd")
        try:
            amount = Decimal(self.max_cost_usd)
        except InvalidOperation as exc:
            raise ValueError("max_cost_usd must be a decimal string") from exc
        if not amount.is_finite() or amount < Decimal("0"):
            raise ValueError("max_cost_usd must be a finite non-negative amount")
        return self


class ResearchContract(BaseModel):
    """Immutable contract governing an individual research run."""

    model_config = ConfigDict(extra="forbid")

    contract_id: str
    version: int = 1
    run_id: str
    topic_id: str
    base_state_version: int
    policy_id: str
    question: str
    question_type: QuestionType
    purpose: str
    depth: ResearchDepth = ResearchDepth.STANDARD
    context: ContextSlice
    requirement_ids: list[str] = Field(default_factory=list)
    permitted_source_ids: list[str] = Field(default_factory=list)
    permitted_artifact_hashes: list[str] = Field(default_factory=list)
    knowledge_cutoff: str
    capabilities_required: CapabilityRequirements = Field(default_factory=CapabilityRequirements)
    budget: BudgetRequirements = Field(default_factory=BudgetRequirements)
    delivery_requirements: list[str] = Field(default_factory=list)
    deadline_at: str | None = None

    @property
    def schema_version(self) -> str:
        """Canonical persistence schema version for this contract model.

        The database stores this version beside the immutable payload.  Keeping
        the value on the parsed model gives handoff validation one canonical
        value to compare with the persisted row without changing the payload
        hash of existing contracts.
        """

        return RESEARCH_CONTRACT_SCHEMA_VERSION

    def canonical_json(self) -> str:
        data = self.model_dump(mode="json")
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def compute_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()
