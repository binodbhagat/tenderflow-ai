"""Verbatim quote + bounding-box grounder and deterministic SBD/regime classifier."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from tender_app.normalizers import normalize_for_quote_match


@dataclass(frozen=True)
class GroundingResult:
    grounded: bool
    file_id: int | None
    page_no: int | None
    bbox: list[float] | None
    match_method: str


@dataclass(frozen=True)
class ClassificationResult:
    procurement_category: str   # goods | works_plant | unknown
    sbd_variant: str            # 1S1E_without_qualification | 1S2E_with_qualification | works_1s2e | other
    regime: str                 # average_bid_2083 | legacy_lowest_evaluated | unknown
    procurement_method: str     # NCB | ICB
    evidence_clause: str | None


def _union_bboxes(bboxes: Sequence[list[float]]) -> list[float]:
    return [
        round(min(b[0] for b in bboxes), 1),
        round(min(b[1] for b in bboxes), 1),
        round(max(b[2] for b in bboxes), 1),
        round(max(b[3] for b in bboxes), 1),
    ]


def _find_bbox_in_blocks(norm_quote: str, blocks: Sequence[Mapping[str, Any]]) -> list[float] | None:
    if not norm_quote or not blocks:
        return None

    # 1. Exact block substring match
    for blk in blocks:
        blk_norm = normalize_for_quote_match(str(blk.get("text", "")))
        if norm_quote in blk_norm and blk.get("bbox"):
            return [float(x) for x in blk["bbox"]]

    # 2. Quote spans 2-3 consecutive blocks or block contains key anchor tokens
    for i in range(len(blocks)):
        joined = normalize_for_quote_match(
            " ".join(str(blocks[j].get("text", "")) for j in range(i, min(i + 3, len(blocks))))
        )
        if norm_quote in joined:
            span_boxes = [
                [float(x) for x in blocks[j]["bbox"]]
                for j in range(i, min(i + 3, len(blocks)))
                if blocks[j].get("bbox")
            ]
            if span_boxes:
                return _union_bboxes(span_boxes)

    # 3. Token overlap fallback for long quotes split across columns
    q_tokens = [tok for tok in norm_quote.split() if len(tok) >= 3]
    if len(q_tokens) >= 4:
        q_set = set(q_tokens)
        best_score = 0.0
        best_bbox = None
        for blk in blocks:
            b_tokens = set(normalize_for_quote_match(str(blk.get("text", ""))).split())
            if not b_tokens:
                continue
            overlap = len(q_set & b_tokens) / len(q_set)
            if overlap > best_score and blk.get("bbox"):
                best_score = overlap
                best_bbox = [float(x) for x in blk["bbox"]]
        if best_score >= 0.60 and best_bbox is not None:
            return best_bbox

    return None


def ground_quote_in_pages(
    quote: str | None,
    pages: Sequence[Mapping[str, Any]],
    *,
    preferred_file_id: int | None = None,
    preferred_page: int | None = None,
) -> GroundingResult:
    """Verify that `quote` exists verbatim (after whitespace/numeral normalization) in parsed pages."""
    if not quote or not quote.strip():
        return GroundingResult(False, None, None, None, "empty_quote")

    norm_quote = normalize_for_quote_match(quote)
    if len(norm_quote) < 3:
        return GroundingResult(False, None, None, None, "quote_too_short")

    # Prioritize preferred page/file first, then scan all other pages
    ordered = sorted(
        pages,
        key=lambda p: (
            0 if (preferred_file_id is None or p.get("file_id") == preferred_file_id) and p.get("page_no") == preferred_page else 1,
            int(p.get("page_no") or 0),
        ),
    )

    for page in ordered:
        page_norm = normalize_for_quote_match(str(page.get("text_content", "")))
        if norm_quote in page_norm:
            raw_blocks = page.get("blocks_json")
            blocks = json.loads(raw_blocks) if isinstance(raw_blocks, str) else (raw_blocks or [])
            bbox = _find_bbox_in_blocks(norm_quote, blocks)
            return GroundingResult(
                grounded=True,
                file_id=int(page["file_id"]) if page.get("file_id") is not None else None,
                page_no=int(page["page_no"]) if page.get("page_no") is not None else None,
                bbox=bbox,
                match_method="exact_normalized",
            )

    return GroundingResult(False, None, None, None, "not_found")


def classify_tender_meta(
    pages: Sequence[Mapping[str, Any]],
    *,
    rules_dir: Path,
) -> ClassificationResult:
    """Deterministically detect category (goods vs works_plant), SBD variant, and evaluation regime."""
    goods_rules = yaml.safe_load((rules_dir / "rules_goods_ncb.yaml").read_text(encoding="utf-8"))
    works_rules = yaml.safe_load((rules_dir / "rules_works_ncb.yaml").read_text(encoding="utf-8"))

    # Combine IFB, TOC, ITB, BDS, EQC, TECH_SPEC headers/text for robust detection
    relevant_text = "\n".join(
        str(p.get("text_content", ""))
        for p in pages
        if p.get("section_code") in {"OTHER", "TOC", "IFB", "ITB", "BDS", "EQC", "TECH_SPEC"}
        or int(p.get("page_no") or 0) <= 50
    )
    low = relevant_text.lower()

    procurement_method = "ICB" if re.search(r"\binternational\s+competitive\s+bidding\b|\bicb\b", low) and "national competitive bidding" not in low else "NCB"

    # Procurement category: Works/Plant vs Goods
    works_signals = (
        "works requirements",
        "employer’s requirement",
        "employer's requirement",
        "bill of quantities",
        "installation, testing and commissioning",
        "section ix – special conditions of contract",
        "section ix - special conditions of contract",
    )
    goods_signals = (
        "procurement of goods",
        "schedule of requirements",
        "supply and delivery of",
        "manufacturer’s authorization",
        "manufacturer's authorization",
    )
    works_hits = sum(1 for sig in works_signals if sig in low)
    goods_hits = sum(1 for sig in goods_signals if sig in low)

    if works_hits > goods_hits and works_hits >= 1:
        procurement_category = "works_plant"
    elif goods_hits >= 1:
        procurement_category = "goods"
    else:
        procurement_category = "unknown"

    # SBD variant
    is_two_envelope = bool(re.search(r"single\s+stage[, ]+two\s+envelope|1s2e|technical\s+bid\s+and\s+(?:the\s+)?price\s+bid", low))
    is_one_envelope = bool(re.search(r"single\s+stage[, ]+one\s+envelope|single\s+stage[, ]+single\s+envelope|1s1e", low))
    is_sealed_q = "sealed quotation" in low

    if is_sealed_q:
        sbd_variant = "sealed_quotation"
    elif procurement_category == "works_plant" and is_two_envelope:
        sbd_variant = "works_1s2e"
    elif is_two_envelope:
        sbd_variant = "1S2E_with_qualification"
    elif is_one_envelope:
        sbd_variant = "1S1E_without_qualification"
    else:
        sbd_variant = "other"

    # Evaluation regime from YAML detect_any lists
    regime = "unknown"
    evidence_clause = None
    regimes_cfg = {**works_rules.get("regimes", {}), **goods_rules.get("regimes", {})}
    for reg_name in ("average_bid_2083", "legacy_lowest_evaluated"):
        cfg = regimes_cfg.get(reg_name, {})
        for phrase in cfg.get("detect_any", []):
            if phrase.lower() in low:
                regime = reg_name
                evidence_clause = phrase
                break
        if regime != "unknown":
            break

    return ClassificationResult(
        procurement_category=procurement_category,
        sbd_variant=sbd_variant,
        regime=regime,
        procurement_method=procurement_method,
        evidence_clause=evidence_clause,
    )
