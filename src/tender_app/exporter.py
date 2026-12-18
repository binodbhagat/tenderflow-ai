"""Export verified tender data to Excel (.xlsx) and Canonical JSON."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from tender_app.config import Settings
from tender_app.corrigendum import compare_tender_versions
from tender_app.db import get_audit_log, utc_now_iso
from tender_app.readiness import evaluate_readiness

_STRICT_NUM_RE = re.compile(r"^\s*(\d[\d,]*(?:\.\d+)?)\s*$")
_INVALID_SHEET_CHARS_RE = re.compile(r"[\\/*?:\[\]]")


def build_canonical_tender_json(
    conn: sqlite3.Connection,
    *,
    tender_id: int,
    version_no: int | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Assemble the complete canonical JSON contract for a tender (for download and Step 2+ plugins)."""
    t_row = conn.execute("SELECT * FROM tenders WHERE id = ?", (tender_id,)).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")

    target_ver = version_no or int(t_row["current_version"])

    files = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, version_no, role, original_filename, file_hash,
                   file_size_bytes, page_count, parsed_status, uploaded_at
            FROM tender_files
            WHERE tender_id = ? AND version_no <= ?
            ORDER BY version_no ASC, id ASC
            """,
            (tender_id, target_ver),
        ).fetchall()
    ]

    fields = {}
    for r in conn.execute(
        """
        SELECT * FROM extracted_fields
        WHERE tender_id = ? AND version_no = ?
        ORDER BY is_critical DESC, field_key ASC
        """,
        (tender_id, target_ver),
    ).fetchall():
        d = dict(r)
        d["value"] = json.loads(d["value_json"]) if d.get("value_json") else None
        d["bbox"] = json.loads(d["bbox_json"]) if d.get("bbox_json") else None
        fields[d["field_key"]] = d

    qualification = [
        {
            **dict(r),
            "bbox": json.loads(r["bbox_json"]) if r["bbox_json"] else None,
        }
        for r in conn.execute(
            "SELECT * FROM qualification_criteria WHERE tender_id = ? AND version_no = ? ORDER BY id ASC",
            (tender_id, target_ver),
        ).fetchall()
    ]

    boq_schedules = [
        {
            **dict(r),
            "headers": json.loads(r["headers_json"]),
            "col_numbers": json.loads(r["col_numbers_json"]) if r["col_numbers_json"] else [],
            "column_roles": json.loads(r["column_roles_json"]) if r["column_roles_json"] else None,
        }
        for r in conn.execute(
            "SELECT * FROM boq_schedules WHERE tender_id = ? AND version_no = ? ORDER BY schedule_order ASC",
            (tender_id, target_ver),
        ).fetchall()
    ]

    boq = [
        {
            **dict(r),
            "cells": json.loads(r["cells_json"]) if r["cells_json"] else [],
        }
        for r in conn.execute(
            "SELECT * FROM boq_items WHERE tender_id = ? AND version_no = ? ORDER BY id ASC",
            (tender_id, target_ver),
        ).fetchall()
    ]

    checklist = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM checklist_items WHERE tender_id = ? AND version_no = ? ORDER BY mandatory DESC, id ASC",
            (tender_id, target_ver),
        ).fetchall()
    ]

    alerts = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM alerts WHERE tender_id = ? AND version_no = ? ORDER BY resolved ASC, id ASC",
            (tender_id, target_ver),
        ).fetchall()
    ]

    audit_log = get_audit_log(conn, tender_id=tender_id, limit=1000)

    corrigendum_diff = None
    if target_ver > 1:
        diff = compare_tender_versions(
            conn,
            tender_id=tender_id,
            from_version=target_ver - 1,
            to_version=target_ver,
            write_alerts=False,
        )
        corrigendum_diff = {
            "from_version": diff.from_version,
            "to_version": diff.to_version,
            "field_diffs": [fd.__dict__ for fd in diff.field_diffs],
            "boq_diffs": [bd.__dict__ for bd in diff.boq_diffs],
            "checklist_added": diff.checklist_added,
        }

    readiness = None
    if settings is not None:
        try:
            readiness = evaluate_readiness(conn, settings, tender_id, target_ver).as_dict()
        except FileNotFoundError:
            readiness = None

    return {
        "schema_version": "2.0",
        "exported_at": utc_now_iso(),
        "tender": dict(t_row),
        "version_no": target_ver,
        "files": files,
        "fields": fields,
        "qualification": qualification,
        "boq_schedules": boq_schedules,
        "boq": boq,
        "checklist": checklist,
        "alerts": alerts,
        "corrigendum_diff": corrigendum_diff,
        "readiness": readiness,
        "audit_log": audit_log,
    }


def export_tender_json(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
) -> Path:
    payload = build_canonical_tender_json(
        conn, tender_id=tender_id, version_no=version_no, settings=settings
    )
    settings.exports_dir.mkdir(parents=True, exist_ok=True)
    ver = payload["version_no"]
    out_path = settings.exports_dir / f"tender_{tender_id}_v{ver}.json"
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return out_path


def _style_header(ws: Any, headers: list[str], row_idx: int = 1) -> None:
    ws.append(headers)
    fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    font = Font(color="FFFFFF", bold=True)
    for cell in ws[row_idx]:
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)
    ws.freeze_panes = f"A{row_idx + 1}"


def _safe_sheet_name(title: str, existing_names: set[str], fallback_idx: int) -> str:
    """Create a unique <=31-char Excel sheet title preserving schedule number/sub-letter/name."""
    clean = _INVALID_SHEET_CHARS_RE.sub(" ", title).strip()
    m = re.search(
        r"(?i)(?:price\s+)?(schedule(?:\s+no\.?)?\s*[a-z0-9]+(?:\.[a-z0-9]+)*(?:\s*\([a-z0-9]{1,3}\))?)(?:\s*[:\-]\s*(.+))?",
        clean,
    )
    if m:
        prefix = re.sub(r"(?i)\s*no\.?\s*", " ", m.group(1)).strip()
        prefix = re.sub(r"(?i)^schedule\b", "Schedule", prefix)
        prefix = re.sub(r"\s+\(", "(", prefix)
        suffix = (m.group(2) or "").strip()
        if not re.search(r"\([a-z0-9]{1,3}\)", prefix, re.I):
            sub_m = re.search(r"(\([a-z0-9]{1,3}\))\s*:", title, re.I)
            if sub_m:
                prefix = f"{prefix}{sub_m.group(1).lower()}"
        candidate = f"BOQ - {prefix}" + (f" ({suffix})" if suffix and "(" not in prefix else "")
    else:
        candidate = f"BOQ - {clean}" if clean else f"BOQ Schedule {fallback_idx}"

    candidate = re.sub(r"\s+", " ", candidate)[:31].strip()
    if not candidate:
        candidate = f"BOQ {fallback_idx}"

    base = candidate
    n = 2
    while candidate in existing_names:
        tail = f" ({n})"
        candidate = base[: 31 - len(tail)] + tail
        n += 1
    existing_names.add(candidate)
    return candidate


def _coerce_excel_val(val: Any) -> Any:
    if val is None:
        return ""
    s = str(val).strip()
    if not s:
        return ""
    if _STRICT_NUM_RE.match(s):
        num_s = s.replace(",", "")
        try:
            return int(num_s) if "." not in num_s else float(num_s)
        except ValueError:
            return s
    return s


_RATE_HEADER_RE = re.compile(r"\b(?:unit\s+rates?|unit\s+prices?|rate)\b")
_QTY_HEADER_RE = re.compile(r"\b(?:qty|quantity|nos?\.?\s+of\s+trainee|total\s+no\.?\s+of\s+sets)\b")
_NON_NUMERIC_FACTOR_RE = re.compile(r"\b(?:remarks?|description|particulars?|sl\.?\s*no|item\s*no)\b")


def _is_non_amount_label(header: str) -> bool:
    h_low = header.lower().strip()
    if _NON_NUMERIC_FACTOR_RE.search(h_low):
        return True
    if "currency" in h_low and not re.search(r"\b(?:amount|price|total|cost|charges|value|extension)\b", h_low):
        return True
    return False


def _is_numeric_factor_header(header: str) -> bool:
    """Return True if the column header represents a numeric multiplier rather than currency/text."""
    h_low = header.lower()
    if "currency" in h_low or _NON_NUMERIC_FACTOR_RE.search(h_low):
        return False
    if re.search(r"\bunit\b", h_low) and not _RATE_HEADER_RE.search(h_low):
        return False
    return True


def _detect_total_col(headers: list[str], *, exclude: set[int] | None = None) -> int | None:
    """Locate the line-total / amount column while excluding Unit Rate and count columns."""
    skip = exclude or set()
    low = [h.lower() for h in headers]
    for i, h in enumerate(low):
        if i in skip or _is_non_amount_label(h) or _RATE_HEADER_RE.search(h):
            continue
        if re.search(r"\b(?:amount|total\s+(?:price|amount|cost|charges|value|exw)|extension)\b", h):
            return i
    for i, h in enumerate(low):
        if i in skip or _is_non_amount_label(h) or _RATE_HEADER_RE.search(h):
            continue
        if re.search(r"\btotal\b", h) and not re.search(r"\btotal\s+(?:no\.?|number|duration)\b", h):
            return i
    return None


def _resolve_formula_plan(
    headers: list[str],
    col_numbers: list[str],
    formula_hint: str | None,
    column_roles: dict[str, Any] | None = None,
) -> tuple[int | None, list[int]]:
    """Determine (target_total_col_idx, factor_col_indices) from LLM semantic roles or header/formula heuristics."""
    if column_roles:
        t_col = column_roles.get("target_amount_col")
        f_cols = column_roles.get("factor_cols") or []
        if (
            isinstance(t_col, int)
            and 0 <= t_col < len(headers)
            and len(f_cols) >= 2
            and all(isinstance(fi, int) and 0 <= fi < len(headers) and fi != t_col and _is_numeric_factor_header(headers[fi]) for fi in f_cols)
        ):
            return t_col, list(f_cols)

    if formula_hint and "=" in formula_hint:
        lhs, rhs = formula_hint.split("=", 1)
        lhs_num = lhs.strip()
        rhs_nums = re.findall(r"\d+", rhs)
        if rhs_nums and any(x in rhs for x in ("x", "×", "*")):
            num_to_idx: dict[str, int] = {}
            for idx, cn in enumerate(col_numbers):
                m = re.match(r"^\s*(\d+)", str(cn))
                if m:
                    num_to_idx[m.group(1)] = idx
            if lhs_num in num_to_idx and all(rn in num_to_idx for rn in rhs_nums):
                target = num_to_idx[lhs_num]
                factors = [num_to_idx[rn] for rn in rhs_nums]
                if all(_is_numeric_factor_header(headers[fi]) for fi in factors):
                    return target, factors

    # Header-based generic fallback: Qty * Unit Rate -> Total / Amount
    low = [h.lower() for h in headers]
    qty_idx = next(
        (i for i, h in enumerate(low) if _QTY_HEADER_RE.search(h) and not _RATE_HEADER_RE.search(h)),
        None,
    )
    rate_idx = next(
        (i for i, h in enumerate(low) if _RATE_HEADER_RE.search(h) and not re.search(r"\bamount\b", h)),
        None,
    )
    total_idx = _detect_total_col(headers, exclude={i for i in (qty_idx, rate_idx) if i is not None})
    if qty_idx is not None and rate_idx is not None and total_idx is not None:
        return total_idx, [qty_idx, rate_idx]

    return None, []


def _resolve_col_formula_specs(
    headers: list[str],
    col_numbers: list[str],
    formula_hint: str | None,
    column_roles: dict[str, Any] | None = None,
) -> list[tuple[int, str, list[int]]]:
    """Return ordered list of (target_col_idx, op '*'|'+', operand_col_indices) supporting multi-formula tables."""
    num_to_idx: dict[str, int] = {}
    for idx, cn in enumerate(col_numbers):
        m = re.match(r"^\s*(\d+)", str(cn))
        if m:
            num_to_idx[m.group(1)] = idx

    specs: list[tuple[int, str, list[int]]] = []
    seen_targets: set[int] = set()
    for idx, cn in enumerate(col_numbers):
        if "=" not in str(cn):
            continue
        lhs, rhs = str(cn).split("=", 1)
        lhs_num = lhs.strip()
        rhs_nums = re.findall(r"\d+", rhs)
        t_idx = num_to_idx.get(lhs_num, idx)
        if not rhs_nums or not (0 <= t_idx < len(headers)) or t_idx in seen_targets:
            continue
        if any(x in rhs for x in ("x", "×", "*")) and "+" not in rhs:
            if all(rn in num_to_idx for rn in rhs_nums):
                factors = [num_to_idx[rn] for rn in rhs_nums if num_to_idx[rn] != t_idx]
                if len(factors) >= 2 and all(_is_numeric_factor_header(headers[fi]) for fi in factors):
                    specs.append((t_idx, "*", factors))
                    seen_targets.add(t_idx)
        elif "+" in rhs and not any(x in rhs for x in ("x", "×", "*")):
            if all(rn in num_to_idx for rn in rhs_nums):
                addends = [num_to_idx[rn] for rn in rhs_nums if num_to_idx[rn] != t_idx]
                if len(addends) >= 2 and all(not _is_non_amount_label(headers[fi]) for fi in addends):
                    specs.append((t_idx, "+", addends))
                    seen_targets.add(t_idx)

    if specs:
        # Evaluate multiplicative formulas before additive summary columns
        specs.sort(key=lambda sp: (0 if sp[1] == "*" else 1, sp[0]))
        return specs

    target_col, factor_cols = _resolve_formula_plan(
        headers,
        col_numbers,
        formula_hint,
        column_roles=column_roles,
    )
    if target_col is not None and len(factor_cols) >= 2:
        return [(target_col, "*", factor_cols)]
    return []


_SUMMARY_SCHED_KEY_RE = re.compile(
    r"(?i)\b(?:shedu[hl]e|schedule(?:\s+no\.?)?|bill(?:\s+no\.?)?)\s*(\d+)(?:\s*([.\-])\s*([a-z0-9]+)|\s*\(([a-z0-9]{1,3})\)|([a-z]))?(?=$|\W)"
)


def _schedule_key_from_text(text: str) -> tuple[str, str] | None:
    """Normalize a schedule title or Grand Summary description into (major_num, sub_suffix)."""
    m = _SUMMARY_SCHED_KEY_RE.search(text or "")
    if not m:
        return None
    major = m.group(1)
    sub = (m.group(3) or m.group(4) or m.group(5) or "").lower().strip()
    return major, sub


def _format_ref_expr(sheet_name: str, addr: str, is_range: bool) -> str:
    safe_sheet = sheet_name.replace("'", "''")
    return f"SUM('{safe_sheet}'!{addr})" if is_range else f"'{safe_sheet}'!{addr}"


def _style_multi_tier_headers(ws: Any, header_rows: list[list[str]], *, start_row: int = 2) -> int:
    """Write and merge multi-row group headers (e.g., Estimated -> Unit | Qty) mirroring tender format."""
    fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    font = Font(color="FFFFFF", bold=True)
    thin_hdr = Side(style="thin", color="476585")
    hdr_border = Border(left=thin_hdr, right=thin_hdr, top=thin_hdr, bottom=thin_hdr)

    num_tiers = len(header_rows)
    width = len(header_rows[0])
    for t_offset, row_vals in enumerate(header_rows):
        r_idx = start_row + t_offset
        ws.append(row_vals)
        for c_idx in range(1, width + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.fill = fill
            cell.font = font
            cell.border = hdr_border
            cell.alignment = Alignment(vertical="center", horizontal="center" if t_offset == 0 and row_vals.count(row_vals[c_idx - 1]) > 1 else "left", wrap_text=True)

    # Merge contiguous identical non-empty group headers horizontally on each tier
    for t_offset, row_vals in enumerate(header_rows):
        r_idx = start_row + t_offset
        col_i = 0
        while col_i < width:
            val = row_vals[col_i]
            if not val:
                col_i += 1
                continue
            end_i = col_i
            while end_i + 1 < width and row_vals[end_i + 1] == val:
                end_i += 1
            if end_i > col_i:
                ws.merge_cells(start_row=r_idx, start_column=col_i + 1, end_row=r_idx, end_column=end_i + 1)
                ws.cell(row=r_idx, column=col_i + 1).alignment = Alignment(vertical="center", horizontal="center", wrap_text=True)
            col_i = end_i + 1

    # Merge top-only column labels vertically down over empty sub-tier cells
    end_row = start_row + num_tiers - 1
    for col_i in range(width):
        if header_rows[0][col_i] and all(not header_rows[t][col_i] for t in range(1, num_tiers)):
            # Skip if already part of a horizontal merge
            is_multi_col = (col_i > 0 and header_rows[0][col_i - 1] == header_rows[0][col_i]) or (
                col_i + 1 < width and header_rows[0][col_i + 1] == header_rows[0][col_i]
            )
            if not is_multi_col:
                ws.merge_cells(start_row=start_row, start_column=col_i + 1, end_row=end_row, end_column=col_i + 1)
                ws.cell(row=start_row, column=col_i + 1).alignment = Alignment(vertical="center", horizontal="left", wrap_text=True)

    ws.freeze_panes = f"A{end_row + 1}"
    return end_row


def _link_grand_summary_sheets(written_sheets: list[dict[str, Any]]) -> None:
    """Link Grand Summary rows dynamically to each referenced BOQ schedule tab's TOTAL cell."""
    refs_by_key: dict[tuple[str, str], list[tuple[str, str, bool]]] = {}
    refs_by_major: dict[str, list[tuple[str, str, bool]]] = {}
    for entry in written_sheets:
        if entry["is_summary"]:
            continue
        key = _schedule_key_from_text(entry["title"])
        if not key:
            continue
        if entry["total_ref"]:
            ref_info = (entry["sheet_name"], entry["total_ref"], False)
        elif entry["sum_col_idx"] is not None and entry["first_item_row"] is not None and entry["last_item_row"] is not None:
            col_let = get_column_letter(entry["sum_col_idx"] + 1)
            rng_ref = f"{col_let}{entry['first_item_row']}:{col_let}{entry['last_item_row']}"
            ref_info = (entry["sheet_name"], rng_ref, True)
        else:
            continue
        refs_by_key.setdefault(key, []).append(ref_info)
        refs_by_major.setdefault(key[0], []).append(ref_info)
        # Also register '(b)' / '(c)' sub-letter found later in title (e.g. 'Schedule No. 4 : ... (b): Training')
        sub_m = re.search(r"(?i)\(([a-z0-9]{1,3})\)\s*:", entry["title"] or "")
        if sub_m and key[1] == "":
            sub_key = (key[0], sub_m.group(1).lower())
            refs_by_key.setdefault(sub_key, []).append(ref_info)

    if not refs_by_key:
        return

    for entry in written_sheets:
        if not entry["is_summary"] or entry["sum_col_idx"] is None:
            continue
        first_r = entry["first_item_row"]
        last_r = entry["last_item_row"]
        if first_r is None or last_r is None:
            continue
        ws = entry["ws"]
        target_col = entry["sum_col_idx"] + 1
        col_let = get_column_letter(target_col)

        # Track top-level summary rows vs indented '(a)/(b)/(c)' sub-rows under a parent Schedule row
        active_major: str | None = None
        parent_row_by_major: dict[str, int] = {}
        subrows_by_major: dict[str, list[int]] = {}
        top_level_rows: list[int] = []

        for r_idx in range(first_r, last_r + 1):
            t_cell = ws.cell(row=r_idx, column=target_col)
            first_col_val = str(ws.cell(row=r_idx, column=1).value or "").strip()
            row_text = " ".join(str(ws.cell(row=r_idx, column=ci).value or "") for ci in range(1, target_col))
            row_key = _schedule_key_from_text(row_text)
            sub_tag_m = re.match(r"^\(?([a-z])\)?\.?$", first_col_val.lower())

            if row_key:
                active_major = row_key[0]
                if row_key[1] == "":
                    parent_row_by_major[active_major] = r_idx
                    top_level_rows.append(r_idx)
                else:
                    subrows_by_major.setdefault(active_major, []).append(r_idx)
                matched = refs_by_key.get(row_key) or (refs_by_major.get(row_key[0]) if row_key[1] == "" else None)
                if matched and t_cell.value in ("", None):
                    terms = [_format_ref_expr(sn, addr, is_rng) for sn, addr, is_rng in matched]
                    t_cell.value = f"={' + '.join(terms)}"
                    t_cell.number_format = "#,##0.00"
            elif sub_tag_m and active_major is not None:
                sub_key = (active_major, sub_tag_m.group(1))
                subrows_by_major.setdefault(active_major, []).append(r_idx)
                matched = refs_by_key.get(sub_key)
                if matched and t_cell.value in ("", None):
                    terms = [_format_ref_expr(sn, addr, is_rng) for sn, addr, is_rng in matched]
                    t_cell.value = f"={' + '.join(terms)}"
                    t_cell.number_format = "#,##0.00"
            else:
                top_level_rows.append(r_idx)

        # If a parent schedule row (e.g. TOTAL SCHEDULE NO. 4) has child (a)/(b)/(c) rows directly below it,
        # sum the child rows cleanly and restrict any bottom TOTAL row to top-level rows (avoiding double count).
        has_nested_subrows = False
        for maj, p_row in parent_row_by_major.items():
            subs = subrows_by_major.get(maj, [])
            if subs:
                has_nested_subrows = True
                p_cell = ws.cell(row=p_row, column=target_col)
                p_cell.value = f"={' + '.join(f'{col_let}{sr}' for sr in subs)}"
                p_cell.number_format = "#,##0.00"

        if has_nested_subrows and entry["total_ref"]:
            tot_row = int(re.sub(r"[^0-9]", "", entry["total_ref"]))
            if top_level_rows:
                ws[entry["total_ref"]].value = f"={' + '.join(f'{col_let}{tr}' for tr in top_level_rows)}"
                ws[entry["total_ref"]].number_format = "#,##0.00"


def _write_schedule_sheet(
    wb: openpyxl.Workbook,
    *,
    sched: dict[str, Any],
    items: list[dict[str, Any]],
    existing_names: set[str],
    order_idx: int,
) -> dict[str, Any]:
    sheet_name = _safe_sheet_name(sched["title"], existing_names, order_idx)
    ws = wb.create_sheet(sheet_name)

    headers: list[str] = sched.get("headers") or ["Item", "Description", "Unit", "Quantity"]
    col_numbers: list[str] = sched.get("col_numbers") or []
    formula_hint: str | None = sched.get("formula_hint")
    meta: dict[str, Any] = sched.get("column_roles") or {}
    header_rows = meta.get("header_rows") if isinstance(meta, dict) else None
    notes_above = list(meta.get("notes_above") or []) if isinstance(meta, dict) else []
    remarks_below = list(meta.get("remarks_below") or []) if isinstance(meta, dict) else []

    thin = Side(style="thin", color="CBD5E1")
    double = Side(style="double", color="1E3A5F")
    cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)
    section_fill = PatternFill(start_color="E8EEF5", end_color="E8EEF5", fill_type="solid")
    sub_fill = PatternFill(start_color="EEF2F6", end_color="EEF2F6", fill_type="solid")
    total_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    note_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

    # Row 1: Schedule Title Banner
    ws.append([sched["title"]])
    ws.cell(row=1, column=1).font = Font(size=11, bold=True, color="1E3A5F")
    if len(headers) > 1:
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))

    # Row 2+: Exact single-tier or multi-tier merged tender headers
    if (
        isinstance(header_rows, list)
        and len(header_rows) >= 2
        and all(isinstance(hr, list) and len(hr) == len(headers) for hr in header_rows)
    ):
        last_hdr_row = _style_multi_tier_headers(ws, header_rows, start_row=2)
    else:
        _style_header(ws, headers, row_idx=2)
        last_hdr_row = 2

    # Optional column numbers / formula hint row
    has_col_nums = any(str(c).strip() for c in col_numbers)
    if has_col_nums:
        padded_cn = (col_numbers + [""] * len(headers))[: len(headers)]
        ws.append(padded_cn)
        for cell in ws[ws.max_row]:
            cell.fill = sub_fill
            cell.font = Font(size=9, italic=True, color="334155")
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = cell_border
        ws.freeze_panes = f"A{ws.max_row + 1}"

    formula_specs = _resolve_col_formula_specs(
        headers,
        col_numbers,
        formula_hint,
        column_roles=meta if meta else None,
    )
    target_col_idx = formula_specs[-1][0] if formula_specs else None
    factor_col_indices = sorted({fi for _, op, fs in formula_specs if op == "*" for fi in fs})
    if target_col_idx is None:
        # Fallback for total summation on Amount/Total column (e.g., Grand Summary)
        sum_col_idx = _detect_total_col(headers)
    else:
        sum_col_idx = target_col_idx

    # Determine whether this schedule has numeric quantities (so parent group rows with blank Qty skip =0.00*)
    col_roles_map = meta.get("columns") if isinstance(meta, dict) else {}
    non_rate_factors = [
        fi
        for fi in factor_col_indices
        if not _RATE_HEADER_RE.search(headers[fi].lower())
        and str((col_roles_map or {}).get(str(fi)) or (col_roles_map or {}).get(fi) or "").lower() != "rate"
    ]
    schedule_has_any_qty = False
    if non_rate_factors:
        for item in items:
            if (item.get("row_kind") or "item") != "item":
                continue
            cs = item.get("cells") or []
            if any(fi < len(cs) and isinstance(_coerce_excel_val(cs[fi]), (int, float)) for fi in non_rate_factors):
                schedule_has_any_qty = True
                break

    first_item_row: int | None = None
    last_item_row: int | None = None
    total_cell_ref: str | None = None

    for item in items:
        row_kind = item.get("row_kind") or "item"
        cells = list(item.get("cells") or [])
        if not cells:
            cells = [item.get("item_no") or "", item.get("description") or "", item.get("unit") or "", item.get("qty") or ""]
        cells = (cells + [""] * len(headers))[: len(headers)]

        row_vals = [_coerce_excel_val(c) for c in cells]
        ws.append(row_vals)
        r_idx = ws.max_row

        for c_idx in range(1, len(headers) + 1):
            c = ws.cell(row=r_idx, column=c_idx)
            c.border = cell_border
            c.alignment = Alignment(vertical="top", wrap_text=True)

        if row_kind == "section":
            for c_idx in range(1, len(headers) + 1):
                c = ws.cell(row=r_idx, column=c_idx)
                c.fill = section_fill
                c.font = Font(bold=True, color="0F172A")
        elif row_kind == "total":
            for c_idx in range(1, len(headers) + 1):
                c = ws.cell(row=r_idx, column=c_idx)
                c.fill = total_fill
                c.font = Font(bold=True, color="0F172A")
                c.border = Border(left=thin, right=thin, top=thin, bottom=double)
            if sum_col_idx is not None and first_item_row is not None and last_item_row is not None:
                col_let = get_column_letter(sum_col_idx + 1)
                t_cell = ws.cell(row=r_idx, column=sum_col_idx + 1)
                t_cell.value = f"=SUM({col_let}{first_item_row}:{col_let}{last_item_row})"
                t_cell.number_format = "#,##0.00"
                total_cell_ref = f"{col_let}{r_idx}"
        else:
            if first_item_row is None:
                first_item_row = r_idx
            last_item_row = r_idx

            for spec_target, spec_op, spec_factors in formula_specs:
                t_cell = ws.cell(row=r_idx, column=spec_target + 1)
                if spec_op == "*":
                    factor_vals = [ws.cell(row=r_idx, column=fi + 1).value for fi in spec_factors]
                    has_text_factor = any(isinstance(v, str) and v.strip() != "" for v in factor_vals)
                    req_non_rate = [
                        fi for fi in spec_factors
                        if not _RATE_HEADER_RE.search(headers[fi].lower())
                        and str((col_roles_map or {}).get(str(fi)) or (col_roles_map or {}).get(fi) or "").lower() != "rate"
                    ]
                    missing_req_qty = schedule_has_any_qty and any(
                        ws.cell(row=r_idx, column=fi + 1).value in ("", None) for fi in req_non_rate
                    )
                    if t_cell.value in ("", None) and not has_text_factor and not missing_req_qty:
                        expr = "*".join(f"{get_column_letter(fi + 1)}{r_idx}" for fi in spec_factors)
                        t_cell.value = f"={expr}"
                        t_cell.number_format = "#,##0.00"
                elif spec_op == "+":
                    add_vals = [ws.cell(row=r_idx, column=fi + 1).value for fi in spec_factors]
                    has_all_sources = all(v not in ("", None) for v in add_vals)
                    if t_cell.value in ("", None) and (has_all_sources or not schedule_has_any_qty):
                        expr = "+".join(f"{get_column_letter(fi + 1)}{r_idx}" for fi in spec_factors)
                        t_cell.value = f"={expr}"
                        t_cell.number_format = "#,##0.00"
            for fi in factor_col_indices:
                f_cell = ws.cell(row=r_idx, column=fi + 1)
                role_label = str((col_roles_map or {}).get(str(fi)) or (col_roles_map or {}).get(fi) or "").lower()
                if role_label == "rate" or _RATE_HEADER_RE.search(headers[fi].lower()):
                    f_cell.number_format = "#,##0.00"

    # Write tender notes & remarks cleanly beneath the table
    footer_notes = [*notes_above, *remarks_below]
    for fn in footer_notes:
        ws.append([fn])
        nr = ws.max_row
        c = ws.cell(row=nr, column=1)
        c.fill = note_fill
        c.font = Font(size=9, italic=True, color="475569")
        c.alignment = Alignment(vertical="center", wrap_text=True)
        if len(headers) > 1:
            ws.merge_cells(start_row=nr, start_column=1, end_row=nr, end_column=len(headers))

    # Set sensible column widths for this schedule
    for col_idx, h in enumerate(headers, start=1):
        col_let = get_column_letter(col_idx)
        max_len = max((len(str(ws.cell(row=r, column=col_idx).value or "")) for r in range(last_hdr_row, ws.max_row + 1)), default=10)
        h_low = h.lower()
        if any(k in h_low for k in ("description", "particular", "imparted", "instruction")):
            ws.column_dimensions[col_let].width = min(max(max_len + 2, 34), 62)
        else:
            ws.column_dimensions[col_let].width = min(max(max_len + 3, 11), 24)

    title_low = sched["title"].lower()
    is_summary = "grand summary" in title_low or "price schedule summary" in title_low
    return {
        "title": sched["title"],
        "sheet_name": sheet_name,
        "ws": ws,
        "is_summary": is_summary,
        "sum_col_idx": sum_col_idx,
        "first_item_row": first_item_row,
        "last_item_row": last_item_row,
        "total_ref": total_cell_ref,
    }


def export_tender_xlsx(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
) -> Path:
    """Export Excel workbook with Summary, Alerts, Qualification, tender-format BOQ sheets, and Checklist."""
    data = build_canonical_tender_json(
        conn, tender_id=tender_id, version_no=version_no, settings=settings
    )
    tender = data["tender"]
    ver = data["version_no"]

    wb = openpyxl.Workbook()
    existing_names: set[str] = set()

    # Tab 1: Summary & Dates
    ws_sum = wb.active
    ws_sum.title = "Summary & Dates"
    existing_names.add(ws_sum.title)
    _style_header(
        ws_sum,
        ["Field Key", "Critical", "Value", "Normalized Value", "Status", "Human Reviewed", "Clause", "Page", "Quote"],
    )
    meta_rows = [
        ("meta.title", "YES", tender.get("title"), "", tender.get("review_status"), "", "", "", ""),
        ("meta.ifb_number", "YES", tender.get("ifb_number"), "", "", "", "", "", ""),
        ("meta.purchaser", "YES", tender.get("purchaser"), "", "", "", "", "", ""),
        ("meta.procurement_category", "NO", tender.get("procurement_category"), "", "", "", "", "", ""),
        ("meta.sbd_variant", "NO", tender.get("sbd_variant"), "", "", "", "", "", ""),
        ("meta.regime", "NO", tender.get("regime"), "", "", "", "", "", ""),
    ]
    for mr in meta_rows:
        ws_sum.append(list(mr))
    for fkey, f in data["fields"].items():
        ws_sum.append(
            [
                fkey,
                "YES" if f.get("is_critical") else "NO",
                str(f.get("value") or ""),
                str(f.get("normalized_value") or ""),
                f.get("status"),
                "YES" if f.get("reviewed_by_human") else "NO",
                f.get("clause") or "",
                f.get("page_no") or "",
                f.get("quote") or "",
            ]
        )

    readiness = data.get("readiness")
    if readiness:
        ws_sum.append(
            [
                "REVIEW READINESS",
                "YES" if readiness.get("ready") else "NO",
                f"ready={bool(readiness.get('ready'))}",
                str(readiness.get("review_status") or ""),
                f"critical missing={readiness.get('critical_missing', 0)}, unverified={readiness.get('critical_unverified', 0)}, "
                f"open errors={readiness.get('open_errors', 0)}, warnings={readiness.get('open_warnings', 0)}, "
                f"mandatory checklist pending={readiness.get('mandatory_pending', 0)}, "
                f"BOQ unreviewed={readiness.get('boq_unreviewed', 0)}, BOQ issues={readiness.get('boq_issues', 0)}",
                "",
                "",
                "",
                "",
            ]
        )
        for kind_key, kind_label in (("hard_blockers", "BLOCKER"), ("review_blockers", "REVIEW ITEM")):
            for b in readiness.get(kind_key) or []:
                ws_sum.append(
                    [
                        kind_label,
                        str(b.get("kind") or ""),
                        str(b.get("title") or ""),
                        str(b.get("detail") or ""),
                        "",
                        "",
                        "",
                        "",
                        "",
                    ]
                )

    # Tab 2: Alerts & Conflicts
    ws_alerts = wb.create_sheet("Alerts & Conflicts")
    existing_names.add(ws_alerts.title)
    _style_header(ws_alerts, ["Severity", "Type", "Field Key", "Title", "Detail", "Resolved", "Resolution Note"])
    for a in data["alerts"]:
        ws_alerts.append(
            [
                a.get("severity"),
                a.get("alert_type"),
                a.get("field_key") or "",
                a.get("title"),
                a.get("detail"),
                "YES" if a.get("resolved") else "NO",
                a.get("resolution_note") or "",
            ]
        )

    # Tab 3: Qualification Criteria
    ws_qual = wb.create_sheet("Qualification Criteria")
    existing_names.add(ws_qual.title)
    _style_header(ws_qual, ["Criterion", "Description", "Threshold (NPR)", "Years", "Contracts", "JV Rule", "Form", "Page", "Quote"])
    for q in data["qualification"]:
        ws_qual.append(
            [
                q.get("criterion"),
                q.get("description"),
                q.get("threshold_npr") or "",
                q.get("years") or "",
                q.get("contracts") or "",
                q.get("jv_rule") or "",
                q.get("form_name") or "",
                q.get("page_no") or "",
                q.get("quote") or "",
            ]
        )

    # Dynamic BOQ Schedule tabs matching the tender's own structure & columns
    boq_schedules = data.get("boq_schedules") or []
    boq_items = data.get("boq") or []
    if boq_schedules:
        items_by_sched: dict[int, list[dict[str, Any]]] = {}
        for b in boq_items:
            if b.get("schedule_id") is not None:
                items_by_sched.setdefault(int(b["schedule_id"]), []).append(b)
        written_boq_sheets = []
        for idx, sched in enumerate(boq_schedules, start=1):
            written_boq_sheets.append(
                _write_schedule_sheet(
                    wb,
                    sched=sched,
                    items=items_by_sched.get(int(sched["id"]), []),
                    existing_names=existing_names,
                    order_idx=idx,
                )
            )
        _link_grand_summary_sheets(written_boq_sheets)
    else:
        ws_boq = wb.create_sheet("BOQ Schedule")
        existing_names.add(ws_boq.title)
        _style_header(ws_boq, ["Section", "Item No", "Description", "Unit", "Qty", "Spec Ref", "Page", "Reviewed"])
        for b in boq_items:
            ws_boq.append(
                [
                    b.get("section") or "",
                    b.get("item_no") or "",
                    b.get("description") or "",
                    b.get("unit") or "",
                    _coerce_excel_val(b.get("qty")),
                    b.get("spec_text") or "",
                    b.get("page_no") or "",
                    "YES" if b.get("reviewed") else "NO",
                ]
            )

    # Tab: Submission Checklist
    ws_chk = wb.create_sheet("Submission Checklist")
    existing_names.add(ws_chk.title)
    _style_header(ws_chk, ["Document / Form", "Category", "Mandatory", "Status", "Clause", "Page", "Quote"])
    for c in data["checklist"]:
        ws_chk.append(
            [
                c.get("name"),
                c.get("category"),
                "YES" if c.get("mandatory") else "NO",
                c.get("status"),
                c.get("clause") or "",
                c.get("page_no") or "",
                c.get("quote") or "",
            ]
        )

    # Final Tab: Audit Log (newest first)
    ws_audit = wb.create_sheet("Audit Log")
    existing_names.add(ws_audit.title)
    _style_header(
        ws_audit,
        ["Timestamp (UTC)", "Actor", "Action", "Entity", "Entity ID", "Old Value", "New Value"],
    )
    for a in data.get("audit_log") or []:
        ws_audit.append(
            [
                a.get("created_at") or "",
                a.get("actor") or "",
                a.get("action") or "",
                a.get("entity_type") or "",
                a.get("entity_id") or "",
                a.get("old_text") or "",
                a.get("new_text") or "",
            ]
        )

    # Auto-fit non-BOQ sheets cleanly
    for ws in (ws_sum, ws_alerts, ws_audit, ws_qual, ws_chk):
        for col in ws.columns:
            max_len = max((len(str(cell.value or "")) for cell in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 3, 12), 55)

    settings.exports_dir.mkdir(parents=True, exist_ok=True)
    out_path = settings.exports_dir / f"tender_{tender_id}_v{ver}.xlsx"
    wb.save(out_path)
    return out_path
