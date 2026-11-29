"""HTML article extractor using Trafilatura."""

from __future__ import annotations

import trafilatura

from irh.infrastructure.extractors.base import ExtractedDocument, ExtractionError


def extract_html(data: bytes) -> ExtractedDocument:
    """Extract clean body text and metadata from raw HTML bytes."""
    try:
        html_str = data.decode("utf-8")
    except UnicodeDecodeError:
        html_str = data.decode("latin-1", errors="replace")

    extracted = trafilatura.extract(
        html_str,
        include_comments=False,
        include_tables=True,
        include_links=False,
        output_format="txt",
        favor_precision=True,
    )

    if not extracted or not extracted.strip():
        raise ExtractionError(
            "HTML document contains no extractable article text (e.g. empty or pure boilerplate)"
        )

    metadata_obj = trafilatura.extract_metadata(html_str)
    meta_dict = {}
    if metadata_obj:
        meta_dict = {
            "title": metadata_obj.title,
            "author": metadata_obj.author,
            "date": metadata_obj.date,
            "sitename": metadata_obj.sitename,
        }

    paragraphs = [p.strip() for p in extracted.split("\n") if p.strip()]
    sections = [(f"p.{idx + 1}", para) for idx, para in enumerate(paragraphs)]
    normalized = "\n\n".join(paragraphs)

    return ExtractedDocument(
        source_type="html",
        media_type="text/html",
        extractor=f"trafilatura.{trafilatura.__version__}",
        raw_size=len(data),
        normalized_text=normalized,
        metadata=meta_dict,
        sections=sections,
    )
