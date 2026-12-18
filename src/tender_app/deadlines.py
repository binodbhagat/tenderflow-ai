"""Derived tender action plan (clarification, submission, opening, validity, security end)."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, timedelta
from typing import Any

import nepali_datetime

from tender_app.config import Settings
from tender_app.normalizers import parse_flexible_date
from tender_app.validators import load_rules

_TIME_RE = re.compile(r"(?i)\b(\d{1,2}):(\d{2})\s*(AM|PM|HRS?|HOURS?)?\b")


def _parse_date(val: str | None) -> date | None:
    if not val:
        return None
    txt = str(val).strip()
    if not txt:
        return None
    try:
        return date.fromisoformat(txt[:10])
    except ValueError:
        pass
    try:
        return parse_flexible_date(txt)
    except ValueError:
        return None


def _bs_date(d: date) -> str:
    try:
        return nepali_datetime.date.from_datetime_date(d).isoformat().replace("-", "/")
    except Exception:
        return ""


def _field_rows(conn: sqlite3.Connection, tender_id: int, version_no: int) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT * FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
        (tender_id, version_no),
    ).fetchall():
        d = dict(r)
        d["value"] = json.loads(d["value_json"]) if d.get("value_json") else None
        out[d["field_key"]] = d
    return out


def build_timeline(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    t_row = conn.execute(
        "SELECT current_version, procurement_category FROM tenders WHERE id = ?", (tender_id,)
    ).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")
    ver = version_no or int(t_row["current_version"])
    today = today or date.today()
    category = str(t_row["procurement_category"])
    rules_file = "rules_works_ncb.yaml" if category == "works_plant" else "rules_goods_ncb.yaml"
    try:
        rules = load_rules(settings.rules_dir / rules_file)
    except Exception:
        rules = {}
    timeline_rules = rules.get("timeline", {})
    sec_rules = rules.get("bid_security", {})
    fields = _field_rows(conn, tender_id, ver)

    def norm(key: str) -> str | None:
        v = fields.get(key, {}).get("normalized_value")
        return str(v).strip() if v not in (None, "") else None

    def raw(key: str) -> str | None:
        v = fields.get(key, {}).get("value")
        return str(v).strip() if v not in (None, "") else None

    def quote(key: str) -> str:
        return str(fields.get(key, {}).get("quote") or "")

    sub = _parse_date(norm("submission_deadline"))
    opening = _parse_date(norm("opening_datetime"))
    bv_days = int(norm("bid_validity_days")) if norm("bid_validity_days") and str(norm("bid_validity_days")).isdigit() else None
    validity_basis = (norm("bid_validity_from") or "").lower()
    sec_printed = _parse_date(norm("bid_security_valid_until"))

    default_clar = int(timeline_rules.get("clarification_request_min_days_before_deadline", 10) or 10)
    clar_days = int(norm("clarification_deadline_days")) if norm("clarification_deadline_days") and str(norm("clarification_deadline_days")).isdigit() else default_clar
    extra_days = int(sec_rules.get("validity_days_beyond_bid_validity", 30) or 30)

    milestones: list[dict[str, Any]] = []
    missing: list[str] = []

    def add(key: str, label: str, d: date | None, source: str, detail: str) -> None:
        if d is None:
            return
        days_left = (d - today).days
        milestones.append({
            "key": key,
            "label": label,
            "date": d.isoformat(),
            "bs_date": _bs_date(d),
            "source": source,
            "detail": detail,
            "days_left": days_left,
            "passed": days_left < 0,
        })

    if sub is not None:
        add(
            "clarification_cutoff",
            "Clarification requests close",
            sub - timedelta(days=clar_days),
            "derived",
            f"{clar_days} day(s) before submission",
        )
        time_m = _TIME_RE.search(quote("submission_deadline"))
        time_note = f"Time as printed: {time_m.group(0).strip()}" if time_m else "Check submission time in source"
        add("submission_deadline", "Bid submission deadline", sub, "printed", time_note)
    else:
        missing.append("Submission deadline not extracted")

    if opening is not None:
        add("opening_datetime", "Bid opening", opening, "printed", raw("opening_datetime") or "")
    else:
        missing.append("Bid opening date/time not extracted")

    validity_end: date | None = None
    if bv_days is not None:
        if "opening" in validity_basis:
            start, basis_label = opening or sub, "bid opening"
        elif "submission" in validity_basis:
            start, basis_label = sub, "submission deadline"
        else:
            start, basis_label = sub, "submission deadline (validity start not extracted)"
            if not validity_basis:
                missing.append("Bid validity start (bid_validity_from) not extracted; validity end derived from submission")
        if start is not None:
            validity_end = start + timedelta(days=bv_days)
            add(
                "bid_validity_end",
                "Bid validity expires",
                validity_end,
                "derived",
                f"{bv_days} days from {basis_label}",
            )
    else:
        missing.append("Bid validity days not extracted")

    if sec_printed is not None:
        add("bid_security_valid_until", "Bid security validity expires", sec_printed, "printed", "As stated in the tender")
    elif validity_end is not None:
        add(
            "bid_security_valid_until",
            "Bid security validity expires",
            validity_end + timedelta(days=extra_days),
            "derived",
            f"Derived bid validity end + {extra_days} days",
        )
    else:
        basis_start = sub
        if basis_start is not None and bv_days is not None:
            add(
                "bid_security_valid_until",
                "Bid security validity expires",
                basis_start + timedelta(days=bv_days + extra_days),
                "derived",
                f"Submission deadline + {bv_days} validity days + {extra_days} security days",
            )
        else:
            missing.append("Bid security validity end not extracted or derivable")

    milestones.sort(key=lambda m: (m["date"], 0 if m["source"] == "printed" else 1))
    upcoming = [m for m in milestones if not m["passed"]]
    next_ms = upcoming[0] if upcoming else None
    return {
        "tender_id": tender_id,
        "version_no": ver,
        "today": today.isoformat(),
        "milestones": milestones,
        "missing": missing,
        "next_milestone": next_ms,
        "overdue": bool(milestones) and next_ms is None,
    }
