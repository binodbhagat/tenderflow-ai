import io
import json
from pathlib import Path

import fitz
import openpyxl
from fastapi.testclient import TestClient

from tender_app.config import get_settings
from tender_app.db import db_session, utc_now_iso
from tender_app.web.app import create_app


def _make_inaruwa_subset_bytes(pages_1based: list[int]) -> bytes:
    import pytest

    root = Path(__file__).resolve().parents[1]
    src = root / "Sample Tender" / "1Inaruwa Bid Document.pdf"
    if not src.exists():
        pytest.skip(f"Local sample PDF not present: {src.name}")
    with fitz.open(str(src)) as src_doc, fitz.open() as out_doc:
        for pno in pages_1based:
            out_doc.insert_pdf(src_doc, from_page=pno - 1, to_page=pno - 1)
        return out_doc.tobytes()


def _make_boq_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Item No", "Description", "Unit", "Qty"])
    ws.append(["101", "220kV CT Testing Unit", "Set", "1"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_full_web_workflow_upload_review_corrigendum_and_exports(tmp_path):
    root = Path(__file__).resolve().parents[1]
    settings = get_settings(tmp_path)
    settings = type(settings)(
        **{
            **settings.__dict__,
            "rules_dir": root / "rules",
            "schemas_dir": root / "schemas",
            "openai_api_key": "",  # force deterministic local pipeline path
        }
    )
    app = create_app(settings)
    client = TestClient(app)

    assert client.get("/health").json() == {"status": "ok"}
    dash = client.get("/")
    assert dash.status_code == 200
    assert "Upload NCB Tender Documents" in dash.text

    pdf_bytes = _make_inaruwa_subset_bytes([7, 8, 37, 39, 55, 189, 686, 687, 690, 691, 698])
    xlsx_bytes = _make_boq_xlsx_bytes()

    # Multi-file upload (PDF + XLSX)
    resp = client.post(
        "/tenders/create",
        data={
            "title": "Inaruwa Substation Test Upload",
            "ifb_number": "",
            "purchaser": "Nepal Electricity Authority",
            "role": "primary",
            "run_llm": "off",
        },
        files=[
            ("files", ("inaruwa_subset.pdf", pdf_bytes, "application/pdf")),
            ("files", ("extra_boq.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")),
        ],
        follow_redirects=False,
    )
    assert resp.status_code == 303
    tender_url = resp.headers["location"]
    tender_id = int(tender_url.rsplit("/", 1)[-1])

    review = client.get(tender_url)
    assert review.status_code == 200
    assert "Inaruwa Substation Test Upload" in review.text
    # Page 7 vs Page 8 conflict detected automatically during upload pipeline
    assert "Clause Conflict" in review.text or "bid_validity_from" in review.text
    # Offline deterministic baseline fields populated
    assert "GOD/2082/083-11" in review.text
    assert "19000000" in review.text
    # Non-BOQ rows from p.189 (Rev. 00) must NOT be in BOQ, while Grand Summary schedule IS preserved
    assert "Project Specification Requirement" not in review.text
    assert "Price Schedule No. 5: Grand Summary" in review.text

    # Dashboard shows uploaded tender & search filter works
    dash_filtered = client.get("/?q=GOD/2082/083-11")
    assert dash_filtered.status_code == 200
    assert "Inaruwa Substation Test Upload" in dash_filtered.text

    # Inspect DB records created by pipeline
    with db_session(settings.db_path) as conn:
        pdf_file = conn.execute(
            "SELECT id FROM tender_files WHERE tender_id = ? AND original_filename = 'inaruwa_subset.pdf'",
            (tender_id,),
        ).fetchone()
        assert pdf_file is not None
        fid = int(pdf_file["id"])

        alert_row = conn.execute(
            "SELECT id FROM alerts WHERE tender_id = ? AND alert_type = 'conflict' LIMIT 1",
            (tender_id,),
        ).fetchone()
        assert alert_row is not None
        alert_id = int(alert_row["id"])

        boq_row = conn.execute(
            "SELECT id FROM boq_items WHERE tender_id = ? LIMIT 1",
            (tender_id,),
        ).fetchone()
        assert boq_row is not None
        boq_id = int(boq_row["id"])

        chk_row = conn.execute(
            "SELECT id FROM checklist_items WHERE tender_id = ? LIMIT 1",
            (tender_id,),
        ).fetchone()
        assert chk_row is not None
        chk_id = int(chk_row["id"])

        # Verify offline extraction already created ifb_number so approve/edit works on it directly
        existing_ifb = conn.execute(
            "SELECT id FROM extracted_fields WHERE tender_id = ? AND field_key = 'ifb_number'",
            (tender_id,),
        ).fetchone()
        assert existing_ifb is not None

    # Render PDF page PNG + text metadata
    img_res = client.get(f"/api/files/{fid}/pages/1/image?dpi=100")
    assert img_res.status_code == 200
    assert img_res.headers["content-type"] == "image/png"
    assert img_res.content.startswith(b"\x89PNG")
    assert float(img_res.headers["X-Page-Width-Pt"]) > 0

    meta_res = client.get(f"/api/files/{fid}/pages/1/text")
    assert meta_res.status_code == 200
    assert meta_res.json()["page_count"] == 11

    # FTS5 search across pages
    fts_res = client.get(f"/api/tenders/{tender_id}/search?q=Inaruwa")
    assert fts_res.status_code == 200
    assert len(fts_res.json()["hits"]) >= 1

    # Human review mutations
    assert client.post(
        f"/api/tenders/{tender_id}/fields/ifb_number",
        json={"action": "approve", "value": "GOD/2082/083-11"},
    ).json()["status"] == "VERIFIED"

    assert client.post(
        f"/api/tenders/{tender_id}/alerts/{alert_id}/resolve",
        json={"resolved": True, "resolution_note": "Clarification sent to NEA"},
    ).json()["resolved"] is True

    assert client.post(
        f"/api/tenders/{tender_id}/boq/{boq_id}",
        json={"qty": "5", "reviewed": True},
    ).json()["ok"] is True

    assert client.post(
        f"/api/tenders/{tender_id}/checklist/{chk_id}",
        json={"status": "ready"},
    ).json()["status"] == "ready"

    # Upload a corrigendum -> bumps version to v2
    corr_res = client.post(
        f"/tenders/{tender_id}/upload",
        data={"role": "corrigendum", "run_llm": "off"},
        files=[("files", ("corrigendum_1.xlsx", _make_boq_xlsx_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))],
        follow_redirects=False,
    )
    assert corr_res.status_code == 303
    review_v2 = client.get(tender_url)
    assert "v2" in review_v2.text
    # Human review decisions from v1 are carried into the corrigendum version.
    with db_session(settings.db_path) as conn:
        v2_ifb = conn.execute(
            "SELECT status, reviewed_by_human FROM extracted_fields WHERE tender_id = ? AND version_no = 2 AND field_key = 'ifb_number'",
            (tender_id,),
        ).fetchone()
        assert v2_ifb is not None and v2_ifb["status"] == "VERIFIED" and v2_ifb["reviewed_by_human"] == 1
        chk_name = conn.execute("SELECT name FROM checklist_items WHERE id = ?", (chk_id,)).fetchone()["name"]
        v2_chk = conn.execute(
            "SELECT status FROM checklist_items WHERE tender_id = ? AND version_no = 2 AND name = ?",
            (tender_id, chk_name),
        ).fetchone()
        assert v2_chk is not None and v2_chk["status"] == "ready"

    # Export Excel (.xlsx) & Canonical JSON (.json)
    xlsx_dl = client.get(f"/tenders/{tender_id}/export.xlsx")
    assert xlsx_dl.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_dl.content))
    assert {
        "Summary & Dates",
        "Alerts & Conflicts",
        "Qualification Criteria",
        "Submission Checklist",
    }.issubset(set(wb.sheetnames))
    # Dynamic BOQ sheets preserve the tender's own schedules & columns (including Unit Rate / Total + Excel formulas)
    boq_sheets = [s for s in wb.sheetnames if s.startswith("BOQ - ")]
    assert len(boq_sheets) >= 2
    first_boq_ws = wb[boq_sheets[0]]
    hdr_row = [c for c in next(first_boq_ws.iter_rows(min_row=2, max_row=2, values_only=True))]
    assert any("Amount" in str(h) or "Rate" in str(h) or "Unit" in str(h) for h in hdr_row if h)

    json_dl = client.get(f"/tenders/{tender_id}/export.json")
    assert json_dl.status_code == 200
    exported = json.loads(json_dl.content.decode("utf-8"))
    assert exported["schema_version"] == "2.0"
    assert exported["version_no"] == 2
    assert len(exported["files"]) == 3
    assert len(exported["boq_schedules"]) >= 2

    # Delete tender cleanly -> removes DB records, unreferenced files, exports, and FTS5 index
    del_res = client.post(f"/tenders/{tender_id}/delete", follow_redirects=False)
    assert del_res.status_code == 303
    assert del_res.headers["location"] == "/"
    assert client.get(tender_url).status_code == 404
    dash_after = client.get("/")
    assert "Uploaded Tenders (0)" in dash_after.text
    assert list(settings.files_dir.glob("*")) == []
    assert list(settings.exports_dir.glob(f"tender_{tender_id}_v*")) == []


def test_background_job_upload_and_polling(tmp_path: Path) -> None:
    import time

    root = Path(__file__).resolve().parents[1]
    settings = get_settings(tmp_path)
    settings = type(settings)(
        **{
            **settings.__dict__,
            "rules_dir": root / "rules",
            "schemas_dir": root / "schemas",
            "openai_api_key": "",
        }
    )
    app = create_app(settings)
    client = TestClient(app)

    res = client.post(
        "/tenders/create?background=1",
        data={
            "title": "Async Background Upload Test",
            "role": "primary",
            "run_llm": "off",
        },
        files=[("files", ("ncb.pdf", _make_inaruwa_subset_bytes([7, 8, 690, 691]), "application/pdf"))],
    )
    assert res.status_code == 200
    payload = res.json()
    assert payload["ok"] is True
    job_id = payload["job_id"]
    tender_id = payload["tender_id"]

    status = "running"
    for _ in range(50):
        jr = client.get(f"/api/jobs/{job_id}")
        assert jr.status_code == 200
        jdata = jr.json()
        status = jdata["status"]
        if status in {"completed", "failed"}:
            break
        time.sleep(0.05)

    assert status == "completed"
    review = client.get(f"/tenders/{tender_id}")
    assert review.status_code == 200
    assert "Async Background Upload Test" in review.text
