"""Context Slice contract for research planning."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from irh.contracts.canonical import CanonicalRevision


class ContextSlice(BaseModel):
    """Structured context slice preserving evidence, falsifiers, and omissions."""

    model_config = ConfigDict(extra="forbid")

    topic_id: str
    base_state_version: int
    theses: list[CanonicalRevision] = Field(default_factory=list)
    claims: list[CanonicalRevision] = Field(default_factory=list)
    evidence: list[CanonicalRevision] = Field(default_factory=list)
    questions: list[CanonicalRevision] = Field(default_factory=list)
    falsifiers: list[str] = Field(default_factory=list)
    competing_hypotheses: list[str] = Field(default_factory=list)
    omissions: list[str] = Field(default_factory=list)
    summary: str = ""
