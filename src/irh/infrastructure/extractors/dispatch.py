"""Dispatcher for document extractors based on source_type."""

from __future__ import annotations

from irh.infrastructure.extractors.base import ExtractedDocument, ExtractionError
from irh.infrastructure.extractors.csv_extractor import extract_csv
from irh.infrastructure.extractors.feed_extractor import extract_feed
from irh.infrastructure.extractors.html_extractor import extract_html
from irh.infrastructure.extractors.pdf_extractor import extract_pdf
from irh.infrastructure.extractors.text_extractor import extract_text


def extract_document(data: bytes, source_type: str) -> ExtractedDocument:
    """Route document bytes to the appropriate extractor by declared source_type."""
    st = source_type.lower().strip()
    if st in ("txt", "text", "md", "markdown"):
        return extract_text(data, source_type=st)
    elif st in ("html", "htm"):
        return extract_html(data)
    elif st == "pdf":
        return extract_pdf(data)
    elif st == "csv":
        return extract_csv(data)
    elif st in ("feed", "rss", "atom", "xml"):
        return extract_feed(data)
    else:
        raise ExtractionError(f"Unsupported source type '{source_type}'")
