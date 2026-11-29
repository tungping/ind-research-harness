"""Unit tests for all 5 document extractors (TXT/MD, HTML, PDF, CSV, Feed)."""

from io import BytesIO

import pypdf
import pytest

from irh.infrastructure.extractors import ExtractionError, extract_document


def test_text_and_markdown_extractor() -> None:
    raw = b"# ComputeCo-A Q2 Report\n\nAccelerator shipments reached 250k units.\n\nManagement expects 30% QoQ growth."
    doc = extract_document(raw, source_type="md")

    assert doc.source_type == "md"
    assert doc.media_type == "text/markdown"
    assert len(doc.sections) == 3
    assert doc.sections[0][0] == "p.1"
    assert "250k units" in doc.sections[1][1]

    # Empty text raises
    with pytest.raises(ExtractionError, match="empty"):
        extract_document(b"   \n\n  ", source_type="txt")


def test_html_extractor() -> None:
    html_bytes = b"""
    <!DOCTYPE html>
    <html>
      <head><title>MemoryCo-B HBM3e Update</title></head>
      <body>
        <!-- Comment to be ignored -->
        <article>
          <h1>MemoryCo-B HBM3e Update</h1>
          <p>HBM3e 12-high production yields improved to 82% in August.</p>
          <p>CapEx allocation for advanced packaging increased by $500M.</p>
        </article>
      </body>
    </html>
    """
    doc = extract_document(html_bytes, source_type="html")
    assert doc.source_type == "html"
    assert doc.media_type == "text/html"
    assert len(doc.sections) >= 1
    assert any("82%" in s[1] for s in doc.sections)

    # Empty HTML raises
    with pytest.raises(ExtractionError, match="no extractable"):
        extract_document(b"<html><body><div></div></body></html>", source_type="html")


def test_pdf_extractor() -> None:
    # 1. Blank PDF contains no text -> must raise ExtractionError
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    blank_buf = BytesIO()
    writer.write(blank_buf)
    with pytest.raises(ExtractionError, match="no extractable text"):
        extract_document(blank_buf.getvalue(), source_type="pdf")

    # 2. Valid text-containing PDF fixture extraction
    from pathlib import Path

    pdf_fixture = (
        Path(__file__).resolve().parents[1] / "fixtures" / "extractors" / "report_sample.pdf"
    )
    assert pdf_fixture.is_file(), f"Missing fixture {pdf_fixture}"
    doc = extract_document(pdf_fixture.read_bytes(), source_type="pdf")
    assert doc.source_type == "pdf"
    assert doc.media_type == "application/pdf"
    assert len(doc.sections) >= 1
    assert "Advanced Packaging Capacity 2027" in doc.normalized_text


def test_csv_extractor() -> None:
    csv_bytes = b"metric,value,unit,period\nHBM_Yield,85.5,percent,Q2\nDRAM_ASP,3.25,USD,Q2\n"
    doc = extract_document(csv_bytes, source_type="csv")
    assert doc.source_type == "csv"
    assert len(doc.sections) == 2
    assert "metric=HBM_Yield" in doc.sections[0][1]
    assert "value=85.5" in doc.sections[0][1]
    assert "metric" in doc.metadata["columns"]

    # Invalid empty CSV raises
    with pytest.raises(ExtractionError, match="empty"):
        extract_document(b"", source_type="csv")


def test_feed_extractor() -> None:
    feed_bytes = b"""<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0">
      <channel>
        <title>Semiconductor Daily News</title>
        <link>http://example.com/rss</link>
        <item>
          <title>Foundry Utilisation Hits 95%</title>
          <link>http://example.com/news/1</link>
          <description>Leading edge wafer capacity remains fully booked.</description>
          <pubDate>Mon, 01 Sep 2026 08:00:00 GMT</pubDate>
        </item>
      </channel>
    </rss>
    """
    doc = extract_document(feed_bytes, source_type="feed")
    assert doc.source_type == "feed"
    assert len(doc.sections) == 1
    assert "Foundry Utilisation Hits 95%" in doc.sections[0][1]
    assert "Body not fetched" in doc.sections[0][1]

    # Corrupt feed fixture raises ExtractionError
    from pathlib import Path

    corrupt_fixture = (
        Path(__file__).resolve().parents[1] / "fixtures" / "extractors" / "corrupt_feed.xml"
    )
    assert corrupt_fixture.is_file(), f"Missing fixture {corrupt_fixture}"
    with pytest.raises(ExtractionError):
        extract_document(corrupt_fixture.read_bytes(), source_type="feed")


def _build_two_page_vector_table_pdf() -> bytes:
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = pypdf.PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    font_ref = writer._add_object(font)

    def _add_table_page(rows: list[tuple[str, str, str]]) -> None:
        page = writer.add_blank_page(width=400, height=300)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        cmds = ["1 w"]
        top = 250
        row_h = 25
        xs = [40, 160, 260, 360]
        for i in range(len(rows) + 1):
            y = top - i * row_h
            cmds.append(f"{xs[0]} {y} m {xs[-1]} {y} l S")
        bottom = top - len(rows) * row_h
        for x in xs:
            cmds.append(f"{x} {top} m {x} {bottom} l S")
        for r_idx, row in enumerate(rows):
            y_text = top - (r_idx + 1) * row_h + 8
            for c_idx, cell in enumerate(row):
                x_text = xs[c_idx] + 6
                cmds.append(f"BT /F1 10 Tf {x_text} {y_text} Td ({cell}) Tj ET")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(cmds).encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)

    _add_table_page(
        [
            ("Vendor", "Node", "WSPM"),
            ("TSMC", "N2", "45000"),
            ("Samsung", "SF2", "18000"),
        ]
    )
    _add_table_page(
        [
            ("Vendor", "Node", "WSPM"),
            ("Intel", "18A", "22000"),
        ]
    )
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_pdf_extractor_2d_cross_page_markdown_tables_and_qa_src05(temp_dir) -> None:
    import json

    from irh.application.ingest import ingest_manifest
    from irh.application.planner import ContractPlanner
    from irh.application.qa import QAEngine, QAVerdict
    from irh.application.workspace import init_workspace
    from irh.contracts.canonical import ConfidenceLevel
    from irh.contracts.research import QuestionType
    from irh.contracts.result import (
        Citation,
        Completeness,
        ExecutionUsage,
        ProposedClaim,
        ResultPackage,
    )
    from irh.domain.common import WorkspaceMode

    pdf_bytes = _build_two_page_vector_table_pdf()
    doc = extract_document(pdf_bytes, source_type="pdf")
    section_map = dict(doc.sections)
    assert "page.1.table.1" in section_map
    assert "page.2.table.1" in section_map
    assert doc.metadata["table_count"] == 2
    assert doc.metadata["cross_page_merged_tables"] == 1
    assert "| TSMC | N2 | 45000 |" in section_map["page.1.table.1"]
    assert "| Intel | 18A | 22000 |" in section_map["page.1.table.1"]

    # Verify QA-SRC-05 exact quote verification against page.1.table.1
    ws_path = temp_dir / "ws_pdf_table"
    init_workspace(ws_path, mode=WorkspaceMode.OFFLINE)
    data_dir = temp_dir / "pdf_data"
    data_dir.mkdir()
    (data_dir / "foundry.pdf").write_bytes(pdf_bytes)
    manifest = {
        "manifest_id": "m-pdf-table",
        "sources": [
            {
                "path": "foundry.pdf",
                "source_type": "pdf",
                "publisher": "FoundryTracker",
                "canonical_locator": "https://example.com/foundry.pdf",
                "identity_key": "ft:2026",
                "published_at": "2026-06-01",
            }
        ],
    }
    (data_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ingest_res = ingest_manifest(ws_path, data_dir / "manifest.json")
    item = ingest_res.items[0]

    planner = ContractPlanner(ws_path)
    contract = planner.plan_contract(
        question="What are the N2 and 18A wafer capacities?",
        question_type=QuestionType.FACTUAL,
    )
    quote_str = "| Samsung | SF2 | 18000 |\n| Intel | 18A | 22000 |"
    pkg = ResultPackage(
        contract_id=contract.contract_id,
        contract_hash=contract.compute_hash(),
        run_id=contract.run_id,
        executor_id="exec-1",
        completeness=Completeness.COMPLETE,
        requirement_manifest=dict.fromkeys(contract.requirement_ids, "MET"),
        proposed_claims=[
            ProposedClaim(
                claim_id="clm-pdf-tbl",
                title="Cross-page Foundry Table",
                statement="Samsung SF2 is 18000 WSPM and Intel 18A is 22000 WSPM.",
                confidence=ConfidenceLevel.MEDIUM,
                citations=[
                    Citation(
                        source_id=item.source_id,
                        snapshot_id=item.snapshot_id,
                        locator="page.1.table.1",
                        text_hash="dummy",
                        quote=quote_str,
                    )
                ],
            )
        ],
        usage=ExecutionUsage(),
        simulated=False,
    )
    qa = QAEngine(ws_path)
    report = qa.evaluate(contract, pkg)
    qa.close()
    assert report.overall_verdict is QAVerdict.PASS
