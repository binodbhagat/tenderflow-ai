"""OpenAI API token/vision cost meter with SQLite persistence and monthly budget cap."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from tender_app.db import utc_now_iso

# USD per 1,000,000 tokens (standard public list rates; overrideable per deployment).
OPENAI_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "gpt-4o-mini": {"input": 0.15, "cached_input": 0.075, "output": 0.60},
    "gpt-4o": {"input": 2.50, "cached_input": 1.25, "output": 10.00},
    "gpt-4.1-mini": {"input": 0.40, "cached_input": 0.10, "output": 1.60},
    "gpt-4.1": {"input": 2.00, "cached_input": 0.50, "output": 8.00},
}

DEFAULT_PRICING = {"input": 2.50, "cached_input": 1.25, "output": 10.00}


class BudgetExceededError(RuntimeError):
    """Raised when a cloud API call would exceed the configured monthly spend cap."""


@dataclass(frozen=True)
class MonthlySpendSummary:
    month_key: str
    total_cost_usd: float
    total_input_tokens: int
    total_output_tokens: int
    total_cached_tokens: int
    total_image_pages: int
    call_count: int


def current_month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def estimate_cost_usd(
    model: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
) -> float:
    rates = OPENAI_PRICING_PER_1M.get(model, DEFAULT_PRICING)
    billable_uncached = max(0, input_tokens - cached_tokens)
    cost = (
        (billable_uncached / 1_000_000.0) * rates["input"]
        + (cached_tokens / 1_000_000.0) * rates["cached_input"]
        + (output_tokens / 1_000_000.0) * rates["output"]
    )
    return round(cost, 6)


def get_monthly_spend(conn: sqlite3.Connection, month_key: str | None = None) -> MonthlySpendSummary:
    mk = month_key or current_month_key()
    row = conn.execute(
        """
        SELECT
            COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd,
            COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
            COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
            COALESCE(SUM(cached_tokens), 0) AS total_cached_tokens,
            COALESCE(SUM(image_pages), 0) AS total_image_pages,
            COUNT(*) AS call_count
        FROM api_usage
        WHERE month_key = ?
        """,
        (mk,),
    ).fetchone()
    return MonthlySpendSummary(
        month_key=mk,
        total_cost_usd=round(float(row["total_cost_usd"]), 6),
        total_input_tokens=int(row["total_input_tokens"]),
        total_output_tokens=int(row["total_output_tokens"]),
        total_cached_tokens=int(row["total_cached_tokens"]),
        total_image_pages=int(row["total_image_pages"]),
        call_count=int(row["call_count"]),
    )


def ensure_within_budget(
    conn: sqlite3.Connection,
    *,
    monthly_cap_usd: float,
    projected_cost_usd: float = 0.0,
    month_key: str | None = None,
) -> MonthlySpendSummary:
    summary = get_monthly_spend(conn, month_key=month_key)
    if summary.total_cost_usd + projected_cost_usd > monthly_cap_usd + 1e-9:
        raise BudgetExceededError(
            f"OpenAI monthly cap (${monthly_cap_usd:.2f}) reached/exceeded for {summary.month_key}: "
            f"spent=${summary.total_cost_usd:.4f}, projected=+${projected_cost_usd:.4f}."
        )
    return summary


def record_api_usage(
    conn: sqlite3.Connection,
    *,
    model: str,
    purpose: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    image_pages: int = 0,
    tender_id: int | None = None,
    provider: str = "openai",
    cost_usd: float | None = None,
    month_key: str | None = None,
) -> float:
    mk = month_key or current_month_key()
    computed_cost = (
        cost_usd
        if cost_usd is not None
        else estimate_cost_usd(
            model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
        )
    )
    conn.execute(
        """
        INSERT INTO api_usage (
            tender_id, provider, model, purpose,
            input_tokens, output_tokens, cached_tokens,
            image_pages, cost_usd, month_key, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tender_id,
            provider,
            model,
            purpose,
            input_tokens,
            output_tokens,
            cached_tokens,
            image_pages,
            computed_cost,
            mk,
            utc_now_iso(),
        ),
    )
    return computed_cost
