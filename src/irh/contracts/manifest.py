"""Source manifest contracts for ingesting local files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from irh.domain.common import TemporalPrecision, TemporalValue


class SourceManifestItem(BaseModel):
    """Manifest entry describing a single local source file."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(description="Relative path to file from manifest root")
    source_type: str = Field(description="One of: txt, md, html, pdf, csv, feed")
    publisher: str
    canonical_locator: str
    identity_key: str
    published_at: TemporalValue | str
    event_time: TemporalValue | str | None = None
    data_period: str | None = None
    provenance: str = "local_file"
    synthetic: bool = False
    expected_hash: str | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_temporal_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            # If published_at is a string, wrap it in TemporalValue
            pub = data.get("published_at")
            if isinstance(pub, str):
                data["published_at"] = TemporalValue(
                    raw_text=pub,
                    normalized_value=pub,
                    precision=TemporalPrecision.DAY
                    if len(pub) == 10
                    else TemporalPrecision.INSTANT,
                )
            evt = data.get("event_time")
            if isinstance(evt, str):
                data["event_time"] = TemporalValue(
                    raw_text=evt,
                    normalized_value=evt,
                    precision=TemporalPrecision.DAY
                    if len(evt) == 10
                    else TemporalPrecision.INSTANT,
                )
        return data

    @model_validator(mode="after")
    def validate_path_safety(self) -> SourceManifestItem:
        p = Path(self.path)
        if p.is_absolute():
            raise ValueError(f"Absolute path forbidden in manifest: '{self.path}'")
        if ".." in p.parts:
            raise ValueError(f"Path traversal '..' forbidden in manifest: '{self.path}'")
        allowed_types = {"txt", "md", "html", "pdf", "csv", "feed"}
        if self.source_type.lower() not in allowed_types:
            raise ValueError(
                f"Unsupported source_type '{self.source_type}'. Allowed: {sorted(allowed_types)}"
            )
        return self


class SourceManifest(BaseModel):
    """Collection of source files to ingest in one batch."""

    model_config = ConfigDict(extra="forbid")

    manifest_id: str
    sources: list[SourceManifestItem] = Field(default_factory=list)
