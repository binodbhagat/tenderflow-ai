"""Multi-file tender ingestion, SHA-256 content-addressed storage, and version tracking."""
from __future__ import annotations

import hashlib
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from tender_app.config import Settings
from tender_app.db import create_tender, log_audit, utc_now_iso

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".doc", ".xlsx", ".xls"}
VALID_ROLES = {"primary", "boq", "corrigendum", "supporting"}


@dataclass(frozen=True)
class IngestedFile:
    file_id: int
    tender_id: int
    version_no: int
    role: str
    original_filename: str
    file_hash: str
    stored_path: Path
    file_size_bytes: int
    deduplicated: bool


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()


def _store_binary_from_path(src_path: Path, files_dir: Path, file_hash: str, ext: str) -> Path:
    files_dir.mkdir(parents=True, exist_ok=True)
    dest = files_dir / f"{file_hash}{ext}"
    if not dest.exists():
        shutil.copy2(src_path, dest)
    return dest


def _store_binary_from_bytes(data: bytes, files_dir: Path, file_hash: str, ext: str) -> Path:
    files_dir.mkdir(parents=True, exist_ok=True)
    dest = files_dir / f"{file_hash}{ext}"
    if not dest.exists():
        dest.write_bytes(data)
    return dest


def ingest_file_path(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    src_path: Path,
    role: str = "primary",
    version_no: int | None = None,
    bump_version_on_corrigendum: bool = True,
    actor: str = "user",
) -> IngestedFile:
    """Ingest a local file path into the content-addressed store and register in tender_files."""
    ext = src_path.suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported file extension {ext!r} for {src_path.name}")
    if role not in VALID_ROLES:
        raise ValueError(f"Invalid role {role!r}; expected one of {sorted(VALID_ROLES)}")
    if not src_path.exists():
        raise FileNotFoundError(src_path)

    file_hash = sha256_file(src_path)
    file_size = src_path.stat().st_size
    dest = _store_binary_from_path(src_path, settings.files_dir, file_hash, ext)

    return _register_tender_file(
        conn,
        tender_id=tender_id,
        role=role,
        original_filename=src_path.name,
        file_hash=file_hash,
        dest=dest,
        file_size=file_size,
        version_no=version_no,
        bump_version_on_corrigendum=bump_version_on_corrigendum,
        actor=actor,
    )


def ingest_file_bytes(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    filename: str,
    data: bytes,
    role: str = "primary",
    version_no: int | None = None,
    bump_version_on_corrigendum: bool = True,
    actor: str = "user",
) -> IngestedFile:
    """Ingest uploaded bytes (e.g., from FastAPI UploadFile) into the store."""
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported file extension {ext!r} for {filename}")
    if role not in VALID_ROLES:
        raise ValueError(f"Invalid role {role!r}; expected one of {sorted(VALID_ROLES)}")

    file_hash = sha256_bytes(data)
    dest = _store_binary_from_bytes(data, settings.files_dir, file_hash, ext)

    return _register_tender_file(
        conn,
        tender_id=tender_id,
        role=role,
        original_filename=Path(filename).name,
        file_hash=file_hash,
        dest=dest,
        file_size=len(data),
        version_no=version_no,
        bump_version_on_corrigendum=bump_version_on_corrigendum,
        actor=actor,
    )


def _register_tender_file(
    conn: sqlite3.Connection,
    *,
    tender_id: int,
    role: str,
    original_filename: str,
    file_hash: str,
    dest: Path,
    file_size: int,
    version_no: int | None,
    bump_version_on_corrigendum: bool,
    actor: str,
) -> IngestedFile:
    row = conn.execute(
        "SELECT current_version FROM tenders WHERE id = ?",
        (tender_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Tender id={tender_id} not found")

    current_ver = int(row["current_version"])
    if version_no is None:
        if role == "corrigendum" and bump_version_on_corrigendum:
            target_ver = current_ver + 1
            conn.execute(
                "UPDATE tenders SET current_version = ?, updated_at = ? WHERE id = ?",
                (target_ver, utc_now_iso(), tender_id),
            )
        else:
            target_ver = current_ver
    else:
        target_ver = version_no
        if target_ver > current_ver:
            conn.execute(
                "UPDATE tenders SET current_version = ?, updated_at = ? WHERE id = ?",
                (target_ver, utc_now_iso(), tender_id),
            )

    existing = conn.execute(
        """
        SELECT id, stored_path FROM tender_files
        WHERE tender_id = ? AND file_hash = ? AND version_no = ?
        """,
        (tender_id, file_hash, target_ver),
    ).fetchone()

    if existing is not None:
        return IngestedFile(
            file_id=int(existing["id"]),
            tender_id=tender_id,
            version_no=target_ver,
            role=role,
            original_filename=original_filename,
            file_hash=file_hash,
            stored_path=Path(existing["stored_path"]),
            file_size_bytes=file_size,
            deduplicated=True,
        )

    now = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO tender_files (
            tender_id, version_no, role, original_filename,
            file_hash, stored_path, file_size_bytes, parsed_status, uploaded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        (
            tender_id,
            target_ver,
            role,
            original_filename,
            file_hash,
            str(dest),
            file_size,
            now,
        ),
    )
    file_id = int(cur.lastrowid)

    log_audit(
        conn,
        tender_id=tender_id,
        action="ingest_file",
        entity_type="tender_file",
        entity_id=str(file_id),
        new_value={
            "filename": original_filename,
            "role": role,
            "version_no": target_ver,
            "file_hash": file_hash,
        },
        actor=actor,
    )

    return IngestedFile(
        file_id=file_id,
        tender_id=tender_id,
        version_no=target_ver,
        role=role,
        original_filename=original_filename,
        file_hash=file_hash,
        stored_path=dest,
        file_size_bytes=file_size,
        deduplicated=False,
    )


def create_tender_with_files(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    title: str,
    file_paths: Iterable[tuple[Path, str]],
    ifb_number: str | None = None,
    purchaser: str | None = None,
    actor: str = "user",
) -> tuple[int, list[IngestedFile]]:
    """Create a tender and ingest multiple files (e.g., Volume I, II, III) together."""
    tender_id = create_tender(conn, title=title, ifb_number=ifb_number, purchaser=purchaser)
    ingested = [
        ingest_file_path(
            conn,
            settings,
            tender_id=tender_id,
            src_path=path,
            role=role,
            version_no=1,
            actor=actor,
        )
        for path, role in file_paths
    ]
    return tender_id, ingested
