"""Explicit manifest for local saved-content acquisition; no fetch or research."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class SavedContentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1)
    path: str = Field(min_length=1)
    identity_key: str = Field(min_length=1)
    publisher: str = Field(min_length=1)
    url: str
    content_type: str
    document_role: Literal["article", "listing"]
    captured_at: str
    title: str | None = None
    expected_raw_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    synthetic: bool = False

    @field_validator("document_id", "identity_key", "publisher")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("blank identity metadata")
        return value

    @field_validator("path")
    @classmethod
    def local_relative(cls, value: str) -> str:
        if Path(value).is_absolute() or ".." in Path(value).parts:
            raise ValueError("saved path must be relative and remain within manifest root")
        return value

    @field_validator("url")
    @classmethod
    def public_locator(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("explicit HTTP(S) canonical URL without credentials required; not fetched")
        return value

    @field_validator("captured_at")
    @classmethod
    def acquired_instant(cls, value: str) -> str:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError("captured_at requires a timezone")
        return instant.astimezone(UTC).isoformat()


class SavedContentManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_name: Literal["irh.saved-content-ingestion.v1"] = Field(alias="schema")
    manifest_id: str = Field(min_length=1)
    documents: list[SavedContentItem] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_documents(self) -> SavedContentManifest:
        ids = [item.document_id for item in self.documents]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate document_id")
        return self
