"""Workspace configuration and metadata models."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from irh.domain.common import WorkspaceMode


class WorkspaceConfig(BaseModel):
    """Schema for workspace.toml."""

    model_config = ConfigDict(extra="forbid")

    workspace_id: str
    mode: WorkspaceMode
    created_at: str
    version: str = "0.1.0"
    topic_id: str
    domain: str = Field(default="semiconductor", pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    policy_name: str
    state_version: int = Field(default=0, ge=0)
    restored_from_backup_id: str | None = None
    restored_from_workspace_id: str | None = None
