"""Text and Markdown extractor."""

from __future__ import annotations

from irh.infrastructure.extractors.base import ExtractedDocument, ExtractionError


def extract_text(data: bytes, source_type: str = "txt") -> ExtractedDocument:
    """Extract paragraphs and clean text from plain text or Markdown bytes."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = data.decode("latin-1")
        except Exception as exc:
            raise ExtractionError(f"Failed to decode text document: {exc}") from exc

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    paragraphs: list[str] = []
    current_chunk: list[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped:
            current_chunk.append(stripped)
        else:
            if current_chunk:
                paragraphs.append(" ".join(current_chunk))
                current_chunk = []
    if current_chunk:
        paragraphs.append(" ".join(current_chunk))

    if not paragraphs:
        raise ExtractionError("Text document is empty or contains only whitespace")

    sections = [(f"p.{idx + 1}", para) for idx, para in enumerate(paragraphs)]
    normalized = "\n\n".join(paragraphs)

    media_type = "text/markdown" if source_type == "md" else "text/plain"

    return ExtractedDocument(
        source_type=source_type,
        media_type=media_type,
        extractor="irh.text.v1",
        raw_size=len(data),
        normalized_text=normalized,
        metadata={"paragraph_count": len(paragraphs)},
        sections=sections,
    )
