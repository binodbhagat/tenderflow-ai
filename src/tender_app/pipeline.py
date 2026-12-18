"""End-to-end Step 1 tender processing pipeline (Parse -> OCR -> Extract -> BOQ -> Audit -> Checklist)."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, replace
from typing import Any, Callable

from tender_app.audit_engine import AuditSummary, audit_tender_version
from tender_app.boq_extractor import BOQExtractionSummary, extract_boq_for_tender
from tender_app.checklist import ChecklistSummary, generate_submission_checklist, normalize_checklist_name
from tender_app.config import Settings
from tender_app.corrigendum import CorrigendumDiffReport, compare_tender_versions
from tender_app.extractor import ExtractionSummary, extract_tender_version
from tender_app.grounding import classify_tender_meta
from tender_app.llm_client import make_openai_client
from tender_app.ocr_vision import VisionOCRResult, ocr_scanned_pages_for_file
from tender_app.offline_extractor import extract_offline_baseline_fields
from tender_app.parser import parse_file_to_db
from tender_app.readiness import refresh_review_status


@dataclass(frozen=True)
class PipelineRunResult:
    tender_id: int
    version_no: int
    files_parsed: int
    ocr_pages: int
    extraction: ExtractionSummary | None
    boq: BOQExtractionSummary
    audit: AuditSummary
    checklist: ChecklistSummary
    corrigendum_diff: CorrigendumDiffReport | None
    notes: list[str]


def process_tender_pipeline(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    run_llm_extraction: bool = True,
    openai_client: Any = None,
    progress_cb: Callable[[str], None] | None = None,
) -> PipelineRunResult:
    """Run all Step 1 processing stages on pending/current files of a tender."""
    t_row = conn.execute("SELECT current_version FROM tenders WHERE id = ?", (tender_id,)).fetchone()
    if t_row is None:
        raise ValueError(f"Tender id={tender_id} not found")
    version_no = int(t_row["current_version"])
    notes: list[str] = []

    # Snapshot checklist decisions so a same-version reprocess keeps human statuses.
    prior_checklist_status = {
        normalize_checklist_name(r["name"]): str(r["status"] or "pending")
        for r in conn.execute(
            "SELECT name, status FROM checklist_items WHERE tender_id = ? AND version_no = ?",
            (tender_id, version_no),
        ).fetchall()
    }

    def _notify(stage: str) -> None:
        if progress_cb is not None:
            progress_cb(stage)

    # 1. Parse any unparsed files
    _notify("parsing")
    file_rows = conn.execute(
        "SELECT id, role, parsed_status FROM tender_files WHERE tender_id = ? AND version_no <= ? ORDER BY id ASC",
        (tender_id, version_no),
    ).fetchall()
    files_parsed = 0
    for fr in file_rows:
        if fr["parsed_status"] != "parsed":
            parse_file_to_db(conn, file_id=int(fr["id"]))
            files_parsed += 1

    # 2. OCR scanned pages if OpenAI client/key is available (skipping heavy supporting annexes by default)
    _notify("ocr")
    ocr_pages = 0
    can_call_openai = (openai_client is not None) or bool(settings.openai_api_key)
    active_client = openai_client
    if active_client is None and run_llm_extraction and can_call_openai:
        active_client = make_openai_client(settings)

    if run_llm_extraction and active_client is not None:
        for fr in file_rows:
            if str(fr["role"] or "").lower() == "supporting":
                continue
            try:
                ocr_res: VisionOCRResult = ocr_scanned_pages_for_file(
                    conn, settings, file_id=int(fr["id"]), openai_client=active_client
                )
                ocr_pages += ocr_res.pages_processed
            except Exception as exc:
                notes.append(f"Vision OCR fallback skipped on file {fr['id']}: {type(exc).__name__}: {exc}")
    else:
        pending_ocr = conn.execute(
            "SELECT COUNT(*) FROM pages WHERE tender_id = ? AND source_type = 'needs_ocr'",
            (tender_id,),
        ).fetchone()[0]
        if pending_ocr > 0:
            notes.append(f"{pending_ocr} scanned page(s) awaiting OPENAI_API_KEY for Vision OCR.")

    # 3. Classify metadata deterministically & run OpenAI dual-pass extraction if enabled
    _notify("extracting")
    all_pages = [
        dict(r)
        for r in conn.execute(
            "SELECT file_id, page_no, section_code, text_content FROM pages WHERE tender_id = ?",
            (tender_id,),
        ).fetchall()
    ]
    if all_pages:
        cls_res = classify_tender_meta(all_pages, rules_dir=settings.rules_dir)
        conn.execute(
            """
            UPDATE tenders
            SET procurement_category = ?, sbd_variant = ?, regime = ?
            WHERE id = ?
            """,
            (cls_res.procurement_category, cls_res.sbd_variant, cls_res.regime, tender_id),
        )

    extraction_summary: ExtractionSummary | None = None
    if run_llm_extraction and active_client is not None:
        try:
            extraction_summary = extract_tender_version(
                conn, settings, tender_id=tender_id, version_no=version_no, openai_client=active_client
            )
        except Exception as exc:
            notes.append(f"LLM extraction fell back to deterministic baseline ({type(exc).__name__}: {exc})")
            extract_offline_baseline_fields(conn, settings, tender_id=tender_id, version_no=version_no)
    else:
        offline_count = extract_offline_baseline_fields(
            conn, settings, tender_id=tender_id, version_no=version_no
        )
        if run_llm_extraction and not can_call_openai:
            notes.append(
                f"OPENAI_API_KEY not configured: extracted {offline_count} baseline IFB/BDS field(s) deterministically."
            )

    # 4. BOQ extraction (uses Option B hybrid X-band + schema mapper + confidence-gated Vision when active_client is set)
    _notify("boq")
    boq_summary = extract_boq_for_tender(
        conn,
        settings,
        tender_id=tender_id,
        version_no=version_no,
        openai_client=active_client if run_llm_extraction else None,
    )

    # 5. Deterministic audit & conflict detection
    _notify("auditing")
    audit_summary = audit_tender_version(conn, settings, tender_id=tender_id, version_no=version_no)

    # 6. Checklist enrichment (restore statuses from a same-version reprocess)
    _notify("checklist")
    checklist_summary = generate_submission_checklist(conn, settings, tender_id=tender_id, version_no=version_no)
    if prior_checklist_status:
        for row in conn.execute(
            "SELECT id, name, status FROM checklist_items WHERE tender_id = ? AND version_no = ?",
            (tender_id, version_no),
        ).fetchall():
            prior = prior_checklist_status.get(normalize_checklist_name(row["name"]))
            if prior and prior != "pending" and str(row["status"] or "pending") == "pending":
                conn.execute("UPDATE checklist_items SET status = ? WHERE id = ?", (prior, int(row["id"])))

    # 7. Corrigendum diff if version > 1
    diff_report: CorrigendumDiffReport | None = None
    if version_no > 1:
        diff_report = compare_tender_versions(
            conn,
            tender_id=tender_id,
            from_version=version_no - 1,
            to_version=version_no,
            write_alerts=True,
        )

    # 8. Single source of truth for review status: critical fields, alerts, checklist and BOQ coverage.
    report = refresh_review_status(conn, settings, tender_id=tender_id, version_no=version_no)
    audit_summary = replace(audit_summary, review_status=report.review_status)

    return PipelineRunResult(
        tender_id=tender_id,
        version_no=version_no,
        files_parsed=files_parsed,
        ocr_pages=ocr_pages,
        extraction=extraction_summary,
        boq=boq_summary,
        audit=audit_summary,
        checklist=checklist_summary,
        corrigendum_diff=diff_report,
        notes=notes,
    )
