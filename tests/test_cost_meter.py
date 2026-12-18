import pytest

from tender_app.cost_meter import (
    BudgetExceededError,
    ensure_within_budget,
    estimate_cost_usd,
    get_monthly_spend,
    record_api_usage,
)
from tender_app.db import db_session, init_db


def test_cost_meter_logs_and_enforces_cap(tmp_path):
    db_path = tmp_path / "cost_test.db"
    init_db(db_path)

    with db_session(db_path) as conn:
        # 1M input + 100k output on gpt-4o-mini = $0.15 + $0.06 = $0.21
        est = estimate_cost_usd("gpt-4o-mini", input_tokens=1_000_000, output_tokens=100_000)
        assert abs(est - 0.21) < 1e-6

        summary = ensure_within_budget(conn, monthly_cap_usd=0.50, projected_cost_usd=est, month_key="2026-12")
        assert summary.total_cost_usd == 0.0

        recorded = record_api_usage(
            conn,
            model="gpt-4o-mini",
            purpose="extract_bds",
            input_tokens=1_000_000,
            output_tokens=100_000,
            month_key="2026-12",
        )
        assert abs(recorded - 0.21) < 1e-6

        after = get_monthly_spend(conn, month_key="2026-12")
        assert after.call_count == 1
        assert abs(after.total_cost_usd - 0.21) < 1e-6

        # Projecting another $0.35 would total $0.56 > $0.50 cap -> must block
        with pytest.raises(BudgetExceededError):
            ensure_within_budget(conn, monthly_cap_usd=0.50, projected_cost_usd=0.35, month_key="2026-12")
