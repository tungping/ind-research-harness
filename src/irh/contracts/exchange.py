"""ExchangeManifest contract for research and review file relay."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ExchangeKind(StrEnum):
    RESEARCH_EXPORT = "RESEARCH_EXPORT"
    RESEARCH_RETURN = "RESEARCH_RETURN"
    REVIEW_EXPORT = "REVIEW_EXPORT"
    REVIEW_RETURN = "REVIEW_RETURN"


class ExchangeFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    byte_size: int
    sha256: str
    media_type: str

    @field_validator("path")
    @classmethod
    def validate_safe_relative_path(cls, v: str) -> str:
        posix = PurePosixPath(v)
        if posix.is_absolute():
            raise ValueError(f"Exchange path '{v}' must not be absolute.")
        if ".." in posix.parts:
            raise ValueError(f"Exchange path '{v}' contains forbidden parent traversal '..'.")
        return v


class ExchangeManifest(BaseModel):
    """Manifest describing an exported or imported relay package."""

    model_config = ConfigDict(extra="forbid")

    manifest_id: str
    exchange_kind: ExchangeKind
    protocol_version: str = "1.0"
    run_id: str
    contract_id: str
    files: list[ExchangeFile] = Field(default_factory=list)
    permitted_artifacts: list[str] = Field(default_factory=list)
    created_at: str
    expires_at: str | None = None

    def canonical_json(self) -> str:
        data = self.model_dump(mode="json")
        return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def compute_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()
