"""Base definitions and protocols for local document extractors."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ExtractionError(Exception):
    """Raised when an extractor fails to extract valid content."""

    pass


class ExtractedDocument(BaseModel):
    """Normalized output from extracting a raw document."""

    model_config = ConfigDict(extra="forbid")

    source_type: str
    media_type: str
    extractor: str
    raw_size: int
    normalized_text: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Sections as (locator, text) tuples e.g. ("p.1", "paragraph text...")
    sections: list[tuple[str, str]] = Field(default_factory=list)
