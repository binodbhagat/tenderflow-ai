import json
from pathlib import Path
from types import SimpleNamespace

import fitz
import openpyxl

from tender_app.boq_extractor import extract_boq_for_tender
from tender_app.config import get_settings
from tender_app.db import create_tender, db_session, init_db
from tender_app.extractor import extract_tender_version
from tender_app.grounding import classify_tender_meta, ground_quote_in_pages
from tender_app.ingestion import create_tender_with_files, ingest_file_bytes, ingest_file_path
from tender_app.ocr_vision import ocr_scanned_pages_for_file
from tender_app.parser import parse_file_to_db
from tender_app.pipeline import process_tender_pipeline


class _FakeCompletions:
    def __init__(self, responses: list[str]):
        self._responses = list(responses)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        content = self._responses.pop(0)
        usage = SimpleNamespace(
            prompt_tokens=1500,
            completion_tokens=400,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0),
        )
        msg = SimpleNamespace(content=content)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


def _fake_openai_client(responses: list[str]):
    return SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions(responses)))


def _make_inaruwa_subset_pdf(dest: Path, page_numbers_1based: list[int]) -> None:
    import pytest

    root = Path(__file__).resolve().parents[1]
    src = root / "Sample Tender" / "1Inaruwa Bid Document.pdf"
    if not src.exists():
        pytest.skip(f"Local sample PDF not present: {src.name}")
    with fitz.open(str(src)) as src_doc, fitz.open() as out_doc:
        for pno in page_numbers_1based:
            out_doc.insert_pdf(src_doc, from_page=pno - 1, to_page=pno - 1)
        out_doc.save(str(dest))


def test_grounding_and_classification_on_inaruwa_subset(tmp_path):
    root = Path(__file__).resolve().parents[1]
    settings = get_settings(tmp_path)
    settings = type(settings)(**{**settings.__dict__, "rules_dir": root / "rules", "schemas_dir": root / "schemas"})
    settings.ensure_dirs()
    init_db(settings.db_path)

    subset_pdf = tmp_path / "inaruwa_subset.pdf"
    # Subset pages corresponding to cover, IFB (p7,p8), ITB/EQC/BDS/SCC/BOQ
    _make_inaruwa_subset_pdf(subset_pdf, [1, 4, 7, 8, 9, 37, 41, 150, 690, 691])

    with db_session(settings.db_path) as conn:
        tid, ing = create_tender_with_files(
            conn, settings, title="Inaruwa Subset", file_paths=[(subset_pdf, "primary")]
        )
        fid = ing[0].file_id
        parse_file_to_db(conn, file_id=fid)
        pages = [dict(r) for r in conn.execute("SELECT * FROM pages WHERE tender_id = ?", (tid,)).fetchall()]

    cls_res = classify_tender_meta(pages, rules_dir=settings.rules_dir)
    assert cls_res.procurement_category == "works_plant"
    assert cls_res.sbd_variant == "works_1s2e"
    assert cls_res.regime == "legacy_lowest_evaluated"
    assert cls_res.procurement_method == "NCB"

    # Page 3 in subset corresponds to original Page 7
    g_ok = ground_quote_in_pages(
        "Bids must be valid for a period of 120 days from the date bid opening",
        pages,
        preferred_file_id=fid,
        preferred_page=3,
    )
    assert g_ok.grounded
    assert g_ok.page_no == 3
    assert g_ok.bbox is not None and len(g_ok.bbox) == 4

    g_bad = ground_quote_in_pages("This quote does not exist anywhere in the tender", pages)
    assert not g_bad.grounded


def test_dual_pass_extractor_agree_disagree_and_ungrounded(tmp_path):
    root = Path(__file__).resolve().parents[1]
    settings = get_settings(tmp_path)
    settings = type(settings)(**{**settings.__dict__, "rules_dir": root / "rules", "schemas_dir": root / "schemas"})
    settings.ensure_dirs()
    init_db(settings.db_path)

    subset_pdf = tmp_path / "inaruwa_ifb_bds.pdf"
    _make_inaruwa_subset_pdf(subset_pdf, [7, 8, 37])

    with db_session(settings.db_path) as conn:
        tid, ing = create_tender_with_files(
            conn, settings, title="Inaruwa Dual Pass", file_paths=[(subset_pdf, "primary")]
        )
        fid = ing[0].file_id
        parse_file_to_db(conn, file_id=fid)

    pass1_json = json.dumps(
        {
            "fields": [
                {
                    "field_key": "ifb_number",
                    "value": "GOD/2082/083-11",
                    "quote": "Contract Identification No: GOD/2082/083-11",
                    "file_id": fid,
                    "page_no": 1,
                    "clause": "IFB",
                    "confidence": 0.99,
                },
                {
                    "field_key": "bid_security_amount_npr",
                    "value": "NRs. 1,90,00,000.00",
                    "unit": "NPR",
                    "quote": "amounting to a minimum of NRs. 1,90,00,000.00",
                    "file_id": fid,
                    "page_no": 1,
                    "clause": "IFB 7",
                    "confidence": 0.98,
                },
                {
                    "field_key": "bid_validity_days",
                    "value": "90",
                    "unit": "days",
                    "quote": "Bids must be valid for a period of 120 days",
                    "file_id": fid,
                    "page_no": 1,
                    "clause": "IFB 7",
                    "confidence": 0.70,
                },
                {
                    "field_key": "cost_estimate_npr",
                    "value": "500000000",
                    "unit": "NPR",
                    "quote": "Imaginary cost estimate not in PDF",
                    "file_id": fid,
                    "page_no": 1,
                    "clause": "IFB",
                    "confidence": 0.50,
                },
            ],
            "qualification": [
                {
                    "criterion": "registration",
                    "description": "Eligible bidders per Section V",
                    "quote": "Bidding is open to all eligible as per Section V",
                    "file_id": fid,
                    "page_no": 1,
                }
            ],
            "required_forms": [
                {
                    "name": "Bid Security (Bank Guarantee)",
                    "category": "security",
                    "mandatory": True,
                    "clause": "IFB 7",
                    "file_id": fid,
                    "page_no": 1,
                    "quote": "accompanied by a bid security or scanned copy of the bid security",
                }
            ],
        }
    )

    pass2_json = json.dumps(
        {
            "fields": [
                {
                    "field_key": "ifb_number",
                    "value": "GOD/2082/083-11",
                    "quote": "The number of the Invitation for Bids is: GOD/2082/083-11",
                    "file_id": fid,
                    "page_no": 3,
                    "clause": "BDS ITB 1.1",
                    "confidence": 0.99,
                },
                {
                    "field_key": "bid_security_amount_npr",
                    "value": "19000000.00",
                    "unit": "NPR",
                    "quote": "amounting to a minimum of NRs. 1,90,00,000.00",
                    "file_id": fid,
                    "page_no": 1,
                    "clause": "IFB 7",
                    "confidence": 0.99,
                },
                {
                    "field_key": "bid_validity_days",
                    "value": "120",
                    "unit": "days",
                    "quote": "Bids must be valid for a period of 120 days from the date bid opening",
                    "file_id": fid,
                    "page_no": 1,
                    "clause": "IFB 7",
                    "confidence": 0.98,
                },
                {
                    "field_key": "cost_estimate_npr",
                    "value": "500000000",
                    "unit": "NPR",
                    "quote": "Imaginary cost estimate not in PDF",
                    "file_id": fid,
                    "page_no": 1,
                    "clause": "IFB",
                    "confidence": 0.50,
                },
            ],
            "qualification": [
                {
                    "criterion": "registration",
                    "description": "Eligible bidders per Section V",
                    "quote": "Bidding is open to all eligible as per Section V",
                    "file_id": fid,
                    "page_no": 1,
                }
            ],
            "required_forms": [
                {
                    "name": "Bid Security (Bank Guarantee)",
                    "category": "security",
                    "mandatory": True,
                    "clause": "IFB 7",
                    "file_id": fid,
                    "page_no": 1,
                    "quote": "accompanied by a bid security or scanned copy of the bid security",
                }
            ],
        }
    )

    client = _fake_openai_client([pass1_json, pass2_json])
    with db_session(settings.db_path) as conn:
        summary = extract_tender_version(conn, settings, tender_id=tid, openai_client=client)
        assert summary.fields_saved == 4
        assert summary.verified_count == 2      # ifb_number + bid_security_amount_npr
        assert summary.needs_review_count == 2  # bid_validity_days disagreement + cost_estimate ungrounded
        assert summary.total_cost_usd > 0

        rows = {
            r["field_key"]: dict(r)
            for r in conn.execute("SELECT * FROM extracted_fields WHERE tender_id = ?", (tid,)).fetchall()
        }
        assert rows["ifb_number"]["status"] == "VERIFIED"
        assert rows["bid_security_amount_npr"]["normalized_value"] == "19000000.00"
        assert rows["bid_security_amount_npr"]["status"] == "VERIFIED"
        assert rows["bid_validity_days"]["status"] == "NEEDS_REVIEW"
        assert rows["cost_estimate_npr"]["status"] == "NEEDS_REVIEW"

        alerts = conn.execute("SELECT alert_type FROM alerts WHERE tender_id = ?", (tid,)).fetchall()
        alert_types = {a["alert_type"] for a in alerts}
        assert "dual_pass_disagreement" in alert_types
        assert "quote_ungrounded" in alert_types


def test_vision_ocr_on_scanned_pdf(tmp_path):
    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    # Build a blank/image-only PDF with zero text layer
    scanned_pdf = tmp_path / "scanned_notice.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=200)
        page.draw_rect(fitz.Rect(20, 20, 380, 180), color=(0, 0, 0), width=1)
        doc.save(str(scanned_pdf))

    with db_session(settings.db_path) as conn:
        tid, ing = create_tender_with_files(
            conn, settings, title="Scanned Notice", file_paths=[(scanned_pdf, "primary")]
        )
        fid = ing[0].file_id
        summary = parse_file_to_db(conn, file_id=fid)
        assert summary.needs_ocr_pages == 1

        client = _fake_openai_client(["Invitation for Bids | बोलपत्र नं. २०८३/०१ | Bid Security Rs. 2,50,000"])
        ocr_res = ocr_scanned_pages_for_file(conn, settings, file_id=fid, openai_client=client)
        assert ocr_res.pages_processed == 1
        assert ocr_res.total_cost_usd > 0

        p_row = conn.execute("SELECT source_type, text_content FROM pages WHERE file_id = ?", (fid,)).fetchone()
        assert p_row["source_type"] == "ocr_vision"
        assert "२०८३/०१" in p_row["text_content"]

        usage = conn.execute("SELECT image_pages FROM api_usage WHERE tender_id = ?", (tid,)).fetchone()
        assert usage["image_pages"] == 1


def test_boq_extraction_on_real_inaruwa_pages_and_xlsx(tmp_path):
    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    boq_pdf = tmp_path / "inaruwa_boq_pages.pdf"
    _make_inaruwa_subset_pdf(boq_pdf, [690, 691])

    boq_xlsx = tmp_path / "extra_boq.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Item No", "Description", "Unit", "Qty"])
    ws.append(["99", "Testing Transformer Oil BDV Kit", "Set", "2"])
    wb.save(boq_xlsx)

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Inaruwa BOQ Test")
        f_pdf = ingest_file_path(conn, settings, tender_id=tid, src_path=boq_pdf, role="boq")
        f_xlsx = ingest_file_path(conn, settings, tender_id=tid, src_path=boq_xlsx, role="boq")
        parse_file_to_db(conn, file_id=f_pdf.file_id)
        parse_file_to_db(conn, file_id=f_xlsx.file_id)

        boq_res = extract_boq_for_tender(conn, settings, tender_id=tid)
        assert boq_res.llm_fallback_pages == 0
        assert boq_res.schedules_detected >= 2
        assert boq_res.rows_inserted >= 10

        items = [dict(r) for r in conn.execute("SELECT * FROM boq_items WHERE tender_id = ?", (tid,)).fetchall()]
        descs = " | ".join(i["description"] for i in items)
        assert "Illumination System" in descs
        assert "Power Cables (PVC)" in descs
        assert "Complete Pole of circuit breaker" in descs
        assert "Testing Transformer Oil BDV Kit" in descs


def test_boq_handles_arbitrary_different_tender_format(tmp_path):
    from tender_app.exporter import export_tender_xlsx

    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    # Create a completely different BOQ format (7 columns with Rate in Figures, Rate in Words, Remarks)
    alt_xlsx = tmp_path / "different_tender_boq.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Bill No. 1 Civil"
    ws.append(["Sl. No.", "Particulars of Work", "Unit", "Quantity", "Rate in Figures", "Rate in Words", "Total Amount", "Remarks"])
    ws.append(["1", "Earthwork Excavation in Hard Rock", "Cum", "125.5", "", "", "", "As per drawing"])
    ws.append(["2", "Gabion Wall Construction", "Cum", "40", "", "", "", ""])
    ws.append(["Total", "", "", "", "", "", "", ""])
    wb.save(alt_xlsx)

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Different Format BOQ Tender")
        f_alt = ingest_file_path(conn, settings, tender_id=tid, src_path=alt_xlsx, role="boq")
        parse_file_to_db(conn, file_id=f_alt.file_id)

        boq_res = extract_boq_for_tender(conn, settings, tender_id=tid)
        assert boq_res.schedules_detected == 1

        sch = conn.execute("SELECT * FROM boq_schedules WHERE tender_id = ?", (tid,)).fetchone()
        headers = json.loads(sch["headers_json"])
        assert headers == [
            "Sl. No.",
            "Particulars of Work",
            "Unit",
            "Quantity",
            "Rate in Figures",
            "Rate in Words",
            "Total Amount",
            "Remarks",
        ]

        xlsx_path = export_tender_xlsx(conn, settings, tender_id=tid)
        out_wb = openpyxl.load_workbook(xlsx_path)
        boq_ws = next(out_wb[name] for name in out_wb.sheetnames if name.startswith("BOQ - "))
        exported_headers = list(next(boq_ws.iter_rows(min_row=2, max_row=2, values_only=True)))
        assert exported_headers == headers
        # Row 3 should have live Excel formula =D3*E3 in Total Amount (col G)
        assert boq_ws["G3"].value == "=D3*E3"
        # Total row (row 5) should have =SUM(G3:G4)
        assert boq_ws["G5"].value == "=SUM(G3:G4)"


def test_exporter_formula_safety_and_word_boundaries(tmp_path):
    from tender_app.exporter import _resolve_formula_plan, export_tender_xlsx

    # Word boundary check: "Directorate" must NOT match "rate", and "Total EXW ... Unit Rate" must map to rate, not total
    headers_s2 = [
        "Item No.",
        "Item description",
        "Quantity",
        "Unit",
        "Total EXW Price (Excluding Taxes and Duties) Unit Rate (NRs)",
        "Amount (NRs)",
        "Remarks",
    ]
    t_col, f_cols = _resolve_formula_plan(headers_s2, ["1", "2", "3", "4", "5", "6", "7"], None)
    assert t_col == 5  # Amount (NRs)
    assert f_cols == [2, 4]  # Quantity * Unit Rate

    # Currency factor column under formula_hint "6 = 4x 5" must be rejected cleanly
    headers_s46 = [
        "Sl. No.",
        "Description",
        "Item",
        "Training duration in days",
        "Training Charges Currency",
        "Total Training Charges",
    ]
    t_col2, f_cols2 = _resolve_formula_plan(headers_s46, ["1", "2", "3", "4", "5", "6 = 4x 5"], "6 = 4x 5")
    assert t_col2 is None and f_cols2 == []

    # Row containing non-numeric string factor "-" must NOT get =qty*rate formula (#VALUE! prevention)
    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Schedule 1 Supply"
    ws.append(["Item No.", "Description", "Unit", "Qty", "Unit Rate", "Total Amount"])
    ws.append(["1", "Switchgear", "Set", "2", "100", ""])
    ws.append(["2", "Optional Item", "Lot", "1", "-", ""])
    p_xlsx = tmp_path / "dash_rate.xlsx"
    wb.save(p_xlsx)

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Formula Safety Tender")
        f_id = ingest_file_path(conn, settings, tender_id=tid, src_path=p_xlsx, role="boq").file_id
        parse_file_to_db(conn, file_id=f_id)
        extract_boq_for_tender(conn, settings, tender_id=tid)
        out_path = export_tender_xlsx(conn, settings, tender_id=tid)
        out_wb = openpyxl.load_workbook(out_path)
        s = next(out_wb[n] for n in out_wb.sheetnames if n.startswith("BOQ - "))
        assert s["F3"].value == "=D3*E3"
        assert s["F4"].value in ("", None)


def test_boq_banner_cleanup_role_scoping_and_deadline_regression(tmp_path):
    from tender_app.boq_extractor import _pop_embedded_title_rows
    from tender_app.offline_extractor import extract_offline_baseline_fields
    from tender_app.section_router import classify_page_section

    # Split banner rows inside a table get stripped and yield the sub-schedule title
    rows_s = [
        ["NEPAL ELECTRICITY AUTHORITY Bid Price Schedule", "", "", "", ""],
        ["Sched", "ule No. 4: Services", "", "", ""],
        ["Sched", "ule 4.5: Training Charges", "", "", ""],
        ["Sl. No.", "Description", "Unit", "Quantity", "Rate"],
        ["1", "Training Batch A", "Day", "5", ""],
    ]
    rows_m = [[c for c in r] for r in rows_s]
    title, b_s, _ = _pop_embedded_title_rows(rows_s, rows_m)
    assert title and "4.5" in title
    assert b_s[0][0] == "Sl. No."

    # Technical spec page with Qty/Nos must NOT flip TECH_SPEC -> BOQ without price columns
    tech_res = classify_page_section("Sl. No.\nDescription\nQty.\nNos. 2\nSet 1", prev_section="TECH_SPEC")
    assert tech_res.section_code == "TECH_SPEC"

    # Dedicated role='boq' scopes extraction away from supporting files & extracts Dharan-style deadline
    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    primary_pdf = tmp_path / "vol1.pdf"
    with fitz.open() as d:
        p = d.new_page()
        p.insert_text(
            (40, 60),
            "Section 2: Bid Data Sheet\nITB 1.1\nContract Identification No: TEST/83/84-9\n"
            "ITB 22.1\nThe deadline for bid submission is:\nDate: 6th November 2026 i.e. 2083 Kartik 20\n"
            "Time: 12:00 Hrs NPT\n",
        )
        d.save(str(primary_pdf))

    sup_xlsx = tmp_path / "vol2_tech.xlsx"
    wb_s = openpyxl.Workbook()
    ws_s = wb_s.active
    ws_s.append(["S.No", "Particulars", "Unit", "Qty"])
    ws_s.append(["1", "Technical Parameter Only", "Nos", "4"])
    wb_s.save(sup_xlsx)

    boq_xlsx = tmp_path / "vol3_boq.xlsx"
    wb_b = openpyxl.Workbook()
    ws_b = wb_b.active
    ws_b.title = "Schedule No. 1 Plant"
    ws_b.append(["Item No.", "Description", "Unit", "Quantity", "Unit Rate", "Amount"])
    ws_b.append(["1", "220 kV Power Transformer", "Set", "2", "", ""])
    wb_b.save(boq_xlsx)

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Scoped Multi-Volume Tender")
        f1 = ingest_file_path(conn, settings, tender_id=tid, src_path=primary_pdf, role="primary").file_id
        f2 = ingest_file_path(conn, settings, tender_id=tid, src_path=sup_xlsx, role="supporting").file_id
        f3 = ingest_file_path(conn, settings, tender_id=tid, src_path=boq_xlsx, role="boq").file_id
        for fid in (f1, f2, f3):
            parse_file_to_db(conn, file_id=fid)

        saved = extract_offline_baseline_fields(conn, settings, tender_id=tid)
        assert saved >= 1
        dl_row = conn.execute(
            "SELECT normalized_value FROM extracted_fields WHERE tender_id = ? AND field_key = 'submission_deadline'",
            (tid,),
        ).fetchone()
        assert dl_row is not None and dl_row["normalized_value"] == "2026-11-06"

        boq = extract_boq_for_tender(conn, settings, tender_id=tid)
        assert boq.schedules_detected == 1
        items = [dict(r) for r in conn.execute("SELECT description FROM boq_items WHERE tender_id = ?", (tid,)).fetchall()]
        assert len(items) == 1
        assert "Transformer" in items[0]["description"]


def test_xband_continuation_prevents_column1_splits_on_inaruwa(tmp_path):
    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    sub_pdf = tmp_path / "inaruwa_cont.pdf"
    _make_inaruwa_subset_pdf(sub_pdf, [687, 692, 695, 697, 699, 700])

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Inaruwa X-Band Test")
        f_id = ingest_file_path(conn, settings, tender_id=tid, src_path=sub_pdf, role="boq").file_id
        parse_file_to_db(conn, file_id=f_id)
        boq = extract_boq_for_tender(conn, settings, tender_id=tid)

        scheds = [dict(r) for r in conn.execute("SELECT title, headers_json, start_page, end_page FROM boq_schedules WHERE tender_id = ? ORDER BY schedule_order", (tid,)).fetchall()]
        titles = [s["title"] for s in scheds]
        assert len(scheds) == 2, f"Expected 2 merged schedules, got {titles}"
        assert all("Column 1" not in s["headers_json"] for s in scheds)
        assert "Price Schedule No. 1" in scheds[0]["title"]
        assert scheds[0]["start_page"] == 1 and scheds[0]["end_page"] == 2
        assert "Price Schedule No. 4A" in scheds[1]["title"]
        assert scheds[1]["start_page"] == 3 and scheds[1]["end_page"] == 6

        descs = " | ".join(r["description"] for r in conn.execute("SELECT description FROM boq_items WHERE tender_id = ?", (tid,)).fetchall())
        assert "REF protection relay" in descs
        assert "Day Works: Unskilled Manpower" in descs
        assert boq.rows_inserted >= 25


def test_option_b_vision_escalation_and_semantic_column_roles(tmp_path):
    from tender_app.exporter import export_tender_xlsx
    from tender_app.llm_client import extract_json_text

    assert extract_json_text("Sure! ```json\n{\"ok\": true}\n```") == '{"ok": true}'

    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    # Create a borderless PDF BOQ with unusual custom headers ("Price Each", "Extension")
    pdf_path = tmp_path / "borderless_boq.pdf"
    with fitz.open() as d:
        p = d.new_page()
        p.insert_text(
            (40, 60),
            "Schedule No. 9: Telemetry Works\nLine ID   Scope of Work   Measure   No. of Batches   Price Each   Extension\n1   SCADA Panel   Lot   3   (blank)   (blank)\n",
        )
        d.save(str(pdf_path))

    vision_json = json.dumps(
        {
            "continues_previous": False,
            "schedule_title": "Schedule No. 9: Telemetry Works",
            "headers": ["Line ID", "Scope of Work", "Measure", "No. of Batches", "Price Each", "Extension"],
            "col_numbers": [],
            "rows": [
                {"row_kind": "item", "cells": ["1", "SCADA Panel Supply & Test", "Lot", "3", "", ""]},
                {"row_kind": "total", "cells": ["", "Total Telemetry Works", "", "", "", ""]},
            ],
        }
    )
    role_map_json = json.dumps(
        {
            "columns": [
                {"col_index": 0, "role": "item_no"},
                {"col_index": 1, "role": "description"},
                {"col_index": 2, "role": "unit"},
                {"col_index": 3, "role": "qty"},
                {"col_index": 4, "role": "rate"},
                {"col_index": 5, "role": "amount"},
            ],
            "target_amount_col": 5,
            "factor_cols": [3, 4],
        }
    )

    fake_client = _fake_openai_client([vision_json, role_map_json])
    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Option B Borderless BOQ")
        fid = ingest_file_path(conn, settings, tender_id=tid, src_path=pdf_path, role="boq").file_id
        parse_file_to_db(conn, file_id=fid)

        boq = extract_boq_for_tender(conn, settings, tender_id=tid, openai_client=fake_client)
        assert boq.llm_fallback_pages == 1
        assert boq.schedules_detected == 1
        assert boq.rows_inserted == 2

        sch = conn.execute("SELECT column_roles_json FROM boq_schedules WHERE tender_id = ?", (tid,)).fetchone()
        assert sch is not None and sch["column_roles_json"]
        roles = json.loads(sch["column_roles_json"])
        assert roles["target_amount_col"] == 5 and roles["factor_cols"] == [3, 4]

        # Even though headers are "No. of Batches" * "Price Each" -> "Extension", Excel formula uses semantic roles!
        xlsx_path = export_tender_xlsx(conn, settings, tender_id=tid)
        wb = openpyxl.load_workbook(xlsx_path)
        ws = next(wb[n] for n in wb.sheetnames if n.startswith("BOQ - "))
        assert ws["F3"].value == "=D3*E3"
        assert ws["F4"].value == "=SUM(F3:F3)"


def test_inaruwa_boq_dedup_merged_headers_and_grand_summary_links(tmp_path):
    from tender_app.exporter import export_tender_xlsx

    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    # Full BOQ section slice of real Inaruwa PDF (Grand Summary p.686 + Schedule 1 p.687 + Schedule 2 p.693 + Schedule 3 p.694 + Schedule 4A p.695-700)
    boq_pdf = tmp_path / "inaruwa_boq_fidelity.pdf"
    _make_inaruwa_subset_pdf(boq_pdf, [686, 687, 693, 694, 695, 697, 698, 699, 700])

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Inaruwa BOQ Mirror Fidelity")
        fid = ingest_file_path(conn, settings, tender_id=tid, src_path=boq_pdf, role="boq").file_id
        parse_file_to_db(conn, file_id=fid)
        extract_boq_for_tender(conn, settings, tender_id=tid)

        # Verify no overlapping-row or nested-table duplicates from p.697/698/699
        items = [dict(r) for r in conn.execute("SELECT description, qty FROM boq_items WHERE tender_id = ? ORDER BY id", (tid,)).fetchall()]
        descs = [i["description"] for i in items]
        assert descs.count("Civil works") == 1
        assert descs.count("Lattice structure, foundation bolts & fasteners") == 2  # once Supply p.697, once Install p.699 (never 4x)
        assert descs.count("Pipe Structure, foundation bolts & fasteners") == 2

        xlsx_path = export_tender_xlsx(conn, settings, tender_id=tid)
        wb = openpyxl.load_workbook(xlsx_path, data_only=False)
        assert "BOQ - Schedule 5" in wb.sheetnames
        assert "BOQ - Schedule 1" in wb.sheetnames
        assert "BOQ - Schedule 2" in wb.sheetnames
        assert "BOQ - Schedule 3" in wb.sheetnames
        assert "BOQ - Schedule 4A" in wb.sheetnames

        # Check 2-tier merged group headers on Schedule 1 (Estimated spans C2:D2, CIP spans E2:F2)
        ws1 = wb["BOQ - Schedule 1"]
        merged_coords = {str(rng) for rng in ws1.merged_cells.ranges}
        assert "C2:D2" in merged_coords and "E2:F2" in merged_coords
        assert ws1["C2"].value == "Estimated" and ws1["C3"].value == "Unit" and ws1["D3"].value == "Quantity"
        # Column numbers row sits on row 4; data items start row 5 -> Power Transformer row has =D6*E6
        assert any(ws1[f"F{r}"].value == f"=D{r}*E{r}" for r in range(5, ws1.max_row + 1))

        # Schedule 2 preserves blank bidder entry rows + =SUM(...) on TOTAL OF SCHEDULE 2
        ws2 = wb["BOQ - Schedule 2"]
        assert ws2["A10"].value == "TOTAL OF SCHEDULE 2"
        assert str(ws2["F10"].value).startswith("=SUM(")

        # Schedule 4A parent group item "4 | Earthwork in Excavation..." (empty Qty) does NOT emit =D*E
        ws4a = wb["BOQ - Schedule 4A"]
        earthwork_row = next(
            r for r in range(4, ws4a.max_row + 1)
            if "Earthwork in Excavation" in str(ws4a[f"B{r}"].value or "")
        )
        assert ws4a[f"F{earthwork_row}"].value in ("", None)

        # Grand Summary links Schedule 1, 2, 4A dynamically (either direct TOTAL cell or =SUM range) and preserves Schedule 3 note
        ws5 = wb["BOQ - Schedule 5"]
        assert str(ws5["C3"].value).startswith("=SUM('BOQ - Schedule 1'!")
        assert str(ws5["C4"].value).startswith("='BOQ - Schedule 2'!")
        assert ws5["C5"].value == "Include in Schedule 1 or 2"
        assert str(ws5["C6"].value).startswith("='BOQ - Schedule 4A'!")


def test_bcu_rotated_boq_multi_formulas_and_summary_links(tmp_path):
    """Verify rotation-corrected BOQ extraction, preamble filtering, multi-formula rows, and Schedule 5 sub-links."""
    from tender_app.exporter import export_tender_xlsx

    import pytest

    root = Path(__file__).resolve().parents[1]
    bcu_pdf = root / "Sample Tender" / "2BID Document_BCU.pdf"
    if not bcu_pdf.exists():
        pytest.skip(f"Local sample PDF not present: {bcu_pdf.name}")

    with fitz.open(str(bcu_pdf)) as src_doc, fitz.open() as out_doc:
        # Include Preamble prose pages (285, 290) + all actual Schedule pages (291-296)
        for pno in [285, 286, 290, 291, 292, 293, 294, 295, 296]:
            out_doc.insert_pdf(src_doc, from_page=pno - 1, to_page=pno - 1)
        subset_bytes = out_doc.tobytes()

    settings = get_settings(tmp_path)
    settings = type(settings)(**{**settings.__dict__, "rules_dir": root / "rules", "schemas_dir": root / "schemas", "openai_api_key": ""})
    init_db(settings.db_path)
    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="BCU Subset BOQ Test")
        ingest_file_bytes(
            conn,
            settings,
            tender_id=tid,
            filename="bcu_boq_subset.pdf",
            data=subset_bytes,
            role="primary",
        )
        process_tender_pipeline(conn, settings, tender_id=tid, run_llm_extraction=False)

        xlsx_path = export_tender_xlsx(conn, settings, tender_id=tid)
        wb = openpyxl.load_workbook(xlsx_path, data_only=False)

        assert wb.sheetnames == [
            "Summary & Dates",
            "Alerts & Conflicts",
            "Qualification Criteria",
            "BOQ - Schedule 1",
            "BOQ - Schedule 2",
            "BOQ - Schedule 4(a)",
            "BOQ - Schedule 4(b)",
            "BOQ - Schedule 4(c)",
            "BOQ - Schedule 5",
            "Submission Checklist",
            "Audit Log",
        ]

        # Schedule 2 multi-expression column formulas (6=(4)x(5), 8=(4)x(7), 9=6+8)
        ws2 = wb["BOQ - Schedule 2"]
        assert ws2["F5"].value == "=D5*E5"
        assert ws2["H5"].value == "=D5*G5"
        assert ws2["I5"].value == "=F5+H5"
        assert ws2["I6"].value == "=SUM(I5:I5)"

        # Rotated Schedule 4(a) extracts actual items cleanly rather than banner words
        ws4a = wb["BOQ - Schedule 4(a)"]
        assert ws4a["B7"].value == "132 kV Bays"
        assert ws4a["D7"].value == 26
        assert ws4a["F7"].value == "=D7*E7"
        assert ws4a["F22"].value == "=SUM(F6:F21)"

        # Grand Summary links Schedule 1, 2, 4(a), 4(b), 4(c) cleanly without double-counting Schedule 4
        ws5 = wb["BOQ - Schedule 5"]
        assert ws5["C3"].value == "='BOQ - Schedule 1'!G24"
        assert ws5["C4"].value == "='BOQ - Schedule 2'!I6"
        assert ws5["C6"].value == "=C7 + C8 + C9"
        assert ws5["C7"].value == "='BOQ - Schedule 4(a)'!F22"
        assert ws5["C8"].value == "='BOQ - Schedule 4(b)'!H7"
        assert ws5["C9"].value == "='BOQ - Schedule 4(c)'!G7"
        assert ws5["C10"].value == "=C3 + C4 + C5 + C6"
