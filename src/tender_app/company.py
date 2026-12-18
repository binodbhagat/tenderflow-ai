"""Reusable bidder profile and deterministic qualification gap analysis."""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from tender_app.db import utc_now_iso
from tender_app.normalizers import parse_flexible_date, parse_npr_amount

_PROFILE_KEYS = (
    "legal_name",
    "registration_no",
    "registration_expiry",
    "pan_vat",
    "tax_clearance_expiry",
    "net_worth_npr",
    "liquid_assets_npr",
    "credit_line_npr",
    "pending_litigation_npr",
    "turnover_1",
    "turnover_2",
    "turnover_3",
    "similar_contracts_count",
    "largest_similar_contract_npr",
    "address",
    "phone",
    "email",
    "signatory_name",
    "signatory_designation",
    "bank_name_branch",
)


def empty_profile() -> dict[str, str]:
    return {k: "" for k in _PROFILE_KEYS}


def get_profile(conn: sqlite3.Connection) -> dict[str, str]:
    row = conn.execute("SELECT profile_json FROM company_profile WHERE id = 1").fetchone()
    profile = empty_profile()
    if row is not None:
        try:
            saved = json.loads(row["profile_json"])
            for k in _PROFILE_KEYS:
                if k in saved and saved[k] is not None:
                    profile[k] = str(saved[k])
        except json.JSONDecodeError:
            pass
    return profile


def save_profile(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, str]:
    profile = empty_profile()
    for k in _PROFILE_KEYS:
        profile[k] = str(data.get(k) or "").strip()
    conn.execute(
        """
        INSERT INTO company_profile (id, profile_json, updated_at) VALUES (1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET profile_json = excluded.profile_json, updated_at = excluded.updated_at
        """,
        (json.dumps(profile, ensure_ascii=False), utc_now_iso()),
    )
    return profile


def _dec(raw: Any) -> Decimal | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        return parse_npr_amount(txt)
    except (ValueError, InvalidOperation):
        return None


def _date(raw: Any) -> date | None:
    txt = str(raw or "").strip()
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


def _fmt(d: Decimal | None) -> str:
    if d is None:
        return "not set"
    return f"{d.normalize():,f}" if d == d.to_integral() else f"{d:,.2f}"


def evaluate_bidder_fit(
    qualification: list[dict[str, Any]],
    profile: dict[str, str],
    *,
    today: date | None = None,
) -> list[dict[str, Any]]:
    today = today or date.today()
    results: list[dict[str, Any]] = []
    turnover = [v for v in (_dec(profile.get(f"turnover_{i}")) for i in (1, 2, 3)) if v is not None]
    net_worth = _dec(profile.get("net_worth_npr"))
    liquid = _dec(profile.get("liquid_assets_npr"))
    credit = _dec(profile.get("credit_line_npr"))
    litigation = _dec(profile.get("pending_litigation_npr"))
    largest = _dec(profile.get("largest_similar_contract_npr"))
    contracts_raw = str(profile.get("similar_contracts_count") or "").strip()
    contracts_count = int(contracts_raw) if contracts_raw.isdigit() else None

    for q in qualification:
        criterion = str(q.get("criterion") or "other").strip()
        c = criterion.lower()
        desc = str(q.get("description") or "").strip()
        threshold = _dec(q.get("threshold_npr"))
        years = q.get("years") if isinstance(q.get("years"), int) and q.get("years") > 0 else None
        need_contracts = q.get("contracts") if isinstance(q.get("contracts"), int) and q.get("contracts") > 0 else None
        jv_rule = str(q.get("jv_rule") or "").strip()

        status = "evidence_missing"
        detail = "No matching profile evidence yet; verify manually against the tender clause."

        if "turnover" in c:
            usable = turnover[:years] if years else turnover
            if threshold is None:
                status, detail = "evidence_missing", "No numeric turnover threshold was extracted; verify manually."
            elif not usable:
                status, detail = "evidence_missing", f"Enter annual turnover in the bidder profile (required {_fmt(threshold)} NPR)."
            else:
                avg = sum(usable, Decimal("0")) / Decimal(len(usable))
                if avg >= threshold:
                    status, detail = "met", f"Average turnover {_fmt(avg)} NPR meets {_fmt(threshold)} NPR."
                else:
                    status, detail = "not_met", f"Average turnover {_fmt(avg)} NPR is short by {_fmt(threshold - avg)} NPR."
        elif "net_worth" in c or ("net worth" in desc.lower()):
            if threshold is not None:
                if net_worth is None:
                    status, detail = "evidence_missing", f"Enter net worth in the profile (required {_fmt(threshold)} NPR)."
                elif net_worth >= threshold:
                    status, detail = "met", f"Net worth {_fmt(net_worth)} NPR meets {_fmt(threshold)} NPR."
                else:
                    status, detail = "not_met", f"Net worth is short by {_fmt(threshold - net_worth)} NPR."
            elif "positive" in desc.lower():
                if net_worth is None:
                    status, detail = "evidence_missing", "Enter net worth in the profile (must be positive)."
                elif net_worth > 0:
                    status, detail = "met", f"Net worth {_fmt(net_worth)} NPR is positive."
                else:
                    status, detail = "not_met", "Net worth must be positive."
        elif "financial_resources" in c or "liquid" in desc.lower() or "credit" in desc.lower():
            if threshold is None:
                status, detail = "evidence_missing", "No numeric financial-resource threshold was extracted; verify manually."
            elif liquid is None and credit is None:
                status, detail = "evidence_missing", f"Enter liquid assets and/or credit line (required {_fmt(threshold)} NPR)."
            else:
                available = (liquid or Decimal("0")) + (credit or Decimal("0"))
                if available >= threshold:
                    status, detail = "met", f"Available financial resources {_fmt(available)} NPR meet {_fmt(threshold)} NPR."
                else:
                    status, detail = "not_met", f"Financial resources are short by {_fmt(threshold - available)} NPR."
        elif "litigation" in c or "litigation" in desc.lower():
            if threshold is None:
                status, detail = "evidence_missing", "No numeric litigation limit was extracted; verify the pending litigation rule manually."
            elif litigation is None:
                status, detail = "evidence_missing", f"Enter pending litigation value in the profile (limit {_fmt(threshold)} NPR)."
            elif litigation <= threshold:
                status, detail = "met", f"Pending litigation {_fmt(litigation)} NPR is within {_fmt(threshold)} NPR."
            else:
                status, detail = "not_met", f"Pending litigation exceeds the limit by {_fmt(litigation - threshold)} NPR."
        elif "experience" in c or "experience" in desc.lower():
            checks_ok = True
            parts: list[str] = []
            missing: list[str] = []
            if need_contracts is not None:
                if contracts_count is None:
                    missing.append(f"enter similar contracts completed (need {need_contracts})")
                elif contracts_count >= need_contracts:
                    parts.append(f"{contracts_count} contract(s) meets {need_contracts} required")
                else:
                    checks_ok = False
                    parts.append(f"only {contracts_count} of {need_contracts} required contracts")
            if threshold is not None:
                if largest is None:
                    missing.append(f"enter largest similar contract value (need {_fmt(threshold)} NPR)")
                elif largest >= threshold:
                    parts.append(f"largest contract {_fmt(largest)} NPR meets {_fmt(threshold)} NPR")
                else:
                    checks_ok = False
                    parts.append(f"largest contract is short by {_fmt(threshold - largest)} NPR")
            if missing:
                status, detail = "evidence_missing", "Profile incomplete: " + "; ".join(missing) + "."
            elif checks_ok and parts:
                status, detail = "met", "; ".join(parts) + "."
            elif parts:
                status, detail = "not_met", "; ".join(parts) + "."
        elif "registration" in c:
            expiry = _date(profile.get("registration_expiry"))
            if expiry is None:
                status, detail = "evidence_missing", "Enter firm/company registration expiry in the profile."
            elif expiry >= today:
                status, detail = "met", f"Registration valid until {expiry.isoformat()}."
            else:
                status, detail = "not_met", f"Registration expired on {expiry.isoformat()}."
        elif "vat_pan" in c or "pan" in c or "vat" in c:
            if str(profile.get("pan_vat") or "").strip():
                status, detail = "met", "VAT/PAN number recorded in the profile."
            else:
                status, detail = "evidence_missing", "Enter VAT/PAN number in the profile."
        elif "tax_clearance" in c or "tax" in desc.lower():
            expiry = _date(profile.get("tax_clearance_expiry"))
            if expiry is None:
                status, detail = "evidence_missing", "Enter tax clearance expiry in the profile."
            elif expiry >= today:
                status, detail = "met", f"Tax clearance valid until {expiry.isoformat()}."
            else:
                status, detail = "not_met", f"Tax clearance expired on {expiry.isoformat()}."

        results.append({
            "criterion": criterion,
            "description": desc,
            "threshold_npr": q.get("threshold_npr") or "",
            "years": years or "",
            "contracts": need_contracts or "",
            "jv_rule": jv_rule,
            "status": status,
            "detail": detail,
            "page_no": q.get("page_no"),
            "file_id": q.get("file_id"),
        })
    return results
