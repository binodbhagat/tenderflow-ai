"""Unified multi-tender deadline calendar (month grid, agenda, and RFC 5545 .ics export)."""
from __future__ import annotations

import calendar
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any

from tender_app.config import Settings
from tender_app.deadlines import _bs_date, build_timeline

_MONTH_NAMES = [
    "", "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def _ics_escape(text: str) -> str:
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def collect_all_calendar_events(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int | None = None,
    event_key: str = "",
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Collect milestone events across all tenders (or a single tender), sorted chronologically."""
    today = today or date.today()
    sql = "SELECT id, title, ifb_number, purchaser, review_status FROM tenders"
    params: list[Any] = []
    if tender_id is not None:
        sql += " WHERE id = ?"
        params.append(tender_id)
    sql += " ORDER BY id ASC"

    events: list[dict[str, Any]] = []
    for row in conn.execute(sql, params).fetchall():
        t = dict(row)
        tid = int(t["id"])
        try:
            tl = build_timeline(conn, settings, tender_id=tid, today=today)
        except Exception:
            continue
        for m in tl.get("milestones", []):
            if event_key and m.get("key") != event_key:
                continue
            d_str = str(m.get("date") or "")
            if len(d_str) != 10:
                continue
            events.append(
                {
                    "tender_id": tid,
                    "tender_title": t["title"],
                    "ifb_number": t.get("ifb_number") or "",
                    "purchaser": t.get("purchaser") or "",
                    "review_status": t.get("review_status") or "",
                    "key": m["key"],
                    "label": m["label"],
                    "date": d_str,
                    "bs_date": m.get("bs_date") or "",
                    "source": m.get("source") or "",
                    "detail": m.get("detail") or "",
                    "days_left": int(m["days_left"]),
                    "passed": bool(m["passed"]),
                }
            )

    events.sort(key=lambda e: (e["date"], e["tender_id"], e["key"]))
    return events


def build_month_calendar(
    events: list[dict[str, Any]],
    *,
    year: int | None = None,
    month: int | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Build a Sun-Sat month grid populated with milestone events and prev/next navigation."""
    today = today or date.today()
    if year is None or month is None:
        # Default to the month of the next upcoming event if any, else current month
        upcoming = [e for e in events if not e["passed"]]
        if upcoming:
            d0 = date.fromisoformat(upcoming[0]["date"])
            year, month = d0.year, d0.month
        elif events:
            d0 = date.fromisoformat(events[-1]["date"])
            year, month = d0.year, d0.month
        else:
            year, month = today.year, today.month

    month = max(1, min(12, int(month)))
    year = max(2000, min(2100, int(year)))

    by_date: dict[str, list[dict[str, Any]]] = {}
    for ev in events:
        by_date.setdefault(ev["date"], []).append(ev)

    cal = calendar.Calendar(firstweekday=6)  # Sunday first (familiar in Nepal)
    weeks: list[list[dict[str, Any]]] = []
    for week in cal.monthdatescalendar(year, month):
        week_cells: list[dict[str, Any]] = []
        for day_obj in week:
            iso = day_obj.isoformat()
            week_cells.append(
                {
                    "iso": iso,
                    "day": day_obj.day,
                    "bs_date": _bs_date(day_obj),
                    "in_month": day_obj.month == month,
                    "is_today": day_obj == today,
                    "is_saturday": day_obj.weekday() == 5,
                    "events": by_date.get(iso, []),
                }
            )
        weeks.append(week_cells)

    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)

    first_day = date(year, month, 1)
    last_day = date(year, month, calendar.monthrange(year, month)[1])
    bs_span = f"{_bs_date(first_day)} – {_bs_date(last_day)}"

    month_event_count = sum(
        1 for ev in events if ev["date"].startswith(f"{year:04d}-{month:02d}-")
    )

    return {
        "year": year,
        "month": month,
        "month_name": _MONTH_NAMES[month],
        "bs_span": bs_span,
        "prev_year": prev_y,
        "prev_month": prev_m,
        "next_year": next_y,
        "next_month": next_m,
        "weeks": weeks,
        "month_event_count": month_event_count,
        "total_event_count": len(events),
    }


def export_calendar_ics(events: list[dict[str, Any]]) -> bytes:
    """Export milestone events as an RFC 5545 .ics calendar file with 3-day and 1-day reminders."""
    now_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Nepal NCB Tender Assistant//Deadline Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Nepal NCB Tender Deadlines",
    ]
    for ev in events:
        d = date.fromisoformat(ev["date"])
        d_next = d + timedelta(days=1)
        uid = f"tender-{ev['tender_id']}-{ev['key']}-{ev['date']}@nepal-ncb-assistant"
        summary = f"[{ev['ifb_number'] or f'Tender #{ev['tender_id']}'}] {ev['label']} — {ev['tender_title']}"
        desc = f"{ev['detail']} | BS: {ev['bs_date']} | Agency: {ev['purchaser']}"
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{now_stamp}",
                f"DTSTART;VALUE=DATE:{d.strftime('%Y%m%d')}",
                f"DTEND;VALUE=DATE:{d_next.strftime('%Y%m%d')}",
                f"SUMMARY:{_ics_escape(summary)}",
                f"DESCRIPTION:{_ics_escape(desc)}",
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{_ics_escape(ev['label'])} in 3 days",
                "TRIGGER:-P3D",
                "END:VALARM",
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{_ics_escape(ev['label'])} tomorrow",
                "TRIGGER:-P1D",
                "END:VALARM",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")
