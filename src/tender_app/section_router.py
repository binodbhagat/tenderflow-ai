"""Section classification and TOC-guided page router for Nepal NCB tenders (Goods & Works/Plant)."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable

# Ordered from most specific to broader patterns.
_HEADER_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("BDS", re.compile(r"(?i)\bsection\s*(?:ii|2)\s*[:\-–—.]?\s*bid\s+data\s+sheet\b|\bbid\s+data\s+sheet\s*\(bds\)")),
    ("EQC", re.compile(r"(?i)\bsection\s*(?:iii|3)\s*[:\-–—.]?\s*evaluation\s+and\s+qualification\b|\bevaluation\s+and\s+qualification\s+criteria\b")),
    ("FORMS", re.compile(r"(?i)\bsection\s*(?:iv|4)\s*[:\-–—.]?\s*bidding\s+forms\b")),
    ("ELIGIBLE_COUNTRIES", re.compile(r"(?i)\bsection\s*(?:v|5)\s*[:\-–—.]?\s*eligible\s+countries\b")),
    ("SCC", re.compile(r"(?i)\bspecial\s+conditions?\s+of\s+contract\b|\bsection\s*(?:viii|ix|8|9)\s*[:\-–—.]?\s*special\s+condition")),
    ("GCC", re.compile(r"(?i)\bgeneral\s+conditions?\s+of\s+contract\b|\bsection\s*(?:vii|viii|7|8)\s*[:\-–—.]?\s*general\s+condition")),
    ("CONTRACT_FORMS", re.compile(r"(?i)\bsection\s*(?:ix|x|9|10)\s*[:\-–—.]?\s*contract\s+forms\b|\bappendix\s+\d+\b")),
    ("BOQ", re.compile(
        r"(?im)\bsection\s*(?:iv|vi|vii|4|6|7)\s*[:\-–—.]?\s*(?:bill\s+of\s+quantities|price\s+schedules?|schedule\s+of\s+prices)\b"
        r"|\bvolume\s+[ivx]+(?:\s+of\s+[ivx]+)?\s*[:\-–—]?\s*(?:bill\s+of\s+quantities|price\s+schedules?)\b"
        r"|^\s*(?:bid\s+)?price\s+schedules?\b(?:\s+no\.?\s*\d+[a-z.]*|\s*[:\-–—]|$)"
        r"|^\s*schedule\s+of\s+prices\b(?:\s*[:\-–—]|$)"
        r"|^\s*schedule\s+(?:no\.?\s*)?\d+(?:\.\d+)?\s*[:\-–—]"
        r"|^\s*bill\s+of\s+quantities\s*(?:\(boq\)\s*)?(?:$|[:\-–—]|no\.?\s*\d)"
    )),
    ("TECH_SPEC", re.compile(r"(?im)\bemployer[’']?s\s+requirement|\bworks\s+requirements?\b|\bschedule\s+of\s+requirements?\b|^\s*(?:section\s+[\w.]+\s*[:\-–—]?\s*)?technical\s+specifications?\b|\bproject\s+specific\s+requirement|\bgeneral\s+technical\s+requirement|(?:^|[^a-z])volume\s+ii\b")),
    ("ITB", re.compile(r"(?i)\bsection\s*(?:i|1)\s*[:\-–—.]?\s*instructions?\s+to\s+bidders?\b")),
    ("IFB", re.compile(r"(?im)^\s*invitation\s+for\s+bids\b")),
]

_TOC_PAGE_HINT = re.compile(r"(?i)\btable\s+of\s+contents\b|\babbreviations\b")
_TOC_CONTINUATION_HINT = re.compile(r"(?i)\bthis\s+section\s+contains\b|\bthe\s+scc\s+is\s+a\s+part\s+of\b")
_MULTI_SECTION_TOC_HINT = re.compile(r"(?im)^\s*SECTION\s+[IVXLC]+\b")
_BOQ_TABLE_HINT = re.compile(r"(?i)\b(?:unit|qty|quantity|rate|amount)\b.*\b(?:lot|nos\.?|no\.?|set|sets|km|m|kg|ls|lump\s*sum)\b|\b(?:lot|nos\.?|set)\s+\d+")
_PRICE_COL_HINT = re.compile(r"(?i)\b(?:unit\s+rate|unit\s+price|total\s+price|amount|npr|nrs|usd|cip|exw|bid\s+price)\b")


@dataclass(frozen=True)
class PageSectionResult:
    section_code: str
    sticky_updated: bool


def classify_page_section(
    text: str,
    *,
    prev_section: str | None = None,
) -> PageSectionResult:
    """Classify a single page into a canonical SBD section code.

    Uses top-of-page lines / headers first and avoids letting TOC overview pages
    corrupt the sticky section state.
    """
    stripped = text.strip()
    if not stripped:
        return PageSectionResult(section_code=prev_section or "OTHER", sticky_updated=False)

    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    top_banner = "\n".join(lines[:4])
    head_text = "\n".join(lines[:10])

    # Avoid false section flips on Table of Contents / Summary Description pages
    toc_hits = len(_MULTI_SECTION_TOC_HINT.findall(stripped))
    if _TOC_PAGE_HINT.search(head_text) or toc_hits >= 4:
        return PageSectionResult(section_code="TOC", sticky_updated=False)
    if prev_section == "TOC" and _TOC_CONTINUATION_HINT.search(stripped) and "tender no:" not in top_banner.lower():
        return PageSectionResult(section_code="TOC", sticky_updated=False)

    # Check running header / top 4 lines first (most reliable in multi-hundred-page SBDs)
    for code, pat in _HEADER_RULES:
        if pat.search(top_banner):
            return PageSectionResult(section_code=code, sticky_updated=True)

    # Next check top 10 lines, then top 25 lines (but don't let BOQ item prose break sticky BOQ)
    if prev_section != "BOQ":
        for region in (head_text, "\n".join(lines[:25])):
            for code, pat in _HEADER_RULES:
                if pat.search(region):
                    return PageSectionResult(section_code=code, sticky_updated=True)

    # Detect embedded BOQ/Price Schedule pages at the back of combined volumes
    # Avoid letting Technical Spec / Quality Plan tables flip TECH_SPEC to BOQ unless explicit price/rate columns exist
    if prev_section in {"CONTRACT_FORMS", "TECH_SPEC", "BOQ", "OTHER", None} and _BOQ_TABLE_HINT.search(stripped):
        if prev_section != "TECH_SPEC" or _PRICE_COL_HINT.search(head_text):
            # Verify at least 2 numeric/unit-like rows to avoid prose false positives
            unit_rows = re.findall(r"(?im)\b(?:lot|nos\.?|set|km|ls)\b\s+\d+", stripped)
            if len(unit_rows) >= 2:
                return PageSectionResult(section_code="BOQ", sticky_updated=True)

    if prev_section and prev_section not in {"TOC", "OTHER"}:
        # IFB rarely spans more than 3 pages; avoid bleeding IFB into cover/ITB
        if prev_section == "IFB" and "instructions to bidders" in stripped.lower():
            return PageSectionResult(section_code="ITB", sticky_updated=True)
        return PageSectionResult(section_code=prev_section, sticky_updated=False)

    return PageSectionResult(section_code="OTHER", sticky_updated=False)


def build_section_index(pages: Iterable[tuple[int, str]]) -> dict[str, list[int]]:
    """Group page numbers by section_code for selective LLM/BOQ routing."""
    index: dict[str, list[int]] = defaultdict(list)
    for page_no, section_code in pages:
        index[section_code].append(page_no)
    return dict(index)


def select_extraction_pages(
    section_index: dict[str, list[int]],
    *,
    include_sections: tuple[str, ...] = ("IFB", "BDS", "EQC", "FORMS", "SCC", "ELIGIBLE_COUNTRIES"),
    max_itb_pages: int = 4,
) -> list[int]:
    """Select only high-signal pages for structured metadata extraction (cuts 700p PDFs down to ~40-80p)."""
    selected: set[int] = set()
    for sec in include_sections:
        selected.update(section_index.get(sec, []))
    # Include first few ITB pages for regime detection / general provisions
    selected.update(section_index.get("ITB", [])[:max_itb_pages])
    # Always include first 2 pages (cover / tender notice metadata)
    for cover_p in section_index.get("OTHER", [])[:2]:
        selected.add(cover_p)
    return sorted(selected)
