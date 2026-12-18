"""Deterministic SBD submission checklist generator & enricher."""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from tender_app.config import Settings
from tender_app.db import log_audit
from tender_app.validators import load_rules

_COMMON_DOMESTIC_DOCS = [
    ("Firm / Company Registration Certificate", "certificate", True, "Section III Eligibility"),
    ("Business Registration Licence", "certificate", True, "Section III Eligibility"),
    ("VAT and PAN Registration Certificate", "certificate", True, "Section III Eligibility"),
    ("Tax Clearance Certificate / Return Evidence", "certificate", True, "Section III Eligibility"),
    ("Bid Document Fee Deposit Voucher", "financial", True, "IFB / e-GP"),
    ("Bid Security (Bank Guarantee / Cash Deposit Voucher)", "security", True, "ITB 19.1 / 21.1"),
    ("Power of Attorney / Authorization to Sign Bid", "authorization", True, "ITB 20.2 / 22"),
    ("Joint Venture Agreement (if bidding as JV)", "other", False, "ITB 4.2"),
]

_FORM_PATTERNS: list[tuple[re.Pattern[str], str, str, str]] = [
    (re.compile(r"(?i)\bletter\s+of\s+technical\s+bid\b"), "Letter of Technical Bid", "form", "Section IV"),
    (re.compile(r"(?i)\bletter\s+of\s+price\s+bid\b"), "Letter of Price Bid", "form", "Section IV"),
    (re.compile(r"(?i)\bletter\s+of\s+bid\b"), "Letter of Bid", "form", "Section IV"),
    (re.compile(r"(?i)\bELI[\s\-]?1\b"), "Form ELI-1: Bidder Information Sheet", "form", "Section IV"),
    (re.compile(r"(?i)\bELI[\s\-]?2\b"), "Form ELI-2: JV Partner Information Sheet", "form", "Section IV"),
    (re.compile(r"(?i)\bFIN[\s\-]?1\b"), "Form FIN-1: Historical Financial Performance", "financial", "Section IV"),
    (re.compile(r"(?i)\bFIN[\s\-]?2\b"), "Form FIN-2: Average Annual Turnover", "financial", "Section IV"),
    (re.compile(r"(?i)\bFIN[\s\-]?3\b"), "Form FIN-3: Financial Resources / Liquid Assets", "financial", "Section IV"),
    (re.compile(r"(?i)\bEXP[\s\-]?1\b"), "Form EXP-1: General Experience", "technical", "Section IV"),
    (re.compile(r"(?i)\bEXP[\s\-]?2\b"), "Form EXP-2: Specific Experience", "technical", "Section IV"),
    (re.compile(r"(?i)\bEXP[\s\-]?3\b"), "Form EXP-3: Technical Experience", "technical", "Section IV"),
    (re.compile(r"(?i)\bEXP[\s\-]?4\b"), "Form EXP-4: Production / Equipment Capacity", "technical", "Section IV"),
    (re.compile(r"(?i)\bLIT[\s\-]?1\b"), "Form LIT-1: Pending Litigation", "form", "Section IV"),
    (re.compile(r"(?i)\bmanufacturer[’']?s?\s+authorization\b"), "Manufacturer Authorization Letter", "authorization", "BDS / Section IV"),
]


@dataclass(frozen=True)
class ChecklistSummary:
    tender_id: int
    version_no: int
    total_items: int
    added_items: int


def _norm_name(name: str) -> str:
    # Normalize form names for deduplication (e.g. "Form ELI-1: ..." -> "eli1")
    low = name.lower().strip()
    m = re.search(r"\b(eli|fin|exp|lit)[\s\-]?(\d)\b", low)
    if m:
        return f"form_{m.group(1)}_{m.group(2)}"
    if "bid security" in low:
        return "bid_security"
    if "letter of technical bid" in low:
        return "letter_of_technical_bid"
    if "letter of price bid" in low:
        return "letter_of_price_bid"
    if "letter of bid" in low:
        return "letter_of_bid"
    if "manufacturer" in low and "authorization" in low:
        return "manufacturer_authorization"
    return re.sub(r"[^a-z0-9]+", "_", low).strip("_")


normalize_checklist_name = _norm_name


def generate_submission_checklist(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
) -> ChecklistSummary:
    """Enrich `checklist_items` deterministically from SBD rules and parsed FORMS/EQC/BDS pages."""
    t_row = conn.execute(
        "SELECT current_version, procurement_category, sbd_variant FROM tenders WHERE id = ?",
        (tender_id,),
    ).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")

    target_ver = version_no or int(t_row["current_version"])
    sbd_variant = str(t_row["sbd_variant"])
    category = str(t_row["procurement_category"])

    # Existing checklist items (e.g., from OpenAI extractor)
    existing_rows = conn.execute(
        "SELECT name FROM checklist_items WHERE tender_id = ? AND version_no = ?",
        (tender_id, target_ver),
    ).fetchall()
    seen_keys = {_norm_name(r["name"]) for r in existing_rows}
    prev_status: dict[str, str] = {}
    if target_ver > 1:
        for r in conn.execute(
            "SELECT name, status FROM checklist_items WHERE tender_id = ? AND version_no = ?",
            (tender_id, target_ver - 1),
        ).fetchall():
            prev_status[_norm_name(r["name"])] = str(r["status"] or "pending")
    added = 0

    def add_item(
        name: str,
        category_val: str,
        mandatory: bool,
        clause: str,
        file_id: int | None = None,
        page_no: int | None = None,
        quote: str | None = None,
    ) -> None:
        nonlocal added
        k = _norm_name(name)
        if k in seen_keys:
            return
        seen_keys.add(k)
        conn.execute(
            """
            INSERT INTO checklist_items (
                tender_id, version_no, name, category, mandatory,
                clause, file_id, page_no, quote, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tender_id,
                target_ver,
                name,
                category_val,
                1 if mandatory else 0,
                clause,
                file_id,
                page_no,
                quote,
                prev_status.get(k, "pending"),
            ),
        )
        added += 1

    # 1. Baseline domestic bidder documents
    for name, cat, mand, clause in _COMMON_DOMESTIC_DOCS:
        add_item(name, cat, mand, clause)

    # 2. SBD variant standard forms from rules YAML
    if category == "goods":
        goods_rules = load_rules(settings.rules_dir / "rules_goods_ncb.yaml")
        if sbd_variant == "1S1E_without_qualification":
            add_item("Letter of Bid", "form", True, "Section IV")
            add_item("Form ELI-1: Bidder Information Sheet", "form", True, "Section III 2.1")
            add_item("Form ELI-2: JV Partner Information Sheet", "form", False, "Section III 2.1")
        elif sbd_variant == "1S2E_with_qualification":
            for code in ("ELI-1", "ELI-2", "FIN-1", "FIN-2", "FIN-3", "EXP-1", "EXP-2", "LIT-1"):
                for pat, label, fcat, fclause in _FORM_PATTERNS:
                    if pat.search(code):
                        add_item(label, fcat, code != "ELI-2", fclause)
        _ = goods_rules  # kept loaded to validate YAML presence
    elif sbd_variant == "works_1s2e":
        add_item("Letter of Technical Bid", "form", True, "Section IV")
        add_item("Letter of Price Bid", "form", True, "Section IV")
        add_item("Priced Bill of Quantities (BOQ)", "financial", True, "Section VII / Price Bid")

    # 3. Scan actual parsed FORMS / EQC / BDS / IFB pages for tender-specific forms
    pages = conn.execute(
        """
        SELECT p.file_id, p.page_no, p.section_code, p.text_content
        FROM pages p
        JOIN tender_files tf ON tf.id = p.file_id
        WHERE p.tender_id = ? AND tf.version_no <= ?
          AND p.section_code IN ('IFB', 'BDS', 'EQC', 'FORMS')
        ORDER BY p.page_no ASC
        """,
        (tender_id, target_ver),
    ).fetchall()

    for p in pages:
        txt = str(p["text_content"])
        for pat, label, fcat, fclause in _FORM_PATTERNS:
            m = pat.search(txt)
            if m:
                # Skip "Letter of Bid" generic entry if Letter of Technical/Price Bid already matched
                if label == "Letter of Bid" and ("letter_of_technical_bid" in seen_keys or "letter_of_price_bid" in seen_keys):
                    continue
                add_item(
                    label,
                    fcat,
                    True,
                    f"{p['section_code']} ({fclause})",
                    file_id=int(p["file_id"]),
                    page_no=int(p["page_no"]),
                    quote=m.group(0),
                )

    total = conn.execute(
        "SELECT COUNT(*) FROM checklist_items WHERE tender_id = ? AND version_no = ?",
        (tender_id, target_ver),
    ).fetchone()[0]

    log_audit(
        conn,
        tender_id=tender_id,
        action="generate_checklist",
        entity_type="tender",
        entity_id=str(tender_id),
        new_value={"version_no": target_ver, "total_items": total, "added_items": added},
        actor="checklist",
    )

    return ChecklistSummary(
        tender_id=tender_id,
        version_no=target_ver,
        total_items=int(total),
        added_items=added,
    )
