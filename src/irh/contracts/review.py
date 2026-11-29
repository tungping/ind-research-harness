"""ReviewTask and ReviewResult contracts for blind and compare reviews."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.context import ContextSlice
from irh.contracts.result import ProposedClaim


class ReviewPhase(StrEnum):
    BLIND = "BLIND"
    COMPARE = "COMPARE"


class ReviewVerdict(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    REVISE = "REVISE"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class ReviewTask(BaseModel):
    """Review task dispatched to a reviewer (blind or compare)."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    run_id: str
    contract_id: str
    phase: ReviewPhase
    question: str
    requirements: list[str] = Field(default_factory=list)
    permitted_source_ids: list[str] = Field(default_factory=list)
    permitted_artifact_hashes: list[str] = Field(default_factory=list)
    context_slice: ContextSlice
    proposals_to_review: list[ProposedClaim] = Field(default_factory=list)
    blind_review_hash: str | None = None
    created_at: str

    def canonical_json(self) -> str:
        data = self.model_dump(mode="json")
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def compute_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


class ReviewResultItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str
    verdict: ReviewVerdict
    rule_id: str
    reason: str
    citations: list[str] = Field(default_factory=list)


class ReviewResult(BaseModel):
    """Review result evaluated by a reviewer."""

    model_config = ConfigDict(extra="forbid")

    result_id: str
    task_id: str
    task_hash: str
    reviewer_id: str
    phase: ReviewPhase
    verdict: ReviewVerdict
    items: list[ReviewResultItem] = Field(default_factory=list)
    material_access: str = "local_permitted_artifacts"
    identified_gaps: list[str] = Field(default_factory=list)
    simulated: bool = False
    created_at: str

    def canonical_json(self) -> str:
        data = self.model_dump(mode="json")
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def compute_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()
