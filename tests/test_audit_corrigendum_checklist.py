import json
from pathlib import Path

import fitz

from tender_app.audit_engine import audit_tender_version
from tender_app.checklist import generate_submission_checklist
from tender_app.config import get_settings
from tender_app.corrigendum import compare_tender_versions
from tender_app.db import create_tender, db_session, init_db, utc_now_iso
from tender_app.grounding import classify_tender_meta
from tender_app.ingestion import create_tender_with_files
from tender_app.parser import parse_file_to_db


def _make_inaruwa_subset(dest: Path, pages_1based: list[int]) -> None:
    import pytest

    root = Path(__file__).resolve().parents[1]
    src = root / "Sample Tender" / "1Inaruwa Bid Document.pdf"
    if not src.exists():
        pytest.skip(f"Local sample PDF not present: {src.name}")
    with fitz.open(str(src)) as src_doc, fitz.open() as out_doc:
        for pno in pages_1based:
            out_doc.insert_pdf(src_doc, from_page=pno - 1, to_page=pno - 1)
        out_doc.save(str(dest))


def test_audit_catches_real_inaruwa_page7_vs_page8_conflict(tmp_path):
    root = Path(__file__).resolve().parents[1]
    settings = get_settings(tmp_path)
    settings = type(settings)(**{**settings.__dict__, "rules_dir": root / "rules", "schemas_dir": root / "schemas"})
    settings.ensure_dirs()
    init_db(settings.db_path)

    pdf_path = tmp_path / "inaruwa_ifb_bds.pdf"
    # Real pages 7, 8 (IFB), 37, 38, 39, 40 (BDS) -> subset pages 1..6
    _make_inaruwa_subset(pdf_path, [7, 8, 37, 38, 39, 40])

    with db_session(settings.db_path) as conn:
        tid, ing = create_tender_with_files(
            conn, settings, title="Inaruwa Audit Test", file_paths=[(pdf_path, "primary")]
        )
        fid = ing[0].file_id
        parse_file_to_db(conn, file_id=fid)

        pages = [dict(r) for r in conn.execute("SELECT * FROM pages WHERE tender_id = ?", (tid,)).fetchall()]
        cls_res = classify_tender_meta(pages, rules_dir=settings.rules_dir)
        conn.execute(
            "UPDATE tenders SET procurement_category = ?, sbd_variant = ?, regime = ? WHERE id = ?",
            ("works_plant", "works_1s2e", cls_res.regime, tid),
        )

        now = utc_now_iso()
        for fkey, val, norm, page_no in [
            ("bid_security_amount_npr", "NRs. 1,90,00,000.00", "19000000.00", 1),
            ("bid_validity_days", "120", "120", 1),
            ("bid_validity_from", "date of bid opening", "bid_opening_date", 1),
            ("submission_deadline", "2026-07-15", "2026-07-15", 1),
        ]:
            conn.execute(
                """
                INSERT INTO extracted_fields (
                    tender_id, version_no, field_key, is_critical, value_json,
                    normalized_value, file_id, page_no, status, updated_at
                ) VALUES (?, 1, ?, 1, ?, ?, ?, ?, 'VERIFIED', ?)
                """,
                (tid, fkey, json.dumps(val), norm, fid, page_no, now),
            )

        summary = audit_tender_version(conn, settings, tender_id=tid)
        assert summary.errors_count >= 1
        assert summary.review_status == "has_conflicts"

        alerts = [dict(r) for r in conn.execute("SELECT * FROM alerts WHERE tender_id = ?", (tid,)).fetchall()]
        conflict_alerts = [a for a in alerts if a["alert_type"] == "conflict"]
        assert any(a["field_key"] == "bid_validity_from" for a in conflict_alerts)
        # 1,90,00,000.00 (IFB) vs 19 million (BDS p.39) must NOT trigger a false conflict
        assert not any(a["field_key"] == "bid_security_amount_npr" for a in conflict_alerts)
        # Clarification cutoff 2026-07-05 info alert present
        assert any("2026-07-05" in a["detail"] for a in alerts)

        # bid_validity_from status flipped to CONFLICT
        bv_status = conn.execute(
            "SELECT status FROM extracted_fields WHERE tender_id = ? AND field_key = 'bid_validity_from'",
            (tid,),
        ).fetchone()[0]
        assert bv_status == "CONFLICT"


def test_corrigendum_v1_to_v2_diff_fields_and_boq(tmp_path):
    settings = get_settings(tmp_path)
    settings.ensure_dirs()
    init_db(settings.db_path)

    with db_session(settings.db_path) as conn:
        tid = create_tender(conn, title="Corrigendum Diff Test")
        now = utc_now_iso()

        # Version 1 fields, BOQ, checklist
        conn.execute(
            """
            INSERT INTO extracted_fields (tender_id, version_no, field_key, value_json, normalized_value, page_no, updated_at)
            VALUES (?, 1, 'submission_deadline', '"2026-07-15"', '2026-07-15', 7, ?)
            """,
            (tid, now),
        )
        conn.execute(
            """
            INSERT INTO boq_items (tender_id, version_no, item_no, description, qty, unit)
            VALUES (?, 1, '1', '220kV Circuit Breaker', '2', 'Set')
            """,
            (tid,),
        )
        conn.execute(
            "INSERT INTO checklist_items (tender_id, version_no, name, category) VALUES (?, 1, 'Bid Security', 'security')",
            (tid,),
        )

        # Version 2 fields, BOQ, checklist
        conn.execute(
            """
            INSERT INTO extracted_fields (tender_id, version_no, field_key, value_json, normalized_value, page_no, updated_at)
            VALUES (?, 2, 'submission_deadline', '"2026-07-29"', '2026-07-29', 1, ?)
            """,
            (tid, now),
        )
        conn.execute(
            """
            INSERT INTO boq_items (tender_id, version_no, item_no, description, qty, unit)
            VALUES (?, 2, '1', '220kV Circuit Breaker', '4', 'Set'),
                   (?, 2, '2', 'Surge Arrester 220kV', '6', 'Nos')
            """,
            (tid, tid),
        )
        conn.execute(
            """
            INSERT INTO checklist_items (tender_id, version_no, name, category)
            VALUES (?, 2, 'Bid Security', 'security'),
                   (?, 2, 'Corrigendum Acknowledgement', 'form')
            """,
            (tid, tid),
        )

        report = compare_tender_versions(conn, tender_id=tid, from_version=1, to_version=2)
        assert len(report.field_diffs) == 1
        assert report.field_diffs[0].field_key == "submission_deadline"
        assert report.field_diffs[0].old_value == "2026-07-15"
        assert report.field_diffs[0].new_value == "2026-07-29"

        assert len(report.boq_diffs) == 2
        assert any(b.change_type == "modified" and b.old_qty == "2" and b.new_qty == "4" for b in report.boq_diffs)
        assert any(b.change_type == "added" and "Surge Arrester" in b.item_key for b in report.boq_diffs)
        assert report.checklist_added == ["Corrigendum Acknowledgement"]

        diff_alerts = conn.execute(
            "SELECT COUNT(*) FROM alerts WHERE tender_id = ? AND version_no = 2 AND alert_type = 'corrigendum_diff'",
            (tid,),
        ).fetchone()[0]
        assert diff_alerts == 3


def test_checklist_enrichment_on_inaruwa_pages(tmp_path):
    root = Path(__file__).resolve().parents[1]
    settings = get_settings(tmp_path)
    settings = type(settings)(**{**settings.__dict__, "rules_dir": root / "rules", "schemas_dir": root / "schemas"})
    settings.ensure_dirs()
    init_db(settings.db_path)

    pdf_path = tmp_path / "inaruwa_forms.pdf"
    _make_inaruwa_subset(pdf_path, [7, 37, 39, 41, 54, 55, 58, 60])

    with db_session(settings.db_path) as conn:
        tid, ing = create_tender_with_files(
            conn, settings, title="Inaruwa Checklist Test", file_paths=[(pdf_path, "primary")]
        )
        parse_file_to_db(conn, file_id=ing[0].file_id)
        conn.execute(
            "UPDATE tenders SET procurement_category = 'works_plant', sbd_variant = 'works_1s2e' WHERE id = ?",
            (tid,),
        )

        res = generate_submission_checklist(conn, settings, tender_id=tid)
        assert res.total_items >= 10
        names = [
            r["name"]
            for r in conn.execute("SELECT name FROM checklist_items WHERE tender_id = ?", (tid,)).fetchall()
        ]
        joined = " | ".join(names)
        assert "Letter of Technical Bid" in joined
        assert "Bid Security" in joined
        assert "VAT and PAN Registration Certificate" in joined
        assert "Power of Attorney" in joined
