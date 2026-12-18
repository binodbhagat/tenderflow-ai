from tender_app.db import create_tender, db_session, init_db, log_audit, utc_now_iso


def test_db_init_wal_fts5_and_roundtrip(tmp_path):
    db_path = tmp_path / "test_tenders.db"
    init_db(db_path)

    with db_session(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert mode.lower() == "wal"

        fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert fk == 1

        tid = create_tender(
            conn,
            title="Inaruwa Substation 220kV",
            ifb_number="GOD/2082/083-11",
            purchaser="Nepal Electricity Authority",
            procurement_category="works_plant",
            sbd_variant="works_1s2e",
            regime="legacy_lowest_evaluated",
        )
        assert tid > 0

        now = utc_now_iso()
        cur = conn.execute(
            """
            INSERT INTO tender_files (
                tender_id, version_no, role, original_filename,
                file_hash, stored_path, file_size_bytes, page_count, parsed_status, uploaded_at
            ) VALUES (?, 1, 'primary', '1Inaruwa.pdf', 'abc123', 'data/files/abc123.pdf', 1024, 702, 'parsed', ?)
            """,
            (tid, now),
        )
        fid = int(cur.lastrowid)

        conn.execute(
            """
            INSERT INTO pages (tender_id, file_id, page_no, source_type, section_code, text_content, char_count)
            VALUES (?, ?, 7, 'text_layer', 'IFB', 'Bids must be valid for 120 days NRs. 1,90,00,000.00', 55)
            """,
            (tid, fid),
        )

        hits = conn.execute(
            "SELECT rowid FROM pages_fts WHERE pages_fts MATCH 'Inaruwa OR 120'"
        ).fetchall()
        assert len(hits) == 1

        audit_id = log_audit(
            conn,
            tender_id=tid,
            action="create_tender",
            entity_type="tender",
            entity_id=str(tid),
            new_value={"ifb": "GOD/2082/083-11"},
            actor="tester",
        )
        assert audit_id > 0
