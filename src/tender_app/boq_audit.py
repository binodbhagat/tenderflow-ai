"""Deterministic BOQ reconciliation: structure, arithmetic, totals, and review coverage."""
from __future__ import annotations

import json
import re
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Any

_NUM_RE = re.compile(r"^\s*-?[\d,]+(?:\.\d+)?\s*$")


def _dec_text(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _num(raw: Any) -> Decimal | None:
    txt = str(raw or "").strip()
    if not txt or not _NUM_RE.match(txt):
        return None
    try:
        return Decimal(txt.replace(",", ""))
    except InvalidOperation:
        return None


def _as_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    try:
        val = json.loads(raw) if raw else []
        return val if isinstance(val, list) else []
    except (TypeError, json.JSONDecodeError):
        return []


def _as_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        val = json.loads(raw) if raw else {}
        return val if isinstance(val, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _role_columns(sched: dict[str, Any], width: int) -> tuple[dict[int, str], int | None, list[int]]:
    roles_raw = _as_dict(sched.get("column_roles"))
    roles = _as_dict(roles_raw.get("columns"))
    by_idx: dict[int, str] = {}
    for idx, role in roles.items():
        try:
            ci = int(idx)
        except (TypeError, ValueError):
            continue
        if 0 <= ci < width:
            by_idx[ci] = str(role)
    target: int | None = None
    try:
        raw_target = int(roles_raw.get("target_amount_col"))
        if 0 <= raw_target < width:
            target = raw_target
    except (TypeError, ValueError):
        pass
    factors: list[int] = []
    for fi in roles_raw.get("factor_cols") or []:
        try:
            fi_int = int(fi)
        except (TypeError, ValueError):
            continue
        if 0 <= fi_int < width:
            factors.append(fi_int)

    # Deterministic header fallback when no semantic role map exists.
    if not by_idx:
        for ci, header in enumerate(_as_list(sched.get("headers"))):
            h = str(header).lower()
            if re.search(r"\b(?:qty|quantity)\b", h):
                by_idx[ci] = "qty"
            elif re.search(r"\b(?:unit\s+rate|unit\s+price|rate)\b", h):
                by_idx[ci] = "rate"
            elif re.search(r"\b(?:amount|total\s+price|line\s+total)\b", h) and target is None:
                target = ci
                by_idx[ci] = "amount"
    if target is None:
        for ci, role in by_idx.items():
            if role in {"amount", "total"}:
                target = ci
                break
    if target is not None and not factors:
        qty_cols = [ci for ci, r in by_idx.items() if r == "qty" and ci != target]
        rate_cols = [ci for ci, r in by_idx.items() if r == "rate" and ci != target]
        if len(qty_cols) == 1 and len(rate_cols) == 1:
            factors = [qty_cols[0], rate_cols[0]]
    return by_idx, target, factors


def _header_field_roles(headers: list[Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    for ci, header in enumerate(headers):
        h = str(header or "").lower().strip()
        if not h:
            continue
        if "item_no" not in out and (
            any(k in h for k in ("item no", "s.no", "s. no", "s.n", "sl. no", "sl no"))
            or h in {"sn", "item"}
        ):
            out["item_no"] = ci
        elif "description" not in out and any(
            k in h for k in ("description", "particular", "imparted", "work", "goods", "item name")
        ):
            out["description"] = ci
        elif "unit" not in out and "unit" in h and "rate" not in h and "price" not in h:
            out["unit"] = ci
        elif "qty" not in out and any(k in h for k in ("qty", "quantity")):
            out["qty"] = ci
    return out


def boq_row_columns(schedule: dict[str, Any] | None) -> dict[str, int]:
    """Map semantic row fields to cell indexes using the schedule's role map or headers."""
    if not schedule:
        return {"item_no": 0, "description": 1, "unit": 2, "qty": 3}
    headers = _as_list(schedule.get("headers_json"))
    width = len(headers)
    cols: dict[str, int] = {}
    roles = _as_dict(_as_dict(schedule.get("column_roles_json")).get("columns"))
    for raw_idx, role in roles.items():
        try:
            ci = int(raw_idx)
        except (TypeError, ValueError):
            continue
        role_s = str(role or "").strip().lower()
        if role_s in {"item_no", "description", "unit", "qty"} and 0 <= ci < width:
            cols.setdefault(role_s, ci)
    for role, ci in _header_field_roles(headers).items():
        cols.setdefault(role, ci)
    if "description" not in cols:
        cols["description"] = 1 if width >= 2 else 0
    return cols


def apply_boq_row_edit(
    row: dict[str, Any],
    schedule: dict[str, Any] | None,
    updates: dict[str, Any],
) -> dict[str, Any]:
    """Apply a BOQ row edit so cells_json and mirrored columns never diverge."""
    width = len(_as_list(schedule.get("headers_json"))) if schedule else 0
    cols = boq_row_columns(schedule)
    existing_cells = _as_list(row.get("cells_json"))
    cells = [str(c) for c in existing_cells]
    if width:
        cells = (cells + [""] * width)[:width]
    fields = {
        "item_no": str(row.get("item_no") or ""),
        "description": str(row.get("description") or ""),
        "unit": str(row.get("unit") or ""),
        "qty": str(row.get("qty") or ""),
    }
    if updates.get("cells") is not None:
        cells = [str(c) for c in updates["cells"]]
        if width:
            cells = (cells + [""] * width)[:width]
        for key, ci in cols.items():
            if ci < len(cells):
                fields[key] = cells[ci]
    for key in ("item_no", "description", "unit", "qty"):
        if updates.get(key) is not None:
            fields[key] = str(updates[key])
    mirror_cells = updates.get("cells") is not None or (bool(existing_cells) and width > 0)
    if mirror_cells:
        for key, ci in cols.items():
            if ci < len(cells):
                cells[ci] = fields[key]

    out = dict(row)
    out.update(fields)
    if mirror_cells:
        out["cells_json"] = json.dumps(cells, ensure_ascii=False)
    if updates.get("reviewed") is not None:
        out["reviewed"] = int(bool(updates["reviewed"]))
    return out


def reconcile_boq(conn: sqlite3.Connection, tender_id: int, version_no: int) -> dict[str, Any]:
    sched_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM boq_schedules WHERE tender_id = ? AND version_no = ? ORDER BY schedule_order ASC",
            (tender_id, version_no),
        ).fetchall()
    ]
    item_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM boq_items WHERE tender_id = ? AND version_no = ? ORDER BY id ASC",
            (tender_id, version_no),
        ).fetchall()
    ]
    by_sched: dict[int, list[dict[str, Any]]] = {}
    for r in item_rows:
        if r.get("schedule_id") is not None:
            by_sched.setdefault(int(r["schedule_id"]), []).append(r)

    schedules_out: list[dict[str, Any]] = []
    issues_total: list[dict[str, Any]] = []
    total_items = 0
    total_unreviewed = 0
    for s in sched_rows:
        items = [r for r in by_sched.get(int(s["id"]), []) if r["row_kind"] == "item"]
        item_like = [r for r in items if str(r.get("description") or "").strip() or any(str(c).strip() for c in _as_list(r.get("cells_json")))]
        totals = [r for r in by_sched.get(int(s["id"]), []) if r["row_kind"] == "total"]
        sched_meta = {
            **s,
            "headers": _as_list(s.get("headers_json")),
            "column_roles": _as_dict(s.get("column_roles_json")),
        }
        width = len(sched_meta["headers"])
        _, target_col, factor_cols = _role_columns(sched_meta, width)
        unreviewed = sum(1 for r in item_like if not r.get("reviewed"))
        total_items += len(item_like)
        total_unreviewed += unreviewed
        issues: list[dict[str, Any]] = []

        missing_qty_unit = 0
        bad_qty = 0
        for r in item_like:
            if not str(r.get("description") or "").strip():
                continue
            if not str(r.get("qty") or "").strip() or not str(r.get("unit") or "").strip():
                missing_qty_unit += 1
            elif _num(r.get("qty")) is None:
                bad_qty += 1
        if missing_qty_unit:
            issues.append({"kind": "missing_qty_unit", "count": missing_qty_unit, "detail": f"{missing_qty_unit} item(s) have no extracted quantity or unit"})
        if bad_qty:
            issues.append({"kind": "non_numeric_qty", "count": bad_qty, "detail": f"{bad_qty} item(s) have a non-numeric quantity"})

        if target_col is not None and factor_cols:
            mismatches = 0
            examples: list[str] = []
            numeric_item_amounts: list[Decimal] = []
            for r in items:
                cells = _as_list(r.get("cells_json"))
                if target_col >= len(cells):
                    continue
                amount = _num(cells[target_col])
                if amount is not None:
                    numeric_item_amounts.append(amount)
                factors_vals = [_num(cells[fi]) if fi < len(cells) else None for fi in factor_cols]
                if amount is None or any(v is None for v in factors_vals):
                    continue
                expected = Decimal("1")
                for v in factors_vals:
                    expected *= v  # type: ignore[operator]
                if abs(expected - amount) > Decimal("0.01"):
                    mismatches += 1
                    if len(examples) < 5:
                        label = str(r.get("item_no") or r.get("description") or r["id"])[:40]
                        examples.append(f"{label}: {_dec_text(expected)} != {_dec_text(amount)}")
            if mismatches:
                issues.append({
                    "kind": "arithmetic_mismatch",
                    "count": mismatches,
                    "detail": f"{mismatches} row(s) where qty x rate does not equal amount ({'; '.join(examples)})",
                })

            if len(totals) == 1 and numeric_item_amounts:
                total_cells = _as_list(totals[0].get("cells_json"))
                printed_total = _num(total_cells[target_col]) if target_col < len(total_cells) else None
                if printed_total is not None:
                    computed = sum(numeric_item_amounts, Decimal("0"))
                    if abs(computed - printed_total) > Decimal("0.01"):
                        issues.append({
                            "kind": "total_mismatch",
                            "count": 1,
                            "detail": f"Item amounts sum to {_dec_text(computed)} but total row prints {_dec_text(printed_total)}",
                        })

        entry = {
            "title": s["title"],
            "start_page": s.get("start_page"),
            "end_page": s.get("end_page"),
            "item_rows": len(item_like),
            "unreviewed": unreviewed,
            "issues": issues,
        }
        schedules_out.append(entry)
        for issue in issues:
            issues_total.append({"schedule": s["title"], **issue})

    return {
        "total_items": total_items,
        "unreviewed_items": total_unreviewed,
        "issue_count": len(issues_total),
        "issues": issues_total,
        "schedules": schedules_out,
    }
