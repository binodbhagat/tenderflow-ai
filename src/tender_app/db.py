"""SQLite (WAL + FTS5) database initialization and lightweight helpers."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tenders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ifb_number TEXT,
    title TEXT NOT NULL,
    purchaser TEXT,
    procurement_category TEXT NOT NULL DEFAULT 'unknown', -- goods | works_plant | unknown
    sbd_variant TEXT NOT NULL DEFAULT 'unknown',          -- 1S1E_without_qualification | 1S2E_with_qualification | works_1s2e | other
    regime TEXT NOT NULL DEFAULT 'unknown',               -- average_bid_2083 | legacy_lowest_evaluated | unknown
    rules_version TEXT,
    current_version INTEGER NOT NULL DEFAULT 1,
    review_status TEXT NOT NULL DEFAULT 'pending',        -- pending | needs_review | has_conflicts | verified
    submission_deadline TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tenders_ifb ON tenders(ifb_number);
CREATE INDEX IF NOT EXISTS idx_tenders_status ON tenders(review_status);

CREATE TABLE IF NOT EXISTS tender_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL DEFAULT 1,
    role TEXT NOT NULL DEFAULT 'primary',                 -- primary | boq | corrigendum | supporting
    original_filename TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    file_size_bytes INTEGER NOT NULL,
    page_count INTEGER,
    parsed_status TEXT NOT NULL DEFAULT 'pending',        -- pending | parsed | failed
    uploaded_at TEXT NOT NULL,
    UNIQUE(tender_id, file_hash, version_no)
);

CREATE INDEX IF NOT EXISTS idx_tender_files_hash ON tender_files(file_hash);

CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES tender_files(id) ON DELETE CASCADE,
    page_no INTEGER NOT NULL,
    source_type TEXT NOT NULL,                            -- text_layer | ocr_vision | docx_converted
    section_code TEXT,                                    -- e.g. IFB, ITB, BDS, EQC, BOQ, GCC, SCC
    text_content TEXT NOT NULL,
    blocks_json TEXT,                                     -- layout-sorted blocks with [x0, y0, x1, y1]
    char_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(file_id, page_no)
);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    text_content,
    content='pages',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
    INSERT INTO pages_fts(rowid, text_content) VALUES (new.id, new.text_content);
END;

CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, text_content) VALUES('delete', old.id, old.text_content);
END;

CREATE TRIGGER IF NOT EXISTS pages_au AFTER UPDATE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, text_content) VALUES('delete', old.id, old.text_content);
    INSERT INTO pages_fts(rowid, text_content) VALUES (new.id, new.text_content);
END;

CREATE TABLE IF NOT EXISTS extracted_fields (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL DEFAULT 1,
    field_key TEXT NOT NULL,
    is_critical INTEGER NOT NULL DEFAULT 0,
    value_json TEXT,
    normalized_value TEXT,
    quote TEXT,
    file_id INTEGER REFERENCES tender_files(id) ON DELETE SET NULL,
    page_no INTEGER,
    bbox_json TEXT,
    clause TEXT,
    pass1_value TEXT,
    pass2_value TEXT,
    confidence REAL,
    status TEXT NOT NULL DEFAULT 'NEEDS_REVIEW',          -- VERIFIED | NEEDS_REVIEW | CONFLICT | EDITED
    reviewed_by_human INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(tender_id, version_no, field_key)
);

CREATE TABLE IF NOT EXISTS qualification_criteria (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL DEFAULT 1,
    criterion TEXT NOT NULL,
    description TEXT,
    threshold_npr TEXT,                                   -- stored as exact string for Decimal
    years INTEGER,
    contracts INTEGER,
    jv_rule TEXT,
    form_name TEXT,
    quote TEXT,
    file_id INTEGER REFERENCES tender_files(id) ON DELETE SET NULL,
    page_no INTEGER,
    bbox_json TEXT
);

CREATE TABLE IF NOT EXISTS boq_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL DEFAULT 1,
    schedule_order INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL,
    headers_json TEXT NOT NULL,
    col_numbers_json TEXT,
    formula_hint TEXT,
    column_roles_json TEXT,
    file_id INTEGER REFERENCES tender_files(id) ON DELETE SET NULL,
    start_page INTEGER,
    end_page INTEGER
);

CREATE TABLE IF NOT EXISTS boq_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL DEFAULT 1,
    schedule_id INTEGER REFERENCES boq_schedules(id) ON DELETE CASCADE,
    row_kind TEXT NOT NULL DEFAULT 'item',                -- section | item | total
    section TEXT,
    item_no TEXT,
    description TEXT NOT NULL,
    qty TEXT,                                             -- stored as exact string for Decimal
    unit TEXT,
    spec_text TEXT,
    delivery_days INTEGER,
    cells_json TEXT,                                      -- exact row cells aligned to schedule headers
    file_id INTEGER REFERENCES tender_files(id) ON DELETE SET NULL,
    page_no INTEGER,
    raw_row_json TEXT,
    reviewed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS checklist_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'form',                -- form | certificate | security | authorization | financial | technical | other
    mandatory INTEGER NOT NULL DEFAULT 1,
    clause TEXT,
    file_id INTEGER REFERENCES tender_files(id) ON DELETE SET NULL,
    page_no INTEGER,
    quote TEXT,
    status TEXT NOT NULL DEFAULT 'pending'                -- pending | ready | not_applicable
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL DEFAULT 1,
    severity TEXT NOT NULL,                               -- error | warning | info
    alert_type TEXT NOT NULL,                             -- rule_validation | conflict | quote_ungrounded | corrigendum_diff | info
    field_key TEXT,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    resolution_note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER REFERENCES tenders(id) ON DELETE CASCADE,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    old_value_json TEXT,
    new_value_json TEXT,
    actor TEXT NOT NULL DEFAULT 'system',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER REFERENCES tenders(id) ON DELETE SET NULL,
    provider TEXT NOT NULL DEFAULT 'openai',
    model TEXT NOT NULL,
    purpose TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    image_pages INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    month_key TEXT NOT NULL,                              -- YYYY-MM
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_api_usage_month ON api_usage(month_key);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id INTEGER REFERENCES tenders(id) ON DELETE CASCADE,
    job_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',                -- queued | running | completed | failed
    payload_json TEXT,
    error_text TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS extraction_coverage (
    tender_id INTEGER NOT NULL REFERENCES tenders(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    file_id INTEGER NOT NULL REFERENCES tender_files(id) ON DELETE CASCADE,
    page_no INTEGER NOT NULL,
    section_code TEXT,
    included INTEGER NOT NULL DEFAULT 0,                  -- 1 = sent to extractor, 0 = skipped
    reason TEXT NOT NULL,                                 -- selected | context_cap | section_not_routed | offline_mode
    PRIMARY KEY (tender_id, version_no, file_id, page_no)
);

CREATE TABLE IF NOT EXISTS company_profile (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db(db_path: Path) -> None:
    with db_session(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        # Safe forward migration for existing DBs created before boq_schedules
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(boq_items)").fetchall()}
        if "schedule_id" not in cols:
            conn.execute("ALTER TABLE boq_items ADD COLUMN schedule_id INTEGER REFERENCES boq_schedules(id) ON DELETE CASCADE")
        if "row_kind" not in cols:
            conn.execute("ALTER TABLE boq_items ADD COLUMN row_kind TEXT NOT NULL DEFAULT 'item'")
        if "cells_json" not in cols:
            conn.execute("ALTER TABLE boq_items ADD COLUMN cells_json TEXT")
        sched_cols = {r["name"] for r in conn.execute("PRAGMA table_info(boq_schedules)").fetchall()}
        if "column_roles_json" not in sched_cols:
            conn.execute("ALTER TABLE boq_schedules ADD COLUMN column_roles_json TEXT")


@contextmanager
def db_session(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_tender(
    conn: sqlite3.Connection,
    *,
    title: str,
    ifb_number: str | None = None,
    purchaser: str | None = None,
    procurement_category: str = "unknown",
    sbd_variant: str = "unknown",
    regime: str = "unknown",
    rules_version: str | None = None,
) -> int:
    now = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO tenders (
            ifb_number, title, purchaser, procurement_category,
            sbd_variant, regime, rules_version, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ifb_number,
            title,
            purchaser,
            procurement_category,
            sbd_variant,
            regime,
            rules_version,
            now,
            now,
        ),
    )
    return int(cur.lastrowid)


def log_audit(
    conn: sqlite3.Connection,
    *,
    tender_id: int | None,
    action: str,
    entity_type: str,
    entity_id: str | None = None,
    old_value: Any = None,
    new_value: Any = None,
    actor: str = "system",
) -> int:
    cur = conn.execute(
        """
        INSERT INTO audit_log (
            tender_id, action, entity_type, entity_id,
            old_value_json, new_value_json, actor, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tender_id,
            action,
            entity_type,
            entity_id,
            json.dumps(old_value, ensure_ascii=False) if old_value is not None else None,
            json.dumps(new_value, ensure_ascii=False) if new_value is not None else None,
            actor,
            utc_now_iso(),
        ),
    )
    return int(cur.lastrowid)


def get_audit_log(conn: sqlite3.Connection, *, tender_id: int, limit: int = 300) -> list[dict[str, Any]]:
    """Newest-first audit trail for one tender with decoded old/new values."""
    rows = conn.execute(
        """
        SELECT id, tender_id, action, entity_type, entity_id,
               old_value_json, new_value_json, actor, created_at
        FROM audit_log
        WHERE tender_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (tender_id, limit),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        entry = dict(r)
        for prefix in ("old", "new"):
            raw = entry.get(f"{prefix}_value_json")
            try:
                value = json.loads(raw) if raw else None
            except (TypeError, json.JSONDecodeError):
                value = raw
            entry[f"{prefix}_value"] = value
            if value is None:
                entry[f"{prefix}_text"] = ""
            elif isinstance(value, str):
                entry[f"{prefix}_text"] = value
            else:
                entry[f"{prefix}_text"] = json.dumps(value, ensure_ascii=False)
        out.append(entry)
    return out
