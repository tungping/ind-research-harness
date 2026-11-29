"""Dual-track PDF extractor: pypdf text + pdfplumber 2D & cross-page Markdown tables."""

from __future__ import annotations

import io
import re
from collections.abc import Sequence
from typing import Any

import pdfplumber
import pypdf

from irh.infrastructure.extractors.base import ExtractedDocument, ExtractionError

_NUMERIC_CELL_RE = re.compile(r"[-+]?\d[\d,.%$]*")


def _clean_cell(cell: Any) -> str:
    if cell is None:
        return ""
    collapsed = " ".join(str(cell).split())
    return collapsed.replace("|", "\\|")


def _clean_table_rows(raw_table: Sequence[Sequence[Any]]) -> list[list[str]]:
    if not raw_table:
        return []
    rows: list[list[str]] = []
    max_cols = 0
    non_empty_cells = 0
    for raw_row in raw_table:
        if not raw_row:
            continue
        cleaned_row = [_clean_cell(c) for c in raw_row]
        if not any(cleaned_row):
            continue
        non_empty_cells += sum(1 for c in cleaned_row if c)
        max_cols = max(max_cols, len(cleaned_row))
        rows.append(cleaned_row)
    if len(rows) < 1 or max_cols < 2 or non_empty_cells < 2:
        return []
    return [r + [""] * (max_cols - len(r)) for r in rows]


def _render_markdown_table(locator: str, rows: Sequence[Sequence[str]]) -> str:
    header = rows[0]
    separator = ["---"] * len(header)
    lines = [
        f"[Table {locator}]",
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(separator) + " |",
    ]
    for row in rows[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _is_continuation_of_prior_table(
    prior_header: Sequence[str],
    current_rows: Sequence[Sequence[str]],
) -> tuple[bool, list[list[str]]]:
    """Detect whether current_rows continues a table from the previous page.

    Returns ``(is_continuation, data_rows_without_repeated_header)``.
    """
    if not current_rows or len(prior_header) != len(current_rows[0]):
        return False, []
    first_row = list(current_rows[0])
    if [c.casefold() for c in first_row] == [c.casefold() for c in prior_header]:
        return True, [list(r) for r in current_rows[1:]]

    header_has_numbers = any(bool(_NUMERIC_CELL_RE.fullmatch(c)) for c in prior_header if c)
    first_row_has_numbers = any(bool(_NUMERIC_CELL_RE.search(c)) for c in first_row if c)
    if not header_has_numbers and first_row_has_numbers:
        return True, [list(r) for r in current_rows]
    return False, []


def extract_pdf(data: bytes) -> ExtractedDocument:
    """Extract page-indexed text and structured 2D/cross-page Markdown tables from PDF bytes."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise ExtractionError(f"Failed to parse PDF document structure: {exc}") from exc

    if reader.is_encrypted:
        raise ExtractionError("Encrypted PDF documents are not supported")

    total_pages = len(reader.pages)
    if total_pages == 0:
        raise ExtractionError("PDF document has 0 pages")

    tables_by_page: dict[int, list[list[list[str]]]] = {}
    try:
        with pdfplumber.open(io.BytesIO(data)) as plumber_pdf:
            for idx, pl_page in enumerate(plumber_pdf.pages):
                raw_tables = pl_page.extract_tables() or []
                cleaned_list = [
                    cleaned for raw_tbl in raw_tables if (cleaned := _clean_table_rows(raw_tbl))
                ]
                if cleaned_list:
                    tables_by_page[idx + 1] = cleaned_list
    except Exception:
        tables_by_page = {}

    sections: list[tuple[str, str]] = []
    extractable_pages = 0
    total_tables = 0
    cross_page_merged = 0
    prev_last_table: dict[str, Any] | None = None

    for page_idx, page in enumerate(reader.pages):
        page_num = page_idx + 1
        page_text = (page.extract_text() or "").strip()
        page_tables = tables_by_page.get(page_num, [])
        if page_text or page_tables:
            extractable_pages += 1
        if page_text:
            sections.append((f"page.{page_num}", page_text))

        if not page_tables:
            prev_last_table = None
            continue

        for tbl_idx, tbl_rows in enumerate(page_tables, start=1):
            locator = f"page.{page_num}.table.{tbl_idx}"
            if (
                tbl_idx == 1
                and prev_last_table is not None
                and prev_last_table["page_num"] == page_num - 1
            ):
                is_cont, cont_rows = _is_continuation_of_prior_table(
                    prev_last_table["header"], tbl_rows
                )
                if is_cont and cont_rows:
                    prev_last_table["rows"].extend(cont_rows)
                    origin_idx = prev_last_table["section_index"]
                    origin_loc = prev_last_table["locator"]
                    sections[origin_idx] = (
                        origin_loc,
                        _render_markdown_table(origin_loc, prev_last_table["rows"]),
                    )
                    self_contained_rows = [list(prev_last_table["header"]), *cont_rows]
                    sections.append((locator, _render_markdown_table(locator, self_contained_rows)))
                    total_tables += 1
                    cross_page_merged += 1
                    if tbl_idx == len(page_tables):
                        prev_last_table["page_num"] = page_num
                    continue

            if len(tbl_rows) < 2:
                continue
            sec_index = len(sections)
            sections.append((locator, _render_markdown_table(locator, tbl_rows)))
            total_tables += 1
            if tbl_idx == len(page_tables):
                prev_last_table = {
                    "page_num": page_num,
                    "locator": locator,
                    "section_index": sec_index,
                    "header": list(tbl_rows[0]),
                    "rows": [list(r) for r in tbl_rows],
                }

    if not sections:
        raise ExtractionError(
            f"PDF document ({total_pages} pages) contains no extractable text (e.g. scanned images without OCR)"
        )

    normalized = "\n\n--- PAGE BREAK ---\n\n".join(text for _, text in sections)
    metadata: dict[str, Any] = {
        "page_count": total_pages,
        "extractable_pages": extractable_pages,
    }
    if total_tables > 0:
        metadata["table_count"] = total_tables
        metadata["cross_page_merged_tables"] = cross_page_merged

    return ExtractedDocument(
        source_type="pdf",
        media_type="application/pdf",
        extractor=f"pypdf.{pypdf.__version__}+pdfplumber.{pdfplumber.__version__}",
        raw_size=len(data),
        normalized_text=normalized,
        metadata=metadata,
        sections=sections,
    )
