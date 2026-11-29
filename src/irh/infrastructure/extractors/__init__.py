"""Extractors package."""

from irh.infrastructure.extractors.base import ExtractedDocument, ExtractionError
from irh.infrastructure.extractors.dispatch import extract_document

__all__ = ["ExtractedDocument", "ExtractionError", "extract_document"]
