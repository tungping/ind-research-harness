"""Triage contracts and rule evaluation outcomes."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class TriageAction(StrEnum):
    """Categorization action resulting from observation triage."""

    IGNORE = "ignore"
    RECORD = "record"
    ANALYZE = "analyze"
    RESEARCH = "research"
    DEFER = "defer"


class TriageDecision(BaseModel):
    """Decision for a single observation."""

    model_config = ConfigDict(extra="forbid")

    observation_id: str
    action: TriageAction
    rule_id: str
    input_digest: str
    reason: str
