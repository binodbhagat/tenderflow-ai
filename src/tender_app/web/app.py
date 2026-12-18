"""FastAPI Review UI and API for Nepal NCB Tender Assistant (Step 1)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import fitz
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from tender_app.audit_engine import audit_tender_version
from tender_app.boq_audit import apply_boq_row_edit, reconcile_boq
from tender_app.calendar_view import build_month_calendar, collect_all_calendar_events, export_calendar_ics
from tender_app.clarification import build_clarification_data, export_clarification_docx
from tender_app.company import empty_profile, evaluate_bidder_fit, get_profile, save_profile
from tender_app.config import Settings, get_settings
from tender_app.corrigendum import compare_tender_versions
from tender_app.cost_meter import get_monthly_spend
from tender_app.coverage import get_coverage_summary
from tender_app.db import create_tender, db_session, get_audit_log, init_db, log_audit, utc_now_iso
from tender_app.deadlines import build_timeline
from tender_app.exporter import export_tender_json, export_tender_xlsx
from tender_app.forms_pack import build_forms_pack_context, export_forms_pack_zip
from tender_app.ingestion import ingest_file_bytes
from tender_app.normalizers import normalize_field_value
from tender_app.pipeline import process_tender_pipeline
from tender_app.readiness import (
    evaluate_readiness,
    load_critical_field_keys,
    load_schema_field_keys,
    refresh_review_status,
)
from tender_app.simulator import simulate_bid_pricing

_WEB_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _WEB_DIR / "templates"
_STATIC_DIR = _WEB_DIR / "static"


class FieldUpdateBody(BaseModel):
    value: str | None = None
    action: str = "approve"  # approve | edit


class AlertResolveBody(BaseModel):
    resolved: bool = True
    resolution_note: str = ""


class BOQUpdateBody(BaseModel):
    item_no: str | None = None
    description: str | None = None
    unit: str | None = None
    qty: str | None = None
    cells: list[str] | None = None
    reviewed: bool | None = None


class ChecklistUpdateBody(BaseModel):
    status: str  # pending | ready | not_applicable


def _refresh_review_status(conn: sqlite3.Connection, settings: Settings, tender_id: int, version_no: int) -> str:
    return refresh_review_status(conn, settings, tender_id, version_no).review_status


_PROFILE_LABELS = {
    "legal_name": "Legal firm / company name",
    "registration_no": "Firm / company registration number",
    "registration_expiry": "Registration valid until (BS or AD date)",
    "pan_vat": "VAT / PAN number",
    "tax_clearance_expiry": "Tax clearance valid until (BS or AD date)",
    "net_worth_npr": "Net worth (NPR)",
    "liquid_assets_npr": "Liquid assets (NPR)",
    "credit_line_npr": "Credit line / overdraft facility (NPR)",
    "pending_litigation_npr": "Pending litigation value (NPR)",
    "turnover_1": "Annual turnover — latest fiscal year (NPR)",
    "turnover_2": "Annual turnover — previous year (NPR)",
    "turnover_3": "Annual turnover — two years ago (NPR)",
    "similar_contracts_count": "Similar contracts completed (number)",
    "largest_similar_contract_npr": "Largest similar contract value (NPR)",
    "address": "Registered office address (e.g., Kathmandu, Nepal)",
    "phone": "Contact phone number",
    "email": "Official email address",
    "signatory_name": "Authorized signatory full name",
    "signatory_designation": "Authorized signatory designation",
    "bank_name_branch": "Preferred issuing bank & branch (for Bid Security)",
}


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    # In-process worker threads die with the server; mark any jobs they left behind as failed.
    with db_session(cfg.db_path) as conn:
        conn.execute(
            """
            UPDATE jobs
            SET status = 'failed',
                error_text = COALESCE(error_text, 'Interrupted by server restart'),
                updated_at = ?
            WHERE status IN ('queued', 'running')
            """,
            (utc_now_iso(),),
        )

    app = FastAPI(title="Nepal NCB Tender Assistant", version="0.1.0")
    app.state.settings = cfg
    app.state.job_progress = {}
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> RedirectResponse:
        return RedirectResponse(url="/static/favicon.svg", status_code=307)

    def _current_version(conn: sqlite3.Connection, tender_id: int) -> int:
        row = conn.execute("SELECT current_version FROM tenders WHERE id = ?", (tender_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Tender not found")
        return int(row["current_version"])

    @app.get("/", response_class=HTMLResponse)
    def dashboard(
        request: Request,
        q: str = Query(default=""),
        status: str = Query(default=""),
        category: str = Query(default=""),
        sort: str = Query(default="deadline"),
    ) -> HTMLResponse:
        with db_session(cfg.db_path) as conn:
            sql = """
                SELECT t.*,
                       (SELECT COUNT(*) FROM tender_files tf WHERE tf.tender_id = t.id) AS file_count,
                       (SELECT COUNT(*) FROM alerts a WHERE a.tender_id = t.id AND a.version_no = t.current_version AND a.resolved = 0 AND a.severity = 'error') AS open_errors,
                       (SELECT COUNT(*) FROM alerts a WHERE a.tender_id = t.id AND a.version_no = t.current_version AND a.resolved = 0 AND a.severity = 'warning') AS open_warnings
                FROM tenders t
                WHERE 1=1
            """
            params: list[Any] = []
            if q.strip():
                like = f"%{q.strip()}%"
                sql += " AND (t.title LIKE ? OR COALESCE(t.ifb_number, '') LIKE ? OR COALESCE(t.purchaser, '') LIKE ?)"
                params.extend([like, like, like])
            if status.strip():
                pass  # Filter after computing live readiness status so Dashboard & Review always match
            if category.strip():
                sql += " AND t.procurement_category = ?"
                params.append(category.strip())
            sql += " ORDER BY t.updated_at DESC, t.id DESC"

            tenders = [dict(r) for r in conn.execute(sql, params).fetchall()]
            for t in tenders:
                tid = int(t["id"])
                try:
                    tl = build_timeline(conn, cfg, tender_id=tid)
                except Exception:
                    tl = {"milestones": [], "next_milestone": None, "overdue": False, "missing": []}
                t["timeline"] = tl
                t["next_milestone"] = tl.get("next_milestone")
                t["timeline_overdue"] = bool(tl.get("overdue"))
                try:
                    t["readiness"] = evaluate_readiness(conn, cfg, tid).as_dict()
                    t["review_status"] = t["readiness"]["review_status"]
                except Exception:
                    t["readiness"] = None
            if status.strip():
                tenders = [t for t in tenders if t.get("review_status") == status.strip()]
            if sort == "deadline":
                tenders.sort(key=lambda t: (0, t["next_milestone"]["date"]) if t.get("next_milestone") else (1, ""))
            spend = get_monthly_spend(conn)

        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "tenders": tenders,
                "q": q,
                "status_filter": status,
                "category_filter": category,
                "sort": sort,
                "spend": spend,
                "monthly_cap": cfg.openai_monthly_cap_usd,
                "has_openai_key": bool(cfg.openai_api_key),
            },
        )

    def _launch_background_pipeline(tender_id: int, *, should_llm: bool) -> int:
        now = utc_now_iso()
        with db_session(cfg.db_path) as conn:
            cur = conn.execute(
                """
                INSERT INTO jobs (tender_id, job_type, status, payload_json, created_at, updated_at)
                VALUES (?, 'process_tender', 'running', ?, ?, ?)
                """,
                (tender_id, json.dumps({"stage": "queued"}), now, now),
            )
            job_id = int(cur.lastrowid)

        app.state.job_progress[job_id] = {"stage": "queued", "started_at": time.monotonic()}

        def _worker() -> None:
            def _on_stage(stage: str) -> None:
                entry = app.state.job_progress.get(job_id)
                if entry is not None:
                    entry["stage"] = stage

            try:
                with db_session(cfg.db_path) as job_conn:
                    process_tender_pipeline(
                        job_conn,
                        cfg,
                        tender_id=tender_id,
                        run_llm_extraction=should_llm,
                        progress_cb=_on_stage,
                    )
                with db_session(cfg.db_path) as fin_conn:
                    fin_conn.execute(
                        "UPDATE jobs SET status = 'completed', payload_json = ?, updated_at = ? WHERE id = ?",
                        (json.dumps({"stage": "completed", "tender_id": tender_id}), utc_now_iso(), job_id),
                    )
                entry = app.state.job_progress.get(job_id)
                if entry is not None:
                    entry["stage"] = "completed"
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                with db_session(cfg.db_path) as err_conn:
                    err_conn.execute(
                        "UPDATE jobs SET status = 'failed', error_text = ?, updated_at = ? WHERE id = ?",
                        (err_msg, utc_now_iso(), job_id),
                    )
                entry = app.state.job_progress.get(job_id)
                if entry is not None:
                    entry["stage"] = "failed"

        t = threading.Thread(target=_worker, name=f"tender-job-{job_id}", daemon=True)
        t.start()
        return job_id

    @app.get("/api/jobs/{job_id}")
    def get_job_status(job_id: int) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found")
        payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
        live = app.state.job_progress.get(job_id, {})
        stage = live.get("stage") or payload.get("stage") or row["status"]
        started_at = live.get("started_at")
        elapsed_sec = round(time.monotonic() - started_at, 1) if isinstance(started_at, float) else None
        return JSONResponse(
            {
                "ok": True,
                "job_id": int(row["id"]),
                "tender_id": row["tender_id"],
                "job_type": row["job_type"],
                "status": row["status"],
                "stage": stage,
                "elapsed_sec": elapsed_sec,
                "error_text": row["error_text"],
            }
        )

    @app.post("/tenders/create", response_model=None)
    async def create_tender_upload(
        title: str = Form(...),
        ifb_number: str = Form(default=""),
        purchaser: str = Form(default=""),
        role: str = Form(default="primary"),
        run_llm: str = Form(default="auto"),
        background: bool = Query(default=False),
        files: list[UploadFile] = File(...),
    ) -> Response:
        if not files or not files[0].filename:
            raise HTTPException(status_code=400, detail="At least one tender file is required")

        file_blobs: list[tuple[str, bytes]] = []
        for up in files:
            if not up.filename:
                continue
            file_blobs.append((up.filename, await up.read()))
        if not file_blobs:
            raise HTTPException(status_code=400, detail="At least one tender file is required")

        safe_role = role if role in {"primary", "boq", "corrigendum", "supporting"} else "primary"
        should_llm = run_llm != "off" and bool(cfg.openai_api_key)

        def _persist_initial() -> int:
            with db_session(cfg.db_path) as conn:
                tid = create_tender(
                    conn,
                    title=title.strip(),
                    ifb_number=ifb_number.strip() or None,
                    purchaser=purchaser.strip() or None,
                )
                for fname, data in file_blobs:
                    ingest_file_bytes(
                        conn,
                        cfg,
                        tender_id=tid,
                        filename=fname,
                        data=data,
                        role=safe_role,
                    )
                if not background:
                    process_tender_pipeline(conn, cfg, tender_id=tid, run_llm_extraction=should_llm)
                return tid

        tid = await run_in_threadpool(_persist_initial)
        if background:
            job_id = await run_in_threadpool(_launch_background_pipeline, tid, should_llm=should_llm)
            return JSONResponse({"ok": True, "job_id": job_id, "tender_id": tid})
        return RedirectResponse(url=f"/tenders/{tid}", status_code=303)

    @app.post("/tenders/{tender_id}/upload", response_model=None)
    async def upload_more_files(
        tender_id: int,
        role: str = Form(default="supporting"),
        run_llm: str = Form(default="auto"),
        background: bool = Query(default=False),
        files: list[UploadFile] = File(...),
    ) -> Response:
        file_blobs: list[tuple[str, bytes]] = []
        for up in files:
            if not up.filename:
                continue
            file_blobs.append((up.filename, await up.read()))

        safe_role = role if role in {"primary", "boq", "corrigendum", "supporting"} else "supporting"
        should_llm = run_llm != "off" and bool(cfg.openai_api_key)

        def _persist_more() -> None:
            with db_session(cfg.db_path) as conn:
                t_row = conn.execute("SELECT id FROM tenders WHERE id = ?", (tender_id,)).fetchone()
                if t_row is None:
                    raise HTTPException(status_code=404, detail="Tender not found")
                running = conn.execute(
                    "SELECT id FROM jobs WHERE tender_id = ? AND status = 'running' LIMIT 1",
                    (tender_id,),
                ).fetchone()
                if running is not None:
                    raise HTTPException(
                        status_code=409,
                        detail="Processing is already running for this tender; wait for it to finish.",
                    )
                for fname, data in file_blobs:
                    ingest_file_bytes(
                        conn,
                        cfg,
                        tender_id=tender_id,
                        filename=fname,
                        data=data,
                        role=safe_role,
                    )
                if not background:
                    process_tender_pipeline(conn, cfg, tender_id=tender_id, run_llm_extraction=should_llm)

        await run_in_threadpool(_persist_more)
        if background:
            job_id = await run_in_threadpool(_launch_background_pipeline, tender_id, should_llm=should_llm)
            return JSONResponse({"ok": True, "job_id": job_id, "tender_id": tender_id})
        return RedirectResponse(url=f"/tenders/{tender_id}", status_code=303)

    def _delete_tender_records(conn: sqlite3.Connection, tender_id: int) -> bool:
        exists = conn.execute("SELECT id FROM tenders WHERE id = ?", (tender_id,)).fetchone()
        if exists is None:
            return False
        candidate_paths = [
            Path(r["stored_path"])
            for r in conn.execute(
                "SELECT DISTINCT stored_path FROM tender_files WHERE tender_id = ?",
                (tender_id,),
            ).fetchall()
            if r["stored_path"]
        ]
        # Remove api_usage rows linked to this tender before deleting (ON DELETE SET NULL otherwise leaves orphaned telemetry)
        conn.execute("DELETE FROM api_usage WHERE tender_id = ?", (tender_id,))
        conn.execute("DELETE FROM tenders WHERE id = ?", (tender_id,))
        for p in candidate_paths:
            still_used = conn.execute(
                "SELECT 1 FROM tender_files WHERE stored_path = ? LIMIT 1",
                (str(p),),
            ).fetchone()
            if not still_used and p.exists() and p.is_file():
                p.unlink(missing_ok=True)
        for exp_file in cfg.exports_dir.glob(f"tender_{tender_id}_v*"):
            if exp_file.is_file():
                exp_file.unlink(missing_ok=True)
        return True

    @app.post("/tenders/{tender_id}/delete")
    def delete_tender_form(tender_id: int) -> RedirectResponse:
        with db_session(cfg.db_path) as conn:
            deleted = _delete_tender_records(conn, tender_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Tender not found")
        return RedirectResponse(url="/", status_code=303)

    @app.delete("/api/tenders/{tender_id}")
    def delete_tender_api(tender_id: int) -> dict[str, Any]:
        with db_session(cfg.db_path) as conn:
            deleted = _delete_tender_records(conn, tender_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Tender not found")
        return {"ok": True, "deleted_tender_id": tender_id}

    @app.get("/tenders/{tender_id}", response_class=HTMLResponse)
    def tender_review_page(request: Request, tender_id: int) -> HTMLResponse:
        with db_session(cfg.db_path) as conn:
            t_row = conn.execute("SELECT * FROM tenders WHERE id = ?", (tender_id,)).fetchone()
            if t_row is None:
                raise HTTPException(status_code=404, detail="Tender not found")
            tender = dict(t_row)
            ver = int(tender["current_version"])

            files = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM tender_files WHERE tender_id = ? ORDER BY version_no DESC, id ASC",
                    (tender_id,),
                ).fetchall()
            ]
            fields = []
            for r in conn.execute(
                """
                SELECT * FROM extracted_fields
                WHERE tender_id = ? AND version_no = ?
                ORDER BY is_critical DESC, field_key ASC
                """,
                (tender_id, ver),
            ).fetchall():
                d = dict(r)
                d["value"] = json.loads(d["value_json"]) if d.get("value_json") else ""
                d["bbox"] = json.loads(d["bbox_json"]) if d.get("bbox_json") else None
                fields.append(d)

            alerts = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM alerts
                    WHERE tender_id = ? AND version_no = ?
                    ORDER BY resolved ASC,
                             CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
                             id ASC
                    """,
                    (tender_id, ver),
                ).fetchall()
            ]
            qualification = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM qualification_criteria WHERE tender_id = ? AND version_no = ? ORDER BY id ASC",
                    (tender_id, ver),
                ).fetchall()
            ]
            boq_schedules = []
            sched_rows = conn.execute(
                "SELECT * FROM boq_schedules WHERE tender_id = ? AND version_no = ? ORDER BY schedule_order ASC",
                (tender_id, ver),
            ).fetchall()
            boq = []
            for r in conn.execute(
                "SELECT * FROM boq_items WHERE tender_id = ? AND version_no = ? ORDER BY id ASC",
                (tender_id, ver),
            ).fetchall():
                bd = dict(r)
                bd["cells"] = json.loads(bd["cells_json"]) if bd.get("cells_json") else []
                boq.append(bd)

            items_by_sched: dict[int, list[dict[str, Any]]] = {}
            for b in boq:
                if b.get("schedule_id") is not None:
                    items_by_sched.setdefault(int(b["schedule_id"]), []).append(b)
            for sr in sched_rows:
                sd = dict(sr)
                sd["headers"] = json.loads(sd["headers_json"])
                sd["col_numbers"] = json.loads(sd["col_numbers_json"]) if sd.get("col_numbers_json") else []
                sd["rows"] = items_by_sched.get(int(sd["id"]), [])
                boq_schedules.append(sd)
            checklist = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM checklist_items WHERE tender_id = ? AND version_no = ? ORDER BY mandatory DESC, id ASC",
                    (tender_id, ver),
                ).fetchall()
            ]
            section_jumps = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT file_id, section_code, MIN(page_no) AS first_page, COUNT(*) AS page_count
                    FROM pages
                    WHERE tender_id = ? AND section_code IS NOT NULL AND section_code NOT IN ('OTHER', 'TOC')
                    GROUP BY file_id, section_code
                    ORDER BY first_page ASC
                    """,
                    (tender_id,),
                ).fetchall()
            ]
            diff_report = None
            if ver > 1:
                diff_report = compare_tender_versions(
                    conn,
                    tender_id=tender_id,
                    from_version=ver - 1,
                    to_version=ver,
                    write_alerts=False,
                )

            pdf_files = [f for f in files if f["original_filename"].lower().endswith(".pdf")]
            initial_file = pdf_files[0] if pdf_files else (files[0] if files else None)

            readiness = evaluate_readiness(conn, cfg, tender_id, ver).as_dict()
            timeline = build_timeline(conn, cfg, tender_id=tender_id, version_no=ver)
            coverage = get_coverage_summary(conn, tender_id, ver)
            boq_audit = reconcile_boq(conn, tender_id, ver)
            profile = get_profile(conn)
            bidder_fit = evaluate_bidder_fit(qualification, profile)
            fields_by_key = {f["field_key"] for f in fields}
            try:
                missing_critical = [k for k in load_critical_field_keys(cfg) if k not in fields_by_key]
            except FileNotFoundError:
                missing_critical = []
            files_by_id = {int(f["id"]): f["original_filename"] for f in files}
            audit_log = get_audit_log(conn, tender_id=tender_id)
            # Keep the header badge in sync with the single readiness model.
            tender["review_status"] = readiness["review_status"]

        return templates.TemplateResponse(
            request=request,
            name="review.html",
            context={
                "tender": tender,
                "files": files,
                "pdf_files": pdf_files,
                "initial_file": initial_file,
                "fields": fields,
                "alerts": alerts,
                "qualification": qualification,
                "boq_schedules": boq_schedules,
                "boq": boq,
                "checklist": checklist,
                "section_jumps": section_jumps,
                "diff_report": diff_report,
                "readiness": readiness,
                "timeline": timeline,
                "coverage": coverage,
                "boq_audit": boq_audit,
                "profile": profile,
                "bidder_fit": bidder_fit,
                "missing_critical": missing_critical,
                "files_by_id": files_by_id,
                "audit_log": audit_log,
                "has_openai_key": bool(cfg.openai_api_key),
            },
        )

    @app.get("/api/files/{file_id}/pages/{page_no}/image")
    def render_pdf_page_image(
        file_id: int,
        page_no: int,
        dpi: int = Query(default=140, ge=72, le=240),
    ) -> Response:
        with db_session(cfg.db_path) as conn:
            row = conn.execute(
                "SELECT stored_path FROM tender_files WHERE id = ?",
                (file_id,),
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="File not found")
        path = Path(row["stored_path"])
        if path.suffix.lower() != ".pdf" or not path.exists():
            raise HTTPException(status_code=400, detail="File is not an existing PDF")

        with fitz.open(str(path)) as doc:
            if page_no < 1 or page_no > len(doc):
                raise HTTPException(status_code=404, detail="Page out of range")
            page = doc[page_no - 1]
            rect = page.rect
            pix = page.get_pixmap(dpi=dpi)
            png_bytes = pix.tobytes("png")

        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                "Cache-Control": "public, max-age=3600",
                "X-Page-Width-Pt": str(round(rect.width, 2)),
                "X-Page-Height-Pt": str(round(rect.height, 2)),
            },
        )

    @app.get("/api/files/{file_id}/pages/{page_no}/text")
    def get_page_text_and_meta(file_id: int, page_no: int) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            row = conn.execute(
                """
                SELECT p.page_no, p.section_code, p.source_type, p.text_content, tf.page_count, tf.stored_path
                FROM pages p
                JOIN tender_files tf ON tf.id = p.file_id
                WHERE p.file_id = ? AND p.page_no = ?
                """,
                (file_id, page_no),
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Page not found")

        width_pt, height_pt = 595.0, 842.0
        path = Path(row["stored_path"])
        if path.suffix.lower() == ".pdf" and path.exists():
            with fitz.open(str(path)) as doc:
                if 1 <= page_no <= len(doc):
                    rect = doc[page_no - 1].rect
                    width_pt, height_pt = float(rect.width), float(rect.height)

        return JSONResponse(
            {
                "file_id": file_id,
                "page_no": int(row["page_no"]),
                "page_count": int(row["page_count"] or 1),
                "section_code": row["section_code"],
                "source_type": row["source_type"],
                "width_pt": width_pt,
                "height_pt": height_pt,
                "text_content": row["text_content"],
            }
        )

    @app.get("/api/tenders/{tender_id}/search")
    def search_tender_pages(tender_id: int, q: str = Query(default="")) -> JSONResponse:
        query = q.strip()
        if not query:
            return JSONResponse({"hits": []})
        with db_session(cfg.db_path) as conn:
            # Escape double quotes for safe FTS5 phrase/token query
            safe_q = '"' + query.replace('"', '""') + '"'
            rows = conn.execute(
                """
                SELECT p.file_id, p.page_no, p.section_code, tf.original_filename,
                       snippet(pages_fts, 0, '[', ']', '...', 18) AS snippet
                FROM pages_fts
                JOIN pages p ON p.id = pages_fts.rowid
                JOIN tender_files tf ON tf.id = p.file_id
                WHERE p.tender_id = ? AND pages_fts MATCH ?
                ORDER BY p.page_no ASC
                LIMIT 30
                """,
                (tender_id, safe_q),
            ).fetchall()
        return JSONResponse({"hits": [dict(r) for r in rows]})

    @app.get("/api/tenders/{tender_id}/audit-log")
    def get_tender_audit_log(tender_id: int, limit: int = Query(default=300, ge=1, le=1000)) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            _current_version(conn, tender_id)
            entries = get_audit_log(conn, tender_id=tender_id, limit=limit)
        return JSONResponse({"ok": True, "tender_id": tender_id, "count": len(entries), "entries": entries})

    @app.get("/api/tenders/{tender_id}/readiness")
    def get_tender_readiness(tender_id: int) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            ver = _current_version(conn, tender_id)
            report = evaluate_readiness(conn, cfg, tender_id, ver)
        return JSONResponse({"ok": True, "tender_id": tender_id, "version_no": ver, **report.as_dict()})

    @app.get("/api/tenders/{tender_id}/timeline")
    def get_tender_timeline(tender_id: int) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            ver = _current_version(conn, tender_id)
            timeline = build_timeline(conn, cfg, tender_id=tender_id, version_no=ver)
        return JSONResponse({"ok": True, **timeline})

    @app.get("/api/tenders/{tender_id}/coverage")
    def get_tender_coverage(tender_id: int) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            ver = _current_version(conn, tender_id)
            coverage = get_coverage_summary(conn, tender_id, ver)
        return JSONResponse({"ok": True, "tender_id": tender_id, "version_no": ver, **coverage})

    @app.get("/api/tenders/{tender_id}/boq-audit")
    def get_tender_boq_audit(tender_id: int) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            ver = _current_version(conn, tender_id)
            audit = reconcile_boq(conn, tender_id, ver)
        return JSONResponse({"ok": True, "tender_id": tender_id, "version_no": ver, **audit})

    @app.get("/api/tenders/{tender_id}/qualification-fit")
    def get_tender_qualification_fit(tender_id: int) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            ver = _current_version(conn, tender_id)
            qualification = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM qualification_criteria WHERE tender_id = ? AND version_no = ? ORDER BY id ASC",
                    (tender_id, ver),
                ).fetchall()
            ]
            profile = get_profile(conn)
            fit = evaluate_bidder_fit(qualification, profile)
        return JSONResponse({"ok": True, "tender_id": tender_id, "version_no": ver, "fit": fit, "profile": profile})

    @app.post("/api/tenders/{tender_id}/fields/{field_key}")
    def update_extracted_field(tender_id: int, field_key: str, body: FieldUpdateBody) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            ver = _current_version(conn, tender_id)
            try:
                schema_keys = set(load_schema_field_keys(cfg))
                critical_keys = set(load_critical_field_keys(cfg))
            except FileNotFoundError as exc:
                raise HTTPException(status_code=500, detail="Tender schema not found") from exc
            if field_key not in schema_keys:
                raise HTTPException(status_code=404, detail="Unknown field key")
            if body.action not in {"approve", "edit"}:
                raise HTTPException(status_code=400, detail="Invalid action")

            old_row = conn.execute(
                "SELECT * FROM extracted_fields WHERE tender_id = ? AND version_no = ? AND field_key = ?",
                (tender_id, ver, field_key),
            ).fetchone()
            if old_row is None and body.action == "approve":
                raise HTTPException(status_code=404, detail="Field not found; add a value with action=edit")
            if body.action == "edit" and (body.value is None or not body.value.strip()):
                raise HTTPException(status_code=400, detail="A non-empty value is required to save an edit")

            new_status = "EDITED" if body.action == "edit" else "VERIFIED"
            provided = body.value if (body.value is not None and (body.value.strip() or body.action == "edit")) else None
            if provided is None:
                assert old_row is not None
                new_val_json = old_row["value_json"]
                new_norm = old_row["normalized_value"]
            else:
                raw = provided.strip()
                try:
                    new_norm = normalize_field_value(field_key, raw)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=f"Invalid value for {field_key}: {exc}") from exc
                if new_norm is None:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Could not parse a valid value for {field_key} from {provided!r}",
                    )
                new_val_json = json.dumps(raw, ensure_ascii=False)

            if old_row is None:
                conn.execute(
                    """
                    INSERT INTO extracted_fields (
                        tender_id, version_no, field_key, is_critical, value_json,
                        normalized_value, status, reviewed_by_human, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        tender_id,
                        ver,
                        field_key,
                        1 if field_key in critical_keys else 0,
                        new_val_json,
                        new_norm,
                        new_status,
                        utc_now_iso(),
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE extracted_fields
                    SET value_json = ?, normalized_value = ?, status = ?, reviewed_by_human = 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_val_json, new_norm, new_status, utc_now_iso(), int(old_row["id"])),
                )
            log_audit(
                conn,
                tender_id=tender_id,
                action="review_field",
                entity_type="extracted_field",
                entity_id=field_key,
                old_value=(
                    {"value": old_row["value_json"], "status": old_row["status"]}
                    if old_row is not None
                    else None
                ),
                new_value={"value": new_val_json, "normalized_value": new_norm, "status": new_status},
                actor="human",
            )
            # Re-run deterministic checks against the updated value, then recompute readiness once.
            audit_tender_version(conn, cfg, tender_id=tender_id, version_no=ver)
            report = refresh_review_status(conn, cfg, tender_id, ver)

        return JSONResponse(
            {
                "ok": True,
                "status": new_status,
                "normalized_value": new_norm,
                "added": old_row is None,
                "review_status": report.review_status,
                "readiness": report.as_dict(),
            }
        )

    @app.post("/api/tenders/{tender_id}/alerts/{alert_id}/resolve")
    def resolve_alert(tender_id: int, alert_id: int, body: AlertResolveBody) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            ver = _current_version(conn, tender_id)

            a_row = conn.execute(
                "SELECT * FROM alerts WHERE id = ? AND tender_id = ?",
                (alert_id, tender_id),
            ).fetchone()
            if a_row is None:
                raise HTTPException(status_code=404, detail="Alert not found")

            conn.execute(
                "UPDATE alerts SET resolved = ?, resolution_note = ? WHERE id = ?",
                (1 if body.resolved else 0, body.resolution_note.strip(), alert_id),
            )
            log_audit(
                conn,
                tender_id=tender_id,
                action="resolve_alert",
                entity_type="alert",
                entity_id=str(alert_id),
                old_value={"resolved": a_row["resolved"]},
                new_value={"resolved": 1 if body.resolved else 0, "note": body.resolution_note},
                actor="human",
            )
            report = refresh_review_status(conn, cfg, tender_id, ver)

        return JSONResponse(
            {
                "ok": True,
                "resolved": body.resolved,
                "review_status": report.review_status,
                "readiness": report.as_dict(),
            }
        )

    @app.post("/api/tenders/{tender_id}/boq/{item_id}")
    def update_boq_item(tender_id: int, item_id: int, body: BOQUpdateBody) -> JSONResponse:
        with db_session(cfg.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM boq_items WHERE id = ? AND tender_id = ?",
                (item_id, tender_id),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="BOQ item not found")

            sched = None
            if row["schedule_id"] is not None:
                sched_row = conn.execute(
                    "SELECT * FROM boq_schedules WHERE id = ? AND tender_id = ?",
                    (int(row["schedule_id"]), tender_id),
                ).fetchone()
                sched = dict(sched_row) if sched_row is not None else None
            updated = apply_boq_row_edit(dict(row), sched, body.model_dump())
            item_no = updated["item_no"]
            desc = updated["description"]
            unit = updated["unit"]
            qty = updated["qty"]
            cells_json = updated.get("cells_json")
            reviewed = int(updated["reviewed"])

            def _cells(raw: str | None) -> list[str]:
                try:
                    val = json.loads(raw or "[]")
                    return val if isinstance(val, list) else []
                except (TypeError, json.JSONDecodeError):
                    return []

            conn.execute(
                """
                UPDATE boq_items
                SET item_no = ?, description = ?, unit = ?, qty = ?, cells_json = ?, reviewed = ?
                WHERE id = ?
                """,
                (item_no, desc, unit, qty, cells_json, reviewed, item_id),
            )
            log_audit(
                conn,
                tender_id=tender_id,
                action="edit_boq_item",
                entity_type="boq_item",
                entity_id=str(item_id),
                old_value={
                    "description": row["description"],
                    "qty": row["qty"],
                    "unit": row["unit"],
                    "reviewed": int(row["reviewed"]),
                    "cells": _cells(row["cells_json"]),
                },
                new_value={
                    "description": desc,
                    "qty": qty,
                    "unit": unit,
                    "reviewed": reviewed,
                    "cells": _cells(cells_json),
                },
                actor="human",
            )
            ver = _current_version(conn, tender_id)
            report = refresh_review_status(conn, cfg, tender_id, ver)
            boq_audit = reconcile_boq(conn, tender_id, ver)
        return JSONResponse(
            {
                "ok": True,
                "review_status": report.review_status,
                "readiness": report.as_dict(),
                "boq_audit": boq_audit,
            }
        )

    @app.post("/api/tenders/{tender_id}/checklist/{item_id}")
    def update_checklist_item(tender_id: int, item_id: int, body: ChecklistUpdateBody) -> JSONResponse:
        if body.status not in {"pending", "ready", "not_applicable"}:
            raise HTTPException(status_code=400, detail="Invalid checklist status")
        with db_session(cfg.db_path) as conn:
            ver = _current_version(conn, tender_id)
            old_row = conn.execute(
                "SELECT status FROM checklist_items WHERE id = ? AND tender_id = ?",
                (item_id, tender_id),
            ).fetchone()
            if old_row is None:
                raise HTTPException(status_code=404, detail="Checklist item not found")
            conn.execute(
                "UPDATE checklist_items SET status = ? WHERE id = ? AND tender_id = ?",
                (body.status, item_id, tender_id),
            )
            log_audit(
                conn,
                tender_id=tender_id,
                action="update_checklist_item",
                entity_type="checklist_item",
                entity_id=str(item_id),
                old_value={"status": old_row["status"]},
                new_value={"status": body.status},
                actor="human",
            )
            report = refresh_review_status(conn, cfg, tender_id, ver)
        return JSONResponse(
            {
                "ok": True,
                "status": body.status,
                "review_status": report.review_status,
                "readiness": report.as_dict(),
            }
        )

    @app.post("/tenders/{tender_id}/audit")
    def rerun_audit(tender_id: int) -> RedirectResponse:
        with db_session(cfg.db_path) as conn:
            ver = _current_version(conn, tender_id)
            audit_tender_version(conn, cfg, tender_id=tender_id, version_no=ver)
            _refresh_review_status(conn, cfg, tender_id, ver)
        return RedirectResponse(url=f"/tenders/{tender_id}", status_code=303)

    @app.get("/company", response_class=HTMLResponse)
    def company_page(request: Request, saved: int = Query(default=0)) -> HTMLResponse:
        with db_session(cfg.db_path) as conn:
            profile = get_profile(conn)
        return templates.TemplateResponse(
            request=request,
            name="company.html",
            context={
                "profile": profile,
                "profile_labels": _PROFILE_LABELS,
                "saved": bool(saved),
            },
        )

    @app.post("/company")
    async def save_company_form(request: Request) -> RedirectResponse:
        form = await request.form()
        data = {k: str(form.get(k) or "") for k in empty_profile()}

        def _persist() -> None:
            with db_session(cfg.db_path) as conn:
                save_profile(conn, data)
                # Do not copy PAN/VAT or financial values into the audit trail.
                log_audit(
                    conn,
                    tender_id=None,
                    action="save_company_profile",
                    entity_type="company_profile",
                    entity_id="1",
                    new_value={"fields_updated": len([v for v in data.values() if v])},
                    actor="human",
                )

        await run_in_threadpool(_persist)
        return RedirectResponse(url="/company?saved=1", status_code=303)

    @app.post("/tenders/{tender_id}/reprocess")
    def reprocess_tender(tender_id: int) -> RedirectResponse:
        with db_session(cfg.db_path) as conn:
            conn.execute("UPDATE tender_files SET parsed_status = 'pending' WHERE tender_id = ?", (tender_id,))
            should_llm = bool(cfg.openai_api_key)
            process_tender_pipeline(conn, cfg, tender_id=tender_id, run_llm_extraction=should_llm)
        return RedirectResponse(url=f"/tenders/{tender_id}", status_code=303)

    @app.get("/calendar", response_class=HTMLResponse)
    def calendar_page(
        request: Request,
        year: int | None = Query(default=None),
        month: int | None = Query(default=None),
        tender_id: str = Query(default=""),
        event_key: str = Query(default=""),
    ) -> HTMLResponse:
        tid_filter = int(tender_id) if tender_id.strip().isdigit() else None
        with db_session(cfg.db_path) as conn:
            tenders_list = [
                dict(r)
                for r in conn.execute("SELECT id, title, ifb_number FROM tenders ORDER BY id DESC").fetchall()
            ]
            events = collect_all_calendar_events(
                conn,
                cfg,
                tender_id=tid_filter,
                event_key=event_key.strip(),
            )
            month_cal = build_month_calendar(events, year=year, month=month)
        return templates.TemplateResponse(
            request=request,
            name="calendar.html",
            context={
                "cal": month_cal,
                "events": events,
                "tenders_list": tenders_list,
                "tender_id_filter": tid_filter,
                "event_key_filter": event_key.strip(),
            },
        )

    @app.get("/calendar.ics")
    def download_calendar_ics(
        tender_id: str = Query(default=""),
        event_key: str = Query(default=""),
    ) -> Response:
        tid_filter = int(tender_id) if tender_id.strip().isdigit() else None
        with db_session(cfg.db_path) as conn:
            events = collect_all_calendar_events(
                conn,
                cfg,
                tender_id=tid_filter,
                event_key=event_key.strip(),
            )
        ics_bytes = export_calendar_ics(events)
        fname = f"tender_{tid_filter}_deadlines.ics" if tid_filter else "nepal_ncb_deadlines.ics"
        return Response(
            content=ics_bytes,
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    @app.get("/tenders/{tender_id}/clarification", response_class=HTMLResponse)
    def clarification_preview_page(request: Request, tender_id: int) -> HTMLResponse:
        with db_session(cfg.db_path) as conn:
            try:
                ctx = build_clarification_data(conn, cfg, tender_id=tender_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return templates.TemplateResponse(request=request, name="clarification.html", context=ctx)

    @app.get("/tenders/{tender_id}/clarification.docx")
    def download_clarification_docx(tender_id: int) -> FileResponse:
        with db_session(cfg.db_path) as conn:
            try:
                out_path = export_clarification_docx(conn, cfg, tender_id=tender_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(
            path=str(out_path),
            filename=out_path.name,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )

    @app.get("/tenders/{tender_id}/forms-pack", response_class=HTMLResponse)
    def forms_pack_preview_page(request: Request, tender_id: int) -> HTMLResponse:
        with db_session(cfg.db_path) as conn:
            try:
                ctx = build_forms_pack_context(conn, tender_id=tender_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return templates.TemplateResponse(request=request, name="forms_pack.html", context=ctx)

    @app.get("/tenders/{tender_id}/forms-pack.zip")
    def download_forms_pack_zip(tender_id: int) -> FileResponse:
        with db_session(cfg.db_path) as conn:
            try:
                out_path = export_forms_pack_zip(conn, cfg, tender_id=tender_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(
            path=str(out_path),
            filename=out_path.name,
            media_type="application/zip",
        )

    @app.get("/tenders/{tender_id}/simulator", response_class=HTMLResponse)
    def simulator_page(request: Request, tender_id: int) -> HTMLResponse:
        with db_session(cfg.db_path) as conn:
            t_row = conn.execute("SELECT * FROM tenders WHERE id = ?", (tender_id,)).fetchone()
            if t_row is None:
                raise HTTPException(status_code=404, detail="Tender not found")
            tender = dict(t_row)
            ver = int(tender["current_version"])
            fmap: dict[str, Any] = {}
            for r in conn.execute(
                "SELECT field_key, normalized_value, value_json FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
                (tender_id, ver),
            ).fetchall():
                fmap[r["field_key"]] = r["normalized_value"] or (json.loads(r["value_json"]) if r["value_json"] else "")
            cost_est = fmap.get("cost_estimate_npr") or ""
            bid_sec = fmap.get("bid_security_amount_npr") or ""
            result = simulate_bid_pricing(
                cfg,
                category=str(tender.get("procurement_category") or "works_plant"),
                regime=str(tender.get("regime") or "legacy_lowest_evaluated"),
                cost_estimate_npr=cost_est,
                my_bid_npr="",
                bid_security_npr=bid_sec,
            )
        return templates.TemplateResponse(
            request=request,
            name="simulator.html",
            context={
                "tender": tender,
                "cost_estimate_npr": cost_est,
                "bid_security_npr": bid_sec,
                "my_bid_npr": "",
                "vat_pct": "13",
                "regime": str(tender.get("regime") or "legacy_lowest_evaluated"),
                "competitor_bids_raw": "",
                "result": result,
            },
        )

    @app.post("/tenders/{tender_id}/simulator", response_class=HTMLResponse)
    async def run_simulator_page(request: Request, tender_id: int) -> HTMLResponse:
        form = await request.form()
        cost_est = str(form.get("cost_estimate_npr") or "").strip()
        bid_sec = str(form.get("bid_security_npr") or "").strip()
        my_bid = str(form.get("my_bid_npr") or "").strip()
        vat_pct = str(form.get("vat_pct") or "13").strip()
        regime = str(form.get("regime") or "legacy_lowest_evaluated").strip()
        comp_raw = str(form.get("competitor_bids_raw") or "").strip()

        with db_session(cfg.db_path) as conn:
            t_row = conn.execute("SELECT * FROM tenders WHERE id = ?", (tender_id,)).fetchone()
            if t_row is None:
                raise HTTPException(status_code=404, detail="Tender not found")
            tender = dict(t_row)
            result = simulate_bid_pricing(
                cfg,
                category=str(tender.get("procurement_category") or "works_plant"),
                regime=regime,
                cost_estimate_npr=cost_est,
                my_bid_npr=my_bid,
                bid_security_npr=bid_sec,
                vat_pct=vat_pct,
                competitor_bids_raw=comp_raw,
            )
        return templates.TemplateResponse(
            request=request,
            name="simulator.html",
            context={
                "tender": tender,
                "cost_estimate_npr": cost_est,
                "bid_security_npr": bid_sec,
                "my_bid_npr": my_bid,
                "vat_pct": vat_pct,
                "regime": regime,
                "competitor_bids_raw": comp_raw,
                "result": result,
            },
        )

    @app.get("/tenders/{tender_id}/export.xlsx")
    def download_xlsx(tender_id: int) -> FileResponse:
        with db_session(cfg.db_path) as conn:
            try:
                out_path = export_tender_xlsx(conn, cfg, tender_id=tender_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(
            path=str(out_path),
            filename=out_path.name,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.get("/tenders/{tender_id}/export.json")
    def download_json(tender_id: int) -> FileResponse:
        with db_session(cfg.db_path) as conn:
            try:
                out_path = export_tender_json(conn, cfg, tender_id=tender_id)
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
        return FileResponse(
            path=str(out_path),
            filename=out_path.name,
            media_type="application/json",
        )

    return app
