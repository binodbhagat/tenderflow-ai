"""OpenAI Vision OCR fallback for scanned PDF pages (`needs_ocr` only)."""
from __future__ import annotations

import base64
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fitz

from tender_app.config import Settings
from tender_app.cost_meter import ensure_within_budget, record_api_usage
from tender_app.db import log_audit
from tender_app.llm_client import make_openai_client
from tender_app.section_router import classify_page_section

_VISION_TRANSCRIBE_PROMPT = (
    "Transcribe ALL text visible on this tender document page verbatim. "
    "Rules: (1) Do NOT summarize, translate, or omit numbers. "
    "(2) Keep Devanagari digits and Nepali/English text exactly as written. "
    "(3) Preserve table rows using pipe '|' separators. "
    "(4) If a stamp or handwritten date is unreadable, write [UNREADABLE]."
)


@dataclass(frozen=True)
class VisionOCRResult:
    pages_processed: int
    total_cost_usd: float


def _call_vision_model(
    client: Any,
    *,
    model: str,
    image_bytes: bytes,
) -> tuple[str, int, int]:
    b64 = base64.b64encode(image_bytes).decode("ascii")
    resp = client.chat.completions.create(
        model=model,
        temperature=0.0,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _VISION_TRANSCRIBE_PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}", "detail": "high"},
                    },
                ],
            }
        ],
    )
    text = (resp.choices[0].message.content or "").strip()
    usage = getattr(resp, "usage", None)
    in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
    out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
    return text, in_tok, out_tok


def ocr_scanned_pages_for_file(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    file_id: int,
    dpi: int = 150,
    openai_client: Any = None,
) -> VisionOCRResult:
    """Run OpenAI Vision OCR only on pages marked `needs_ocr`, deleting temp PNGs immediately."""
    rows = conn.execute(
        """
        SELECT id, tender_id, page_no, section_code
        FROM pages
        WHERE file_id = ? AND source_type = 'needs_ocr'
        ORDER BY page_no ASC
        """,
        (file_id,),
    ).fetchall()
    if not rows:
        return VisionOCRResult(pages_processed=0, total_cost_usd=0.0)

    file_row = conn.execute(
        "SELECT stored_path, tender_id FROM tender_files WHERE id = ?",
        (file_id,),
    ).fetchone()
    if file_row is None:
        raise ValueError(f"tender_files id={file_id} not found")

    if openai_client is None:
        if not settings.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is required to OCR scanned pages")
        openai_client = make_openai_client(settings)

    pdf_path = Path(file_row["stored_path"])
    tender_id = int(file_row["tender_id"])
    total_cost = 0.0
    processed = 0

    with fitz.open(str(pdf_path)) as doc:
        for row in rows:
            ensure_within_budget(
                conn,
                monthly_cap_usd=settings.openai_monthly_cap_usd,
                projected_cost_usd=0.01,
            )
            page_no = int(row["page_no"])
            page = doc[page_no - 1]
            pix = page.get_pixmap(dpi=dpi)
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                    tmp_path = Path(tmp.name)
                pix.save(str(tmp_path))
                img_bytes = tmp_path.read_bytes()
            finally:
                if tmp_path is not None and tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)

            text, in_tok, out_tok = _call_vision_model(
                openai_client,
                model=settings.openai_vision_model,
                image_bytes=img_bytes,
            )
            cost = record_api_usage(
                conn,
                tender_id=tender_id,
                model=settings.openai_vision_model,
                purpose=f"vision_ocr_p{page_no}",
                input_tokens=in_tok,
                output_tokens=out_tok,
                image_pages=1,
            )
            total_cost += cost
            processed += 1

            sec_res = classify_page_section(text, prev_section=row["section_code"])
            conn.execute(
                """
                UPDATE pages
                SET source_type = 'ocr_vision',
                    section_code = ?,
                    text_content = ?,
                    char_count = ?
                WHERE id = ?
                """,
                (sec_res.section_code, text, len(text), int(row["id"])),
            )

    log_audit(
        conn,
        tender_id=tender_id,
        action="vision_ocr",
        entity_type="tender_file",
        entity_id=str(file_id),
        new_value={"pages_processed": processed, "cost_usd": round(total_cost, 6)},
        actor="ocr_vision",
    )
    return VisionOCRResult(pages_processed=processed, total_cost_usd=round(total_cost, 6))
