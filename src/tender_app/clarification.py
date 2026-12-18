"""Auto-draft formal Nepal NCB pre-bid clarification letters (.docx + structured preview)."""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from docx import Document
from docx.shared import Pt, RGBColor

from tender_app.company import get_profile
from tender_app.config import Settings
from tender_app.deadlines import _bs_date, build_timeline
from tender_app.readiness import evaluate_readiness


def build_clarification_data(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Assemble structured pre-bid clarification queries from open alerts & missing critical fields."""
    today = today or date.today()
    t_row = conn.execute("SELECT * FROM tenders WHERE id = ?", (tender_id,)).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")
    tender = dict(t_row)
    ver = version_no or int(tender["current_version"])

    fields: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT * FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
        (tender_id, ver),
    ).fetchall():
        d = dict(r)
        d["value"] = json.loads(d["value_json"]) if d.get("value_json") else None
        fields[d["field_key"]] = d

    alerts = [
        dict(r)
        for r in conn.execute(
            """
            SELECT * FROM alerts
            WHERE tender_id = ? AND version_no = ? AND resolved = 0
            ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, id ASC
            """,
            (tender_id, ver),
        ).fetchall()
    ]

    readiness = evaluate_readiness(conn, settings, tender_id, ver)
    timeline = build_timeline(conn, settings, tender_id=tender_id, version_no=ver, today=today)
    profile = get_profile(conn)

    clar_milestone = next((m for m in timeline["milestones"] if m["key"] == "clarification_cutoff"), None)
    sub_milestone = next((m for m in timeline["milestones"] if m["key"] == "submission_deadline"), None)

    queries: list[dict[str, Any]] = []
    seen_titles: set[str] = set()

    # 1. Clause conflicts and open error/warning alerts
    for a in alerts:
        atype = str(a.get("alert_type") or "")
        title = str(a.get("title") or "").strip()
        detail = str(a.get("detail") or "").strip()
        sev = str(a.get("severity") or "info")
        if sev == "info" and "cost estimate" not in title.lower():
            continue
        if title.lower() in seen_titles:
            continue
        seen_titles.add(title.lower())

        fkey = a.get("field_key")
        clause = ""
        page_ref = ""
        if fkey and fkey in fields:
            clause = str(fields[fkey].get("clause") or "")
            pno = fields[fkey].get("page_no")
            page_ref = f"p.{pno}" if pno else ""
        if a.get("page_no") and not page_ref:
            page_ref = f"p.{a['page_no']}"

        if atype == "conflict":
            question = (
                f"There appears to be conflicting information regarding {fkey or title}: {detail} "
                "Please confirm which stipulation governs and issue an addendum/corrigendum if required."
            )
            action = "Confirm governing clause"
        elif atype == "dual_pass_disagreement":
            question = (
                f"Please clarify the exact requirement for {fkey or title}. "
                f"Ambiguity observed: {detail}"
            )
            action = "Provide exact wording"
        elif atype == "quote_ungrounded":
            question = (
                f"Please confirm the applicable clause and exact specification for {fkey or title}."
            )
            action = "Clarify clause/value"
        elif atype == "boq_mismatch":
            question = (
                f"A discrepancy was noted in the Bill of Quantities / Price Schedule: {detail} "
                "Please confirm the correct quantity/rate/total basis."
            )
            action = "Confirm BOQ figures"
        else:
            question = f"Please clarify the following point: {title}. {detail}"
            action = "Confirm requirement"

        queries.append(
            {
                "sn": len(queries) + 1,
                "severity": sev,
                "alert_type": atype or "clarification",
                "reference": clause or (fkey or title),
                "page": page_ref or "-",
                "question": question,
                "requested_action": action,
            }
        )

    # 2. Missing critical fields
    for b in readiness.hard_blockers:
        if b.get("kind") == "critical_missing":
            detail = str(b.get("detail") or "")
            queries.append(
                {
                    "sn": len(queries) + 1,
                    "severity": "warning",
                    "alert_type": "missing_critical",
                    "reference": "Bidding Document (General)",
                    "page": "-",
                    "question": (
                        f"The following key bidding parameter(s) were not clearly located in the issued document: {detail}. "
                        "Please confirm where these are specified or provide the applicable values."
                    ),
                    "requested_action": "Confirm missing values",
                }
            )

    purchaser = (
        (fields.get("purchaser") or {}).get("value")
        or tender.get("purchaser")
        or "[Procuring Entity / Employer]"
    )
    ifb_no = (
        (fields.get("ifb_number") or {}).get("value")
        or tender.get("ifb_number")
        or "[IFB / Contract No.]"
    )
    contract_title = (
        (fields.get("tender_title") or {}).get("value")
        or tender.get("title")
        or "[Contract Title]"
    )

    return {
        "tender": tender,
        "version_no": ver,
        "today_ad": today.isoformat(),
        "today_bs": _bs_date(today),
        "company_name": profile.get("legal_name") or "[Bidder Legal Name]",
        "company_pan": profile.get("pan_vat") or "[PAN/VAT No.]",
        "company_address": profile.get("address") or "",
        "company_phone": profile.get("phone") or "",
        "company_email": profile.get("email") or "",
        "signatory_name": profile.get("signatory_name") or "[Authorized Signatory Name]",
        "signatory_designation": profile.get("signatory_designation") or "[Designation]",
        "purchaser": str(purchaser),
        "ifb_number": str(ifb_no),
        "contract_title": str(contract_title),
        "clarification_cutoff": clar_milestone,
        "submission_deadline": sub_milestone,
        "queries": queries,
    }


def export_clarification_docx(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
    today: date | None = None,
) -> Path:
    """Generate a formal Word (.docx) Pre-Bid Clarification Letter and return its path."""
    ctx = build_clarification_data(conn, settings, tender_id=tender_id, version_no=version_no, today=today)
    settings.exports_dir.mkdir(parents=True, exist_ok=True)
    out_path = settings.exports_dir / f"clarification_tender_{tender_id}_v{ctx['version_no']}.docx"

    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(10.5)

    # Header block
    p_comp = doc.add_paragraph()
    r = p_comp.add_run(ctx["company_name"])
    r.bold = True
    r.font.size = Pt(13)
    r.font.color.rgb = RGBColor(0x1E, 0x3A, 0x5F)
    contact_parts = [p for p in (ctx["company_address"], ctx["company_phone"], ctx["company_email"]) if p]
    contact_line = f"PAN/VAT: {ctx['company_pan']}" + (f"  |  {'  |  '.join(contact_parts)}" if contact_parts else "")
    p_sub = doc.add_paragraph(f"{contact_line}  |  Ref: [Outgoing Letter Ref.]")
    p_sub.runs[0].font.size = Pt(9.5)

    doc.add_paragraph(
        f"Date: {ctx['today_ad']}" + (f" ({ctx['today_bs']} BS)" if ctx["today_bs"] else "")
    )
    doc.add_paragraph(f"To,\nThe Project Manager / Procurement Unit,\n{ctx['purchaser']}")

    p_subj = doc.add_paragraph()
    rs = p_subj.add_run(
        f"Subject: Request for Pre-Bid Clarification — {ctx['contract_title']} (IFB No.: {ctx['ifb_number']})"
    )
    rs.bold = True

    doc.add_paragraph("Dear Sir/Madam,")
    intro = (
        f"With reference to the Invitation for Bids No. {ctx['ifb_number']} for "
        f"\"{ctx['contract_title']}\", we respectfully request your kind clarification on the "
        "following points observed during our review of the Bidding Document:"
    )
    doc.add_paragraph(intro)

    if ctx["clarification_cutoff"]:
        cm = ctx["clarification_cutoff"]
        p_cut = doc.add_paragraph()
        rc = p_cut.add_run(
            f"Note — Estimated Clarification Cutoff: {cm['date']}"
            + (f" ({cm['bs_date']} BS)" if cm.get("bs_date") else "")
        )
        rc.italic = True
        rc.font.size = Pt(9.5)

    if ctx["queries"]:
        table = doc.add_table(rows=1, cols=5)
        table.style = "Table Grid"
        hdrs = ["S.N.", "Clause / Ref", "Page", "Clarification Query", "Requested Action"]
        for i, h in enumerate(hdrs):
            cell = table.rows[0].cells[i]
            cell.text = h
            for para in cell.paragraphs:
                for run in para.runs:
                    run.bold = True
                    run.font.size = Pt(9.5)
        for q in ctx["queries"]:
            row = table.add_row().cells
            row[0].text = str(q["sn"])
            row[1].text = str(q["reference"])
            row[2].text = str(q["page"])
            row[3].text = str(q["question"])
            row[4].text = str(q["requested_action"])
    else:
        doc.add_paragraph(
            "No open conflicts, warnings, or missing critical fields were detected for this version. "
            "Add any manual technical or commercial queries here before submitting."
        )

    doc.add_paragraph("")
    doc.add_paragraph(
        "We kindly request your written response / addendum through the PPMO e-GP portal "
        "(www.bolpatra.gov.np/egp) at your earliest convenience so we can prepare a responsive bid."
    )
    doc.add_paragraph(
        f"\nYours faithfully,\n\n____________________________\n{ctx['signatory_name']}\n{ctx['signatory_designation']}\n{ctx['company_name']}"
    )

    doc.save(str(out_path))
    return out_path
