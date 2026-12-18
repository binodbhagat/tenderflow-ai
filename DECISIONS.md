# Architectural & Domain Decisions Log

## 2026-12-13 — Milestone 1.1 (Step 1 Foundation)

1. **Step-by-step product scope:** Step 1 focuses exclusively on manual multi-file NCB tender upload, hybrid extraction, deterministic validation/conflict detection, Review UI, and Excel/JSON exports. Online portal scraping, company profile/go-no-go, product matching, costing, and bid package assembly are deferred to Step 2+ via modular SQLite/service boundaries.
2. **Procurement scope:** Support both **Goods NCB** (`1S1E`, `1S2E`) and **Works/Plant/Design-Supply-Install NCB** (e.g., NEA substation tenders like `1Inaruwa Bid Document.pdf`), keeping Goods and Works rule overlays separate in `rules/`.
3. **LLM / Vision provider:** Standardized on the **OpenAI API** (Structured Outputs + Vision fallback only for scanned pages) guarded by a local SQLite `api_usage` cost meter and configurable monthly USD cap (`OPENAI_MONTHLY_CAP_USD`).
4. **Numeric & Date Precision:** Replaced floating-point arithmetic in `validators.py` with `decimal.Decimal` to prevent rounding drift on crore-scale NPR amounts. Added BS↔AD dual-date verification using `nepali-datetime` and South Asian lakh/crore comma normalization (`1,90,00,000.00`).
5. **Sample-driven safeguards:** Analysis of `Sample Tender/1Inaruwa Bid Document.pdf` revealed reversed line order on Page 7 under default text extraction and an intra-document contradiction (`bid_validity_from` Page 7 vs. Page 8). Therefore, Step 1 requires layout-sorted extraction with bounding boxes (`bbox`) and an automated cross-clause conflict detector.
6. **Reference files preservation:** Original files in `Plan files for just reference/` and `Sample Tender/` are left untouched; working rules and schemas live in `rules/` and `schemas/`.
