# TenderFlow AI — Architecture

## Overview
TenderFlow AI is a local-first, human-in-the-loop tender document intelligence platform built with **FastAPI**, **SQLite (WAL + FTS5)**, **PyMuPDF**, **OpenPyXL**, **python-docx**, and optional **OpenAI-compatible structured outputs**.

## Core Modules (`src/tender_app/`)

| Module | Responsibility |
| --- | --- |
| `ingestion.py` | Content-addressed SHA-256 ingestion, deduplication, and version bumping (`v1 → v2`) |
| `parser.py` & `section_router.py` | Resource-guarded PDF/DOCX/XLSX parsing, FTS5 indexing, and section classification (`IFB`, `BDS`, `EQC`, `SCC`, `BOQ`, `ITB`, `FORMS`) |
| `extractor.py` & `llm_client.py` | Concurrent dual-pass extraction plus focused `EQC` and `SCC` passes, verbatim quote grounding, and shared HTTP/JSON client |
| `ocr_vision.py` | Selective Vision OCR fallback for scanned (`needs_ocr`) pages only |
| `boq_extractor.py` & `boq_audit.py` | Universal BOQ schedule extractor (rotation-aware word projection, multi-tier header grids, LLM column-role mapper, arithmetic reconciliation) |
| `normalizers.py` & `validators.py` | Devanagari/ASCII normalization, BS/AD dual-date parsing, NPR lakh/crore parsing, security/conflict/average-bid rules |
| `audit_engine.py` & `readiness.py` | Clause-conflict detection, value-vs-quote checks, and unified readiness gating model |
| `company.py` | Reusable bidder profile and qualification gap analysis |
| `deadlines.py` & `calendar_view.py` | Milestone derivation, AD/BS month grid, and RFC 5545 `.ics` export |
| `clarification.py` & `forms_pack.py` | Pre-bid clarification `.docx` generator and 4-form draft `.zip` pack |
| `simulator.py` | What-if VAT, bid security %, performance security, and average-bid / 30% floor simulator |
| `exporter.py` | Mirror-grade Excel workbook export with dynamic formulas and canonical JSON export |
| `web/` | FastAPI routes, Jinja2 templates, accessible progressive-enhancement JS/CSS |

## Data & Persistence
All state lives inside `data/tenders.db` (SQLite with WAL mode and FTS5 search). Uploaded binaries live under `data/files/<sha256>.<ext>` and generated exports live under `data/exports/`.
