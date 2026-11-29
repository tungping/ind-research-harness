"""ResultPackage and proposal structures."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import ClaimType, ConfidenceLevel, LinkRelation
from irh.domain.common import NumericFact


class Completeness(StrEnum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    WAITING = "WAITING"


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str
    snapshot_id: str
    locator: str
    text_hash: str
    quote: str
    numeric_fact: NumericFact | None = None
    reported_origin: str | None = None


class ProposedClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_id: str
    title: str
    statement: str
    claim_type: ClaimType = ClaimType.FACT
    confidence: ConfidenceLevel = ConfidenceLevel.MEDIUM
    citations: list[Citation] = Field(default_factory=list)
    valid_from: str | None = None
    valid_to: str | None = None
    numeric_facts: list[NumericFact] = Field(default_factory=list)


class ProposedThesis(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thesis_id: str
    title: str
    statement: str
    confidence: ConfidenceLevel = ConfidenceLevel.MEDIUM
    falsifiers: list[str] = Field(default_factory=list)


class ProposedEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evidence_id: str
    claim_id: str
    snapshot_id: str
    locator: str
    quote: str
    quote_hash: str
    modality: str = "text"


class ProposedLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str
    target_id: str
    relation: LinkRelation
    weight: str = "1.0"


class ExecutionUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Provider CLIs do not all expose token usage.  ``None`` means that the
    # value was not reported; zero would incorrectly claim an observed count.
    tokens_used: int | None = None
    # A subscription CLI does not establish billable cost.  Keep unknown cost
    # distinct from an observed USD 0 amount.
    cost_usd: str | None = None
    external_calls: int = 0


class ResultPackage(BaseModel):
    """Normalized research result package returned by an executor."""

    model_config = ConfigDict(extra="forbid")

    contract_id: str
    contract_hash: str
    run_id: str
    executor_id: str
    completeness: Completeness
    requirement_manifest: dict[str, str] = Field(default_factory=dict)
    failed_searches: list[str] = Field(default_factory=list)
    unmet_requirements: list[str] = Field(default_factory=list)
    proposed_theses: list[ProposedThesis] = Field(default_factory=list)
    proposed_claims: list[ProposedClaim] = Field(default_factory=list)
    proposed_evidence: list[ProposedEvidence] = Field(default_factory=list)
    proposed_links: list[ProposedLink] = Field(default_factory=list)
    falsifiers_identified: list[str] = Field(default_factory=list)
    questions_raised: list[str] = Field(default_factory=list)
    identified_gaps: list[str] = Field(default_factory=list)
    cited_sources: list[Citation] = Field(default_factory=list)
    usage: ExecutionUsage = Field(default_factory=ExecutionUsage)
    simulated: bool = False
    notes: str = ""

    def canonical_json(self) -> str:
        data = self.model_dump(mode="json")
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def compute_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()
