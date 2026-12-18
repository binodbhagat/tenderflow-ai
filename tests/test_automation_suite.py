import io
import json
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from tender_app.company import save_profile
from tender_app.config import get_settings
from tender_app.db import create_tender, db_session, init_db, utc_now_iso
from tender_app.web.app import create_app


def _make_settings(tmp_path: Path):
    root = Path(__file__).resolve().parents[1]
    s = get_settings(tmp_path)
    return type(s)(
        **{
            **s.__dict__,
            "rules_dir": root / "rules",
            "schemas_dir": root / "schemas",
            "openai_api_key": "",
        }
    )


def _seed_tender(settings) -> int:
    init_db(settings.db_path)
    with db_session(settings.db_path) as conn:
        save_profile(
            conn,
            {
                "legal_name": "Everest Grid Builders Pvt. Ltd.",
                "registration_no": "REG-998877",
                "pan_vat": "300112233",
            },
        )
        tid = create_tender(
            conn,
            title="Test 132kV Substation Upgrade",
            ifb_number="NEA/TEST/083-01",
            purchaser="Nepal Electricity Authority",
            procurement_category="works_plant",
            sbd_variant="works_1s2e",
            regime="average_bid_2083",
        )
        for fk, val, norm, clause, pno in (
            ("ifb_number", "NEA/TEST/083-01", "nea/test/083-01", "IFB 1", 1),
            ("purchaser", "Nepal Electricity Authority", "nepal electricity authority", "BDS 1.1", 39),
            ("submission_deadline", "2026/07/15 12:00 Hrs.", "2026-07-15", "IFB 6", 7),
            ("opening_datetime", "2026/07/15 12:15 Hrs.", "2026-07-15", "IFB 7", 7),
            ("bid_validity_days", "120", "120", "IFB 7", 7),
            ("bid_security_amount_npr", "2500000", "2500000", "IFB 7", 7),
            ("cost_estimate_npr", "100000000", "100000000", "BDS", 39),
        ):
            conn.execute(
                """
                INSERT INTO extracted_fields
                (tender_id, version_no, field_key, value_json, normalized_value, status, is_critical, clause, page_no, quote, updated_at)
                VALUES (?, 1, ?, ?, ?, 'VERIFIED', 1, ?, ?, 'Sample quote', ?)
                """,
                (tid, fk, json.dumps(val), norm, clause, pno, utc_now_iso()),
            )
        conn.execute(
            """
            INSERT INTO alerts (tender_id, version_no, severity, alert_type, field_key, title, detail, resolved, created_at)
            VALUES (?, 1, 'error', 'conflict', 'bid_validity_from', 'Clause Conflict', 'IFB p.7 says opening, p.8 says submission', 0, ?)
            """,
            (tid, utc_now_iso()),
        )
    return tid


def test_clarification_preview_and_docx_export(tmp_path: Path):
    settings = _make_settings(tmp_path)
    tid = _seed_tender(settings)
    client = TestClient(create_app(settings))

    html = client.get(f"/tenders/{tid}/clarification")
    assert html.status_code == 200
    assert "Everest Grid Builders Pvt. Ltd." in html.text
    assert "NEA/TEST/083-01" in html.text
    assert "bid_validity_from" in html.text

    dl = client.get(f"/tenders/{tid}/clarification.docx")
    assert dl.status_code == 200
    assert dl.headers["content-type"].endswith("wordprocessingml.document")
    assert len(dl.content) > 5000


def test_calendar_page_month_grid_filters_and_ics_export(tmp_path: Path):
    settings = _make_settings(tmp_path)
    tid = _seed_tender(settings)
    client = TestClient(create_app(settings))

    cal = client.get("/calendar?year=2026&month=7")
    assert cal.status_code == 200
    assert "July 2026" in cal.text
    assert "Submission Deadline" in cal.text
    assert "Clarification" in cal.text
    assert f"/tenders/{tid}" in cal.text

    filtered = client.get(f"/calendar?year=2026&month=7&tender_id={tid}&event_key=submission_deadline")
    assert filtered.status_code == 200
    assert "2026-07-15" in filtered.text

    ics = client.get(f"/calendar.ics?tender_id={tid}")
    assert ics.status_code == 200
    text = ics.content.decode("utf-8")
    assert "BEGIN:VCALENDAR" in text
    assert "BEGIN:VEVENT" in text
    assert "DTSTART;VALUE=DATE:20260715" in text
    assert "BEGIN:VALARM" in text


def test_forms_pack_preview_and_zip_export(tmp_path: Path):
    settings = _make_settings(tmp_path)
    tid = _seed_tender(settings)
    client = TestClient(create_app(settings))

    page = client.get(f"/tenders/{tid}/forms-pack")
    assert page.status_code == 200
    assert "Everest Grid Builders Pvt. Ltd." in page.text
    assert "300112233" in page.text

    zresp = client.get(f"/tenders/{tid}/forms-pack.zip")
    assert zresp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zresp.content)) as zf:
        names = set(zf.namelist())
        assert names == {
            "01_Letter_of_Bid_Draft.docx",
            "02_Bank_Bid_Security_Request_Draft.docx",
            "03_Eligibility_and_Non_Blacklisting_Declaration.docx",
            "04_Power_of_Attorney_Draft.docx",
        }


def test_bid_simulator_vat_security_and_average_bid(tmp_path: Path):
    settings = _make_settings(tmp_path)
    tid = _seed_tender(settings)
    client = TestClient(create_app(settings))

    get_res = client.get(f"/tenders/{tid}/simulator")
    assert get_res.status_code == 200
    assert "100000000" in get_res.text

    post_res = client.post(
        f"/tenders/{tid}/simulator",
        data={
            "regime": "average_bid_2083",
            "cost_estimate_npr": "100000000",
            "my_bid_npr": "85000000",
            "bid_security_npr": "2500000",
            "vat_pct": "13",
            "competitor_bids_raw": "88000000, 91000000, 65000000",
        },
    )
    assert post_res.status_code == 200
    assert "96,050,000.00" in post_res.text  # 85M + 13% VAT
    assert "2.5%" in post_res.text           # bid security %
    assert "4,250,000.00" in post_res.text   # 5% performance security
    assert "Rejected below 30% floor" in post_res.text
    assert "Competitor 3" in post_res.text   # 65M rejected below 70M floor
