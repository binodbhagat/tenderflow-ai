import json
import zipfile
from pathlib import Path

import openpyxl

from tender_app.config import get_settings
from tender_app.db import create_tender, db_session, init_db
from tender_app.ingestion import (
    create_tender_with_files,
    ingest_file_bytes,
    ingest_file_path,
)
from tender_app.parser import parse_file_guarded, parse_file_to_db
from tender_app.section_router import select_extraction_pages


def _make_minimal_docx(path: Path, text: str, table_rows: list[list[str]]) -> None:
    rows_xml = "".join(
        "<w:tr>"
        + "".join(f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in row)
        + "</w:tr>"
        for row in table_rows
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p><w:tbl>{rows_xml}</w:tbl></w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)


def test_ingestion_dedup_and_corrigendum_version_bump(tmp_path):
    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    sample_docx = tmp_path / "tender_notice.docx"
    _make_minimal_docx(
        sample_docx,
        "Invitation for Bids: Goods NCB",
        [["Item", "Qty", "Unit"], ["Relay Tester", "2", "Set"]],
    )

    with db_session(settings.db_path) as conn:
        tid, ingested = create_tender_with_files(
            conn,
            settings,
            title="Test Goods Tender",
            file_paths=[(sample_docx, "primary")],
            ifb_number="IFB-01/2083",
        )
        assert len(ingested) == 1
        first = ingested[0]
        assert first.version_no == 1
        assert not first.deduplicated

        # Duplicate upload in same version -> deduplicated
        dup = ingest_file_path(conn, settings, tender_id=tid, src_path=sample_docx, role="primary")
        assert dup.deduplicated
        assert dup.file_id == first.file_id

        # Parse docx
        summary = parse_file_to_db(conn, file_id=first.file_id)
        assert summary.page_count == 1
        page_row = conn.execute(
            "SELECT text_content, section_code FROM pages WHERE file_id = ?", (first.file_id,)
        ).fetchone()
        assert "Relay Tester | 2 | Set" in page_row["text_content"]
        assert page_row["section_code"] == "IFB"

        # Upload corrigendum bytes -> bumps version_no to 2
        corr = ingest_file_bytes(
            conn,
            settings,
            tender_id=tid,
            filename="corrigendum_1.docx",
            data=sample_docx.read_bytes() + b" ",  # distinct hash
            role="corrigendum",
        )
        assert corr.version_no == 2
        cur_ver = conn.execute("SELECT current_version FROM tenders WHERE id = ?", (tid,)).fetchone()[0]
        assert cur_ver == 2


def test_xlsx_boq_parsing(tmp_path):
    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    xlsx_path = tmp_path / "boq.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Schedule_1"
    ws.append(["Item No", "Description", "Unit", "Qty"])
    ws.append(["1.1", "220kV Power Transformer", "Set", 1])
    wb.save(xlsx_path)

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="XLSX BOQ Test")
        ing = ingest_file_path(conn, settings, tender_id=tid, src_path=xlsx_path, role="boq")
        summary = parse_file_to_db(conn, file_id=ing.file_id)
        assert summary.page_count == 1
        assert summary.section_index == {"BOQ": [1]}
        txt = conn.execute("SELECT text_content FROM pages WHERE file_id = ?", (ing.file_id,)).fetchone()[0]
        assert "220kV Power Transformer | Set | 1" in txt


def test_real_702_page_inaruwa_guarded_parse(tmp_path):
    import pytest

    root = Path(__file__).resolve().parents[1]
    sample_pdf = root / "Sample Tender" / "1Inaruwa Bid Document.pdf"
    if not sample_pdf.exists():
        pytest.skip(f"Local sample PDF not present: {sample_pdf.name}")

    settings = get_settings(tmp_path)
    # Point pythonpath to actual repo src for guarded subprocess
    repo_settings = get_settings(root)
    settings = type(settings)(
        **{
            **settings.__dict__,
            "root_dir": repo_settings.root_dir,
        }
    )
    settings.ensure_dirs()
    init_db(settings.db_path)

    with db_session(settings.db_path) as conn:
        tid, ingested = create_tender_with_files(
            conn,
            settings,
            title="Inaruwa Substation 220kV",
            file_paths=[(sample_pdf, "primary")],
            ifb_number="GOD/2082/083-11",
        )
        file_id = ingested[0].file_id

    guard_res = parse_file_guarded(settings, file_id=file_id, max_ram_mb=2048, timeout_sec=60)
    assert guard_res.ok, f"Guarded parse failed: {guard_res.killed_reason} | {guard_res.stderr}"
    assert guard_res.peak_ram_mb < 2048

    out = guard_res.output_json
    assert out["page_count"] == 702
    assert out["text_layer_pages"] == 702
    assert out["needs_ocr_pages"] == 0

    sec_idx = out["section_index"]
    assert 7 in sec_idx.get("IFB", [])
    assert 37 in sec_idx.get("BDS", [])
    assert 41 in sec_idx.get("EQC", [])
    assert 54 in sec_idx.get("FORMS", [])
    assert 150 in sec_idx.get("SCC", [])
    assert 690 in sec_idx.get("BOQ", [])

    routed_pages = select_extraction_pages(sec_idx)
    # 702 pages trimmed down to high-signal procurement clauses
    assert 40 <= len(routed_pages) <= 150

    with db_session(settings.db_path) as conn:
        p7 = conn.execute(
            "SELECT text_content, blocks_json FROM pages WHERE file_id = ? AND page_no = 7",
            (file_id,),
        ).fetchone()
        txt7 = p7["text_content"]
        # Verify layout-sorted reading order fixed Page 7
        assert txt7.index("Invitation for Bids") < txt7.index("1.  Nepal Electricity Authority")
        assert txt7.index("1.  Nepal Electricity Authority") < txt7.index("7.")
        blocks7 = json.loads(p7["blocks_json"])
        assert len(blocks7) > 5 and len(blocks7[0]["bbox"]) == 4

        fts_hits = conn.execute(
            "SELECT COUNT(*) FROM pages_fts WHERE pages_fts MATCH '\"1,90,00,000.00\" OR Inaruwa'"
        ).fetchone()[0]
        assert fts_hits >= 1
