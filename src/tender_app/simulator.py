"""Interactive Nepal NCB bid price & evaluation simulator wrapping validators.py."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from tender_app.config import Settings
from tender_app.normalizers import parse_npr_amount
from tender_app.validators import (
    evaluate_average_bid,
    load_rules,
    performance_security,
)


def _to_dec(raw: Any) -> Decimal | None:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        return parse_npr_amount(txt)
    except Exception:
        return None


def simulate_bid_pricing(
    settings: Settings,
    *,
    category: str = "works_plant",
    regime: str = "legacy_lowest_evaluated",
    cost_estimate_npr: Any = None,
    my_bid_npr: Any = None,
    bid_security_npr: Any = None,
    vat_pct: Any = "13",
    competitor_bids_raw: str = "",
) -> dict[str, Any]:
    """Run VAT, bid-security %, performance security, and average-bid / 30% floor what-if checks."""
    rules_file = "rules_works_ncb.yaml" if category == "works_plant" else "rules_goods_ncb.yaml"
    rules = load_rules(settings.rules_dir / rules_file)

    est = _to_dec(cost_estimate_npr)
    bid = _to_dec(my_bid_npr)
    sec = _to_dec(bid_security_npr)
    vat_rate = _to_dec(vat_pct)
    if vat_rate is None:
        vat_rate = Decimal("13")

    safe_regime = regime if regime in {"average_bid_2083", "legacy_lowest_evaluated"} else "legacy_lowest_evaluated"

    out: dict[str, Any] = {
        "category": category,
        "regime": safe_regime,
        "cost_estimate_npr": float(est) if est is not None else None,
        "my_bid_npr": float(bid) if bid is not None else None,
        "vat_pct": float(vat_rate),
        "vat_amount_npr": None,
        "bid_with_vat_npr": None,
        "discount_pct": None,
        "floor_30pct_npr": None,
        "bid_security_pct": None,
        "bid_security_status": "unknown",
        "performance_security": None,
        "average_bid_result": None,
        "notes": [],
    }

    if bid is not None and bid > 0:
        vat_amt = (bid * vat_rate / Decimal("100")).quantize(Decimal("0.01"))
        out["vat_amount_npr"] = float(vat_amt)
        out["bid_with_vat_npr"] = float((bid + vat_amt).quantize(Decimal("0.01")))

    if est is not None and est > 0:
        floor_val = (Decimal("0.70") * est).quantize(Decimal("0.01"))
        out["floor_30pct_npr"] = float(floor_val)
        if bid is not None and bid > 0:
            disc = ((est - bid) / est * Decimal("100")).quantize(Decimal("0.01"))
            out["discount_pct"] = float(disc)
            if bid < floor_val:
                out["notes"].append(f"Warning: bid NPR {bid:,.2f} is below the 30% floor (NPR {floor_val:,.2f}).")
            try:
                ps_amt = performance_security(safe_regime, bid, est if safe_regime == "legacy_lowest_evaluated" else None)
                formula = (
                    "5% of bid price (Average Bid 2083)"
                    if safe_regime == "average_bid_2083"
                    else (
                        "5% of bid price (bid >= 85% of estimate)"
                        if bid >= Decimal("0.85") * est
                        else "5% of bid price + 50% of shortfall below 85% of estimate"
                    )
                )
                out["performance_security"] = {
                    "amount_npr": float(ps_amt),
                    "formula": formula,
                }
            except Exception as exc:
                out["notes"].append(f"Performance security calc skipped: {exc}")

    if est is not None and est > 0 and sec is not None and sec > 0:
        pct = (sec / est * Decimal("100")).quantize(Decimal("0.01"))
        out["bid_security_pct"] = float(pct)
        min_pct = Decimal(str(rules.get("bid_security", {}).get("min_pct_of_estimate", 2)))
        max_pct = Decimal(str(rules.get("bid_security", {}).get("max_pct_of_estimate", 3)))
        if min_pct <= pct <= max_pct:
            out["bid_security_status"] = "ok"
        else:
            out["bid_security_status"] = "warning"
            out["notes"].append(f"Bid security {pct}% is outside typical {min_pct}%–{max_pct}% range.")

    # Average-bid / 30% floor simulation
    comp_map: dict[str, Decimal] = {}
    if bid is not None and bid > 0:
        comp_map["My Bid"] = bid
    for idx, tok in enumerate(competitor_bids_raw.replace("\n", ",").split(","), start=1):
        val = _to_dec(tok)
        if val is not None and val > 0:
            comp_map[f"Competitor {idx}"] = val

    if est is not None and est > 0 and len(comp_map) >= 2:
        try:
            avg_res = evaluate_average_bid(comp_map, est)
            out["average_bid_result"] = {
                "floor_amount": float((Decimal("0.70") * est).quantize(Decimal("0.01"))),
                "average": float(avg_res.average.quantize(Decimal("0.01"))) if avg_res.average is not None else None,
                "ranking": [{"bidder": b, "amount": float(a)} for b, a in avg_res.ranking],
                "rejected_below_floor": [{"bidder": b, "amount": float(a)} for b, a in avg_res.rejected_below_floor.items()],
                "exact_ties_needing_lots": [list(t) for t in avg_res.exact_ties_needing_lots],
            }
        except Exception as exc:
            out["notes"].append(f"Average-bid simulation skipped: {exc}")

    return out
