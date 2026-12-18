"""Deterministic tender audit engine: rule validation, dual-date verification, and cross-clause conflict detection."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import fitz

from tender_app.config import Settings
from tender_app.db import log_audit, utc_now_iso
from tender_app.normalizers import (
    devanagari_to_ascii,
    parse_ad_date,
    parse_bs_date,
    parse_npr_amount,
)
from tender_app.validators import (
    Finding,
    check_bid_security,
    check_clause_conflicts,
    check_dual_date_consistency,
    load_rules,
)

_PAIRED_BS_AD_RE = re.compile(
    r"(20\d{2}\s*/\s*\d{1,2}\s*/\s*\d{1,2})\s*\(\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2})\s*\)"
)
_VALIDITY_OPENING_RE = re.compile(r"(?i)\b(?:valid|validity)[^.\n]{0,80}\bfrom\s+(?:the\s+)?date\s+(?:of\s+)?bid\s+opening\b")
_VALIDITY_SUBMISSION_RE = re.compile(r"(?i)(?:valid|validity|\d+\s+days)[^.\n]{0,80}\bfrom\s+(?:the\s+)?(?:last\s+)?date\s+(?:of\s+)?bid\s+submission\b")
_VALIDITY_DAYS_RE = re.compile(r"(?i)(?:bid\s+validity(?:\s+period)?|valid\s+for\s+a\s+period\s+of)[^.\n]{0,60}?\b(\d{2,3})\b(?:\s*\(\s*\1\s*\))?\s*days\b|\b(\d{2,3})\s+days\s+from\s+the\s+last\s+date", re.DOTALL)
_VALIDITY_WORDS_DAYS_RE = re.compile(r"(?i)bid\s+validity\s+period\s+shall\s+be[^.\n]{0,60}\((\d{2,3})\)\s*days")
_BID_SEC_AMT_RE = re.compile(
    r"(?is)(?:bid\s+security[^.\n]{0,160}?(?:nrs\.?|npr|rs\.?)\s*([\d,]+(?:\.\d+)?(?:\s*(?:million|crores?|lakhs?))?)|"
    r"bid\s+security\s+amount\s*\(nrs\.?\)[^0-9\n]{0,40}([\d,]+(?:\.\d+)?))"
)
_QUOTE_CURRENCY_AMOUNT_RE = re.compile(
    r"(?i)(?:nrs?\.?|npr|rs\.?|रु\.?)\s*([\d,]+(?:\.\d+)?)\s*(crores?|lakhs?|millions?|thousands?)?"
)
_QUOTE_BS_DATE_RE = re.compile(r"\b(?:20\d{2}|21\d{2})\s*[/\-.]\s*\d{1,2}\s*[/\-.]\s*\d{1,2}\b")
_QUOTE_AD_MDY_RE = re.compile(
    r"(?i)\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{1,2},?\s+\d{4}\b"
)
_QUOTE_AD_DMY_RE = re.compile(
    r"(?i)\b\d{1,2}\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+\d{4}\b"
)
_QUOTE_AD_ISO_RE = re.compile(r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b")
_DATE_FIELD_KEYS = {"bid_security_valid_until", "submission_deadline", "opening_datetime"}


def _value_quote_mismatch(field_key: str, norm: str, quote: str) -> str | None:
    """Compare a normalized value with its own quote; return a warning detail on mismatch, else None."""
    if field_key == "cost_estimate_npr":
        q_low = (quote or "").lower()
        qual_hits = [k for k in ("turnover", "cash flow", "liquid asset", "bid capacity", "similar size") if k in q_low]
        if qual_hits and not any(k in q_low for k in ("cost estimate", "estimated cost", "official estimate")):
            return (
                f"cost_estimate_npr appears to capture qualification criteria ({', '.join(qual_hits)}) "
                "instead of the official tender Cost Estimate. Please verify or clear this field."
            )
    if field_key.endswith("_npr"):
        try:
            norm_dec = parse_npr_amount(norm)
        except ValueError:
            return None
        found: list[Decimal] = []
        for m in _QUOTE_CURRENCY_AMOUNT_RE.finditer(quote):
            raw_amt = m.group(1) + (" " + m.group(2) if m.group(2) else "")
            try:
                found.append(parse_npr_amount(raw_amt))
            except ValueError:
                continue
        if found and not any(abs(v - norm_dec) <= Decimal("0.01") for v in found):
            shown = ", ".join(str(v.normalize()) for v in found)
            return f"{field_key}: normalized value {norm} does not match currency amount(s) {shown} in quote."
        return None
    if field_key.endswith("_days"):
        try:
            norm_int = int(norm)
        except ValueError:
            return None
        nums = {int(x) for x in re.findall(r"\b\d{1,4}\b", quote)}
        if nums and norm_int not in nums:
            return f"{field_key}: normalized value {norm_int} does not appear in quote numbers {sorted(nums)}."
        return None
    if field_key in _DATE_FIELD_KEYS:
        found_dates: set[str] = set()
        for m in _QUOTE_BS_DATE_RE.finditer(quote):
            year_m = re.search(r"(20\d{2}|21\d{2})", m.group(0))
            try:
                if year_m and 2060 <= int(year_m.group(1)) <= 2199:
                    found_dates.add(parse_bs_date(m.group(0))[1].isoformat())
                else:
                    found_dates.add(parse_ad_date(m.group(0)).isoformat())
            except ValueError:
                continue
        for pat in (_QUOTE_AD_MDY_RE, _QUOTE_AD_DMY_RE, _QUOTE_AD_ISO_RE):
            for m in pat.finditer(quote):
                try:
                    found_dates.add(parse_ad_date(m.group(0)).isoformat())
                except ValueError:
                    continue
        norm_day = norm[:10]
        if found_dates and norm_day not in found_dates:
            return f"{field_key}: normalized date {norm_day} does not match quote date(s) {sorted(found_dates)}."
    return None


@dataclass(frozen=True)
class AuditSummary:
    tender_id: int
    version_no: int
    errors_count: int
    warnings_count: int
    info_count: int
    review_status: str


def _insert_alert(
    conn: sqlite3.Connection,
    *,
    tender_id: int,
    version_no: int,
    severity: str,
    alert_type: str,
    field_key: str | None,
    title: str,
    detail: str,
    now: str,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO alerts (
            tender_id, version_no, severity, alert_type,
            field_key, title, detail, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (tender_id, version_no, severity, alert_type, field_key, title, detail, now),
    )
    return int(cur.lastrowid)


def _collect_ifb_bds_table_cells(pages: list[dict[str, Any]]) -> dict[tuple[int, int], str]:
    """Extract clean table-cell text per (file_id, page_no) for IFB/BDS PDF pages."""
    out: dict[tuple[int, int], str] = {}
    by_file: dict[int, list[dict[str, Any]]] = {}
    for p in pages:
        if p.get("section_code") in {"IFB", "BDS"} and p.get("stored_path"):
            by_file.setdefault(int(p["file_id"]), []).append(p)

    for fid, f_pages in by_file.items():
        path = Path(str(f_pages[0]["stored_path"]))
        if path.suffix.lower() != ".pdf" or not path.exists():
            continue
        with fitz.open(str(path)) as doc:
            for p in f_pages:
                pno = int(p["page_no"])
                if 1 <= pno <= len(doc):
                    tabs = doc[pno - 1].find_tables()
                    cell_texts = []
                    for tab in tabs.tables:
                        for row in tab.extract():
                            for cell in row:
                                if cell:
                                    cell_texts.append(re.sub(r"\s+", " ", str(cell)).strip())
                    if cell_texts:
                        out[(fid, pno)] = " | ".join(cell_texts)
    return out


def _scan_page_level_conflicts(pages: list[dict[str, Any]]) -> tuple[list[Finding], set[str]]:
    """Scan IFB and BDS pages deterministically for dual-date errors & intra-document conflicts."""
    findings: list[Finding] = []
    conflict_fields: set[str] = set()

    ifb_bds_pages = [p for p in pages if p.get("section_code") in {"IFB", "BDS", "OTHER"}]
    table_cells_map = _collect_ifb_bds_table_cells(ifb_bds_pages)
    validity_from_occ: list[dict[str, Any]] = []
    validity_days_occ: list[dict[str, Any]] = []
    bid_sec_occ: list[dict[str, Any]] = []

    for p in ifb_bds_pages:
        raw_txt = devanagari_to_ascii(str(p.get("text_content", "")))
        fid = int(p.get("file_id") or 0)
        pno = int(p.get("page_no") or 0)
        extra_cells = devanagari_to_ascii(table_cells_map.get((fid, pno), ""))
        txt = re.sub(r"\s+", " ", raw_txt)
        combined = f"{txt} | {extra_cells}" if extra_cells else txt
        sec = str(p.get("section_code") or "?")

        # 1. Paired BS (AD) date check
        for m in _PAIRED_BS_AD_RE.finditer(combined):
            f = check_dual_date_consistency(m.group(1), m.group(2))
            if not f.ok:
                findings.append(
                    Finding(
                        ok=False,
                        rule="dual_date_consistency",
                        detail=f"Page {pno} ({sec}): {f.detail}",
                        severity="error",
                    )
                )

        # 2. bid_validity_from occurrences
        if _VALIDITY_OPENING_RE.search(combined):
            validity_from_occ.append({"section": sec, "page": pno, "normalized_value": "bid_opening_date"})
        if _VALIDITY_SUBMISSION_RE.search(combined):
            validity_from_occ.append({"section": sec, "page": pno, "normalized_value": "submission_deadline"})

        # 3. bid_validity_days occurrences
        for pat in (_VALIDITY_DAYS_RE, _VALIDITY_WORDS_DAYS_RE):
            for m in pat.finditer(combined):
                num = next((g for g in m.groups() if g), None)
                if num:
                    validity_days_occ.append({"section": sec, "page": pno, "normalized_value": str(int(num))})

        # 4. bid_security_amount_npr occurrences
        for m in _BID_SEC_AMT_RE.finditer(combined):
            raw_amt = next((g for g in m.groups() if g), None)
            if raw_amt:
                try:
                    amt_dec = parse_npr_amount(raw_amt).quantize(Decimal("0.01"))
                    bid_sec_occ.append({"section": sec, "page": pno, "normalized_value": str(amt_dec)})
                except ValueError:
                    pass

        # Also check IFB Summary Table pattern where Bid Security Amount appears in table row
        if sec == "IFB" and "bid security" in combined.lower() and "contract no" in combined.lower():
            for m in re.finditer(r"(?i)nrs\.?\s*([\d,]+\.\d{2})", combined):
                try:
                    amt_dec = parse_npr_amount(m.group(1)).quantize(Decimal("0.01"))
                    if amt_dec >= Decimal("100000"):
                        bid_sec_occ.append({"section": f"{sec} Table", "page": pno, "normalized_value": str(amt_dec)})
                except ValueError:
                    pass

    for field_key, occs in (
        ("bid_validity_from", validity_from_occ),
        ("bid_validity_days", validity_days_occ),
        ("bid_security_amount_npr", bid_sec_occ),
    ):
        c_list = check_clause_conflicts(field_key, occs)
        if c_list:
            findings.extend(c_list)
            conflict_fields.add(field_key)

    return findings, conflict_fields


def _parse_date_safe(val: str | None) -> date | None:
    if not val:
        return None
    txt = str(val).strip()
    try:
        return date.fromisoformat(txt[:10])
    except ValueError:
        pass
    try:
        return parse_ad_date(txt)
    except ValueError:
        pass
    try:
        _, ad_dt = parse_bs_date(txt)
        return ad_dt
    except ValueError:
        return None


def audit_tender_version(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
) -> AuditSummary:
    """Run deterministic rule validations and intra-document conflict detection."""
    t_row = conn.execute(
        "SELECT id, current_version, procurement_category, regime FROM tenders WHERE id = ?",
        (tender_id,),
    ).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")

    target_ver = version_no or int(t_row["current_version"])
    category = str(t_row["procurement_category"])
    regime = str(t_row["regime"])

    rules_file = "rules_works_ncb.yaml" if category == "works_plant" else "rules_goods_ncb.yaml"
    rules = load_rules(settings.rules_dir / rules_file)

    page_rows = conn.execute(
        """
        SELECT p.file_id, p.page_no, p.section_code, p.text_content, tf.stored_path
        FROM pages p
        JOIN tender_files tf ON tf.id = p.file_id
        WHERE p.tender_id = ? AND tf.version_no <= ?
        ORDER BY p.file_id ASC, p.page_no ASC
        """,
        (tender_id, target_ver),
    ).fetchall()
    pages = [dict(r) for r in page_rows]

    field_rows = conn.execute(
        "SELECT * FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
        (tender_id, target_ver),
    ).fetchall()
    fields = {r["field_key"]: dict(r) for r in field_rows}

    # Refresh deterministic audit alerts in place so IDs stay stable across reruns and human resolutions survive.
    audit_alert_types = "('rule_validation', 'conflict', 'info', 'value_quote_mismatch')"
    existing_alerts: dict[tuple[str, str | None, str], dict[str, Any]] = {}
    for r in conn.execute(
        f"""
        SELECT id, alert_type, field_key, title, resolved, resolution_note FROM alerts
        WHERE tender_id = ? AND version_no = ? AND alert_type IN {audit_alert_types}
        ORDER BY id ASC
        """,
        (tender_id, target_ver),
    ).fetchall():
        key = (r["alert_type"], r["field_key"], r["title"])
        existing_alerts.setdefault(key, dict(r))
    seen_alert_ids: set[int] = set()

    now = utc_now_iso()
    findings, conflict_fields = _scan_page_level_conflicts(pages)

    # Mark conflicting extracted_fields rows, unless a human already chose the effective value.
    for fkey in conflict_fields:
        if fkey in fields and not fields[fkey].get("reviewed_by_human"):
            conn.execute(
                """
                UPDATE extracted_fields
                SET status = 'CONFLICT', updated_at = ?
                WHERE tender_id = ? AND version_no = ? AND field_key = ?
                """,
                (now, tender_id, target_ver, fkey),
            )

    # 0. Extracted value vs its own quote (human-edited overrides are intentional, so skip those).
    for fkey, row in fields.items():
        if row.get("reviewed_by_human"):
            continue
        quote = str(row.get("quote") or "").strip()
        norm = str(row.get("normalized_value") or "").strip()
        if not quote or not norm:
            continue
        mismatch = _value_quote_mismatch(fkey, norm, quote)
        if mismatch:
            findings.append(
                Finding(
                    ok=False,
                    rule=f"value_quote_mismatch:{fkey}",
                    detail=mismatch,
                    severity="warning",
                )
            )

    # 1. Regime check
    if regime == "unknown":
        findings.append(
            Finding(
                ok=False,
                rule="regime_detection",
                detail="Evaluation regime (average_bid_2083 vs legacy_lowest_evaluated) could not be determined automatically.",
                severity="warning",
            )
        )

    # 2. Bid validity allowed days check
    allowed_days = rules.get("bid_validity", {}).get("allowed_days", [90, 120])
    bv_days: int | None = None
    if "bid_validity_days" in fields and fields["bid_validity_days"].get("normalized_value"):
        try:
            bv_days = int(fields["bid_validity_days"]["normalized_value"])
            if bv_days not in allowed_days:
                findings.append(
                    Finding(
                        ok=False,
                        rule="bid_validity_days",
                        detail=f"Extracted bid validity {bv_days} days is outside standard SBD options {allowed_days}.",
                        severity="warning",
                    )
                )
        except ValueError:
            pass

    # 3. Bid security check (amount vs estimate + validity days + 30)
    sec_amt_raw = fields.get("bid_security_amount_npr", {}).get("normalized_value")
    est_raw = fields.get("cost_estimate_npr", {}).get("normalized_value")
    sub_date = _parse_date_safe(fields.get("submission_deadline", {}).get("normalized_value"))
    sec_valid_until = _parse_date_safe(fields.get("bid_security_valid_until", {}).get("normalized_value"))
    opening_date = _parse_date_safe(fields.get("opening_datetime", {}).get("normalized_value"))

    # 3a. Basic chronology: bid opening cannot precede the submission deadline.
    if sub_date is not None and opening_date is not None and opening_date < sub_date:
        findings.append(
            Finding(
                ok=False,
                rule="submission_opening_chronology",
                detail=f"Bid opening date {opening_date.isoformat()} is before submission deadline {sub_date.isoformat()}.",
                severity="error",
            )
        )

    if sec_amt_raw and bv_days and sub_date and sec_valid_until:
        sec_cfg = rules.get("bid_security", {})
        findings.extend(
            check_bid_security(
                amount=sec_amt_raw,
                estimate_ex_vat_cont=est_raw,
                validity_days=bv_days,
                validity_start=sub_date,
                security_valid_until=sec_valid_until,
                pct_min=sec_cfg.get("percent_of_estimate_min", 2),
                pct_max=sec_cfg.get("percent_of_estimate_max", 3),
                extra_days=sec_cfg.get("validity_days_beyond_bid_validity", 30),
            )
        )
    elif sec_amt_raw and not est_raw:
        findings.append(
            Finding(
                ok=True,
                rule="cost_estimate_absent",
                detail="Cost estimate is not stated in the extracted pages; verify bid security 2-3% ratio against official estimate when available.",
                severity="info",
            )
        )

    # 4. Clarification deadline reminder (ITB 8.1 / 7.5: 10 days before submission)
    if sub_date is not None:
        cutoff_days = int(rules.get("timeline", {}).get("clarification_request_min_days_before_deadline", 10))
        cutoff_dt = sub_date - timedelta(days=cutoff_days)
        findings.append(
            Finding(
                ok=True,
                rule="clarification_cutoff",
                detail=f"Pre-bid clarification cutoff ({cutoff_days} days before {sub_date.isoformat()}): {cutoff_dt.isoformat()}.",
                severity="info",
            )
        )

    errors_count = 0
    warnings_count = 0
    info_count = 0

    for f in findings:
        # Skip info-only positive checks from creating noise except explicit informational reminders
        if f.ok and f.severity == "info" and f.rule not in {"cost_estimate_absent", "clarification_cutoff"}:
            continue

        sev = f.severity
        if not f.ok and sev == "error":
            errors_count += 1
        elif not f.ok:
            warnings_count += 1
        else:
            info_count += 1

        alert_type = (
            "conflict"
            if f.rule.startswith("clause_conflict:") or f.rule == "dual_date_consistency"
            else ("value_quote_mismatch" if f.rule.startswith("value_quote_mismatch:") else ("info" if f.ok else "rule_validation"))
        )
        field_key = (
            f.rule.split(":", 1)[1]
            if f.rule.startswith(("clause_conflict:", "value_quote_mismatch:"))
            else None
        )
        title = f.rule.replace("_", " ").replace(":", " — ").title()
        existing = existing_alerts.get((alert_type, field_key, title))
        if existing is not None:
            seen_alert_ids.add(int(existing["id"]))
            conn.execute(
                "UPDATE alerts SET severity = ?, detail = ? WHERE id = ?",
                (sev, f.detail, int(existing["id"])),
            )
        else:
            cur = _insert_alert(
                conn,
                tender_id=tender_id,
                version_no=target_ver,
                severity=sev,
                alert_type=alert_type,
                field_key=field_key,
                title=title,
                detail=f.detail,
                now=now,
            )
            seen_alert_ids.add(cur)

    # Remove deterministic alerts that no longer apply.
    stale_ids = [
        int(a["id"]) for key, a in existing_alerts.items() if int(a["id"]) not in seen_alert_ids
    ]
    for stale_id in stale_ids:
        conn.execute("DELETE FROM alerts WHERE id = ?", (stale_id,))

    # Compute overall review_status
    unresolved_errors = conn.execute(
        "SELECT COUNT(*) FROM alerts WHERE tender_id = ? AND version_no = ? AND severity = 'error' AND resolved = 0",
        (tender_id, target_ver),
    ).fetchone()[0]
    unverified_crit = conn.execute(
        """
        SELECT COUNT(*) FROM extracted_fields
        WHERE tender_id = ? AND version_no = ? AND is_critical = 1
          AND status IN ('NEEDS_REVIEW', 'CONFLICT')
        """,
        (tender_id, target_ver),
    ).fetchone()[0]

    if unresolved_errors > 0 or conflict_fields:
        review_status = "has_conflicts"
    elif unverified_crit > 0 or warnings_count > 0:
        review_status = "needs_review"
    else:
        review_status = "verified"

    conn.execute(
        "UPDATE tenders SET review_status = ?, rules_version = ?, updated_at = ? WHERE id = ?",
        (review_status, rules_file, now, tender_id),
    )

    log_audit(
        conn,
        tender_id=tender_id,
        action="audit_tender_version",
        entity_type="tender",
        entity_id=str(tender_id),
        new_value={
            "version_no": target_ver,
            "errors": errors_count,
            "warnings": warnings_count,
            "info": info_count,
            "review_status": review_status,
        },
        actor="audit_engine",
    )

    return AuditSummary(
        tender_id=tender_id,
        version_no=target_ver,
        errors_count=errors_count,
        warnings_count=warnings_count,
        info_count=info_count,
        review_status=review_status,
    )
