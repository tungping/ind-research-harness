"""Local RSS and Atom feed extractor using feedparser."""

from __future__ import annotations

import feedparser

from irh.infrastructure.extractors.base import ExtractedDocument, ExtractionError


def extract_feed(data: bytes) -> ExtractedDocument:
    """Parse local RSS/Atom feed bytes without network access."""
    parsed = feedparser.parse(data)

    if parsed.bozo and not parsed.entries:
        raise ExtractionError(f"Failed to parse feed data: {parsed.bozo_exception}")

    # Validate that entries actually contain extractable data
    valid_entries = [
        e for e in parsed.entries if (e.get("title") or e.get("summary") or e.get("link"))
    ]
    if not valid_entries:
        if parsed.bozo:
            raise ExtractionError(f"Corrupt feed data: {parsed.bozo_exception}")
        raise ExtractionError("Feed contains no entries with valid content")

    entries = valid_entries
    sections: list[tuple[str, str]] = []
    feed_title = parsed.feed.get("title", "Untitled Feed")

    for idx, entry in enumerate(entries):
        entry_idx = idx + 1
        title = entry.get("title", "").strip()
        summary = entry.get("summary", "").strip()
        link = entry.get("link", "").strip()
        published = entry.get("published", "").strip()

        desc = f"Title: {title}\nPublished: {published}\nLink: {link}\nSummary: {summary} (Body not fetched)"
        sections.append((f"entry.{entry_idx}", desc))

    normalized = "\n\n---\n\n".join(text for _, text in sections)

    return ExtractedDocument(
        source_type="feed",
        media_type="application/rss+xml",
        extractor=f"feedparser.{feedparser.__version__}",
        raw_size=len(data),
        normalized_text=normalized,
        metadata={
            "feed_title": feed_title,
            "entry_count": len(entries),
        },
        sections=sections,
    )
