"""CSV tabular extractor with Decimal preservation."""

from __future__ import annotations

import csv
import io
from decimal import Decimal, InvalidOperation

from irh.infrastructure.extractors.base import ExtractedDocument, ExtractionError


def extract_csv(data: bytes) -> ExtractedDocument:
    """Extract CSV records preserving column names and decimal numbers."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1", errors="replace")

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)

    if not rows:
        raise ExtractionError("CSV document is empty")

    header = [col.strip() for col in rows[0]]
    if not header or all(not h for h in header):
        raise ExtractionError("CSV document is missing valid header row")

    sections: list[tuple[str, str]] = []
    numeric_columns: set[str] = set()

    for row_idx, row in enumerate(rows[1:]):
        row_num = row_idx + 1
        row_items = []
        for col_idx, col_name in enumerate(header):
            val = row[col_idx].strip() if col_idx < len(row) else ""
            # Check if decimal
            try:
                # Remove comman separators if any e.g. 1,000.00
                cleaned_val = val.replace(",", "")
                Decimal(cleaned_val)
                numeric_columns.add(col_name)
            except (InvalidOperation, ValueError):
                pass
            row_items.append(f"{col_name}={val}")

        row_text = ", ".join(row_items)
        sections.append((f"row.{row_num}", row_text))

    if not sections:
        raise ExtractionError("CSV contains header but 0 data rows")

    normalized = "\n".join(f"[{loc}] {text}" for loc, text in sections)

    return ExtractedDocument(
        source_type="csv",
        media_type="text/csv",
        extractor="irh.csv.v1",
        raw_size=len(data),
        normalized_text=normalized,
        metadata={
            "columns": header,
            "row_count": len(sections),
            "numeric_columns": sorted(numeric_columns),
        },
        sections=sections,
    )
