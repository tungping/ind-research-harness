"""Result contract for a workspace-global, local source replacement."""

from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel

from irh.contracts.automation import AutomationSchedule, SourceDefinition


def source_policy_hash(source: SourceDefinition) -> str:
    """Bind all normalized policy fields, including the enabled state."""
    encoded = json.dumps(
        source.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class SourceReplacementResult(BaseModel):
    status: str
    workspace_id: str
    old_source: SourceDefinition
    new_source: SourceDefinition
    expected_old_policy_hash: str
    new_policy_hash: str
    old_source_after: SourceDefinition | None = None
    old_policy_hash_after: str | None = None
    enabled_before: list[str]
    enabled_after: list[str]
    schedules: list[AutomationSchedule]
    blockers: list[str]
    impact: str = "workspace-global enabled sources; no source-to-schedule membership"
    website_readability: str = "UNVERIFIED"
    preserved_history: str = (
        "all prior cursors, robots, budgets, tasks, windows, attempts and history"
    )
    live_compatibility: str = "UNVERIFIED; no daemon hot reload or frozen W8 compatibility"
