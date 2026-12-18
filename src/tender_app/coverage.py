"""Page-level extraction coverage tracking so skipped pages and sections are visible."""
from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Mapping


def record_coverage(
    conn: sqlite3.Connection,
    *,
    tender_id: int,
    version_no: int,
    pages: Iterable[Mapping[str, Any]],
    included_keys: set[tuple[int, int]],
    included_reason: str = "selected",
    skipped_reason_for: dict[tuple[int, int], str] | None = None,
    default_skipped_reason: str = "section_not_routed",
) -> None:
    reason_overrides = skipped_reason_for or {}
    conn.execute(
        "DELETE FROM extraction_coverage WHERE tender_id = ? AND version_no = ?",
        (tender_id, version_no),
    )
    rows = []
    for p in pages:
        key = (int(p["file_id"]), int(p["page_no"]))
        included = key in included_keys
        if included:
            reason = included_reason
        else:
            reason = reason_overrides.get(key, default_skipped_reason)
        rows.append(
            (
                tender_id,
                version_no,
                key[0],
                key[1],
                str(p.get("section_code") or "OTHER"),
                1 if included else 0,
                reason,
            )
        )
    if rows:
        conn.executemany(
            """
            INSERT INTO extraction_coverage (
                tender_id, version_no, file_id, page_no, section_code, included, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


def get_coverage_summary(conn: sqlite3.Connection, tender_id: int, version_no: int) -> dict[str, Any]:
    rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT file_id, page_no, section_code, included, reason
            FROM extraction_coverage
            WHERE tender_id = ? AND version_no = ?
            ORDER BY file_id ASC, page_no ASC
            """,
            (tender_id, version_no),
        ).fetchall()
    ]
    included = sum(1 for r in rows if r["included"])
    skipped_by_reason: dict[str, int] = {}
    for r in rows:
        if not r["included"]:
            skipped_by_reason[r["reason"]] = skipped_by_reason.get(r["reason"], 0) + 1
    skipped_pages = [
        {
            "file_id": r["file_id"],
            "page_no": r["page_no"],
            "section_code": r["section_code"],
            "reason": r["reason"],
        }
        for r in rows
        if not r["included"]
    ][:200]
    return {
        "total_pages": len(rows),
        "included_pages": included,
        "skipped_pages": len(rows) - included,
        "skipped_by_reason": skipped_by_reason,
        "skipped_list": skipped_pages,
    }
