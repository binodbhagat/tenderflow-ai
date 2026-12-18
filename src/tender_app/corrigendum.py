"""Corrigendum v(n-1) -> v(n) comparison and diff alert generator."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from tender_app.db import log_audit, utc_now_iso


@dataclass(frozen=True)
class FieldDiff:
    field_key: str
    change_type: str   # added | removed | modified
    old_value: str | None
    new_value: str | None
    old_page: int | None
    new_page: int | None


@dataclass(frozen=True)
class BOQDiff:
    item_key: str
    change_type: str   # added | removed | modified
    old_qty: str | None
    new_qty: str | None
    old_unit: str | None
    new_unit: str | None


@dataclass(frozen=True)
class CorrigendumDiffReport:
    tender_id: int
    from_version: int
    to_version: int
    field_diffs: list[FieldDiff]
    boq_diffs: list[BOQDiff]
    checklist_added: list[str]


def compare_tender_versions(
    conn: sqlite3.Connection,
    *,
    tender_id: int,
    from_version: int,
    to_version: int,
    write_alerts: bool = True,
) -> CorrigendumDiffReport:
    """Compare two extracted versions of the same tender and optionally record diff alerts."""
    old_fields = {
        r["field_key"]: dict(r)
        for r in conn.execute(
            "SELECT * FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
            (tender_id, from_version),
        ).fetchall()
    }
    new_fields = {
        r["field_key"]: dict(r)
        for r in conn.execute(
            "SELECT * FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
            (tender_id, to_version),
        ).fetchall()
    }

    field_diffs: list[FieldDiff] = []
    for key in sorted(set(old_fields.keys()) | set(new_fields.keys())):
        o = old_fields.get(key)
        n = new_fields.get(key)
        if o is None and n is not None:
            field_diffs.append(
                FieldDiff(
                    field_key=key,
                    change_type="added",
                    old_value=None,
                    new_value=_display_val(n),
                    old_page=None,
                    new_page=n.get("page_no"),
                )
            )
        elif o is not None and n is None:
            field_diffs.append(
                FieldDiff(
                    field_key=key,
                    change_type="removed",
                    old_value=_display_val(o),
                    new_value=None,
                    old_page=o.get("page_no"),
                    new_page=None,
                )
            )
        elif o is not None and n is not None:
            o_norm = str(o.get("normalized_value") or _display_val(o) or "")
            n_norm = str(n.get("normalized_value") or _display_val(n) or "")
            if o_norm != n_norm:
                field_diffs.append(
                    FieldDiff(
                        field_key=key,
                        change_type="modified",
                        old_value=_display_val(o),
                        new_value=_display_val(n),
                        old_page=o.get("page_no"),
                        new_page=n.get("page_no"),
                    )
                )

    old_boq = _boq_map(conn, tender_id, from_version)
    new_boq = _boq_map(conn, tender_id, to_version)
    boq_diffs: list[BOQDiff] = []
    for key in sorted(set(old_boq.keys()) | set(new_boq.keys())):
        ob = old_boq.get(key)
        nb = new_boq.get(key)
        if ob is None and nb is not None:
            boq_diffs.append(BOQDiff(key, "added", None, nb["qty"], None, nb["unit"]))
        elif ob is not None and nb is None:
            boq_diffs.append(BOQDiff(key, "removed", ob["qty"], None, ob["unit"], None))
        elif ob is not None and nb is not None:
            if (ob["qty"] != nb["qty"]) or ((ob["unit"] or "").lower() != (nb["unit"] or "").lower()):
                boq_diffs.append(BOQDiff(key, "modified", ob["qty"], nb["qty"], ob["unit"], nb["unit"]))

    old_chk = {
        r["name"].strip().lower()
        for r in conn.execute(
            "SELECT name FROM checklist_items WHERE tender_id = ? AND version_no = ?",
            (tender_id, from_version),
        ).fetchall()
    }
    new_chk_rows = conn.execute(
        "SELECT name FROM checklist_items WHERE tender_id = ? AND version_no = ?",
        (tender_id, to_version),
    ).fetchall()
    checklist_added = [r["name"] for r in new_chk_rows if r["name"].strip().lower() not in old_chk]

    if write_alerts:
        conn.execute(
            "DELETE FROM alerts WHERE tender_id = ? AND version_no = ? AND alert_type = 'corrigendum_diff'",
            (tender_id, to_version),
        )
        now = utc_now_iso()
        for fd in field_diffs:
            conn.execute(
                """
                INSERT INTO alerts (
                    tender_id, version_no, severity, alert_type,
                    field_key, title, detail, created_at
                ) VALUES (?, ?, 'warning', 'corrigendum_diff', ?, ?, ?, ?)
                """,
                (
                    tender_id,
                    to_version,
                    fd.field_key,
                    f"Corrigendum v{from_version} -> v{to_version}: {fd.field_key} {fd.change_type}",
                    f"Old: {fd.old_value!r} (p.{fd.old_page}) -> New: {fd.new_value!r} (p.{fd.new_page})",
                    now,
                ),
            )
        for bd in boq_diffs:
            conn.execute(
                """
                INSERT INTO alerts (
                    tender_id, version_no, severity, alert_type,
                    field_key, title, detail, created_at
                ) VALUES (?, ?, 'warning', 'corrigendum_diff', 'boq', ?, ?, ?)
                """,
                (
                    tender_id,
                    to_version,
                    f"BOQ item {bd.change_type}: {bd.item_key}",
                    f"Qty {bd.old_qty} {bd.old_unit or ''} -> {bd.new_qty} {bd.new_unit or ''}".strip(),
                    now,
                ),
            )

        log_audit(
            conn,
            tender_id=tender_id,
            action="compare_versions",
            entity_type="tender",
            entity_id=str(tender_id),
            new_value={
                "from_version": from_version,
                "to_version": to_version,
                "field_diffs": len(field_diffs),
                "boq_diffs": len(boq_diffs),
                "checklist_added": len(checklist_added),
            },
            actor="corrigendum",
        )

    return CorrigendumDiffReport(
        tender_id=tender_id,
        from_version=from_version,
        to_version=to_version,
        field_diffs=field_diffs,
        boq_diffs=boq_diffs,
        checklist_added=checklist_added,
    )


def _display_val(row: dict[str, Any]) -> str | None:
    raw = row.get("value_json")
    if raw is None:
        return None
    try:
        val = json.loads(raw)
        return str(val) if val is not None else None
    except json.JSONDecodeError:
        return str(raw)


def _boq_map(conn: sqlite3.Connection, tender_id: int, version_no: int) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT item_no, description, qty, unit FROM boq_items WHERE tender_id = ? AND version_no = ?",
        (tender_id, version_no),
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        item_no = (r["item_no"] or "").strip()
        desc = " ".join(str(r["description"]).split())
        key = f"{item_no}: {desc[:80]}" if item_no else desc[:80]
        out[key] = {"qty": r["qty"], "unit": r["unit"]}
    return out
