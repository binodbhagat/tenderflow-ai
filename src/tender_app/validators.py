"""Deterministic checks for Nepal NCB tenders (Goods & Works/Plant).

All financial calculations use decimal.Decimal to avoid floating-point drift on
crore-scale NPR values. Rules are loaded from versioned YAML in rules/*.yaml.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import yaml

from tender_app.normalizers import parse_ad_date, parse_bs_date

Number = Decimal | int | float | str


def _d(val: Number) -> Decimal:
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


@dataclass(frozen=True)
class Finding:
    ok: bool
    rule: str
    detail: str
    severity: str = "error"  # error | warning | info


@dataclass(frozen=True)
class AverageBidResult:
    ranking: list[tuple[str, Decimal]]
    average: Optional[Decimal]
    rejected_below_floor: dict[str, Decimal]
    rejected_above_cap: dict[str, Decimal]
    exact_ties_needing_lots: list[tuple[str, ...]]


def load_rules(rules_path: Path) -> dict[str, Any]:
    with rules_path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def check_bid_security(
    amount: Number,
    estimate_ex_vat_cont: Optional[Number],
    validity_days: int,
    validity_start: date,
    security_valid_until: date,
    pct_min: Number = Decimal("2.0"),
    pct_max: Number = Decimal("3.0"),
    extra_days: int = 30,
    holiday_adjusted_start: Optional[date] = None,
    validity_tied_to_original_on_holiday: bool = True,
) -> list[Finding]:
    """ITB 21.1: 2-3% of estimate (ex VAT/contingency, incl PS); valid >= bid validity + 30 days."""
    out: list[Finding] = []
    amt = _d(amount)
    p_min = _d(pct_min)
    p_max = _d(pct_max)

    if estimate_ex_vat_cont is not None and _d(estimate_ex_vat_cont) > 0:
        est = _d(estimate_ex_vat_cont)
        pct = (Decimal("100") * amt) / est
        ok_pct = p_min <= pct <= p_max
        out.append(
            Finding(
                ok=ok_pct,
                rule="bid_security_pct",
                detail=f"{pct:.2f}% of estimate (allowed {p_min}-{p_max}%)",
                severity="info" if ok_pct else "error",
            )
        )
    else:
        out.append(
            Finding(
                ok=False,
                rule="bid_security_pct",
                detail="cost estimate unknown: cannot verify percentage",
                severity="warning",
            )
        )

    effective_start = validity_start
    if holiday_adjusted_start is not None and not validity_tied_to_original_on_holiday:
        effective_start = holiday_adjusted_start

    need = effective_start + timedelta(days=validity_days + extra_days)
    ok_val = security_valid_until >= need
    out.append(
        Finding(
            ok=ok_val,
            rule="bid_security_validity",
            detail=f"valid until {security_valid_until}, needs >= {need} (from {effective_start})",
            severity="info" if ok_val else "error",
        )
    )
    return out


def performance_security(
    regime: str,
    bid_price: Number,
    cost_estimate: Optional[Number] = None,
) -> Decimal:
    """Compute required performance security in NPR using Decimal precision."""
    bp = _d(bid_price)
    if regime == "average_bid_2083":
        return (Decimal("0.05") * bp).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if regime == "legacy_lowest_evaluated":
        if cost_estimate is None:
            raise ValueError("cost estimate required for legacy formula")
        ce = _d(cost_estimate)
        threshold = Decimal("0.85") * ce
        if bp >= threshold:
            ps = Decimal("0.05") * bp
        else:
            ps = (threshold - bp) * Decimal("0.5") + Decimal("0.05") * bp
        return ps.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    raise ValueError(f"unknown regime {regime}")


def evaluate_average_bid(
    bids: Mapping[str, Number],
    cost_estimate: Number,
    max_over_estimate: Optional[Number] = None,
) -> AverageBidResult:
    """ITB 36 (1S1E, Aug 2026) deterministic simulator with exact-tie detection."""
    ce = _d(cost_estimate)
    dec_bids = {b: _d(p) for b, p in bids.items()}
    floor = Decimal("0.70") * ce

    rejected_below = {b: p for b, p in dec_bids.items() if p < floor}
    live = {b: p for b, p in dec_bids.items() if b not in rejected_below}

    if not live:
        return AverageBidResult(
            ranking=[],
            average=None,
            rejected_below_floor=rejected_below,
            rejected_above_cap={},
            exact_ties_needing_lots=[],
        )

    avg = sum(live.values()) / Decimal(len(live))

    def sort_key(item: tuple[str, Decimal]) -> tuple[Decimal, int, Decimal, str]:
        bidder, price = item
        return (abs(price - avg), 0 if price < avg else 1, price, bidder)

    ranking = sorted(live.items(), key=sort_key)
    rejected_above: dict[str, Decimal] = {}
    if max_over_estimate is not None:
        cap = _d(max_over_estimate) * ce
        rejected_above = {b: p for b, p in ranking if p > cap}
        ranking = [(b, p) for b, p in ranking if p <= cap]

    # Detect identical prices among ranked candidates (ITB 36.8: draw of lots)
    by_price: dict[Decimal, list[str]] = {}
    for b, p in ranking:
        by_price.setdefault(p, []).append(b)
    exact_ties = [tuple(bidders) for bidders in by_price.values() if len(bidders) > 1]

    return AverageBidResult(
        ranking=ranking,
        average=avg,
        rejected_below_floor=rejected_below,
        rejected_above_cap=rejected_above,
        exact_ties_needing_lots=exact_ties,
    )


def select_average_bid(
    bids: Mapping[str, Number],
    cost_estimate: Number,
    max_over_estimate: Optional[Number] = None,
) -> tuple[list[tuple[str, Decimal]], Optional[Decimal], dict[str, Decimal]]:
    """Backwards-compatible wrapper returning (ranking, avg, rejected_below_floor)."""
    res = evaluate_average_bid(bids, cost_estimate, max_over_estimate=max_over_estimate)
    return res.ranking, res.average, res.rejected_below_floor


def correct_line(
    unit_price: Number,
    qty: Number,
    quoted_total: Number,
    decimal_misplacement: bool = False,
) -> dict[str, Decimal]:
    """ITB 34.1(a): unit price prevails; exception for obvious decimal misplacement."""
    up = _d(unit_price)
    q = _d(qty)
    qt = _d(quoted_total)
    if decimal_misplacement:
        return {
            "unit_price": (qt / q).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
            "total": qt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        }
    return {
        "unit_price": up,
        "total": (up * q).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
    }


def check_dual_date_consistency(bs_text: str, ad_text: str) -> Finding:
    """Verify that a printed BS date and AD date refer to the exact same calendar day."""
    try:
        bs_norm, bs_as_ad = parse_bs_date(bs_text)
        ad_parsed = parse_ad_date(ad_text)
    except ValueError as exc:
        return Finding(ok=False, rule="dual_date_consistency", detail=str(exc), severity="warning")

    if bs_as_ad == ad_parsed:
        return Finding(
            ok=True,
            rule="dual_date_consistency",
            detail=f"BS {bs_norm} matches AD {ad_parsed.isoformat()}",
            severity="info",
        )
    return Finding(
        ok=False,
        rule="dual_date_consistency",
        detail=f"BS {bs_norm} converts to {bs_as_ad.isoformat()}, but document prints AD {ad_parsed.isoformat()}",
        severity="error",
    )


def check_clause_conflicts(
    field_key: str,
    occurrences: Sequence[dict[str, Any]],
) -> list[Finding]:
    """Flag intra-document contradictions across sections (e.g., IFB prose vs IFB table vs BDS)."""
    if len(occurrences) < 2:
        return []

    by_norm: dict[str, list[dict[str, Any]]] = {}
    for occ in occurrences:
        norm = str(occ.get("normalized_value") or occ.get("value") or "").strip().lower()
        by_norm.setdefault(norm, []).append(occ)

    if len(by_norm) <= 1:
        return []

    parts = []
    for norm_val, items in by_norm.items():
        locs = ", ".join(
            f"{it.get('section', '?')} p.{it.get('page', '?')}" for it in items
        )
        parts.append(f"'{norm_val}' ({locs})")

    return [
        Finding(
            ok=False,
            rule=f"clause_conflict:{field_key}",
            detail=f"Conflicting values for {field_key}: " + " vs ".join(parts),
            severity="error",
        )
    ]
