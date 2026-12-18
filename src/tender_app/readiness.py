"""Single tender readiness model: critical fields, conflicts, checklist, and BOQ integrity."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tender_app.boq_audit import reconcile_boq
from tender_app.config import Settings
from tender_app.db import utc_now_iso

VERIFIED_FIELD_STATUSES = {"VERIFIED", "EDITED"}


@dataclass(frozen=True)
class ReadinessReport:
    tender_id: int
    version_no: int
    review_status: str
    ready: bool
    hard_blockers: list[dict[str, Any]]
    review_blockers: list[dict[str, Any]]
    critical_total: int
    critical_missing: int
    critical_unverified: int
    open_errors: int
    open_warnings: int
    mandatory_pending: int
    boq_unreviewed: int
    boq_issues: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "review_status": self.review_status,
            "ready": self.ready,
            "hard_blockers": self.hard_blockers,
            "review_blockers": self.review_blockers,
            "critical_total": self.critical_total,
            "critical_missing": self.critical_missing,
            "critical_unverified": self.critical_unverified,
            "open_errors": self.open_errors,
            "open_warnings": self.open_warnings,
            "mandatory_pending": self.mandatory_pending,
            "boq_unreviewed": self.boq_unreviewed,
            "boq_issues": self.boq_issues,
        }


def _schema_field_props(settings: Settings) -> dict[str, Any]:
    raw = json.loads((Path(settings.schemas_dir) / "tender_schema_v2.json").read_text(encoding="utf-8"))
    return raw.get("properties", {}).get("fields", {}).get("properties", {})


def load_schema_field_keys(settings: Settings) -> list[str]:
    return list(_schema_field_props(settings).keys())


def load_critical_field_keys(settings: Settings) -> list[str]:
    props = _schema_field_props(settings)
    return [k for k, v in props.items() if isinstance(v, dict) and v.get("x-critical")]


def evaluate_readiness(
    conn: sqlite3.Connection,
    settings: Settings,
    tender_id: int,
    version_no: int | None = None,
) -> ReadinessReport:
    t_row = conn.execute("SELECT current_version FROM tenders WHERE id = ?", (tender_id,)).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")
    ver = version_no or int(t_row["current_version"])

    critical_keys = load_critical_field_keys(settings)
    field_rows = {
        r["field_key"]: dict(r)
        for r in conn.execute(
            "SELECT field_key, status, reviewed_by_human FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
            (tender_id, ver),
        ).fetchall()
    }
    missing = [k for k in critical_keys if k not in field_rows]
    unverified = [
        f"{k} ({field_rows[k]['status']})"
        for k in critical_keys
        if k in field_rows and field_rows[k]["status"] not in VERIFIED_FIELD_STATUSES
    ]

    alerts = [
        dict(r)
        for r in conn.execute(
            """
            SELECT severity, title, detail FROM alerts
            WHERE tender_id = ? AND version_no = ? AND resolved = 0
            ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, id ASC
            """,
            (tender_id, ver),
        ).fetchall()
    ]
    errors = [a for a in alerts if a["severity"] == "error"]
    warnings = [a for a in alerts if a["severity"] == "warning"]

    checklist_rows = conn.execute(
        """
        SELECT name, status FROM checklist_items
        WHERE tender_id = ? AND version_no = ? AND mandatory = 1 AND status NOT IN ('ready', 'not_applicable')
        ORDER BY id ASC
        """,
        (tender_id, ver),
    ).fetchall()
    mandatory_pending = len(checklist_rows)

    boq = reconcile_boq(conn, tender_id, ver)

    hard: list[dict[str, Any]] = []
    if missing:
        hard.append({
            "kind": "critical_missing",
            "title": f"{len(missing)} required field(s) not found",
            "detail": ", ".join(missing),
        })
    if unverified:
        hard.append({
            "kind": "critical_unverified",
            "title": f"{len(unverified)} required field(s) need verification",
            "detail": ", ".join(unverified),
        })
    for a in errors:
        hard.append({"kind": "alert_error", "title": a["title"], "detail": a["detail"]})

    review: list[dict[str, Any]] = []
    for a in warnings:
        review.append({"kind": "alert_warning", "title": a["title"], "detail": a["detail"]})
    if mandatory_pending:
        names = ", ".join(r["name"] for r in checklist_rows[:8])
        more = "" if mandatory_pending <= 8 else f" (+{mandatory_pending - 8} more)"
        review.append({
            "kind": "checklist_pending",
            "title": f"{mandatory_pending} mandatory checklist item(s) not ready",
            "detail": names + more,
        })
    if boq["unreviewed_items"]:
        review.append({
            "kind": "boq_unreviewed",
            "title": f"{boq['unreviewed_items']} BOQ item(s) not reviewed",
            "detail": "Mark each BOQ row OK in the BOQ tab after checking it against the source.",
        })
    if boq["issue_count"]:
        details = "; ".join(
            f"{i['schedule']}: {i['detail']}" for i in boq["issues"][:5]
        )
        more = "" if boq["issue_count"] <= 5 else f" (+{boq['issue_count'] - 5} more)"
        review.append({
            "kind": "boq_issue",
            "title": f"{boq['issue_count']} BOQ reconciliation issue(s)",
            "detail": details + more,
        })

    if hard:
        status = "has_conflicts"
    elif review:
        status = "needs_review"
    else:
        status = "verified"

    return ReadinessReport(
        tender_id=tender_id,
        version_no=ver,
        review_status=status,
        ready=not hard and not review,
        hard_blockers=hard,
        review_blockers=review,
        critical_total=len(critical_keys),
        critical_missing=len(missing),
        critical_unverified=len(unverified),
        open_errors=len(errors),
        open_warnings=len(warnings),
        mandatory_pending=mandatory_pending,
        boq_unreviewed=int(boq["unreviewed_items"]),
        boq_issues=int(boq["issue_count"]),
    )


def refresh_review_status(
    conn: sqlite3.Connection,
    settings: Settings,
    tender_id: int,
    version_no: int | None = None,
) -> ReadinessReport:
    report = evaluate_readiness(conn, settings, tender_id, version_no)
    conn.execute(
        "UPDATE tenders SET review_status = ?, updated_at = ? WHERE id = ?",
        (report.review_status, utc_now_iso(), tender_id),
    )
    return report
