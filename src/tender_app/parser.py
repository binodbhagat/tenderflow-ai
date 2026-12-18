"""Layout-sorted PDF, DOCX, and XLSX parser with bounding-box provenance."""
from __future__ import annotations

import json
import sqlite3
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fitz
import openpyxl

from tender_app.config import Settings
from tender_app.db import db_session, log_audit
from tender_app.resource_guard import GuardResult, run_guarded_python_fn
from tender_app.section_router import build_section_index, classify_page_section


@dataclass(frozen=True)
class ParseSummary:
    file_id: int
    tender_id: int
    page_count: int
    text_layer_pages: int
    needs_ocr_pages: int
    section_index: dict[str, list[int]]


def _extract_pdf_page_payload(page: fitz.Page, *, min_text_chars: int = 50) -> dict[str, Any]:
    """Extract layout-sorted text and bounding boxes for one PDF page."""
    text = page.get_text("text", sort=True) or ""
    raw_blocks = page.get_text("blocks", sort=True) or []
    blocks = []
    for blk in raw_blocks:
        # blk = (x0, y0, x1, y1, text, block_no, block_type)
        if len(blk) >= 7 and blk[6] == 0:
            blk_text = (blk[4] or "").strip()
            if blk_text:
                blocks.append(
                    {
                        "bbox": [round(float(blk[0]), 1), round(float(blk[1]), 1), round(float(blk[2]), 1), round(float(blk[3]), 1)],
                        "text": blk_text,
                    }
                )
    stripped = text.strip()
    stripped_len = len(stripped)
    ctrl_chars = sum(1 for ch in stripped if ord(ch) < 32 and ch not in "\n\r\t")
    garbled = stripped_len > 0 and (ctrl_chars / stripped_len > 0.05)
    source_type = "text_layer" if (stripped_len >= min_text_chars and not garbled) else "needs_ocr"
    return {
        "text": text,
        "blocks": blocks,
        "char_count": stripped_len,
        "source_type": source_type,
    }


def _extract_docx_text(path: Path) -> str:
    """Extract paragraphs and tables from a .docx file without external heavy dependencies."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    parts: list[str] = []
    with zipfile.ZipFile(path) as zf:
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    body = root.find("w:body", ns)
    if body is None:
        return ""

    for child in body:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            txt = "".join(t.text for t in child.findall(".//w:t", ns) if t.text)
            if txt.strip():
                parts.append(txt.strip())
        elif tag == "tbl":
            for tr in child.findall(".//w:tr", ns):
                cells = []
                for tc in tr.findall("./w:tc", ns):
                    c_txt = " ".join(
                        "".join(t.text for t in p.findall(".//w:t", ns) if t.text).strip()
                        for p in tc.findall(".//w:p", ns)
                    ).strip()
                    cells.append(c_txt)
                if any(cells):
                    parts.append(" | ".join(cells))
    return "\n".join(parts)


def _extract_xlsx_sheets(path: Path) -> list[tuple[str, str]]:
    """Extract each worksheet into pipe-delimited text rows."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    pages: list[tuple[str, str]] = []
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            lines = [f"Sheet: {name}"]
            for row in ws.iter_rows(values_only=True):
                vals = [str(v).strip() if v is not None else "" for v in row]
                if any(vals):
                    lines.append(" | ".join(vals))
            pages.append((name, "\n".join(lines)))
    finally:
        wb.close()
    return pages


def parse_file_to_db(
    conn: sqlite3.Connection,
    *,
    file_id: int,
    min_text_chars: int = 50,
) -> ParseSummary:
    """Parse an ingested file (PDF, DOCX, or XLSX) page-by-page into SQLite `pages`."""
    row = conn.execute(
        """
        SELECT id, tender_id, role, stored_path, original_filename
        FROM tender_files WHERE id = ?
        """,
        (file_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"tender_files id={file_id} not found")

    tender_id = int(row["tender_id"])
    file_role = str(row["role"] or "").lower()
    path = Path(row["stored_path"])
    ext = path.suffix.lower()

    conn.execute("DELETE FROM pages WHERE file_id = ?", (file_id,))

    prev_section: str | None = "BOQ" if file_role == "boq" else None
    section_pairs: list[tuple[int, str]] = []
    text_layer_pages = 0
    needs_ocr_pages = 0

    if ext == ".pdf":
        with fitz.open(str(path)) as doc:
            page_count = len(doc)
            for idx in range(page_count):
                page_no = idx + 1
                payload = _extract_pdf_page_payload(doc[idx], min_text_chars=min_text_chars)
                if file_role == "boq":
                    sec_code = "BOQ"
                else:
                    sec_res = classify_page_section(payload["text"], prev_section=prev_section)
                    if sec_res.sticky_updated:
                        prev_section = sec_res.section_code
                    sec_code = sec_res.section_code

                if payload["source_type"] == "text_layer":
                    text_layer_pages += 1
                else:
                    needs_ocr_pages += 1

                conn.execute(
                    """
                    INSERT INTO pages (
                        tender_id, file_id, page_no, source_type,
                        section_code, text_content, blocks_json, char_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tender_id,
                        file_id,
                        page_no,
                        payload["source_type"],
                        sec_code,
                        payload["text"],
                        json.dumps(payload["blocks"], ensure_ascii=False),
                        payload["char_count"],
                    ),
                )
                section_pairs.append((page_no, sec_code))

    elif ext == ".docx":
        full_text = _extract_docx_text(path)
        sec_res = classify_page_section(full_text, prev_section=None)
        page_count = 1
        text_layer_pages = 1
        conn.execute(
            """
            INSERT INTO pages (
                tender_id, file_id, page_no, source_type,
                section_code, text_content, blocks_json, char_count
            ) VALUES (?, ?, 1, 'docx_converted', ?, ?, '[]', ?)
            """,
            (tender_id, file_id, sec_res.section_code, full_text, len(full_text.strip())),
        )
        section_pairs.append((1, sec_res.section_code))

    elif ext == ".xlsx":
        sheets = _extract_xlsx_sheets(path)
        page_count = len(sheets)
        text_layer_pages = page_count
        for idx, (_sheet_name, sheet_text) in enumerate(sheets, start=1):
            conn.execute(
                """
                INSERT INTO pages (
                    tender_id, file_id, page_no, source_type,
                    section_code, text_content, blocks_json, char_count
                ) VALUES (?, ?, ?, 'text_layer', 'BOQ', ?, '[]', ?)
                """,
                (tender_id, file_id, idx, sheet_text, len(sheet_text.strip())),
            )
            section_pairs.append((idx, "BOQ"))
    else:
        raise ValueError(f"Parser not yet supported for {ext!r} (convert .doc to .docx/.pdf first)")

    conn.execute(
        "UPDATE tender_files SET page_count = ?, parsed_status = 'parsed' WHERE id = ?",
        (page_count, file_id),
    )
    sec_index = build_section_index(section_pairs)
    log_audit(
        conn,
        tender_id=tender_id,
        action="parse_file",
        entity_type="tender_file",
        entity_id=str(file_id),
        new_value={
            "page_count": page_count,
            "text_layer_pages": text_layer_pages,
            "needs_ocr_pages": needs_ocr_pages,
            "sections": {k: len(v) for k, v in sec_index.items()},
        },
        actor="parser",
    )

    return ParseSummary(
        file_id=file_id,
        tender_id=tender_id,
        page_count=page_count,
        text_layer_pages=text_layer_pages,
        needs_ocr_pages=needs_ocr_pages,
        section_index=sec_index,
    )


def _subprocess_parse_entry(payload: dict[str, Any]) -> dict[str, Any]:
    db_path = Path(payload["db_path"])
    file_id = int(payload["file_id"])
    min_text_chars = int(payload.get("min_text_chars", 50))
    with db_session(db_path) as conn:
        summary = parse_file_to_db(conn, file_id=file_id, min_text_chars=min_text_chars)
    return {
        "file_id": summary.file_id,
        "tender_id": summary.tender_id,
        "page_count": summary.page_count,
        "text_layer_pages": summary.text_layer_pages,
        "needs_ocr_pages": summary.needs_ocr_pages,
        "section_index": summary.section_index,
    }


def parse_file_guarded(
    settings: Settings,
    *,
    file_id: int,
    min_text_chars: int = 50,
    max_ram_mb: int | None = None,
    timeout_sec: float | None = None,
) -> GuardResult:
    """Run parsing inside a RAM/timeout-bounded subprocess."""
    return run_guarded_python_fn(
        "tender_app.parser",
        "_subprocess_parse_entry",
        {
            "db_path": str(settings.db_path),
            "file_id": file_id,
            "min_text_chars": min_text_chars,
        },
        max_ram_mb=max_ram_mb or settings.subprocess_default_ram_mb,
        timeout_sec=timeout_sec or settings.subprocess_default_timeout_sec,
        pythonpath=settings.root_dir / "src",
    )
