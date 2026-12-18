"""Auto-filled draft Nepal NCB bidding form pack (.docx ZIP) built from Company Profile + tender fields."""
from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

from docx import Document
from docx.shared import Pt, RGBColor

from tender_app.company import get_profile
from tender_app.config import Settings
from tender_app.deadlines import _bs_date


def _val_or_verify(val: Any, label: str) -> str:
    txt = str(val or "").strip()
    return txt if txt else f"[VERIFY: {label}]"


def build_forms_pack_context(
    conn: sqlite3.Connection,
    *,
    tender_id: int,
    version_no: int | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    today = today or date.today()
    t_row = conn.execute("SELECT * FROM tenders WHERE id = ?", (tender_id,)).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")
    tender = dict(t_row)
    ver = version_no or int(tender["current_version"])
    profile = get_profile(conn)

    fields: dict[str, Any] = {}
    for r in conn.execute(
        "SELECT field_key, value_json, normalized_value FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
        (tender_id, ver),
    ).fetchall():
        fields[r["field_key"]] = json.loads(r["value_json"]) if r["value_json"] else r["normalized_value"]

    values = {
        "company_name": _val_or_verify(profile.get("legal_name"), "Bidder Legal Name"),
        "registration_no": _val_or_verify(profile.get("registration_no"), "Company Registration No."),
        "pan_vat": _val_or_verify(profile.get("pan_vat"), "PAN/VAT No."),
        "company_address": _val_or_verify(profile.get("address"), "Office Address"),
        "signatory_name": _val_or_verify(profile.get("signatory_name"), "Authorized Signatory"),
        "signatory_designation": _val_or_verify(profile.get("signatory_designation"), "Signatory Designation"),
        "bank_name_branch": _val_or_verify(profile.get("bank_name_branch"), "Issuing Bank Name & Branch"),
        "purchaser": _val_or_verify(fields.get("purchaser") or tender.get("purchaser"), "Procuring Entity"),
        "ifb_number": _val_or_verify(fields.get("ifb_number") or tender.get("ifb_number"), "IFB / Contract No."),
        "tender_title": _val_or_verify(fields.get("tender_title") or tender.get("title"), "Contract Title"),
        "bid_validity_days": _val_or_verify(fields.get("bid_validity_days"), "Bid Validity Days"),
        "bid_security_amount_npr": _val_or_verify(fields.get("bid_security_amount_npr"), "Bid Security Amount (NPR)"),
        "bid_security_valid_until": _val_or_verify(fields.get("bid_security_valid_until"), "Bid Security Validity"),
        "submission_deadline": _val_or_verify(fields.get("submission_deadline"), "Submission Deadline"),
        "today_ad": today.isoformat(),
        "today_bs": _bs_date(today),
    }
    missing = [k for k, v in values.items() if str(v).startswith("[VERIFY:")]
    return {
        "tender": tender,
        "version_no": ver,
        "values": values,
        "missing_keys": missing,
    }


def _new_styled_doc(heading: str, company_name: str, pan_vat: str) -> Document:
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(10.5)
    p = doc.add_paragraph()
    r = p.add_run(company_name)
    r.bold = True
    r.font.size = Pt(12.5)
    r.font.color.rgb = RGBColor(0x1E, 0x3A, 0x5F)
    p2 = doc.add_paragraph(f"PAN/VAT: {pan_vat}   |   DRAFT — REVIEW & SIGN BEFORE SUBMISSION")
    p2.runs[0].font.size = Pt(8.5)
    p2.runs[0].italic = True
    ph = doc.add_paragraph()
    rh = ph.add_run(heading)
    rh.bold = True
    rh.font.size = Pt(12)
    return doc


def _doc_to_bytes(doc: Document) -> bytes:
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_forms_pack_zip(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
    today: date | None = None,
) -> Path:
    """Create a ZIP containing 4 pre-filled draft Word (.docx) bidding forms."""
    ctx = build_forms_pack_context(conn, tender_id=tender_id, version_no=version_no, today=today)
    v = ctx["values"]
    settings.exports_dir.mkdir(parents=True, exist_ok=True)
    out_path = settings.exports_dir / f"forms_pack_tender_{tender_id}_v{ctx['version_no']}.zip"
    date_line = f"Date: {v['today_ad']}" + (f" ({v['today_bs']} BS)" if v["today_bs"] else "")

    # 1. Letter of Bid Draft
    d1 = _new_styled_doc("LETTER OF BID (DRAFT TEMPLATE)", v["company_name"], v["pan_vat"])
    d1.add_paragraph(date_line)
    d1.add_paragraph(f"IFB / Contract No.: {v['ifb_number']}\nTo: {v['purchaser']}")
    d1.add_paragraph(
        f"We, the undersigned ({v['company_name']}, Reg. No.: {v['registration_no']}), declare that:\n"
        f"(a) We have examined and have no reservations to the Bidding Document for \"{v['tender_title']}\".\n"
        f"(b) The total price of our Bid, excluding any discounts offered, is: [VERIFY: Total Bid Price in NPR, in figures and words].\n"
        f"(c) Our Bid shall remain valid for a period of {v['bid_validity_days']} days from the date fixed for bid opening/submission as stipulated in the BDS.\n"
        f"(d) We have attached a Bid Security in the amount of NPR {v['bid_security_amount_npr']} (valid: {v['bid_security_valid_until']}).\n"
        "(e) We understand this Bid, together with your written acceptance, shall constitute a binding contract."
    )
    d1.add_paragraph(f"\nAuthorized Signature: _______________________\nName: {v['signatory_name']} ({v['signatory_designation']})\nFor and on behalf of: {v['company_name']}")

    # 2. Bank Bid Security Request Letter
    d2 = _new_styled_doc("REQUEST FOR ISSUANCE OF BID SECURITY (BANK GUARANTEE)", v["company_name"], v["pan_vat"])
    d2.add_paragraph(date_line)
    d2.add_paragraph(f"To,\nThe Branch Manager,\n{v['bank_name_branch']}")
    d2.add_paragraph(
        f"Subject: Request to Issue Bid Security Guarantee — IFB No. {v['ifb_number']}\n\n"
        f"We request your bank to issue a Bid Security Bank Guarantee on behalf of {v['company_name']} "
        f"(PAN/VAT: {v['pan_vat']}) with the following details:\n"
        f"  • Beneficiary (Employer): {v['purchaser']}\n"
        f"  • Contract / Project: {v['tender_title']}\n"
        f"  • IFB / Tender No.: {v['ifb_number']}\n"
        f"  • Guarantee Amount: NPR {v['bid_security_amount_npr']}\n"
        f"  • Submission Deadline: {v['submission_deadline']}\n"
        f"  • Required Validity: {v['bid_security_valid_until']} (minimum 30 days beyond {v['bid_validity_days']}-day bid validity)"
    )
    d2.add_paragraph(f"\nYours sincerely,\n_______________________\n{v['company_name']}")

    # 3. Eligibility & Non-Blacklisting Declaration
    d3 = _new_styled_doc("DECLARATION OF ELIGIBILITY & NON-BLACKLISTING (DRAFT)", v["company_name"], v["pan_vat"])
    d3.add_paragraph(date_line)
    d3.add_paragraph(f"To: {v['purchaser']}\nContract: {v['tender_title']} (IFB No.: {v['ifb_number']})")
    d3.add_paragraph(
        f"I/We, {v['company_name']} (Company Reg. No.: {v['registration_no']}, PAN/VAT: {v['pan_vat']}), "
        "solemnly declare in accordance with the Public Procurement Act and Regulations of Nepal that:\n"
        "1. Our firm is legally eligible to participate in this procurement proceeding.\n"
        "2. We have no conflict of interest in this bidding process.\n"
        "3. Neither our firm nor any director/proprietor/JV partner has been blacklisted by PPMO, disqualified, "
        "or convicted of fraud/corruption related to public procurement.\n"
        "4. All documents, financial statements, and experience certificates submitted are true and accurate."
    )
    d3.add_paragraph(f"\nSignature & Company Stamp: _______________________\n{v['company_name']}")

    # 4. Power of Attorney Draft
    d4 = _new_styled_doc("POWER OF ATTORNEY (DRAFT TEMPLATE)", v["company_name"], v["pan_vat"])
    d4.add_paragraph(date_line)
    d4.add_paragraph(
        f"KNOW ALL MEN BY THESE PRESENTS that {v['company_name']} (Reg. No.: {v['registration_no']}), "
        "hereby appoints [VERIFY: Attorney Full Name, Citizenship/Passport No., Designation] as its true and "
        "lawful attorney to sign, submit, and act on its behalf in connection with:\n"
        f"  • Contract Title: {v['tender_title']}\n"
        f"  • IFB / Contract No.: {v['ifb_number']}\n"
        f"  • Procuring Entity: {v['purchaser']}\n\n"
        "All acts lawfully done by the said attorney in connection with this bid shall be binding on the company."
    )
    d4.add_paragraph("\nGranted by (Director/MD): _______________________\nAccepted by (Attorney): _______________________")

    files = [
        ("01_Letter_of_Bid_Draft.docx", _doc_to_bytes(d1)),
        ("02_Bank_Bid_Security_Request_Draft.docx", _doc_to_bytes(d2)),
        ("03_Eligibility_and_Non_Blacklisting_Declaration.docx", _doc_to_bytes(d3)),
        ("04_Power_of_Attorney_Draft.docx", _doc_to_bytes(d4)),
    ]
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files:
            zf.writestr(name, data)
    return out_path
