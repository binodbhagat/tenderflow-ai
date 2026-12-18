import io
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import fitz
import openpyxl

from tender_app.audit_engine import _value_quote_mismatch
from tender_app.boq_audit import reconcile_boq
from tender_app.boq_extractor import extract_boq_for_tender
from tender_app.company import evaluate_bidder_fit, get_profile, save_profile
from tender_app.config import get_settings
from tender_app.coverage import get_coverage_summary, record_coverage
from tender_app.db import create_tender, db_session, init_db, log_audit, utc_now_iso
from tender_app.deadlines import build_timeline
from tender_app.extractor import extract_tender_version
from tender_app.ingestion import ingest_file_bytes, ingest_file_path
from tender_app.normalizers import normalize_field_value
from tender_app.offline_extractor import extract_offline_baseline_fields
from tender_app.parser import parse_file_to_db
from tender_app.readiness import evaluate_readiness, load_critical_field_keys, refresh_review_status
from tender_app.web.app import create_app


def _settings(tmp_path: Path):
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
    settings.ensure_dirs()
    init_db(settings.db_path)
    return settings


def _insert_fields(conn, tid, version_no, fields, *, status="VERIFIED", reviewed=0):
    now = utc_now_iso()
    for key in fields:
        conn.execute(
            """
            INSERT INTO extracted_fields (
                tender_id, version_no, field_key, is_critical, value_json,
                normalized_value, status, reviewed_by_human, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (tid, version_no, key, json.dumps("x"), "x", status, reviewed, now),
        )


def test_coverage_records_included_and_skipped_reasons(tmp_path):
    settings = _settings(tmp_path)
    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Coverage")
        fid = conn.execute(
            """
            INSERT INTO tender_files (
                tender_id, version_no, role, original_filename, file_hash,
                stored_path, file_size_bytes, parsed_status, uploaded_at
            ) VALUES (?, 1, 'primary', 'a.pdf', 'hash1', 'a.pdf', 1, 'parsed', ?)
            """,
            (tid, utc_now_iso()),
        ).lastrowid
        pages = [
            {"file_id": fid, "page_no": 1, "section_code": "IFB"},
            {"file_id": fid, "page_no": 2, "section_code": "EQC"},
        ]
        record_coverage(
            conn,
            tender_id=tid,
            version_no=1,
            pages=pages,
            included_keys={(fid, 1)},
            skipped_reason_for={(fid, 2): "context_cap"},
        )
        summary = get_coverage_summary(conn, tid, 1)
        assert summary["total_pages"] == 2
        assert summary["included_pages"] == 1
        assert summary["skipped_pages"] == 1
        assert summary["skipped_by_reason"] == {"context_cap": 1}
        assert summary["skipped_list"][0]["page_no"] == 2


def test_readiness_blockers_and_status_transitions(tmp_path):
    settings = _settings(tmp_path)
    critical = load_critical_field_keys(settings)
    assert len(critical) >= 10

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Readiness")
        report = evaluate_readiness(conn, settings, tid)
        assert report.review_status == "has_conflicts"
        assert not report.ready
        assert report.critical_missing == len(critical)

        _insert_fields(conn, tid, 1, critical)
        conn.execute(
            """
            INSERT INTO checklist_items (tender_id, version_no, name, mandatory, status)
            VALUES (?, 1, 'Bid Security', 1, 'pending')
            """,
            (tid,),
        )
        report = refresh_review_status(conn, settings, tid)
        assert report.review_status == "needs_review"
        assert report.critical_missing == 0
        assert report.mandatory_pending == 1
        assert report.hard_blockers == []

        conn.execute("UPDATE checklist_items SET status = 'ready' WHERE tender_id = ?", (tid,))
        report = refresh_review_status(conn, settings, tid)
        assert report.review_status == "verified"
        assert report.ready

        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO alerts (tender_id, version_no, severity, alert_type, title, detail, created_at)
            VALUES (?, 1, 'warning', 'rule_validation', 'Check', 'Detail', ?)
            """,
            (tid, now),
        )
        assert refresh_review_status(conn, settings, tid).review_status == "needs_review"
        conn.execute(
            """
            INSERT INTO alerts (tender_id, version_no, severity, alert_type, title, detail, created_at)
            VALUES (?, 1, 'error', 'rule_validation', 'Bad', 'Detail', ?)
            """,
            (tid, now),
        )
        report = refresh_review_status(conn, settings, tid)
        assert report.review_status == "has_conflicts"
        assert report.open_errors == 1


def test_deadlines_timeline_bs_dates_and_derived_security(tmp_path):
    settings = _settings(tmp_path)
    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Timeline", procurement_category="works_plant")
        now = utc_now_iso()
        rows = [
            ("submission_deadline", "2026-07-15", "2026-07-15", "2026/03/31 (2026-07-15) at 12:00 hrs"),
            ("opening_datetime", "2026-07-16", "2026-07-16", "2026/04/01 (2026-07-16) at 13:00 hrs"),
            ("bid_validity_days", "120", "120", "Bids must be valid for a period of 120 days from the date bid opening"),
            ("bid_validity_from", "date of bid opening", "date of bid opening", ""),
        ]
        for key, val, norm, quote in rows:
            conn.execute(
                """
                INSERT INTO extracted_fields (
                    tender_id, version_no, field_key, is_critical, value_json,
                    normalized_value, quote, status, updated_at
                ) VALUES (?, 1, ?, 1, ?, ?, ?, 'VERIFIED', ?)
                """,
                (tid, key, json.dumps(val), norm, quote, now),
            )
        tl = build_timeline(conn, settings, tender_id=tid, today=date(2026, 7, 1))
        by_key = {m["key"]: m for m in tl["milestones"]}
        assert by_key["clarification_cutoff"]["date"] == "2026-07-05"
        assert by_key["submission_deadline"]["date"] == "2026-07-15"
        assert by_key["submission_deadline"]["bs_date"] == "2083/03/31"
        assert by_key["bid_validity_end"]["date"] == "2026-11-13"
        assert by_key["bid_security_valid_until"]["date"] == "2026-12-13"
        assert by_key["bid_security_valid_until"]["source"] == "derived"
        assert tl["next_milestone"]["key"] == "clarification_cutoff"
        assert tl["next_milestone"]["days_left"] == 4
        assert tl["overdue"] is False

        past = build_timeline(conn, settings, tender_id=tid, today=date(2027, 1, 1))
        assert past["next_milestone"] is None
        assert past["overdue"] is True


def test_boq_audit_detects_arithmetic_and_total_mismatch(tmp_path):
    settings = _settings(tmp_path)
    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="BOQ Audit")
        headers = ["Description", "Unit", "Qty", "Rate", "Amount"]
        roles = {"columns": {"2": "qty", "3": "rate", "4": "amount"}, "target_amount_col": 4, "factor_cols": [2, 3]}
        sid = conn.execute(
            """
            INSERT INTO boq_schedules (
                tender_id, version_no, schedule_order, title, headers_json, column_roles_json
            ) VALUES (?, 1, 1, 'Schedule 1', ?, ?)
            """,
            (tid, json.dumps(headers), json.dumps(roles)),
        ).lastrowid
        for row_kind, desc, qty, unit, cells, reviewed in [
            ("item", "Good row", "2", "Nos", ["Good row", "Nos", "2", "10", "20"], 1),
            ("item", "Wrong amount", "3", "Nos", ["Wrong amount", "Nos", "3", "5", "99"], 0),
            ("total", "Total", "", "", ["Total", "", "", "", "20"], 0),
        ]:
            conn.execute(
                """
                INSERT INTO boq_items (
                    tender_id, version_no, schedule_id, row_kind, description, qty, unit,
                    cells_json, reviewed
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tid, sid, row_kind, desc, qty, unit, json.dumps(cells), reviewed),
            )
        report = reconcile_boq(conn, tid, 1)
        assert report["total_items"] == 2
        assert report["unreviewed_items"] == 1
        kinds = {i["kind"] for i in report["issues"]}
        assert "arithmetic_mismatch" in kinds
        assert "total_mismatch" in kinds
        arith = next(i for i in report["issues"] if i["kind"] == "arithmetic_mismatch")
        assert arith["count"] == 1
        total = next(i for i in report["issues"] if i["kind"] == "total_mismatch")
        assert "119" in total["detail"] and "20" in total["detail"]


def test_company_profile_fit_met_not_met_and_missing():
    profile = {
        "legal_name": "Test JV",
        "registration_expiry": "2083/03/31",
        "pan_vat": "123456789",
        "tax_clearance_expiry": "2026-06-30",
        "net_worth_npr": "2,00,00,000",
        "liquid_assets_npr": "50,00,000",
        "credit_line_npr": "1,00,00,000",
        "turnover_1": "5 crore",
        "turnover_2": "4,00,00,000",
        "turnover_3": "3,00,00,000",
        "similar_contracts_count": "1",
        "largest_similar_contract_npr": "80000000",
    }
    quals = [
        {"criterion": "turnover", "description": "Average annual turnover", "threshold_npr": "40000000", "years": 3},
        {"criterion": "experience", "description": "Similar contracts", "threshold_npr": "100000000", "contracts": 2},
        {"criterion": "registration", "description": "Valid registration"},
        {"criterion": "tax_clearance", "description": "Valid tax clearance"},
        {"criterion": "net_worth", "description": "Positive net worth"},
    ]
    fit = evaluate_bidder_fit(quals, profile, today=date(2026, 7, 1))
    assert fit[0]["status"] == "met"          # average 4,00,00,000 meets 4,00,00,000
    assert fit[1]["status"] == "not_met"      # only 1 of 2 contracts and 80m < 100m
    assert fit[2]["status"] == "met"          # 2083/03/31 == 2026-07-14 >= today
    assert fit[3]["status"] == "not_met"      # expired 2026-06-30
    assert fit[4]["status"] == "met"

    missing = evaluate_bidder_fit(quals[:1], {}, today=date(2026, 7, 1))
    assert missing[0]["status"] == "evidence_missing"


def test_normalize_field_value_handles_amounts_days_dates():
    assert normalize_field_value("bid_security_amount_npr", "NRs. 1,90,00,000.00") == "19000000.00"
    assert normalize_field_value("bid_validity_days", "120 days") == "120"
    assert normalize_field_value("submission_deadline", "2083/03/31") == "2026-07-15"
    assert normalize_field_value("submission_deadline", "15 July 2026") == "2026-07-15"
    assert normalize_field_value("submission_deadline", "not a date") is None
    assert normalize_field_value("ifb_number", "  GOD/2082/083-11 ") == "god/2082/083-11"


def test_value_quote_mismatch_flags_bad_amount_day_and_date():
    assert _value_quote_mismatch("bid_security_amount_npr", "19000000.00", "NRs. 2,00,00,000.00")
    assert _value_quote_mismatch("bid_security_amount_npr", "19000000.00", "NRs. 1,90,00,000.00") is None
    assert _value_quote_mismatch("bid_validity_days", "120", "valid for 90 days")
    assert _value_quote_mismatch("bid_validity_days", "120", "valid for 120 days") is None
    assert _value_quote_mismatch("submission_deadline", "2026-07-15", "deadline 2026/07/16")
    assert _value_quote_mismatch("submission_deadline", "2026-07-15", "deadline 2083/03/31") is None


class _FakeCompletions:
    def __init__(self, responses):
        self._responses = list(responses)

    def create(self, **kwargs):
        content = self._responses.pop(0)
        usage = SimpleNamespace(
            prompt_tokens=100, completion_tokens=50,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0),
        )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))], usage=usage
        )


def _fake_client(responses):
    return SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions(responses)))


def test_extractor_same_version_reprocess_marks_amended_and_keeps_unreturned_fields(tmp_path):
    import pytest

    settings = _settings(tmp_path)
    root = Path(__file__).resolve().parents[1]
    src = root / "Sample Tender" / "1Inaruwa Bid Document.pdf"
    if not src.exists():
        pytest.skip(f"Local sample PDF not present: {src.name}")
    subset = tmp_path / "subset.pdf"
    with fitz.open(str(src)) as src_doc, fitz.open() as out_doc:
        for pno in (7, 8, 37):
            out_doc.insert_pdf(src_doc, from_page=pno - 1, to_page=pno - 1)
        out_doc.save(str(subset))

    from tender_app.grounding import classify_tender_meta
    from tender_app.ingestion import create_tender_with_files
    from tender_app.parser import parse_file_to_db

    with db_session(settings.db_path) as conn:
        tid, ing = create_tender_with_files(
            conn, settings, title="Carry Forward", file_paths=[(subset, "primary")]
        )
        fid = ing[0].file_id
        parse_file_to_db(conn, file_id=fid)
        pages = [dict(r) for r in conn.execute("SELECT * FROM pages WHERE tender_id = ?", (tid,)).fetchall()]
        cls = classify_tender_meta(pages, rules_dir=settings.rules_dir)
        conn.execute(
            "UPDATE tenders SET procurement_category = ?, sbd_variant = ?, regime = ? WHERE id = ?",
            (cls.procurement_category, cls.sbd_variant, cls.regime, tid),
        )

        def _payload(ifb_value):
            return json.dumps({
                "fields": [{
                    "field_key": "ifb_number",
                    "value": ifb_value,
                    "quote": "The number of the Invitation for Bids is: GOD/2082/083-11",
                    "file_id": fid,
                    "page_no": 3,
                    "clause": "IFB",
                    "confidence": 0.99,
                }],
                "qualification": [],
                "required_forms": [],
            })

        extract_tender_version(
            conn, settings, tender_id=tid, openai_client=_fake_client([_payload("GOD/2082/083-11")] * 2)
        )
        conn.execute(
            """
            UPDATE extracted_fields
            SET status = 'EDITED', reviewed_by_human = 1, normalized_value = 'god/2082/083-11'
            WHERE tender_id = ? AND field_key = 'ifb_number'
            """,
            (tid,),
        )
        # A manually added field missing from the second extraction should also survive.
        _insert_fields(conn, tid, 1, ["purchaser"], status="EDITED", reviewed=1)

        extract_tender_version(
            conn, settings, tender_id=tid, openai_client=_fake_client([_payload("GOD/2082/083-12")] * 2)
        )
        rows = {
            r["field_key"]: dict(r)
            for r in conn.execute("SELECT * FROM extracted_fields WHERE tender_id = ?", (tid,)).fetchall()
        }
        assert rows["ifb_number"]["status"] == "AMENDED"
        assert json.loads(rows["ifb_number"]["value_json"]) == "GOD/2082/083-12"
        assert rows["purchaser"]["status"] == "EDITED"
        assert rows["purchaser"]["reviewed_by_human"] == 1


def test_web_field_add_company_profile_and_readiness_api(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)
    from fastapi.testclient import TestClient

    client = TestClient(app)
    assert client.get("/company").status_code == 200
    save_res = client.post(
        "/company",
        data={"legal_name": "Test Builders", "pan_vat": "123456789", "turnover_1": "2 crore"},
        follow_redirects=False,
    )
    assert save_res.status_code == 303
    with db_session(settings.db_path) as conn:
        profile = get_profile(conn)
    assert profile["legal_name"] == "Test Builders"
    assert profile["turnover_1"] == "2 crore"

    with db_session(settings.db_path) as conn:
        tid = create_tender(
            conn,
            title="API Tender",
            procurement_category="works_plant",
            sbd_variant="works_1s2e",
            regime="legacy_lowest_evaluated",
        )
        conn.execute(
            """
            INSERT INTO checklist_items (tender_id, version_no, name, mandatory, status)
            VALUES (?, 1, 'Form', 1, 'ready')
            """,
            (tid,),
        )

    # Adding a missing critical field normalizes the value and creates the row.
    res = client.post(
        f"/api/tenders/{tid}/fields/submission_deadline",
        json={"action": "edit", "value": "2083/03/31"},
    )
    assert res.status_code == 200
    out = res.json()
    assert out["added"] is True
    assert out["normalized_value"] == "2026-07-15"

    bad = client.post(
        f"/api/tenders/{tid}/fields/submission_deadline",
        json={"action": "edit", "value": "not a date"},
    )
    assert bad.status_code == 400

    bad_amount = client.post(
        f"/api/tenders/{tid}/fields/cost_estimate_npr",
        json={"action": "edit", "value": "abc"},
    )
    assert bad_amount.status_code == 400

    missing_key = client.post(f"/api/tenders/{tid}/fields/not_a_key", json={"action": "edit", "value": "x"})
    assert missing_key.status_code == 404

    readiness = client.get(f"/api/tenders/{tid}/readiness").json()
    assert readiness["review_status"] == "has_conflicts"
    assert "submission_deadline" not in readiness["hard_blockers"][0]["detail"]

    # Fill every remaining critical field through the API to prove the offline review loop can reach verified.
    critical = load_critical_field_keys(settings)
    values = {
        "ifb_number": "GOD/2082/083-11",
        "tender_title": "Test Tender",
        "purchaser": "NEA",
        "manufacturer_authorization": "Required",
        "bid_validity_days": "120",
        "bid_validity_from": "date of bid opening",
        "bid_security_amount_npr": "19000000",
        "bid_security_valid_until": "2026-12-20",
        "submission_deadline": "2026-07-15",
        "opening_datetime": "2026-07-16",
        "cost_estimate_npr": "700000000",
    }
    for key in critical:
        r = client.post(f"/api/tenders/{tid}/fields/{key}", json={"action": "edit", "value": values[key]})
        assert r.status_code == 200, (key, r.text)
    # Opening before submission triggers the chronology error; fix it to get a clean timeline.
    r = client.post(
        f"/api/tenders/{tid}/fields/opening_datetime",
        json={"action": "edit", "value": "2026-07-17"},
    )
    assert r.status_code == 200
    readiness = client.get(f"/api/tenders/{tid}/readiness").json()
    assert readiness["critical_missing"] == 0
    assert readiness["critical_unverified"] == 0
    assert readiness["ready"] is True, readiness["hard_blockers"] + readiness["review_blockers"]
    assert readiness["review_status"] == "verified"


def test_boq_edit_syncs_cells_and_columns_and_reconciles(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)
    from fastapi.testclient import TestClient

    client = TestClient(app)
    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="BOQ Sync")
        headers = ["Description", "Unit", "Qty", "Rate", "Amount"]
        roles = {
            "columns": {"0": "description", "1": "unit", "2": "qty", "3": "rate", "4": "amount"},
            "target_amount_col": 4,
            "factor_cols": [2, 3],
        }
        sid = conn.execute(
            """
            INSERT INTO boq_schedules (
                tender_id, version_no, schedule_order, title, headers_json, column_roles_json
            ) VALUES (?, 1, 1, 'Schedule 1', ?, ?)
            """,
            (tid, json.dumps(headers), json.dumps(roles)),
        ).lastrowid
        item_id = conn.execute(
            """
            INSERT INTO boq_items (
                tender_id, version_no, schedule_id, row_kind, item_no, description, unit, qty,
                cells_json, reviewed
            ) VALUES (?, 1, ?, 'item', '1', 'Widget', 'Nos', '2', ?, 0)
            """,
            (tid, sid, json.dumps(["Widget", "Nos", "2", "10", "20"])),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO boq_items (
                tender_id, version_no, schedule_id, row_kind, description, cells_json, reviewed
            ) VALUES (?, 1, ?, 'total', 'Total', ?, 1)
            """,
            (tid, sid, json.dumps(["Total", "", "", "", "20"])),
        )

    # Editing legacy mirrored columns also rewrites the matching cells and flags the total mismatch.
    res = client.post(
        f"/api/tenders/{tid}/boq/{item_id}",
        json={"description": "Widget 2", "unit": "Set", "qty": "3", "reviewed": True},
    )
    assert res.status_code == 200
    out = res.json()
    assert out["ok"] is True
    # Printed amount stays untouched, so the qty edit surfaces an arithmetic mismatch for review.
    assert any(i["kind"] == "arithmetic_mismatch" for i in out["boq_audit"]["issues"])

    with db_session(settings.db_path) as conn:
        row = dict(conn.execute("SELECT * FROM boq_items WHERE id = ?", (item_id,)).fetchone())
        assert row["description"] == "Widget 2"
        assert row["unit"] == "Set"
        assert row["qty"] == "3"
        assert row["reviewed"] == 1
        assert json.loads(row["cells_json"]) == ["Widget 2", "Set", "3", "10", "20"]
        audit = conn.execute(
            "SELECT * FROM audit_log WHERE tender_id = ? AND action = 'edit_boq_item' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        old = json.loads(audit["old_value_json"])
        new = json.loads(audit["new_value_json"])
        assert old["qty"] == "2" and old["cells"] == ["Widget", "Nos", "2", "10", "20"]
        assert new["qty"] == "3" and new["cells"] == ["Widget 2", "Set", "3", "10", "20"]

    # Editing a dynamic cells row mirrors back to description/unit/qty and clears reconciliation issues.
    res = client.post(
        f"/api/tenders/{tid}/boq/{item_id}",
        json={"cells": ["Widget 2", "Set", "2", "10", "20"], "reviewed": True},
    )
    assert res.status_code == 200
    assert res.json()["boq_audit"]["issue_count"] == 0
    with db_session(settings.db_path) as conn:
        row = dict(conn.execute("SELECT * FROM boq_items WHERE id = ?", (item_id,)).fetchone())
        assert row["description"] == "Widget 2"
        assert row["unit"] == "Set"
        assert row["qty"] == "2"
        assert json.loads(row["cells_json"]) == ["Widget 2", "Set", "2", "10", "20"]
        report = reconcile_boq(conn, tid, 1)
        assert report["issue_count"] == 0
        assert report["unreviewed_items"] == 0


def test_boq_reviewed_flags_carry_forward_with_current_version_override(tmp_path):
    settings = _settings(tmp_path)
    headers = ["Item No", "Description", "Unit", "Qty"]

    def _xlsx(rows: list[list[str]]) -> bytes:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "BOQ"
        ws.append(headers)
        for row in rows:
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="BOQ Carry Forward")
        conn.execute("UPDATE tenders SET current_version = 2 WHERE id = ?", (tid,))
        sid1 = conn.execute(
            """
            INSERT INTO boq_schedules (tender_id, version_no, schedule_order, title, headers_json)
            VALUES (?, 1, 1, 'BOQ', ?)
            """,
            (tid, json.dumps(headers)),
        ).lastrowid
        for item_no, desc, unit, qty in [
            ("101", "Widget A", "Set", "1"),
            ("102", "Widget B", "Nos", "2"),
            ("103", "Widget C", "Nos", "3"),
        ]:
            conn.execute(
                """
                INSERT INTO boq_items (
                    tender_id, version_no, schedule_id, row_kind, item_no, description, unit, qty,
                    cells_json, reviewed
                ) VALUES (?, 1, ?, 'item', ?, ?, ?, ?, ?, 1)
                """,
                (tid, sid1, item_no, desc, unit, qty, json.dumps([item_no, desc, unit, qty])),
            )
        # The current version explicitly unticks row 101: that must override the previous version's tick.
        sid2 = conn.execute(
            """
            INSERT INTO boq_schedules (tender_id, version_no, schedule_order, title, headers_json)
            VALUES (?, 2, 1, 'BOQ', ?)
            """,
            (tid, json.dumps(headers)),
        ).lastrowid
        conn.execute(
            """
            INSERT INTO boq_items (
                tender_id, version_no, schedule_id, row_kind, item_no, description, unit, qty,
                cells_json, reviewed
            ) VALUES (?, 2, ?, 'item', '101', 'Widget A', 'Set', '1', ?, 0)
            """,
            (tid, sid2, json.dumps(["101", "Widget A", "Set", "1"])),
        )
        ingested = ingest_file_bytes(
            conn,
            settings,
            tender_id=tid,
            filename="boq_v2.xlsx",
            data=_xlsx([
                ["101", "Widget A", "Set", "1"],
                ["102", "Widget B", "Nos", "5"],
                ["103", "Widget C", "Nos", "3"],
            ]),
            role="corrigendum",
            version_no=2,
            bump_version_on_corrigendum=False,
        )
        parse_file_to_db(conn, file_id=ingested.file_id)
        extract_boq_for_tender(conn, settings, tender_id=tid)
        rows = [dict(r) for r in conn.execute(
            "SELECT item_no, qty, reviewed FROM boq_items WHERE tender_id = ? AND version_no = 2",
            (tid,),
        ).fetchall()]
        items = {str(r["item_no"]).strip(): r for r in rows if r["item_no"]}
        assert int(items["101"]["reviewed"]) == 0
        assert str(items["102"]["qty"]) == "5"
        assert int(items["102"]["reviewed"]) == 0
        assert int(items["103"]["reviewed"]) == 1


def test_audit_log_api_page_and_exports(tmp_path):
    settings = _settings(tmp_path)
    app = create_app(settings)
    from fastapi.testclient import TestClient

    client = TestClient(app)
    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Audit Trail", procurement_category="works_plant")
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO extracted_fields (
                tender_id, version_no, field_key, is_critical, value_json,
                normalized_value, status, updated_at
            ) VALUES (?, 1, 'ifb_number', 1, ?, ?, 'NEEDS_REVIEW', ?)
            """,
            (tid, json.dumps("old/1"), "old/1", now),
        )
        chk_id = conn.execute(
            """
            INSERT INTO checklist_items (tender_id, version_no, name, mandatory, status)
            VALUES (?, 1, 'Bid Security', 1, 'pending')
            """,
            (tid,),
        ).lastrowid
        log_audit(
            conn,
            tender_id=None,
            action="save_company_profile",
            entity_type="company_profile",
            entity_id="1",
            new_value={"fields_updated": 1},
            actor="human",
        )

    field_res = client.post(
        f"/api/tenders/{tid}/fields/ifb_number",
        json={"action": "edit", "value": "GOD/2082/083-11"},
    )
    assert field_res.status_code == 200
    chk_res = client.post(f"/api/tenders/{tid}/checklist/{chk_id}", json={"status": "ready"})
    assert chk_res.status_code == 200

    res = client.get(f"/api/tenders/{tid}/audit-log")
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["count"] == len(data["entries"])
    actions = [e["action"] for e in data["entries"]]
    assert actions[0] == "update_checklist_item"
    assert "review_field" in actions
    assert "save_company_profile" not in actions
    ids = [e["id"] for e in data["entries"]]
    assert ids == sorted(ids, reverse=True)
    newest = data["entries"][0]
    assert newest["old_value"] == {"status": "pending"}
    assert newest["new_value"] == {"status": "ready"}
    assert newest["old_text"] and newest["new_text"]

    page = client.get(f"/tenders/{tid}")
    assert page.status_code == 200
    assert "Audit Log" in page.text
    assert "update_checklist_item" in page.text

    xlsx_res = client.get(f"/tenders/{tid}/export.xlsx")
    assert xlsx_res.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
    assert "Audit Log" in wb.sheetnames
    ws = wb["Audit Log"]
    headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
    assert headers == ["Timestamp (UTC)", "Actor", "Action", "Entity", "Entity ID", "Old Value", "New Value"]
    first_row = [c.value for c in next(ws.iter_rows(min_row=2, max_row=2))]
    assert first_row[2] == "update_checklist_item"

    json_res = client.get(f"/tenders/{tid}/export.json")
    assert json_res.status_code == 200
    exported = json_res.json()
    assert exported["audit_log"][0]["action"] == "update_checklist_item"
    assert all(e["entity_type"] != "company_profile" for e in exported["audit_log"])


def test_offline_extraction_grounded_patterns_for_new_critical_fields(tmp_path):
    import pytest

    settings = _settings(tmp_path)
    root = Path(__file__).resolve().parents[1]
    sample_pdf = root / "Sample Tender" / "1Inaruwa Bid Document.pdf"
    if not sample_pdf.exists():
        pytest.skip(f"Local sample PDF not present: {sample_pdf.name}")
    subset = tmp_path / "inaruwa_offline.pdf"
    with fitz.open(str(sample_pdf)) as src_doc, fitz.open() as out_doc:
        for pno in (7, 8, 37, 38, 39, 40):
            out_doc.insert_pdf(src_doc, from_page=pno - 1, to_page=pno - 1)
        out_doc.save(str(subset))

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Offline Inaruwa")
        fid = ingest_file_path(conn, settings, tender_id=tid, src_path=subset, role="primary").file_id
        parse_file_to_db(conn, file_id=fid)
        extract_offline_baseline_fields(conn, settings, tender_id=tid)
        fields = {
            r["field_key"]: dict(r)
            for r in conn.execute("SELECT * FROM extracted_fields WHERE tender_id = ?", (tid,)).fetchall()
        }
        assert fields["opening_datetime"]["normalized_value"] == "2026-07-15"
        assert "Inaruwa" in json.loads(fields["tender_title"]["value_json"])
        assert json.loads(fields["manufacturer_authorization"]["value_json"]) == "Required"
        assert fields["bid_validity_from"]["normalized_value"] == "bid_opening_date"
        assert fields["bid_security_valid_until"]["normalized_value"] == "2026-12-12"
        for key in (
            "tender_title", "opening_datetime", "manufacturer_authorization",
            "bid_validity_from", "bid_security_valid_until",
        ):
            assert fields[key]["quote"] and fields[key]["page_no"]

    synthetic = tmp_path / "synthetic_bds.pdf"
    text = (
        "Section 2: Bid Data Sheet\n"
        "The name of the Project is Design and Construction of Solar Plant at Jumla.\n"
        "ITB 18.1 The bid validity period shall be: One Hundred Twenty (120) days.\n"
        "ITB 19.1 Bid security valid up to 2026-12-31.\n"
        "ITB 25.1 The Technical Bid opening shall take place at: Date: 2026/08/01 Time: 12:00 Hrs.\n"
        "Estimated cost of the contract is NRs. 75,00,00,000.00.\n"
        "Manufacturers Authorization letter required for major items.\n"
        "Bids must be valid for a period of 120 days from the date fixed for the bid submission deadline.\n"
        "The deadline for bid submission is:\n"
        "Date: 2026/07/16\n"
    )
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(36, 36, 560, 760), text, fontsize=10)
        doc.save(str(synthetic))

    with db_session(settings.db_path) as conn:
        tid2 = create_tender(conn, title="Offline Synthetic")
        fid2 = ingest_file_path(conn, settings, tender_id=tid2, src_path=synthetic, role="primary").file_id
        parse_file_to_db(conn, file_id=fid2)
        extract_offline_baseline_fields(conn, settings, tender_id=tid2)
        rows = {
            r["field_key"]: dict(r)
            for r in conn.execute("SELECT * FROM extracted_fields WHERE tender_id = ?", (tid2,)).fetchall()
        }
        assert "Solar Plant at Jumla" in json.loads(rows["tender_title"]["value_json"])
        assert float(rows["cost_estimate_npr"]["normalized_value"]) == 750000000.0
        assert rows["opening_datetime"]["normalized_value"] == "2026-08-01"
        assert rows["submission_deadline"]["normalized_value"] == "2026-07-16"
        assert rows["bid_security_valid_until"]["normalized_value"] == "2026-12-31"
        assert rows["bid_validity_from"]["normalized_value"] == "submission_deadline"
        assert json.loads(rows["manufacturer_authorization"]["value_json"]) == "Required"


def test_date_normalization_ad_with_time_never_falls_back_to_bs(tmp_path):
    import pytest
    from fastapi.testclient import TestClient

    from tender_app.normalizers import normalize_field_value, parse_flexible_date

    assert parse_flexible_date("2026/07/15 12:00 Hrs.").isoformat() == "2026-07-15"
    assert parse_flexible_date("09 June 2026, 12:00 Hrs").isoformat() == "2026-06-09"
    assert parse_flexible_date("9th June 2026, 12:15 Hrs (Nepal Standard Time)").isoformat() == "2026-06-09"
    assert parse_flexible_date("2083/03/31 (July 15, 2026) at 12:00 hrs").isoformat() == "2026-07-15"
    assert normalize_field_value("submission_deadline", "2026/07/15 12:00 Hrs.") == "2026-07-15"
    with pytest.raises(ValueError):
        parse_flexible_date("2026/13/45 12:00 Hrs.")

    settings = _settings(tmp_path)
    app = create_app(settings)
    with db_session(settings.db_path) as conn:
        tid = create_tender(
            conn,
            title="Status Parity Tender",
            procurement_category="works_plant",
            sbd_variant="works_1s2e",
            regime="legacy_lowest_evaluated",
        )
        # Intentionally leave stale DB review_status='needs_review' while critical fields are missing (hard blocker)
        conn.execute("UPDATE tenders SET review_status = 'needs_review' WHERE id = ?", (tid,))

    client = TestClient(app)
    dash = client.get("/")
    assert dash.status_code == 200
    assert "Has Conflicts" in dash.text
    assert ">Status Parity Tender<" in client.get("/?status=has_conflicts").text
    assert ">Status Parity Tender<" not in client.get("/?status=needs_review").text

    review = client.get(f"/tenders/{tid}")
    assert review.status_code == 200
    assert "Has Conflicts" in review.text
    assert 'id="readiness-details"' in review.text
