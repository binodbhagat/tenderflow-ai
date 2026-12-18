<p align="center">
  <img src="docs/assets/logo.svg" alt="TenderFlow AI" width="380" />
</p>

<p align="center">
  <strong>Nepal PPMO Tender Process (NCB) — Document Extraction, Verification, BOQ Mirroring &amp; Bid Automation</strong><br/>
  Built specifically for Nepal Public Procurement Monitoring Office (PPMO) National Competitive Bidding (NCB) workflows — turn multi-volume PDF/Word/Excel bid documents into structured, verified, audit-ready packages.
</p>

<p align="center">
  <img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12%2B-blue" />
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-0.115%2B-009688" />
  <img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-green" />
  <img alt="Tests" src="https://img.shields.io/badge/tests-pytest-brightgreen" />
</p>

---

## Features

- **Multi-File Upload & Version Tracking:** Upload Volume I/II/III PDFs, BOQ Excel workbooks, Word `.docx` files, and corrigenda with SHA-256 deduplication and automatic `v1 → v2` diffing.
- **Hybrid Parsing & Grounded Extraction:**
  - Local PyMuPDF parsing, section routing (`IFB`, `BDS`, `EQC`, `SCC`, `BOQ`, `ITB`, `FORMS`), and FTS5 full-text search.
  - Concurrent dual-pass LLM extraction (`OpenAI` or any OpenAI-compatible gateway) plus dedicated **`EQC`** and **`SCC`** passes so qualification criteria and contract terms (`payment_terms`, `liquidated_damages`, `warranty_or_defects_liability`, etc.) are never truncated.
  - Verbatim quote grounding with clickable PDF bounding-box highlights and Vision OCR fallback for scanned pages.
- **Universal Schedule-Preserving BOQ Engine:** Zero hardcoded tender formats — handles arbitrary columns, rotated landscape PDF tables (`page.rotation_matrix`), multi-tier merged headers, multi-expression column formulas (`6=(4)x(5)`, `8=(4)x(7)`, `9=6+8`), and dynamic cross-sheet Grand Summary links.
- **Visual Deadline Calendar (`/calendar`):** Interactive Sun–Sat month grid showing dual **AD & BS dates**, color-coded milestone pills, filters, chronological agenda, and RFC 5545 **`.ics` export** with 3-day and 1-day reminders.
- **Pre-Bid Clarification Letter (`/tenders/{id}/clarification`):** Auto-drafts numbered queries from open conflicts, warnings, and missing critical fields with exact clause/page citations and `.docx` export.
- **Auto-Filled Bidding Forms Pack (`/tenders/{id}/forms-pack`):** Generates a ZIP of 4 pre-filled draft Word `.docx` templates (Letter of Bid, Bank Bid Security Request, Eligibility & Non-Blacklisting Declaration, Power of Attorney) from your `Company Profile`, marking any missing field as `[VERIFY: ...]`.
- **Bid Price & Evaluation Simulator (`/tenders/{id}/simulator`):** Live VAT, discount %, bid-security %, performance-security, and average-bid / 30% floor calculations.
- **Readiness Gate & Audit Trail:** Single readiness model syncing Dashboard and Review status badges, collapsible blocking/review summaries, immutable human-edit audit log, and Excel/JSON exports.

---

## Screenshots

| Dashboard | Split-Screen Review Workspace | Bid Price Simulator |
| :---: | :---: | :---: |
| ![Dashboard](docs/screenshots/dashboard.png) | ![Review Workspace](docs/screenshots/review-workspace.png) | ![Bid Simulator](docs/screenshots/simulator.png) |

---

## Architecture

```mermaid
flowchart LR
    U[User Upload: PDF / DOCX / XLSX] --> I[Ingestion & SHA-256 Dedup]
    I --> P[PyMuPDF Parser + Section Router + FTS5]
    P --> E[Parallel LLM Extraction: Pass1 + Pass2 + EQC + SCC]
    P --> B[Universal BOQ Engine + Rotation Matrix + Vision]
    E --> A[Deterministic Audit Engine + BS/AD Normalizer]
    B --> A
    A --> R[Readiness Model + Company Profile Fit]
    R --> W[FastAPI Review UI + Calendar + Simulator]
    R --> X[Exports: Excel BOQ, JSON, .docx, .zip, .ics]
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/USER_GUIDE.md](docs/USER_GUIDE.md) for full details.

---

## Quick Start (Clone & Run in 3 Commands)

```bash
# 1. Clone and install dependencies
git clone https://github.com/binodbhagat/tenderflow-ai.git
cd tenderflow-ai
python -m pip install -e .

# 2. Configure environment (copy template and add your API key if using Hybrid LLM mode)
cp .env.example .env

# 3. Start the server
PYTHONPATH=src python -m tender_app.main
```

Open **`http://127.0.0.1:8000`** in your browser.

> **PowerShell (Windows):**
> ```powershell
> Copy-Item .env.example .env
> $env:PYTHONPATH="src"; python -m tender_app.main
> ```
> Works fully offline in **Local Deterministic Parse & Audit Mode** even without an API key.

---

## Environment Configuration (`.env`)

Never commit `.env` — it is ignored by Git. Copy `.env.example` and configure:

| Variable | Description | Default |
| --- | --- | --- |
| `OPENAI_API_KEY` | API key for OpenAI or compatible gateway | *(empty — offline mode)* |
| `OPENAI_BASE_URL` | Optional custom OpenAI-compatible endpoint | *(OpenAI default)* |
| `OPENAI_MODEL_FAST` | Fast structured-output model | `gpt-4o-mini` |
| `OPENAI_MODEL_STRONG` | Verification pass model | `gpt-4o` |
| `OPENAI_VISION_MODEL` | Vision OCR / table fallback model | `gpt-4o-mini` |
| `OPENAI_MONTHLY_CAP_USD` | Hard monthly API spend cap | `20.00` |
| `APP_HOST` / `APP_PORT` | Server bind address | `127.0.0.1:8000` |

---

## Running Tests

```bash
pytest -v
```

Tests that depend on local large sample PDFs (`Sample Tender/`) skip automatically when those PDFs are not present, so CI runs cleanly on any fresh clone.

---

## Security & Privacy

See [SECURITY.md](SECURITY.md). All uploaded tender files (`data/files/`), databases (`data/tenders.db`), backups (`backups/`), and credentials (`.env`) stay local and are excluded from version control.

## License

MIT License — see [LICENSE](LICENSE).
