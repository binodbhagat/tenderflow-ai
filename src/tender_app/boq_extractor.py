"""Generic schedule-preserving BOQ / Price Schedule extractor (zero hardcoded formats)."""
from __future__ import annotations

import base64
import json
import re
import sqlite3
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import fitz
from pydantic import BaseModel, Field

from tender_app.config import Settings
from tender_app.cost_meter import ensure_within_budget, record_api_usage
from tender_app.db import log_audit
from tender_app.llm_client import call_structured_json
from tender_app.normalizers import devanagari_to_ascii

_KNOWN_UNITS = {
    "lot", "lots", "nos", "no", "no.", "set", "sets", "bay", "bays",
    "km", "m", "mtr", "rm", "r.m", "kg", "ton", "mt", "ls", "lump sum",
    "each", "ea", "unit", "units", "pair", "pairs",
    "sqm", "sq.m", "sq m", "m2", "m²", "sqft",
    "cum", "cu.m", "cu m", "m3", "m³", "cft",
    "l", "ltr", "liter", "liters", "bag", "bags", "roll", "rolls", "day", "days", "hr", "hrs",
}
_STRICT_NUM_RE = re.compile(r"^\s*(\d[\d,]*(?:\.\d+)?)\s*$")
_COL_FORMULA_RE = re.compile(r"^\s*(\d+)\s*=\s*(.+)$")
_HEADER_WORDS_RE = re.compile(
    r"(?i)\b(?:s\.?\s*n\.?|s\.?\s*no\.?|item(?:\s*no\.?)?|sl\.?\s*no\.?|description|particulars?|unit|qty|quantity|"
    r"rate|amount|charges?|trainee|training|duration|country|currency|spec(?:ification)?|delivery|total|remarks?|estimate[d]?)\b"
)
_SCHEDULE_TITLE_RE = re.compile(
    r"(?im)^\s*((?:bid\s+)?(?:price\s+schedule|schedule\s*(?:no\.?\s*)?(?:[:.\s]+)?\d+(?:\.\d+)?(?:\s*\([a-z0-9]{1,3}\))?|schedule\s+of\s+(?:prices|requirements)|bill\s+of\s+quantities|bill\s+no\.?\s*\d*)\b[^\n]{0,160})"
)
_SPECIFIC_SCHEDULE_RE = re.compile(
    r"(?im)\b((?:(?:bid\s+)?price\s+schedule\s*(?:no\.?\s*)?(?:[:.\s]+)?\d+[a-z.]*(?:\s*\([a-z0-9]{1,3}\))?(?:\s*[:\-–—]\s*(?:(?!\bschedule\s+(?:no\.?\s*)?\d+\b)[^\n]){2,140})?|schedule\s*(?:no\.?\s*)?(?:[:.\s]+)?\d+(?:\.\d+)?(?:\s*\([a-z0-9]{1,3}\))?(?:\s*[:\-–—\s]\s*(?:(?!\bschedule\s+(?:no\.?\s*)?\d+\b)[^\n]){2,140})?|schedule\s+of\s+(?:prices|requirements)[^\n]{0,120}|bill\s+of\s+quantities(?:\s*[:\-–—]\s*[^\n]{2,120})?|bill\s+no\.?\s*\d+[^\n]{0,120}))"
)
_COLUMN_HEADER_HINT_RE = re.compile(
    r"(?i)\b(?:item\s*no|sl\.?\s*no|s\.?\s*no|description\s+of|quantity|unit\s+rate|unit\s+price|amount\s*\(|total\s+price|remarks)\b"
)


class BOQFallbackItem(BaseModel):
    section: str | None = None
    item_no: str | None = None
    description: str
    unit: str | None = None
    qty: str | None = None
    spec_text: str | None = None


class BOQFallbackPayload(BaseModel):
    items: list[BOQFallbackItem] = Field(default_factory=list)


class BOQColRole(BaseModel):
    col_index: int
    role: str  # item_no | description | unit | qty | rate | currency | amount | spec | remarks | other


class BOQColumnMappingPayload(BaseModel):
    columns: list[BOQColRole] = Field(default_factory=list)
    target_amount_col: int | None = None
    factor_cols: list[int] = Field(default_factory=list)


class BOQVisionRow(BaseModel):
    row_kind: str = "item"  # section | item | total
    cells: list[str] = Field(default_factory=list)


class BOQVisionPagePayload(BaseModel):
    continues_previous: bool = False
    schedule_title: str | None = None
    headers: list[str] = Field(default_factory=list)
    col_numbers: list[str] = Field(default_factory=list)
    rows: list[BOQVisionRow] = Field(default_factory=list)


@dataclass(frozen=True)
class BOQExtractionSummary:
    tender_id: int
    version_no: int
    boq_pages_scanned: int
    schedules_detected: int
    rows_inserted: int
    llm_fallback_pages: int
    total_cost_usd: float


@dataclass
class _ScheduleBuffer:
    title: str
    headers: list[str]
    col_numbers: list[str]
    formula_hint: str | None
    file_id: int
    start_page: int
    end_page: int
    col_map: dict[str, int]
    header_rows: list[list[str]] | None = None
    notes_above: list[str] = field(default_factory=list)
    remarks_below: list[str] = field(default_factory=list)
    x_bands: list[tuple[float, float]] | None = None
    column_roles: dict[str, Any] | None = None
    is_inferred_headers: bool = False
    rows: list[dict[str, Any]] = field(default_factory=list)
    current_section: str | None = None
    last_unit: str | None = None


def _clean_cell(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val)).strip()


def _clean_multiline_cell(val: Any) -> str:
    if val is None:
        return ""
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in str(val).splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _looks_like_unit(text: str) -> bool:
    return _clean_cell(text).lower().strip(" .") in _KNOWN_UNITS


def _parse_qty_str(text: str) -> str | None:
    cleaned = devanagari_to_ascii(_clean_cell(text))
    m = _STRICT_NUM_RE.match(cleaned)
    if not m:
        return None
    try:
        return str(Decimal(m.group(1).replace(",", "")))
    except InvalidOperation:
        return None


def _is_column_number_row(cells: list[str]) -> bool:
    non_empty = [c for c in cells if c]
    if len(non_empty) < 2:
        return False
    if any(_COL_FORMULA_RE.match(c) for c in non_empty):
        return True
    ints: list[int] = []
    for c in non_empty:
        if re.fullmatch(r"\d{1,2}", c):
            ints.append(int(c))
        else:
            break
    return len(ints) >= 3 and ints == list(range(1, len(ints) + 1))


def _is_boilerplate_table(cleaned_rows: list[list[str]]) -> bool:
    """Reject repeated employer letterhead blocks and bidder signature footers."""
    if not cleaned_rows:
        return True
    flat = " | ".join(c for r in cleaned_rows for c in r if c).lower()
    if not flat:
        return True
    if len(cleaned_rows) <= 2 and any(k in flat for k in ("name of bidder", "sign of bidder", "signature of bidder")):
        return True
    has_header = any(len(_HEADER_WORDS_RE.findall(" ".join(r))) >= 2 for r in cleaned_rows[:4])
    if not has_header and ("contract no" in flat or "authority" in flat or "directorate" in flat) and len(cleaned_rows) <= 8:
        non_empty_cells = sum(1 for r in cleaned_rows for c in r if c)
        if non_empty_cells <= len(cleaned_rows) * 2:
            return True
    return False


def _normalize_schedule_title(title: str) -> str:
    """Clean OCR/punctuation quirks like 'Schedule No : .4(a)' -> 'Schedule No. 4(a)'."""
    s = re.sub(r"\s+", " ", title).strip(" .:-")
    s = re.sub(r"(?i)\bSchedule\s+No\s*:\s*\.?\s*(\d+)", r"Schedule No. \1", s)
    return s[:180]


def _extract_best_schedule_title(text: str) -> str | None:
    """Pick the most specific Schedule / Price Schedule title from a multi-line banner or page header."""
    matches = [_normalize_schedule_title(m.group(1)) for m in _SPECIFIC_SCHEDULE_RE.finditer(text)]
    if matches:
        # Prefer a sub-schedule (e.g. Schedule 4.2 or 4(b) over bare Schedule 4), then explicit colon titles
        with_sub = [m for m in matches if re.search(r"\d+(?:\.\d+|\s*\([a-z0-9]+\))", m, re.I)]
        if with_sub:
            return with_sub[-1][:180]
        with_colon = [m for m in matches if ":" in m]
        if with_colon:
            return with_colon[-1][:180]
        informative = [m for m in matches if len(m) > 22]
        if informative:
            return informative[-1][:180]
        return matches[-1][:180]
    m = _SCHEDULE_TITLE_RE.search(text)
    if m:
        val = _normalize_schedule_title(m.group(1))
        if val.lower() not in {"bid price schedule", "price schedule"}:
            return val[:180]
    return None


def _get_visual_page_text(page: fitz.Page) -> str:
    """Extract lines sorted top-to-bottom in visual (rotation-corrected) reading coordinates."""
    d = page.get_text("dict")
    rot_m = page.rotation_matrix
    raw_lines: list[tuple[float, float, str]] = []
    for blk in d.get("blocks", []):
        for ln in blk.get("lines", []):
            txt = "".join(sp.get("text", "") for sp in ln.get("spans", [])).strip()
            if not txt:
                continue
            r = fitz.Rect(ln["bbox"]) * rot_m
            raw_lines.append((r.y0, r.x0, re.sub(r"[ \t]+", " ", txt)))
    if not raw_lines:
        return ""
    raw_lines.sort(key=lambda item: (round(item[0] / 4.0), item[1]))
    grouped: list[str] = []
    cur_bucket: int | None = None
    cur_parts: list[tuple[float, str]] = []
    for y0, x0, txt in raw_lines:
        bkt = int(round(y0 / 4.0))
        if cur_bucket is None or abs(bkt - cur_bucket) <= 1:
            if cur_bucket is None:
                cur_bucket = bkt
            cur_parts.append((x0, txt))
        else:
            cur_parts.sort(key=lambda p: p[0])
            grouped.append(" ".join(p[1] for p in cur_parts))
            cur_bucket = bkt
            cur_parts = [(x0, txt)]
    if cur_parts:
        cur_parts.sort(key=lambda p: p[0])
        grouped.append(" ".join(p[1] for p in cur_parts))
    return "\n".join(grouped)


def _looks_like_preamble_page(page_text: str) -> bool:
    """Return True if page is narrative BOQ/Price Schedule Preamble or Conditions rather than a Price Schedule."""
    low = page_text.lower()
    head_lines = [ln.strip().lower() for ln in page_text.splitlines() if ln.strip()][:12]
    if any(re.match(r"^(?:preamble|provisional sums|a\.\s*general|b\.\s*day\s*work)\b", ln) for ln in head_lines):
        return True
    if "preamble of bill of quantities" in low or "are divided into separate schedules as follows" in low:
        return True
    if "shall be read in conjunction with the instructions" in low and "item" not in low[:400]:
        return True
    return False


def _pop_embedded_title_rows(
    rows_single: list[list[str]],
    rows_multi: list[list[str]],
) -> tuple[str | None, list[list[str]], list[list[str]]]:
    """Strip leading letterhead / Schedule-banner rows inside a PDF table and return any extracted title."""
    extracted_titles: list[str] = []
    idx = 0
    while idx < min(len(rows_single), 4):
        row_s = rows_single[idx]
        row_m = rows_multi[idx] if idx < len(rows_multi) else row_s
        non_empty_s = [c for c in row_s if c]
        non_empty_m = [c for c in row_m if c]
        if not non_empty_s:
            idx += 1
            continue

        # Stitch split lines when a banner is divided across 2 horizontal cells (e.g. 'Sched' | 'ule No. 4.5: ...')
        multiline_stitched = _coalesce_multiline_columns(non_empty_m)
        single_stitched = _stitch_line_fragments(non_empty_s)
        combined = "\n".join(non_empty_m)

        # True table header rows carry real column labels (Item No., Description, Quantity, Unit Rate, Remarks)
        # Note: if a giant single-cell merged banner sits above columns, len(non_empty_s) <= 2 and NO standard column grid exists.
        has_col_grid = len(non_empty_s) >= 3 and bool(_COLUMN_HEADER_HINT_RE.search(" ".join(non_empty_s)))
        is_banner_row = False
        if not has_col_grid:
            if len(non_empty_s) == 1 and (
                _SPECIFIC_SCHEDULE_RE.search(combined)
                or _SCHEDULE_TITLE_RE.search(combined)
                or any(k in single_stitched.lower() for k in ("authority", "directorate", "bid price schedule", "ifb no", "contract no", "project"))
            ):
                is_banner_row = True
            elif len(non_empty_s) == 2 and (
                _SPECIFIC_SCHEDULE_RE.search(multiline_stitched)
                or _SPECIFIC_SCHEDULE_RE.search(single_stitched)
                or "bid price schedule" in single_stitched.lower()
            ) and not _COLUMN_HEADER_HINT_RE.search(single_stitched):
                is_banner_row = True

        if not is_banner_row:
            break

        best = _extract_best_schedule_title(multiline_stitched) or _extract_best_schedule_title(combined)
        if best:
            extracted_titles.append(best)
        idx += 1

    if idx == 0:
        return None, rows_single, rows_multi
    title = _extract_best_schedule_title("\n".join(extracted_titles)) or (extracted_titles[-1] if extracted_titles else None)
    return title, rows_single[idx:], rows_multi[idx:]


def _detect_header_block(cleaned_rows: list[list[str]]) -> tuple[int, list[str], list[str], str | None]:
    """Identify header row count, merged column headers, optional col numbers, and formula hint."""
    if not cleaned_rows:
        return 0, [], [], None

    first_text = " ".join(cleaned_rows[0])
    top2_text = " ".join(" ".join(r) for r in cleaned_rows[:2])
    if len(_HEADER_WORDS_RE.findall(first_text)) < 2 and len(_HEADER_WORDS_RE.findall(top2_text)) < 3:
        return 0, [], [], None

    header_end = 1
    while header_end < min(len(cleaned_rows), 5):
        nxt = cleaned_rows[header_end]
        if _is_column_number_row(nxt):
            break
        nxt_text = " ".join(nxt)
        # Header continuation rows carry sub-headers with empty col 0 or multiple header keywords and no qty numbers
        if (not nxt[0] and _HEADER_WORDS_RE.search(nxt_text)) or (
            len(_HEADER_WORDS_RE.findall(nxt_text)) >= 2 and not any(_parse_qty_str(c) for c in nxt)
        ):
            header_end += 1
        else:
            break

    width = max(len(r) for r in cleaned_rows)
    merged_headers = [""] * width
    for r in cleaned_rows[:header_end]:
        for idx, val in enumerate(r):
            if val:
                merged_headers[idx] = f"{merged_headers[idx]} {val}".strip()

    col_numbers = [""] * width
    formula_hint: str | None = None
    consume = header_end
    if header_end < len(cleaned_rows) and _is_column_number_row(cleaned_rows[header_end]):
        num_row = cleaned_rows[header_end]
        for idx, val in enumerate(num_row):
            if val:
                col_numbers[idx] = val
                if _COL_FORMULA_RE.match(val):
                    formula_hint = val
        consume += 1

    # Align shifted formula/column-number cells (e.g. col k has '7 = ...' while col k+1 has header)
    for idx in range(width - 1):
        if not merged_headers[idx] and col_numbers[idx] and merged_headers[idx + 1] and not col_numbers[idx + 1]:
            col_numbers[idx + 1] = col_numbers[idx]
            col_numbers[idx] = ""

    return consume, merged_headers, col_numbers, formula_hint


def _stitch_line_fragments(parts: list[str]) -> str:
    """Join horizontally split text fragments from the same line without breaking mid-word."""
    out = ""
    for part in parts:
        p = part.strip()
        if not p:
            continue
        if not out:
            out = p
        elif out[-1].isalpha() and out[-1].islower() and p[0].isalpha() and p[0].islower():
            out += p
        else:
            out += " " + p
    return out


def _coalesce_multiline_columns(col_lists: list[list[str]]) -> str:
    """Stitch multiple horizontally split PDF sub-columns line-by-line into one clean string."""
    split_cols = [c.splitlines() if c else [] for c in col_lists]
    max_lines = max((len(lines) for lines in split_cols), default=0)
    if max_lines == 0:
        return ""
    stitched_lines = []
    for li in range(max_lines):
        parts = [lines[li] if li < len(lines) else "" for lines in split_cols]
        line_str = _stitch_line_fragments(parts)
        if line_str:
            stitched_lines.append(line_str)
    return re.sub(r"\s+", " ", " ".join(stitched_lines)).strip()


def _coalesce_and_strip_columns(
    headers: list[str],
    col_numbers: list[str],
    multiline_data_rows: list[list[str]],
) -> tuple[list[str], list[str], list[list[str]]]:
    """Coalesce merged-span sub-columns (preserving split words) and strip empty spacer columns."""
    width = max([len(headers), len(col_numbers), *(len(r) for r in multiline_data_rows)] or [0])
    if width == 0:
        return [], [], []

    h = [_clean_cell(x) for x in headers] + [""] * (width - len(headers))
    cn = [_clean_cell(x) for x in col_numbers] + [""] * (width - len(col_numbers))
    rows = [list(r) + [""] * (width - len(r)) for r in multiline_data_rows]

    has_any_header = any(h)
    if has_any_header:
        # Group consecutive columns belonging to one merged header span:
        # e.g. h=['ITEM', 'DESCRIPTION', '', '', 'ESTIMATED UNIT', ...] and cn=['1', '', '', '2', '3', ...]
        span_groups: list[list[int]] = []
        current_group: list[int] = []
        for c in range(width):
            if h[c]:
                if current_group:
                    span_groups.append(current_group)
                current_group = [c]
            else:
                if current_group:
                    # Only start a new independent group if BOTH headerless sub-col has its own col_number
                    # AND the current_group already has a col_number!
                    group_has_cn = any(cn[g] for g in current_group)
                    if cn[c] and group_has_cn:
                        span_groups.append(current_group)
                        current_group = [c]
                    else:
                        current_group.append(c)
                else:
                    current_group = [c]
        if current_group:
            span_groups.append(current_group)

        merged_h: list[str] = []
        merged_cn: list[str] = []
        merged_rows: list[list[str]] = [[] for _ in rows]

        for grp in span_groups:
            gh = next((h[g] for g in grp if h[g]), "")
            gcn = next((cn[g] for g in grp if cn[g]), "")
            # Drop completely empty headerless & data-less groups
            if not gh and not gcn and all(not rows[ri][g] for ri in range(len(rows)) for g in grp):
                continue
            merged_h.append(gh)
            merged_cn.append(gcn)
            for ri, r in enumerate(rows):
                merged_rows[ri].append(_coalesce_multiline_columns([r[g] for g in grp]))
        return merged_h, merged_cn, merged_rows

    # Headerless continuation rows: flatten multiline and drop empty columns
    keep_cols = [c for c in range(width) if any(r[c] for r in rows)]
    clean_rows = [[_clean_cell(r[c]) for c in keep_cols] for r in rows]
    return [], [], clean_rows


def _detect_columns(headers: list[str]) -> dict[str, int]:
    """Best-effort semantic mapping for searching/editing, without dropping any original columns."""
    low = [h.lower() for h in headers]
    mapping: dict[str, int] = {}
    for idx, cell in enumerate(low):
        if any(k in cell for k in ("item no", "s.no", "s. no", "s.n", "sn", "sl")) and "item_no" not in mapping:
            mapping["item_no"] = idx
        elif cell == "item" and "item_no" not in mapping:
            mapping["item_no"] = idx
        elif any(k in cell for k in ("description", "particular", "work", "goods", "item name")) and "description" not in mapping:
            mapping["description"] = idx
        elif "unit" in cell and "rate" not in cell and "unit" not in mapping:
            mapping["unit"] = idx
        elif any(k in cell for k in ("qty", "quantity", "nos. of trainee")) and "qty" not in mapping:
            mapping["qty"] = idx
        elif any(k in cell for k in ("spec", "delivery")) and "spec_text" not in mapping:
            mapping["spec_text"] = idx
    return mapping


def _detect_page_schedule_title(page_text: str) -> str | None:
    if _looks_like_preamble_page(page_text):
        return None
    lines = [ln.strip() for ln in page_text.splitlines() if ln.strip()][:24]
    banner_lines: list[str] = []
    for ln in lines:
        # Stop scanning once we reach table column headers or Note/Remark lines
        # so cross-references like "Note: Include in Schedule 1 or 2" never overwrite the banner title.
        if re.search(r"(?i)^(?:s\.?\s*n\.?|sl\.?\s*no\.?|item\s*no\.?|notes?|remarks?)\b", ln) or (
            re.search(r"(?i)\bdescription\b", ln) and re.search(r"(?i)\b(?:unit|qty|quantity|rate|amount|currency)\b", ln)
        ):
            break
        banner_lines.append(ln)
    head = "\n".join(banner_lines or lines[:8])
    title = _extract_best_schedule_title(head)
    if title and not re.search(r"\([a-z0-9]{1,3}\)\s*[:\-]", title, re.I):
        # Capture next-line sub-schedule subtitle such as '(b):Training Charges...' or '(c):Training Charges...'
        sub_m = re.search(r"(?im)^\s*(\([a-z0-9]{1,3}\)\s*[:\-]\s*[^\n]{3,110})", head)
        if sub_m:
            sub_txt = re.sub(r"\s+", " ", sub_m.group(1)).strip()
            title = f"{title} {sub_txt}"[:180]
    return title


def _filter_outer_tables(tables: list[Any]) -> list[Any]:
    """Drop smaller nested PyMuPDF tables enclosed inside another table's bbox on the same page."""
    if len(tables) <= 1:
        return tables
    kept: list[Any] = []
    for idx, t in enumerate(tables):
        x0, y0, x1, y1 = t.bbox
        area = max(1.0, (x1 - x0) * (y1 - y0))
        enclosed = False
        for jdx, outer in enumerate(tables):
            if idx == jdx:
                continue
            ox0, oy0, ox1, oy1 = outer.bbox
            o_area = max(1.0, (ox1 - ox0) * (oy1 - oy0))
            if o_area <= area * 1.15:
                continue
            ix0, iy0 = max(x0, ox0), max(y0, oy0)
            ix1, iy1 = min(x1, ox1), min(y1, oy1)
            if ix1 > ix0 and iy1 > iy0:
                overlap = (ix1 - ix0) * (iy1 - iy0)
                if overlap / area >= 0.85:
                    enclosed = True
                    break
        if not enclosed:
            kept.append(t)
    return kept


def _extract_merged_header_grid(
    raw_rows: list[list[Any]],
    header_orig_indices: list[int],
    kept_raw_groups: list[list[int]],
) -> list[list[str]] | None:
    """Build preserved multi-tier header rows (expanding horizontal None spans cleanly) when header_end >= 2."""
    if len(header_orig_indices) < 2 or not kept_raw_groups:
        return None
    grid: list[list[str]] = []
    for ri in header_orig_indices:
        raw_r = raw_rows[ri]
        # Forward-fill horizontal None cells only on non-empty spanned cells in the header row
        filled_raw: list[str] = []
        last_val = ""
        has_started = False
        for val in raw_r:
            if val is None:
                filled_raw.append(last_val if has_started else "")
            else:
                s = _clean_cell(val)
                filled_raw.append(s)
                if s:
                    last_val = s
                    has_started = True
                else:
                    last_val = ""
                    has_started = False
        row_out: list[str] = []
        for grp in kept_raw_groups:
            vals = [filled_raw[g] for g in grp if g < len(filled_raw) and filled_raw[g]]
            # Deduplicate repeated fill tokens inside the same coalesced group
            dedup: list[str] = []
            for v in vals:
                if v not in dedup:
                    dedup.append(v)
            row_out.append(" ".join(dedup).strip())
        grid.append(row_out)

    # Only keep multi-tier grid if at least 2 distinct rows have meaningful labels
    if sum(1 for r in grid if any(r)) >= 2:
        return grid
    return None


def _extract_page_notes_and_remarks(page_text: str) -> tuple[list[str], list[str]]:
    """Extract numbered schedule instructions above the table and trailing Remarks/Note paragraphs below."""
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in page_text.splitlines()]
    non_empty = [ln for ln in lines if ln]

    notes_above: list[str] = []
    remarks_below: list[str] = []
    cur_note: list[str] = []
    cur_rem: list[str] = []
    in_table = False
    after_footer = False

    for ln in non_empty:
        low = ln.lower()
        if re.match(r"^(?:s\.?\s*no\.?|sl\.?\s*no\.?|item\s*no\.?|s\.?\s*n\.?)\b", low) or _is_column_number_row([ln]):
            if cur_note:
                notes_above.append(" ".join(cur_note))
                cur_note = []
            in_table = True
            continue
        if re.match(r"^(?:name\s+of\s+bidder|sign(?:ature)?\s+of\s+bidder)\b", low):
            if cur_rem:
                remarks_below.append(" ".join(cur_rem))
                cur_rem = []
            continue

        if not in_table:
            if re.match(r"^(?:\d+\.\s+(?:if|all|the|s\.?\s*no)|notes?\s*[:\-])", low):
                if cur_note:
                    notes_above.append(" ".join(cur_note))
                cur_note = [ln]
            elif re.match(r"^remarks?\s*[:\-]", low):
                remarks_below.append(ln)
            elif cur_note:
                if re.match(r"^(?:price\s+schedule|schedule\s+(?:no\.?)?\s*\d+|bill\s+of\s+quantities|contract\s+no)", low):
                    notes_above.append(" ".join(cur_note))
                    cur_note = []
                else:
                    cur_note.append(ln)
        else:
            if re.match(r"^(?:remarks?|notes?)\s*[:\-]", low):
                if cur_rem:
                    remarks_below.append(" ".join(cur_rem))
                cur_rem = [ln]
            elif cur_rem:
                if len(ln) <= 10 and ln.replace(".", "").isdigit():
                    continue
                cur_rem.append(ln)

    if cur_note:
        notes_above.append(" ".join(cur_note))
    if cur_rem:
        remarks_below.append(" ".join(cur_rem))
    return notes_above[:5], remarks_below[:5]


def _classify_and_build_rows(
    sched: _ScheduleBuffer,
    data_rows: list[list[str]],
    *,
    file_id: int,
    page_no: int,
) -> None:
    col_map = sched.col_map
    desc_idx = col_map.get("description")
    item_idx = col_map.get("item_no", 0)
    unit_idx = col_map.get("unit")
    qty_idx = col_map.get("qty")
    spec_idx = col_map.get("spec_text")

    if desc_idx is None:
        desc_idx = 1 if len(sched.headers) >= 2 else 0

    seen_total = any(r["row_kind"] == "total" for r in sched.rows)
    for cells in data_rows:
        if not any(cells):
            continue
        if _is_column_number_row(cells):
            continue

        joined_low = " ".join(c.lower() for c in cells if c)
        if joined_low.startswith(("remarks:", "note:", "name of bidder", "sign of bidder")):
            continue

        item_no = cells[item_idx] if item_idx < len(cells) else ""
        desc = cells[desc_idx] if desc_idx < len(cells) else ""
        if not desc and desc_idx + 1 < len(cells) and cells[desc_idx + 1]:
            desc = cells[desc_idx + 1]

        if not desc and not item_no:
            continue

        if seen_total and not any(_parse_qty_str(c) for c in cells):
            continue

        item_has_index = bool(re.match(r"^(?:\d{1,2}|\([a-z0-9]+\)|[ivx]+\.?)$", item_no.strip().lower()))
        is_sched_ref_item = item_has_index and ("schedule" in joined_low or "bill no" in joined_low)
        if not is_sched_ref_item and any(c.lower().startswith(("total", "sub-total", "grand total")) for c in cells[:3] if c):
            seen_total = True
            sched.rows.append(
                {
                    "row_kind": "total",
                    "section": sched.current_section,
                    "item_no": item_no or None,
                    "description": desc or item_no,
                    "unit": None,
                    "qty": None,
                    "spec_text": None,
                    "cells": cells,
                    "file_id": file_id,
                    "page_no": page_no,
                }
            )
            continue

        unit = cells[unit_idx] if unit_idx is not None and unit_idx < len(cells) else ""
        qty_raw = cells[qty_idx] if qty_idx is not None and qty_idx < len(cells) else ""
        spec = cells[spec_idx] if spec_idx is not None and spec_idx < len(cells) else ""

        if unit_idx is None and qty_idx is None:
            for c_idx in range(len(cells)):
                if c_idx in (item_idx, desc_idx):
                    continue
                if not unit and _looks_like_unit(cells[c_idx]):
                    unit = cells[c_idx]
                elif not qty_raw and _parse_qty_str(cells[c_idx]) is not None:
                    qty_raw = cells[c_idx]

        qty_norm = _parse_qty_str(qty_raw)
        if unit and _looks_like_unit(unit):
            sched.last_unit = unit

        other_non_empty = [
            c for idx, c in enumerate(cells)
            if idx not in (item_idx, desc_idx) and c
        ]
        if len(sched.headers) >= 4 and not other_non_empty and len(item_no) <= 8:
            sec_label = f"{item_no} {desc}".strip() if item_no else desc
            sched.current_section = sec_label
            sched.rows.append(
                {
                    "row_kind": "section",
                    "section": sec_label,
                    "item_no": item_no or None,
                    "description": desc or item_no,
                    "unit": None,
                    "qty": None,
                    "spec_text": None,
                    "cells": cells,
                    "file_id": file_id,
                    "page_no": page_no,
                }
            )
            continue

        if not unit and qty_norm is not None and sched.last_unit and re.match(r"^[a-z]\.?$", item_no.lower()):
            unit = sched.last_unit

        sched.rows.append(
            {
                "row_kind": "item",
                "section": sched.current_section,
                "item_no": item_no or None,
                "description": desc or item_no,
                "unit": unit or None,
                "qty": qty_norm,
                "spec_text": spec or None,
                "cells": cells,
                "file_id": file_id,
                "page_no": page_no,
            }
        )


def _pad_or_trim(cells: list[str], target_len: int) -> list[str]:
    if len(cells) < target_len:
        return cells + [""] * (target_len - len(cells))
    if len(cells) > target_len:
        return cells[:target_len]
    return cells


def _align_continuation_rows(
    raw_multiline_rows: list[list[str]],
    target_headers: list[str],
    *,
    raw_header_groups: list[list[int]] | None = None,
    raw_header_width: int | None = None,
) -> list[list[str]]:
    """Align headerless continuation table rows (handles both same-grid splits and empty spacers)."""
    if not raw_multiline_rows:
        return []
    width = max(len(r) for r in raw_multiline_rows)
    padded_raw = [list(r) + [""] * (width - len(r)) for r in raw_multiline_rows]

    # Case 1: Continuation table shares the EXACT same raw PyMuPDF column count as the header table
    if raw_header_groups and raw_header_width == width:
        out = []
        for r in padded_raw:
            row_cells = [_coalesce_multiline_columns([r[g] for g in grp]) for grp in raw_header_groups]
            out.append(_pad_or_trim(row_cells, len(target_headers)))
        return out

    # Case 2: Different raw column count (e.g. split header vs body table) -> strip empty spacer columns
    _, _, flat_rows = _coalesce_and_strip_columns([], [], padded_raw)
    if flat_rows and len(flat_rows[0]) > len(target_headers):
        # Detect unit column anchor so split Description sub-columns stitch cleanly before Unit -> Qty
        num_cols = len(flat_rows[0])
        unit_col = next(
            (ci for ci in range(2, num_cols) if sum(1 for r in flat_rows if _looks_like_unit(r[ci])) >= 2),
            None,
        )
        if unit_col is not None and unit_col > 2:
            target_unit_idx = next(
                (i for i, h in enumerate(target_headers) if "unit" in h.lower() and "rate" not in h.lower()),
                2,
            )
            if target_unit_idx == 2:
                # Find the actual quantity column anchor after unit_col (skips stray spacer columns)
                qty_col = next(
                    (
                        ci
                        for ci in range(unit_col + 1, num_cols)
                        if sum(1 for r in flat_rows if _parse_qty_str(r[ci]) is not None) >= 2
                    ),
                    unit_col + 1,
                )
                stitched_rows = []
                for r in flat_rows:
                    desc_parts = [r[k] for k in range(1, unit_col) if r[k]]
                    desc = _stitch_line_fragments(desc_parts) if desc_parts else ""
                    unit_val = r[unit_col]
                    tail = r[qty_col:]
                    stitched_rows.append(_pad_or_trim([r[0], desc, unit_val, *tail], len(target_headers)))
                return stitched_rows

    return [_pad_or_trim(r, len(target_headers)) for r in flat_rows]


def _schedule_identity(title: str) -> tuple[str | None, str | None, bool]:
    """Normalize a schedule title to (major_num, sub_suffix, has_descriptive_subtitle)."""
    low = re.sub(r"\s+", " ", (title or "").lower()).strip()
    has_subtitle = ":" in low or len(low) > 22
    # Convert major/sub numbers consistently across both '(4)(a)' and '4.a'
    m = re.search(r"\b(?:schedule(?:\s+no\.?)?|bill(?:\s+no\.?)?)\s*(\d+)(?:\s*([.\-])\s*([a-z0-9]+)|\s*\(([a-z0-9]{1,3})\)|([a-z]))?(?=$|\W)", low)
    if not m:
        return None, None, has_subtitle
    major = m.group(1)
    sub = (m.group(3) or m.group(4) or m.group(5) or "").strip() or None
    return major, sub, has_subtitle


def _is_same_schedule_title(active_title: str, candidate_title: str) -> bool:
    """Return True if candidate_title is the same schedule or an abbreviated running header (e.g. 'SCHEDULE 1')."""
    if active_title == candidate_title:
        return True
    if candidate_title.startswith("BOQ Schedule (p."):
        return False
    a_maj, a_sub, _ = _schedule_identity(active_title)
    c_maj, c_sub, c_has_sub = _schedule_identity(candidate_title)
    if a_maj is None or c_maj is None or a_maj != c_maj:
        return False
    if a_sub == c_sub:
        return True
    # Bare abbreviated running header like "SCHEDULE 4" continues "Price Schedule No. 4A: ..."
    if c_sub is None and not c_has_sub:
        return True
    return False


def _compute_x_bands(
    tab: Any,
    kept_raw_groups: list[list[int]],
    *,
    header_row_idx: int,
) -> list[tuple[float, float]] | None:
    """Compute contiguous (x0, x1) column bands from a PyMuPDF table's header/data cell boxes."""
    tab_rows = getattr(tab, "rows", None)
    if not tab_rows or not kept_raw_groups:
        return None

    spans: list[tuple[float, float]] = []
    # Prefer the lowest header row (most split) plus data rows to recover individual sub-column boxes
    sample_indices = [header_row_idx, *range(header_row_idx + 1, min(len(tab_rows), header_row_idx + 6))]
    for grp in kept_raw_groups:
        x0s: list[float] = []
        x1s: list[float] = []
        for ri in sample_indices:
            if ri < 0 or ri >= len(tab_rows):
                continue
            cells = tab_rows[ri].cells
            grp_boxes = [cells[g] for g in grp if g < len(cells) and cells[g] is not None]
            if grp_boxes:
                x0s.append(min(b[0] for b in grp_boxes))
                x1s.append(max(b[2] for b in grp_boxes))
        if not x0s:
            return None
        # Median bounds resist merged-row outliers cleanly
        x0s.sort()
        x1s.sort()
        spans.append((x0s[len(x0s) // 2], x1s[len(x1s) // 2]))

    bands: list[tuple[float, float]] = []
    for idx, (_cx0, _cx1) in enumerate(spans):
        left = -1e9 if idx == 0 else (spans[idx - 1][1] + spans[idx][0]) / 2.0
        right = 1e9 if idx == len(spans) - 1 else (spans[idx][1] + spans[idx + 1][0]) / 2.0
        bands.append((left, right))
    return bands


def _project_table_words_by_x_bands(
    page: fitz.Page,
    tab: Any,
    x_bands: list[tuple[float, float]],
    *,
    skip_top_rows: int = 0,
) -> list[list[str]]:
    """Slice a headerless continuation PyMuPDF table into active column X-bands using word coordinates."""
    tab_rows = getattr(tab, "rows", None)
    if not tab_rows or not x_bands:
        return []
    target_rows = tab_rows[skip_top_rows:]
    if not target_rows:
        return []

    if page.rotation:
        clip_rect = fitz.Rect(tab.bbox) * page.derotation_matrix
        raw_words = page.get_text("words", clip=clip_rect) or []
        rot_m = page.rotation_matrix
        words: list[tuple[Any, ...]] = []
        for w in raw_words:
            wr = fitz.Rect(w[:4]) * rot_m
            words.append((wr.x0, wr.y0, wr.x1, wr.y1, w[4], *w[5:]))
    else:
        words = page.get_text("words", clip=tab.bbox) or []
    if not words:
        return []

    out_rows: list[list[str]] = []
    consumed_words: set[int] = set()
    prev_y_span: tuple[float, float] | None = None

    for r_obj in target_rows:
        ry0, _, ry1 = r_obj.bbox[1], r_obj.bbox[2], r_obj.bbox[3]
        if prev_y_span is not None:
            overlap = min(ry1, prev_y_span[1]) - max(ry0, prev_y_span[0])
            min_h = max(1.0, min(ry1 - ry0, prev_y_span[1] - prev_y_span[0]))
            if overlap / min_h >= 0.75:
                continue

        row_word_entries = [
            (wi, w) for wi, w in enumerate(words)
            if wi not in consumed_words and (ry0 - 1.5) <= ((w[1] + w[3]) / 2.0) <= (ry1 + 1.5)
        ]
        if not row_word_entries:
            continue

        col_buckets: list[list[tuple[float, float, str]]] = [[] for _ in x_bands]
        for wi, w in row_word_entries:
            consumed_words.add(wi)
            wx_mid = (w[0] + w[2]) / 2.0
            placed = False
            for ci, (bx0, bx1) in enumerate(x_bands):
                if bx0 <= wx_mid < bx1:
                    col_buckets[ci].append((w[1], w[0], w[4]))
                    placed = True
                    break
            if not placed:
                col_buckets[-1].append((w[1], w[0], w[4]))

        row_cells: list[str] = []
        for bucket in col_buckets:
            if not bucket:
                row_cells.append("")
                continue
            bucket.sort(key=lambda item: (round(item[0] / 4.0), item[1]))
            row_cells.append(re.sub(r"\s+", " ", " ".join(item[2] for item in bucket)).strip())
        if any(row_cells):
            out_rows.append(row_cells)
            prev_y_span = (ry0, ry1)
    return out_rows


def _map_schedule_column_roles_llm(
    conn: sqlite3.Connection,
    settings: Settings,
    openai_client: Any,
    *,
    tender_id: int,
    sched: _ScheduleBuffer,
    sched_idx: int,
    cache: dict[tuple[Any, ...], dict[str, Any]],
) -> float:
    """Ask LLM once per unique header schema to map column semantic roles & formula factors."""
    if not sched.headers or sched.is_inferred_headers or sched.headers == ["S.N.", "Description", "Note / Instruction"]:
        return 0.0
    sig = (tuple(sched.headers), tuple(sched.col_numbers), sched.formula_hint)
    if sig in cache:
        sched.column_roles = cache[sig]
        return 0.0

    from tender_app.extractor import _strict_json_schema

    sample_rows = [r["cells"] for r in sched.rows if r["row_kind"] == "item"][:3]
    indexed_headers = [{"col_index": i, "header": h, "col_num": sched.col_numbers[i] if i < len(sched.col_numbers) else ""} for i, h in enumerate(sched.headers)]
    schema = _strict_json_schema(BOQColumnMappingPayload.model_json_schema())
    try:
        ensure_within_budget(conn, monthly_cap_usd=settings.openai_monthly_cap_usd, projected_cost_usd=0.01)
        content, in_tok, out_tok, c_tok = call_structured_json(
            openai_client,
            model=settings.openai_model_fast,
            schema_name="boq_column_roles",
            json_schema=schema,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Classify each BOQ table column into a role: item_no, description, unit, qty, rate, "
                        "currency, amount, spec, remarks, or other. Also identify target_amount_col (the line total "
                        "price/amount column) and factor_cols (ALL numeric columns multiplied to compute line amount, "
                        "e.g. [qty_col, rate_col], even when Unit Rate cells are blank in unpriced templates; "
                        "never return only 1 column in factor_cols)."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "schedule_title": sched.title,
                            "formula_hint": sched.formula_hint,
                            "columns": indexed_headers,
                            "sample_rows": sample_rows,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
        )
        cost = record_api_usage(
            conn,
            tender_id=tender_id,
            model=settings.openai_model_fast,
            purpose=f"boq_schema_map_{sched_idx}",
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=c_tok,
        )
        parsed = BOQColumnMappingPayload.model_validate_json(content)
        width = len(sched.headers)
        role_map = {
            c.col_index: c.role
            for c in parsed.columns
            if 0 <= c.col_index < width
        }
        target_col = parsed.target_amount_col if parsed.target_amount_col is not None and 0 <= parsed.target_amount_col < width else None
        factors = [fi for fi in parsed.factor_cols if 0 <= fi < width and fi != target_col and role_map.get(fi) not in {"currency", "remarks", "description", "item_no", "unit"}]
        if target_col is not None and len(factors) < 2:
            # Reconstruct [qty, rate] from mapped column roles when LLM omitted blank Unit Rate from factor_cols
            qty_cols = [idx for idx, role in sorted(role_map.items()) if role == "qty" and idx != target_col]
            rate_cols = [idx for idx, role in sorted(role_map.items()) if role == "rate" and idx != target_col]
            if len(qty_cols) == 1 and len(rate_cols) == 1:
                factors = [qty_cols[0], rate_cols[0]]
            else:
                factors = []
        result = {
            "columns": role_map,
            "target_amount_col": target_col,
            "factor_cols": factors if (target_col is not None and len(factors) >= 2) else [],
        }
        cache[sig] = result
        sched.column_roles = result

        # Update summary row fields if LLM resolved item_no / description / unit / qty cleanly
        rev = {role: idx for idx, role in role_map.items()}
        for item in sched.rows:
            if item["row_kind"] != "item":
                continue
            cells = item["cells"]
            if "item_no" in rev and rev["item_no"] < len(cells) and cells[rev["item_no"]]:
                item["item_no"] = cells[rev["item_no"]]
            if "description" in rev and rev["description"] < len(cells) and cells[rev["description"]]:
                item["description"] = cells[rev["description"]]
            if "unit" in rev and rev["unit"] < len(cells) and cells[rev["unit"]]:
                item["unit"] = cells[rev["unit"]]
            if "qty" in rev and rev["qty"] < len(cells):
                qn = _parse_qty_str(cells[rev["qty"]])
                if qn is not None:
                    item["qty"] = qn
        return cost
    except Exception:
        return 0.0


def _extract_boq_page_via_vision(
    conn: sqlite3.Connection,
    settings: Settings,
    openai_client: Any,
    *,
    tender_id: int,
    file_id: int,
    page_no: int,
    page: fitz.Page,
    active_sched: _ScheduleBuffer | None,
) -> tuple[BOQVisionPagePayload | None, float]:
    """Render one flagged BOQ PDF page to PNG and extract its table via Vision Structured Outputs."""
    from tender_app.extractor import _strict_json_schema

    ensure_within_budget(conn, monthly_cap_usd=settings.openai_monthly_cap_usd, projected_cost_usd=0.02)
    pix = page.get_pixmap(dpi=150)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        pix.save(str(tmp_path))
        b64 = base64.b64encode(tmp_path.read_bytes()).decode("ascii")
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    active_ctx = ""
    if active_sched is not None and not active_sched.is_inferred_headers:
        active_ctx = (
            f"Active previous schedule: '{active_sched.title}' with exact columns: {json.dumps(active_sched.headers)}. "
            "If this page continues that schedule, set continues_previous=true and align every row's cells to those exact columns. "
        )

    schema = _strict_json_schema(BOQVisionPagePayload.model_json_schema())
    content, in_tok, out_tok, c_tok = call_structured_json(
        openai_client,
        model=settings.openai_vision_model,
        schema_name="boq_vision_page",
        json_schema=schema,
        max_tokens=2048,
        messages=[
            {
                "role": "system",
                "content": (
                    "Extract the Bill of Quantities / Price Schedule table visible on this tender page as structured JSON. "
                    + active_ctx
                    + "For a new schedule table, set continues_previous=false and output exact column headers, "
                    "schedule_title, and all rows preserving row_kind ('section', 'item', 'total'). "
                    "Do NOT invent rows or prices; return empty strings for blank columns. "
                    "If the page has only bidder signature blocks or no BOQ table items, return rows=[]."
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Extract BOQ table from page {page_no}."},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}", "detail": "high"}},
                ],
            },
        ],
    )
    cost = record_api_usage(
        conn,
        tender_id=tender_id,
        model=settings.openai_vision_model,
        purpose=f"boq_vision_p{page_no}",
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_tokens=c_tok,
        image_pages=1,
    )
    payload = BOQVisionPagePayload.model_validate_json(content)
    return payload, cost


def extract_boq_for_tender(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
    openai_client: Any = None,
) -> BOQExtractionSummary:
    """Extract BOQ schedules and dynamic-column rows from BOQ-classified PDF/XLSX files."""
    t_row = conn.execute("SELECT current_version FROM tenders WHERE id = ?", (tender_id,)).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")
    target_ver = version_no or int(t_row["current_version"])

    boq_pages = conn.execute(
        """
        SELECT p.id, p.file_id, p.page_no, p.source_type, p.text_content,
               tf.stored_path, tf.original_filename, LOWER(tf.role) AS file_role
        FROM pages p
        JOIN tender_files tf ON tf.id = p.file_id
        WHERE p.tender_id = ? AND tf.version_no <= ? AND p.section_code = 'BOQ'
        ORDER BY p.file_id ASC, p.page_no ASC
        """,
        (tender_id, target_ver),
    ).fetchall()

    # If a dedicated BOQ file (role='boq') was uploaded, scope BOQ extraction to it (+ corrigenda)
    # so Technical Specifications / Works Requirement volumes never pollute the BOQ workbook.
    roles_present = {str(r["file_role"] or "primary") for r in boq_pages}
    if "boq" in roles_present:
        boq_pages = [r for r in boq_pages if str(r["file_role"] or "") in {"boq", "corrigendum"}]
    elif "primary" in roles_present:
        boq_pages = [r for r in boq_pages if str(r["file_role"] or "") in {"primary", "corrigendum"}]

    # Carry human "OK" ticks for unchanged rows across corrigenda and same-version reprocesses.
    def _row_fingerprint(title: str, item: dict[str, Any]) -> tuple[str, ...]:
        def norm(value: Any) -> str:
            return re.sub(r"\s+", " ", str(value or "")).strip().lower()

        return (
            norm(title),
            norm(item.get("row_kind") or "item"),
            norm(item.get("item_no")),
            norm(item.get("description")),
            norm(item.get("qty")),
            norm(item.get("unit")),
            tuple(norm(c) for c in (item.get("cells") or [])),
        )

    # Previous-version ticks apply only where the current version has no explicit vote for that row.
    snapshot_rows = conn.execute(
        """
        SELECT s.title AS schedule_title, b.*
        FROM boq_items b
        LEFT JOIN boq_schedules s ON s.id = b.schedule_id
        WHERE b.tender_id = ? AND b.version_no IN (?, ?)
        ORDER BY b.version_no ASC, b.id ASC
        """,
        (tender_id, target_ver - 1, target_ver),
    ).fetchall()
    reviewed_fingerprints: set[tuple[str, ...]] = set()
    for rr in snapshot_rows:
        rd = dict(rr)
        try:
            rd["cells"] = json.loads(rd.get("cells_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            rd["cells"] = []
        fp = _row_fingerprint(str(rd.get("schedule_title") or ""), rd)
        if int(rd.get("reviewed") or 0):
            reviewed_fingerprints.add(fp)
        else:
            reviewed_fingerprints.discard(fp)

    conn.execute("DELETE FROM boq_items WHERE tender_id = ? AND version_no = ?", (tender_id, target_ver))
    conn.execute("DELETE FROM boq_schedules WHERE tender_id = ? AND version_no = ?", (tender_id, target_ver))

    schedules: list[_ScheduleBuffer] = []
    llm_fallback_pages = 0
    total_cost = 0.0

    by_file: dict[int, list[sqlite3.Row]] = {}
    for r in boq_pages:
        by_file.setdefault(int(r["file_id"]), []).append(r)

    for file_id, f_pages in by_file.items():
        stored_path = Path(f_pages[0]["stored_path"])
        ext = stored_path.suffix.lower()
        active_sched: _ScheduleBuffer | None = None
        active_raw_groups: list[list[int]] | None = None
        active_raw_width: int | None = None

        if ext == ".xlsx":
            for p_row in f_pages:
                page_no = int(p_row["page_no"])
                lines = str(p_row["text_content"]).splitlines()
                sheet_title = lines[0].replace("Sheet:", "").strip() if lines and lines[0].startswith("Sheet:") else f"BOQ Sheet {page_no}"
                raw_rows = [[c.strip() for c in ln.split("|")] for ln in lines[1:]]
                cleaned = [[_clean_cell(c) for c in r] for r in raw_rows if any(r)]
                if not cleaned:
                    continue
                consume, headers, col_nums, formula_hint = _detect_header_block(cleaned)
                if not headers:
                    headers = [f"Col {i+1}" for i in range(len(cleaned[0]))]
                    col_nums = [""] * len(headers)
                headers, col_nums, data_rows = _coalesce_and_strip_columns(headers, col_nums, cleaned[consume:])
                active_sched = _ScheduleBuffer(
                    title=sheet_title,
                    headers=headers,
                    col_numbers=col_nums,
                    formula_hint=formula_hint,
                    file_id=file_id,
                    start_page=page_no,
                    end_page=page_no,
                    col_map=_detect_columns(headers),
                )
                _classify_and_build_rows(active_sched, data_rows, file_id=file_id, page_no=page_no)
                if active_sched.rows:
                    schedules.append(active_sched)

        elif ext == ".pdf":
            with fitz.open(str(stored_path)) as doc:
                vision_pages_used = 0
                max_vision_pages = 5
                for p_row in f_pages:
                    page_no = int(p_row["page_no"])
                    page_obj = doc[page_no - 1]
                    raw_txt = str(p_row["text_content"])
                    visual_txt = _get_visual_page_text(page_obj) or raw_txt
                    txt = visual_txt
                    is_cover_ref = "refer to volume" in txt.lower() and len(txt.strip()) < 400
                    if is_cover_ref:
                        continue

                    page_title = _detect_page_schedule_title(visual_txt) or _detect_page_schedule_title(raw_txt)
                    if page_title and active_sched is not None and not _is_same_schedule_title(active_sched.title, page_title):
                        active_sched = None
                        active_raw_groups = None

                    page_notes, page_remarks = _extract_page_notes_and_remarks(visual_txt)
                    found_tables_on_page = 0
                    page_low_confidence = False
                    fallback_scheds_created_here: list[_ScheduleBuffer] = []

                    if p_row["source_type"] == "text_layer":
                        tabs = page_obj.find_tables()
                        outer_tables = _filter_outer_tables(list(tabs.tables))
                        for tab in outer_tables:
                            raw_rows = tab.extract()
                            non_empty_orig_indices = [ri for ri, r in enumerate(raw_rows) if any(_clean_cell(c) for c in r)]
                            cleaned_single = [[_clean_cell(c) for c in raw_rows[ri]] for ri in non_empty_orig_indices]
                            cleaned_multi = [[_clean_multiline_cell(c) for c in raw_rows[ri]] for ri in non_empty_orig_indices]

                            if _is_boilerplate_table(cleaned_single):
                                continue

                            embedded_title, body_single, body_multi = _pop_embedded_title_rows(cleaned_single, cleaned_multi)
                            popped_cnt = len(cleaned_single) - len(body_single)
                            if embedded_title:
                                page_title = embedded_title
                                if active_sched is not None and not _is_same_schedule_title(active_sched.title, embedded_title):
                                    active_sched = None
                                    active_raw_groups = None

                            if not body_single:
                                continue

                            consume, headers, col_nums, formula_hint = _detect_header_block(body_single)
                            if consume > 0:
                                width_h = max(len(headers), len(col_nums))
                                if width_h >= 12:
                                    page_low_confidence = True
                                raw_groups: list[list[int]] = []
                                cur_grp: list[int] = []
                                h_pad = headers + [""] * (width_h - len(headers))
                                cn_pad = col_nums + [""] * (width_h - len(col_nums))
                                for ci in range(width_h):
                                    if h_pad[ci]:
                                        if cur_grp:
                                            raw_groups.append(cur_grp)
                                        cur_grp = [ci]
                                    elif cur_grp:
                                        if cn_pad[ci] and any(cn_pad[g] for g in cur_grp):
                                            raw_groups.append(cur_grp)
                                            cur_grp = [ci]
                                        else:
                                            cur_grp.append(ci)
                                    else:
                                        cur_grp = [ci]
                                if cur_grp:
                                    raw_groups.append(cur_grp)

                                data_multi = body_multi[consume:]
                                kept_raw_groups = [
                                    grp for grp in raw_groups
                                    if any(h_pad[g] or cn_pad[g] or any(g < len(r) and r[g] for r in data_multi) for g in grp)
                                ]
                                headers, col_nums, data_rows = _coalesce_and_strip_columns(
                                    headers, col_nums, data_multi
                                )
                                header_end = consume - (1 if any(str(c).strip() for c in col_nums) else 0)
                                header_orig_indices = [
                                    non_empty_orig_indices[popped_cnt + hi]
                                    for hi in range(max(1, header_end))
                                    if (popped_cnt + hi) < len(non_empty_orig_indices)
                                ]
                                header_rows = _extract_merged_header_grid(raw_rows, header_orig_indices, kept_raw_groups)

                                orig_hdr_idx = non_empty_orig_indices[min(popped_cnt + consume - 1, len(non_empty_orig_indices) - 1)]
                                x_bands = _compute_x_bands(tab, kept_raw_groups, header_row_idx=orig_hdr_idx)

                                # Count empty filler rows inside raw_rows (e.g. Price Schedule No. 2 bidder entry grid)
                                data_start_orig = non_empty_orig_indices[popped_cnt + consume] if (popped_cnt + consume) < len(non_empty_orig_indices) else len(raw_rows)
                                blank_raw_rows = sum(1 for r in raw_rows[data_start_orig:] if not any(_clean_cell(c) for c in r))
                                if len(raw_rows) > popped_cnt + consume:
                                    # Check blank rows sandwiched between header and TOTAL row
                                    tot_orig = next(
                                        (
                                            ri for ri in range(non_empty_orig_indices[min(popped_cnt + consume - 1, len(non_empty_orig_indices) - 1)] + 1, len(raw_rows))
                                            if any(_clean_cell(c).lower().startswith("total") for c in raw_rows[ri][:3])
                                        ),
                                        None,
                                    )
                                    if tot_orig is not None:
                                        blank_raw_rows = sum(
                                            1 for ri in range(non_empty_orig_indices[popped_cnt + consume - 1] + 1, tot_orig)
                                            if not any(_clean_cell(c) for c in raw_rows[ri])
                                        )

                                title = page_title or f"BOQ Schedule (p.{page_no})"
                                if (
                                    active_sched is None
                                    or not _is_same_schedule_title(active_sched.title, title)
                                    or [h.lower() for h in active_sched.headers] != [h.lower() for h in headers]
                                ):
                                    active_sched = _ScheduleBuffer(
                                        title=title,
                                        headers=headers,
                                        col_numbers=col_nums,
                                        formula_hint=formula_hint,
                                        file_id=file_id,
                                        start_page=page_no,
                                        end_page=page_no,
                                        col_map=_detect_columns(headers),
                                        header_rows=header_rows,
                                        notes_above=list(page_notes),
                                        remarks_below=list(page_remarks),
                                        x_bands=x_bands,
                                    )
                                    active_raw_groups = [
                                        grp for grp in raw_groups
                                        if any(h_pad[g] or cn_pad[g] for g in grp)
                                    ]
                                    active_raw_width = width_h
                                    schedules.append(active_sched)
                                else:
                                    active_sched.end_page = page_no
                                    if x_bands and not active_sched.x_bands:
                                        active_sched.x_bands = x_bands
                                    for rem in page_remarks:
                                        if rem not in active_sched.remarks_below:
                                            active_sched.remarks_below.append(rem)

                                pre_count = len(active_sched.rows)
                                _classify_and_build_rows(active_sched, data_rows, file_id=file_id, page_no=page_no)
                                # If schedule is an empty bidder fill-in form (e.g. Schedule 2) with blank rows + TOTAL row, preserve blank entry rows
                                added_items = [r for r in active_sched.rows[pre_count:] if r["row_kind"] == "item"]
                                if not added_items and blank_raw_rows > 0:
                                    tot_pos = next((i for i in range(pre_count, len(active_sched.rows)) if active_sched.rows[i]["row_kind"] == "total"), len(active_sched.rows))
                                    blank_entry = {
                                        "row_kind": "item",
                                        "section": None,
                                        "item_no": None,
                                        "description": "",
                                        "unit": None,
                                        "qty": None,
                                        "spec_text": None,
                                        "cells": [""] * len(headers),
                                        "file_id": file_id,
                                        "page_no": page_no,
                                    }
                                    for _ in range(min(blank_raw_rows, 5)):
                                        active_sched.rows.insert(tot_pos, dict(blank_entry))
                                        tot_pos += 1
                                found_tables_on_page += 1
                            else:
                                cur_raw_width = max((len(r) for r in body_multi), default=0)
                                if active_sched is None:
                                    _, _, data_rows = _coalesce_and_strip_columns([], [], body_multi)
                                    if not data_rows:
                                        continue
                                    page_low_confidence = True
                                    inferred_headers = [f"Column {i+1}" for i in range(len(data_rows[0]))]
                                    active_sched = _ScheduleBuffer(
                                        title=page_title or f"BOQ Schedule (p.{page_no})",
                                        headers=inferred_headers,
                                        col_numbers=[""] * len(inferred_headers),
                                        formula_hint=None,
                                        file_id=file_id,
                                        start_page=page_no,
                                        end_page=page_no,
                                        col_map=_detect_columns(inferred_headers),
                                        notes_above=list(page_notes),
                                        remarks_below=list(page_remarks),
                                        is_inferred_headers=True,
                                    )
                                    schedules.append(active_sched)
                                    fallback_scheds_created_here.append(active_sched)
                                else:
                                    active_sched.end_page = page_no
                                    for rem in page_remarks:
                                        if rem not in active_sched.remarks_below:
                                            active_sched.remarks_below.append(rem)
                                    projected: list[list[str]] = []
                                    if (
                                        active_sched.x_bands
                                        and len(active_sched.x_bands) == len(active_sched.headers)
                                        and cur_raw_width != active_raw_width
                                    ):
                                        orig_skip = non_empty_orig_indices[popped_cnt] if popped_cnt < len(non_empty_orig_indices) else 0
                                        projected = _project_table_words_by_x_bands(
                                            page_obj,
                                            tab,
                                            active_sched.x_bands,
                                            skip_top_rows=orig_skip,
                                        )
                                    if projected:
                                        data_rows = projected
                                    else:
                                        data_rows = _align_continuation_rows(
                                            body_multi,
                                            active_sched.headers,
                                            raw_header_groups=active_raw_groups,
                                            raw_header_width=active_raw_width,
                                        )

                                _classify_and_build_rows(active_sched, data_rows, file_id=file_id, page_no=page_no)
                                found_tables_on_page += 1

                    # Handle note-only Price Schedules (e.g. "Price Schedule No. 3: ... Note: Please include in Schedule 1 or 2")
                    combined_page_notes = [*page_notes, *page_remarks]
                    has_explicit_note = any(
                        re.match(r"^(?:notes?|remarks?|please\s+include|no\s+items|included\s+in)\b", n.lower())
                        for n in combined_page_notes
                    )
                    if (
                        found_tables_on_page == 0
                        and page_title
                        and combined_page_notes
                        and has_explicit_note
                        and not _looks_like_preamble_page(visual_txt)
                    ):
                        s_maj, s_sub, _ = _schedule_identity(page_title)
                        if s_maj is not None:
                            sn_label = f"{s_maj}{(s_sub or '').upper()}".strip()
                            note_sched = _ScheduleBuffer(
                                title=page_title,
                                headers=["S.N.", "Description", "Note / Instruction"],
                                col_numbers=["1", "2", "3"],
                                formula_hint=None,
                                file_id=file_id,
                                start_page=page_no,
                                end_page=page_no,
                                col_map={"item_no": 0, "description": 1, "spec_text": 2},
                                rows=[
                                    {
                                        "row_kind": "item",
                                        "section": None,
                                        "item_no": sn_label or "Note",
                                        "description": page_title,
                                        "unit": None,
                                        "qty": None,
                                        "spec_text": " | ".join(combined_page_notes),
                                        "cells": [sn_label or "Note", page_title, " | ".join(combined_page_notes)],
                                        "file_id": file_id,
                                        "page_no": page_no,
                                    }
                                ],
                            )
                            schedules.append(note_sched)
                            active_sched = None
                            found_tables_on_page = 1

                    # Layer 3: Confidence-gated OpenAI Vision escalation on missing/scanned/broken BOQ pages
                    is_scanned_or_ocr = str(p_row["source_type"]) in {"needs_ocr", "ocr_vision"}
                    looks_like_sign_only = ("name of bidder" in txt.lower() and "signature of bidder" in txt.lower() and len(txt.strip()) < 650)
                    should_try_vision = (
                        openai_client is not None
                        and vision_pages_used < max_vision_pages
                        and not looks_like_sign_only
                        and len(txt.strip()) > 60
                        and (is_scanned_or_ocr or found_tables_on_page == 0 or page_low_confidence)
                    )
                    if should_try_vision:
                        try:
                            payload, v_cost = _extract_boq_page_via_vision(
                                conn,
                                settings,
                                openai_client,
                                tender_id=tender_id,
                                file_id=file_id,
                                page_no=page_no,
                                page=page_obj,
                                active_sched=active_sched,
                            )
                            total_cost += v_cost
                            llm_fallback_pages += 1
                            vision_pages_used += 1
                            if payload and payload.rows:
                                # Remove low-confidence inferred schedules created only on this page if Vision succeeded cleanly
                                for fb_buf in fallback_scheds_created_here:
                                    if fb_buf in schedules and fb_buf.start_page == page_no and fb_buf.end_page == page_no:
                                        schedules.remove(fb_buf)
                                        if active_sched is fb_buf:
                                            active_sched = None

                                v_rows = [
                                    (r.row_kind if r.row_kind in {"section", "item", "total"} else "item", r.cells)
                                    for r in payload.rows
                                    if any(_clean_cell(c) for c in r.cells)
                                ]
                                if v_rows:
                                    if payload.continues_previous and active_sched is not None and not active_sched.is_inferred_headers:
                                        active_sched.end_page = page_no
                                        target_rows = [_pad_or_trim([_clean_cell(c) for c in cells], len(active_sched.headers)) for _, cells in v_rows]
                                        _classify_and_build_rows(active_sched, target_rows, file_id=file_id, page_no=page_no)
                                    else:
                                        v_headers = [_clean_cell(h) for h in payload.headers if _clean_cell(h)]
                                        if not v_headers:
                                            v_headers = [f"Col {i+1}" for i in range(len(v_rows[0][1]))]
                                        v_cn = _pad_or_trim([_clean_cell(c) for c in payload.col_numbers], len(v_headers))
                                        new_buf = _ScheduleBuffer(
                                            title=payload.schedule_title or page_title or f"BOQ Schedule (p.{page_no})",
                                            headers=v_headers,
                                            col_numbers=v_cn,
                                            formula_hint=None,
                                            file_id=file_id,
                                            start_page=page_no,
                                            end_page=page_no,
                                            col_map=_detect_columns(v_headers),
                                        )
                                        for r_kind, cells in v_rows:
                                            padded_c = _pad_or_trim([_clean_cell(c) for c in cells], len(v_headers))
                                            desc_i = new_buf.col_map.get("description", 1 if len(v_headers) > 1 else 0)
                                            item_i = new_buf.col_map.get("item_no", 0)
                                            unit_i = new_buf.col_map.get("unit")
                                            qty_i = new_buf.col_map.get("qty")
                                            new_buf.rows.append(
                                                {
                                                    "row_kind": r_kind,
                                                    "section": None,
                                                    "item_no": padded_c[item_i] or None if item_i < len(padded_c) else None,
                                                    "description": padded_c[desc_i] if desc_i < len(padded_c) else "",
                                                    "unit": padded_c[unit_i] or None if unit_i is not None and unit_i < len(padded_c) else None,
                                                    "qty": _parse_qty_str(padded_c[qty_i]) if qty_i is not None and qty_i < len(padded_c) else None,
                                                    "spec_text": None,
                                                    "cells": padded_c,
                                                    "file_id": file_id,
                                                    "page_no": page_no,
                                                }
                                            )
                                        schedules.append(new_buf)
                                        active_sched = new_buf
                        except Exception:
                            # Keep deterministic output cleanly if Vision gateway hits transient timeout/quota
                            pass

    # Layer 2: One-time LLM semantic column-role mapping per unique schedule header format
    schema_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
    rows_inserted = 0
    kept_schedules = 0
    for sched in schedules:
        if not sched.rows and not sched.headers:
            continue
        kept_schedules += 1
        if openai_client is not None and sched.rows:
            total_cost += _map_schedule_column_roles_llm(
                conn,
                settings,
                openai_client,
                tender_id=tender_id,
                sched=sched,
                sched_idx=kept_schedules,
                cache=schema_cache,
            )
        meta_roles: dict[str, Any] = dict(sched.column_roles or {})
        if sched.header_rows and len(sched.header_rows) >= 2:
            meta_roles["header_rows"] = sched.header_rows
        if sched.notes_above:
            meta_roles["notes_above"] = sched.notes_above
        if sched.remarks_below:
            meta_roles["remarks_below"] = sched.remarks_below

        cur = conn.execute(
            """
            INSERT INTO boq_schedules (
                tender_id, version_no, schedule_order, title, headers_json,
                col_numbers_json, formula_hint, column_roles_json, file_id, start_page, end_page
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tender_id,
                target_ver,
                kept_schedules,
                sched.title,
                json.dumps(sched.headers, ensure_ascii=False),
                json.dumps(sched.col_numbers, ensure_ascii=False),
                sched.formula_hint,
                json.dumps(meta_roles, ensure_ascii=False) if meta_roles else None,
                sched.file_id,
                sched.start_page,
                sched.end_page,
            ),
        )
        schedule_id = int(cur.lastrowid)

        for item in sched.rows:
            is_reviewed = int(_row_fingerprint(sched.title, item) in reviewed_fingerprints)
            conn.execute(
                """
                INSERT INTO boq_items (
                    tender_id, version_no, schedule_id, row_kind, section, item_no,
                    description, qty, unit, spec_text, cells_json, file_id, page_no,
                    raw_row_json, reviewed
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tender_id,
                    target_ver,
                    schedule_id,
                    item["row_kind"],
                    item["section"],
                    item["item_no"],
                    item["description"],
                    item["qty"],
                    item["unit"],
                    item["spec_text"],
                    json.dumps(item["cells"], ensure_ascii=False),
                    item["file_id"],
                    item["page_no"],
                    json.dumps(item["cells"], ensure_ascii=False),
                    is_reviewed,
                ),
            )
            rows_inserted += 1

    log_audit(
        conn,
        tender_id=tender_id,
        action="extract_boq",
        entity_type="tender",
        entity_id=str(tender_id),
        new_value={
            "boq_pages_scanned": len(boq_pages),
            "schedules_detected": kept_schedules,
            "rows_inserted": rows_inserted,
            "llm_fallback_pages": llm_fallback_pages,
            "cost_usd": round(total_cost, 6),
        },
        actor="boq_extractor",
    )

    return BOQExtractionSummary(
        tender_id=tender_id,
        version_no=target_ver,
        boq_pages_scanned=len(boq_pages),
        schedules_detected=kept_schedules,
        rows_inserted=rows_inserted,
        llm_fallback_pages=llm_fallback_pages,
        total_cost_usd=round(total_cost, 6),
    )
