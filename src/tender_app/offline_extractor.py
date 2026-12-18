"""Deterministic offline baseline extractor for key IFB/BDS fields when OpenAI is disabled."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from tender_app.config import Settings
from tender_app.coverage import record_coverage
from tender_app.db import log_audit, utc_now_iso
from tender_app.grounding import ground_quote_in_pages
from tender_app.normalizers import (
    devanagari_to_ascii,
    norm_values_equal,
    parse_ad_date,
    parse_flexible_date,
    parse_npr_amount,
)

_PATTERNS: list[tuple[str, bool, str, re.Pattern[str]]] = [
    (
        "ifb_number",
        True,
        "IFB / BDS ITB 1.1",
        re.compile(r"(?i)(?:contract\s+identification\s+no|invitation\s+for\s+bids\s+is|ncb\s+no\.?|ifb\s+no\.?)\s*[:\-]\s*([A-Za-z0-9\-_/]+)"),
    ),
    (
        "tender_title",
        True,
        "BDS ITB 2.1",
        re.compile(r"(?i)(?:the\s+)?name\s+of\s+the\s+(?:project|contract|tender)\s+is\s*[:\-]?\s*([^.;\n]{10,300})"),
    ),
    (
        "tender_title",
        True,
        "IFB / cover",
        re.compile(
            r"(?i)(?:invitation\s+for\s+bids|bid\s+document)\s+for\s+(?:the\s+)?(.{12,240}?)"
            r"(?=\s+(?:contract\s+identification|tender\s+no|ifb\s+no|date\s+of\s+publication)\b|[.;]|$)"
        ),
    ),
    (
        "tender_title",
        True,
        "Cover page",
        re.compile(
            r"(?is)\bvolume\s+[ivx0-9]+\s+of\s+[ivx0-9]+\s+(.{10,300}?)"
            r"(?=\s+(?:tender\s+no|contract\s+identification|ifb\s+no|invitation\s+for\s+bids)\b)"
        ),
    ),
    (
        "purchaser",
        True,
        "BDS ITB 1.1",
        re.compile(r"(?i)the\s+employer\s+is\s*:\s*([^\n.;]+(?:\([^\n)]+\)[^\n.;]*)?)"),
    ),
    (
        "bid_document_fee_npr",
        False,
        "IFB",
        re.compile(r"(?i)(?:cost\s+of\s+bidding\s+document|non-refundable\s+fee\s+of)\s+(?:nrs\.?|npr|rs\.?)\s*([\d,]+(?:\.\d+)?)"),
    ),
    (
        "bid_security_amount_npr",
        True,
        "IFB / BDS ITB 19.1",
        re.compile(r"(?i)bid\s+security[^.\n]{0,160}?(?:nrs\.?|npr|rs\.?)\s*([\d,]+(?:\.\d+)?(?:\s*(?:million|crores?|lakhs?))?)"),
    ),
    (
        "bid_validity_days",
        True,
        "IFB / BDS ITB 18.1",
        re.compile(r"(?i)(?:bid\s+validity\s+period\s+shall\s+be[^.\n]{0,40}\((\d{2,3})\)|valid\s+for\s+a\s+period\s+of\s+(\d{2,3}))\s*days"),
    ),
    (
        "bid_security_valid_until",
        True,
        "BDS ITB 19.1 / IFB",
        re.compile(
            r"(?i)(?:bid\s+security|security)[^.]{0,220}?"
            r"(?:valid\s+(?:up\s+to|until|till)|validity\s+(?:up\s+to|until|till))"
            r"\s*(?:date\s*[:\-]?\s*)?"
            r"(20\d{2}/\d{1,2}/\d{1,2}|\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4}|[A-Za-z]+\s+\d{1,2},?\s+\d{4})"
        ),
    ),
    (
        "bid_validity_from",
        True,
        "IFB / BDS ITB 18.1",
        re.compile(r"(?i)\bfrom\s+the\s+date\s+of\s+bid\s+opening\b"),
    ),
    (
        "bid_validity_from",
        True,
        "IFB / BDS ITB 18.1",
        re.compile(r"(?i)\bfrom\s+the\s+(?:last\s+)?date\s+(?:of\s+|for\s+)?bid\s+(?:opening|submission)\b"),
    ),
    (
        "bid_validity_from",
        True,
        "IFB",
        re.compile(r"(?i)\bfrom\s+the\s+date\s+fixed\s+for\s+(?:the\s+)?bid\s+submission\s+deadline\b"),
    ),
    (
        "bid_validity_from",
        True,
        "IFB",
        re.compile(r"(?i)\bfrom\s+the\s+date\s+(?:of\s+)?bid\s+(?:opening|submission)\b"),
    ),
    (
        "cost_estimate_npr",
        True,
        "IFB / BDS",
        re.compile(
            r"(?i)(?:(?:approved\s+)?(?:cost|engineer[’']?s?)\s+estimate|estimated\s+(?:cost|value|amount))"
            r"(?:\s+(?:amount|value|of\s+(?:the\s+)?(?:contract|work|project|tender)))?\s*"
            r"(?:\([^)]{0,20}\)\s*)?(?:is|of|:|-|=)?\s*"
            r"(?:nrs?\.?|npr|rs\.?)\s*([\d,]+(?:\.\d+)?(?:\s*(?:million|crores?|lakhs?))?)"
        ),
    ),
    (
        "clarification_deadline_days",
        False,
        "BDS ITB 7.5 / 8.1",
        re.compile(r"(?i)requests?\s+for\s+clarification[^.\n]{0,60}no\s+later\s+than\s+(\d{1,2})\s*days"),
    ),
    (
        "submission_deadline",
        True,
        "IFB / BDS",
        re.compile(
            r"(?i)(?:"
            r"(?:the\s+)?deadline\s+for\s+(?:bid\s+)?submission\s+is[^.\n]{0,60}?date\s*[:\-]"
            r"|received\s+after\s+this\s+deadline"
            r"|(?:on\s+or\s+)?before\s+\d{1,2}[:.]\d{2}\s*(?:hrs?|hours|am|pm)?(?:\s+[A-Z]{2,5})?\s+on"
            r")\s*"
            r"(20\d{2}/\d{1,2}/\d{1,2}(?:\s*\([^)]+\))?|\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})"
        ),
    ),
    (
        "opening_datetime",
        True,
        "IFB / BDS ITB 25.1 / 27.1",
        re.compile(
            r"(?i)(?:opening\s+shall\s+take\s+place|date\s*&?\s*time\s+for\s+bid\s+opening\s+is)[^.\n]{0,140}?date\s*[:\-]\s*"
            r"(20\d{2}/\d{1,2}/\d{1,2}|\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})"
        ),
    ),
    (
        "opening_datetime",
        True,
        "BDS ITB 25.1",
        re.compile(
            r"(?i)date\s*[:\-]\s*(20\d{2}/\d{1,2}/\d{1,2}|\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})"
            r"[^.]{0,220}?(?:technical\s+|financial\s+)?bid\s+opening\s+shall\s+take\s+place"
        ),
    ),
    (
        "opening_datetime",
        True,
        "BDS ITB 25.1",
        re.compile(
            r"(?i)(?:technical\s+|financial\s+)?bid\s+opening\s+shall\s+take\s+place[\s\S]{0,260}?\bdate\s*[:\-]\s*"
            r"(20\d{2}/\d{1,2}/\d{1,2}|\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})"
        ),
    ),
    (
        "opening_datetime",
        True,
        "IFB / BDS ITB 25.1",
        re.compile(
            r"(?i)(?:bid\s+opening\s+date|date\s+of\s+bid\s+opening)\s*[:\-]\s*"
            r"(20\d{2}/\d{1,2}/\d{1,2}|\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})"
        ),
    ),
    (
        "opening_datetime",
        True,
        "IFB",
        re.compile(
            r"(?i)(?:bids?\s+will\s+be\s+opened|bid\s+opening\s+shall\s+take\s+place)[\s\S]{0,220}?\bon\s+"
            r"(20\d{2}/\d{1,2}/\d{1,2}\s*\([^)]+\)|\d{4}-\d{2}-\d{2}|\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})"
        ),
    ),
]


def _normalize_offline(field_key: str, raw_val: str) -> str:
    val = devanagari_to_ascii(raw_val).strip()
    if field_key.endswith("_npr"):
        try:
            return str(parse_npr_amount(val))
        except ValueError:
            return val
    if field_key in {"submission_deadline", "opening_datetime", "bid_security_valid_until"}:
        m_ad = re.search(r"\(([^)]+)\)", val)
        if m_ad:
            try:
                return parse_ad_date(m_ad.group(1)).isoformat()
            except ValueError:
                pass
        try:
            return parse_flexible_date(val).isoformat()
        except ValueError:
            pass
    if field_key == "bid_validity_from":
        low = val.lower()
        if "opening" in low:
            return "bid_opening_date"
        if "submission" in low:
            return "submission_deadline"
    return re.sub(r"\s+", " ", val).strip().lower().rstrip(".")


def extract_offline_baseline_fields(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
) -> int:
    """Populate baseline IFB/BDS fields deterministically with quote+bbox grounding."""
    t_row = conn.execute("SELECT current_version FROM tenders WHERE id = ?", (tender_id,)).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")
    target_ver = version_no or int(t_row["current_version"])

    pages = [
        dict(r)
        for r in conn.execute(
            """
            SELECT p.file_id, p.page_no, p.section_code, p.text_content, p.blocks_json
            FROM pages p
            JOIN tender_files tf ON tf.id = p.file_id
            WHERE p.tender_id = ? AND tf.version_no <= ?
              AND p.section_code IN ('IFB', 'BDS', 'OTHER')
            ORDER BY tf.version_no DESC, CASE p.section_code WHEN 'BDS' THEN 0 WHEN 'IFB' THEN 1 ELSE 2 END, p.page_no ASC
            """,
            (tender_id, target_ver),
        ).fetchall()
    ]
    all_page_rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT p.file_id, p.page_no, p.section_code
            FROM pages p JOIN tender_files tf ON tf.id = p.file_id
            WHERE p.tender_id = ? AND tf.version_no <= ?
            """,
            (tender_id, target_ver),
        ).fetchall()
    ]
    record_coverage(
        conn,
        tender_id=tender_id,
        version_no=target_ver,
        pages=all_page_rows,
        included_keys={(int(p["file_id"]), int(p["page_no"])) for p in pages},
        included_reason="selected",
        default_skipped_reason="offline_mode",
    )
    if not pages:
        return 0

    existing = {
        r["field_key"]
        for r in conn.execute(
            "SELECT field_key FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
            (tender_id, target_ver),
        ).fetchall()
    }
    prev_fields: dict[str, dict[str, Any]] = {}
    if target_ver > 1:
        prev_fields = {
            r["field_key"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
                (tender_id, target_ver - 1),
            ).fetchall()
        }

    inserted = 0
    now = utc_now_iso()

    def insert_prev(prev: dict[str, Any]) -> None:
        nonlocal inserted
        conn.execute(
            """
            INSERT INTO extracted_fields (
                tender_id, version_no, field_key, is_critical, value_json,
                normalized_value, quote, file_id, page_no, bbox_json, clause,
                pass1_value, pass2_value, confidence, status, reviewed_by_human, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tender_id, target_ver, prev["field_key"], int(prev.get("is_critical") or 0),
                prev.get("value_json"), prev.get("normalized_value"), prev.get("quote"),
                prev.get("file_id"), prev.get("page_no"), prev.get("bbox_json"), prev.get("clause"),
                prev.get("pass1_value"), prev.get("pass2_value"), prev.get("confidence"),
                prev.get("status") or "NEEDS_REVIEW", int(prev.get("reviewed_by_human") or 0), now,
            ),
        )
        existing.add(prev["field_key"])
        inserted += 1

    def save_field(
        field_key: str, is_crit: bool, clause: str, raw_val: str, quote: str, norm_val: str,
        file_id: int, page_no: int, bbox: list[float] | None, confidence: float,
    ) -> None:
        nonlocal inserted
        prev = prev_fields.get(field_key)
        status = "NEEDS_REVIEW"
        if prev is not None:
            prev_norm = str(prev.get("normalized_value") or "").strip()
            if norm_values_equal(prev_norm, norm_val) and prev.get("reviewed_by_human"):
                insert_prev(prev)
                return
            if not norm_values_equal(prev_norm, norm_val):
                status = "AMENDED"
        conn.execute(
            """
            INSERT INTO extracted_fields (
                tender_id, version_no, field_key, is_critical, value_json,
                normalized_value, quote, file_id, page_no, bbox_json, clause,
                confidence, status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tender_id, target_ver, field_key, 1 if is_crit else 0,
                json.dumps(raw_val, ensure_ascii=False), norm_val, quote,
                file_id, page_no, json.dumps(bbox) if bbox else None, clause,
                confidence, status, now,
            ),
        )
        existing.add(field_key)
        inserted += 1

    for field_key, is_crit, clause, pat in _PATTERNS:
        if field_key in existing:
            continue
        for p in pages:
            flat = re.sub(r"\s+", " ", devanagari_to_ascii(str(p["text_content"])))
            m = pat.search(flat)
            if not m:
                continue
            raw_val = next((g for g in m.groups() if g), m.group(0)).strip()
            if field_key == "purchaser":
                raw_val = re.sub(r"\s+ITB\s+\d+(?:\.\d+)?$", "", raw_val, flags=re.IGNORECASE).strip()
            quote = m.group(0).strip()
            norm_val = _normalize_offline(field_key, raw_val)
            g = ground_quote_in_pages(
                quote, pages, preferred_file_id=int(p["file_id"]), preferred_page=int(p["page_no"])
            )
            save_field(
                field_key, is_crit, clause, raw_val, quote, norm_val,
                g.file_id or int(p["file_id"]), g.page_no or int(p["page_no"]), g.bbox, 0.85,
            )
            break

    # Check price_adjustable in BDS
    bds_pages = [p for p in pages if p.get("section_code") == "BDS"]
    for p in bds_pages:
        flat = re.sub(r"\s+", " ", devanagari_to_ascii(str(p["text_content"])))
        if "price_adjustable" not in existing:
            m_pa = re.search(r"(?i)prices?\s+quoted\s+by\s+the\s+bidder\s+[“\"]?(shall\s+not\s+be|shall\s+be)[”\"]?\s+subject\s+to\s+adjustment", flat)
            if m_pa:
                val = "No" if "not" in m_pa.group(1).lower() else "Yes"
                g = ground_quote_in_pages(m_pa.group(0), pages, preferred_file_id=int(p["file_id"]), preferred_page=int(p["page_no"]))
                save_field(
                    "price_adjustable", False, "BDS", val, m_pa.group(0), val.lower(),
                    g.file_id or int(p["file_id"]), g.page_no or int(p["page_no"]), g.bbox, 0.85,
                )

    # Manufacturer authorization may be listed as an IFB/BDS/EQC submission requirement.
    if "manufacturer_authorization" not in existing:
        ma_re = re.compile(
            r"(?i)manufacturer[’']?s?\s+authorization(?:\s+letter)?[^.]{0,200}?(?=\s+\d+\)\s|\s+ITB\s+\d|\.|$)"
        )
        for p in pages:
            flat = re.sub(r"\s+", " ", devanagari_to_ascii(str(p["text_content"])))
            m_ma = ma_re.search(flat)
            if not m_ma:
                continue
            snippet = m_ma.group(0).strip()
            not_required = bool(re.search(r"(?i)\b(?:not\s+required|not\s+applicable|not\s+mandatory)\b", snippet))
            val = "Not required" if not_required else "Required"
            g = ground_quote_in_pages(snippet, pages, preferred_file_id=int(p["file_id"]), preferred_page=int(p["page_no"]))
            save_field(
                "manufacturer_authorization", True, p.get("section_code") or "IFB / BDS", val, snippet, val.lower(),
                g.file_id or int(p["file_id"]), g.page_no or int(p["page_no"]), g.bbox, 0.8,
            )
            break

    # Derive bid security validity when the tender states a day offset beyond bid validity.
    if "bid_security_valid_until" not in existing:
        sec_offset_re = re.compile(
            r"(?i)valid\s+for\s+(\d{1,3})\s+days?\s+beyond\s+the\s+(?:validity\s+period\s+of\s+the\s+bid|bid\s+validity(?:\s+period)?)"
        )
        for p in pages:
            flat = re.sub(r"\s+", " ", devanagari_to_ascii(str(p["text_content"])))
            m_off = sec_offset_re.search(flat)
            if not m_off:
                continue
            extracted = {
                r["field_key"]: r["normalized_value"]
                for r in conn.execute(
                    "SELECT field_key, normalized_value FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
                    (tender_id, target_ver),
                ).fetchall()
            }

            def _date_norm(key: str) -> date | None:
                raw = extracted.get(key)
                if not raw:
                    return None
                try:
                    return parse_flexible_date(str(raw))
                except ValueError:
                    return None

            opening = _date_norm("opening_datetime")
            sub = _date_norm("submission_deadline")
            days_raw = str(extracted.get("bid_validity_days") or "").strip()
            if not days_raw.isdigit():
                continue
            basis = str(extracted.get("bid_validity_from") or "").lower()
            if "opening" in basis:
                start = opening or sub
            else:
                start = sub
            if start is None:
                continue
            sec_date = start + timedelta(days=int(days_raw) + int(m_off.group(1)))
            quote = m_off.group(0).strip()
            g = ground_quote_in_pages(quote, pages, preferred_file_id=int(p["file_id"]), preferred_page=int(p["page_no"]))
            save_field(
                "bid_security_valid_until", True, "IFB / BDS ITB 19.1 (derived)",
                sec_date.isoformat(), quote, sec_date.isoformat(),
                g.file_id or int(p["file_id"]), g.page_no or int(p["page_no"]), g.bbox, 0.75,
            )
            break

    for key, prev in prev_fields.items():
        if key not in existing:
            insert_prev(prev)

    # Sync tenders.ifb_number, purchaser, and submission_deadline if still blank
    ifb_row = conn.execute(
        "SELECT value_json FROM extracted_fields WHERE tender_id = ? AND version_no = ? AND field_key = 'ifb_number'",
        (tender_id, target_ver),
    ).fetchone()
    purch_row = conn.execute(
        "SELECT value_json FROM extracted_fields WHERE tender_id = ? AND version_no = ? AND field_key = 'purchaser'",
        (tender_id, target_ver),
    ).fetchone()
    sub_row = conn.execute(
        "SELECT normalized_value FROM extracted_fields WHERE tender_id = ? AND version_no = ? AND field_key = 'submission_deadline'",
        (tender_id, target_ver),
    ).fetchone()
    if ifb_row or purch_row or sub_row:
        ifb_str = json.loads(ifb_row["value_json"]) if ifb_row and ifb_row["value_json"] else None
        purch_str = json.loads(purch_row["value_json"]) if purch_row and purch_row["value_json"] else None
        sub_str = sub_row["normalized_value"] if sub_row else None
        conn.execute(
            """
            UPDATE tenders
            SET ifb_number = COALESCE(ifb_number, ?),
                purchaser = COALESCE(purchaser, ?),
                submission_deadline = COALESCE(submission_deadline, ?),
                updated_at = ?
            WHERE id = ?
            """,
            (ifb_str, purch_str, sub_str, now, tender_id),
        )

    if inserted > 0:
        log_audit(
            conn,
            tender_id=tender_id,
            action="extract_offline_baseline",
            entity_type="tender",
            entity_id=str(tender_id),
            new_value={"fields_inserted": inserted},
            actor="offline_extractor",
        )
    return inserted
