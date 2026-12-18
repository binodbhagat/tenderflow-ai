from datetime import date
from decimal import Decimal
from pathlib import Path

from tender_app.normalizers import (
    devanagari_to_ascii,
    normalize_for_quote_match,
    parse_ad_date,
    parse_bs_date,
    parse_npr_amount,
)
from tender_app.validators import (
    check_bid_security,
    check_clause_conflicts,
    check_dual_date_consistency,
    correct_line,
    evaluate_average_bid,
    load_rules,
    performance_security,
    select_average_bid,
)


def test_bid_security_ok():
    f = check_bid_security(250_000, 10_000_000, 90, date(2027, 1, 10), date(2027, 5, 11))
    assert all(x.ok for x in f), f


def test_bid_security_too_short():
    f = check_bid_security(250_000, 10_000_000, 90, date(2027, 1, 10), date(2027, 4, 15))
    assert not f[1].ok


def test_bid_security_pct_out_of_range():
    f = check_bid_security(150_000, 10_000_000, 90, date(2027, 1, 10), date(2027, 6, 1))
    assert not f[0].ok


def test_bid_security_holiday_rule():
    # Original deadline Jan 10, holiday pushed submission to Jan 12, validity stays tied to original Jan 10
    f = check_bid_security(
        250_000,
        10_000_000,
        90,
        date(2027, 1, 10),
        date(2027, 5, 10),
        holiday_adjusted_start=date(2027, 1, 12),
        validity_tied_to_original_on_holiday=True,
    )
    assert f[1].ok


def test_performance_security_regimes_decimal():
    assert performance_security("average_bid_2083", 8_000_000) == Decimal("400000.00")
    assert performance_security("legacy_lowest_evaluated", 7_000_000, 10_000_000) == Decimal("1100000.00")


def test_average_bid_example():
    ranking, avg, rej = select_average_bid({"A": 512, "B": 517, "C": 523}, 600)
    assert ranking[0][0] == "B"
    assert abs(avg - Decimal("517.333333")) < Decimal("0.001")
    assert not rej


def test_floor_30pct():
    ranking, avg, rej = select_average_bid({"A": "6.0", "B": "9.0", "C": "10.0"}, "10.0")
    assert "A" in rej and ranking[0][0] in ("B", "C")


def test_tie_prefers_below_average():
    ranking, avg, rej = select_average_bid({"A": 90, "B": 110}, 100)
    assert avg == Decimal("100") and ranking[0][0] == "A"


def test_identical_prices_flag_draw_of_lots():
    res = evaluate_average_bid({"A": 100, "B": 100, "C": 120}, 110)
    assert ("A", "B") in res.exact_ties_needing_lots


def test_arithmetic_correction():
    assert correct_line("120.0", 10, 1000)["total"] == Decimal("1200.00")
    assert correct_line("1.2", 10, 120, decimal_misplacement=True)["unit_price"] == Decimal("12.00")


def test_normalizers_nepali_and_lakh_crore():
    assert devanagari_to_ascii("२०८३/०३/३१") == "2083/03/31"
    assert parse_npr_amount("NRs. 1,90,00,000.00") == Decimal("19000000.00")
    assert parse_npr_amount("रु. २०,०००") == Decimal("20000")
    assert normalize_for_quote_match("  Bid\n  Security — “२०,०००” ") == 'bid security - "20,000"'


def test_bs_ad_dual_date_consistency():
    # Matches Sample Tender/1Inaruwa Bid Document.pdf Page 7: 2083/03/31 (July 15, 2026)
    bs_str, ad_dt = parse_bs_date("२०८३/०३/३१")
    assert bs_str == "2083-03-31"
    assert ad_dt == date(2026, 7, 15)
    assert parse_ad_date("July 15, 2026") == date(2026, 7, 15)

    ok_finding = check_dual_date_consistency("2083/03/31", "July 15, 2026")
    assert ok_finding.ok

    bad_finding = check_dual_date_consistency("2083/03/31", "July 16, 2026")
    assert not bad_finding.ok and bad_finding.severity == "error"


def test_clause_conflict_detection():
    conflicts = check_clause_conflicts(
        "bid_validity_from",
        [
            {"section": "IFB Prose", "page": 7, "normalized_value": "bid_opening_date"},
            {"section": "IFB Summary Table", "page": 8, "normalized_value": "submission_deadline"},
        ],
    )
    assert len(conflicts) == 1
    assert not conflicts[0].ok
    assert "IFB Prose p.7" in conflicts[0].detail


def test_rules_yaml_loadable():
    root = Path(__file__).resolve().parents[1]
    goods = load_rules(root / "rules" / "rules_goods_ncb.yaml")
    works = load_rules(root / "rules" / "rules_works_ncb.yaml")
    assert "regimes" in goods and "average_bid_2083" in goods["regimes"]
    assert "sbd_structure" in works and works["bid_security"]["validity_days_beyond_bid_validity"] == 30
