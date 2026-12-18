# TenderFlow AI — User Guide

1. **Upload Tender Documents (`/`):**
   - Enter a Tender Title (IFB and Procuring Entity are auto-extracted if left blank).
   - Choose file role (`primary`, `boq`, or `supporting`) and mode (`Hybrid` with LLM or `Local Deterministic Parse & Audit Only`).
   - Upload one or more `.pdf`, `.docx`, or `.xlsx` files. A live progress bar tracks background processing stages without blocking the browser.
2. **Review & Verify (`/tenders/{id}`):**
   - Use the split-screen PDF viewer (`Prev`/`Next`/`Go`, section pills, and FTS5 search) alongside clickable `p.` citation buttons with bounding-box highlights.
   - Check **Submission readiness** at the top of the right pane (expand **View details** to inspect blocking vs. review items).
   - Approve or edit extracted fields in **Summary**, resolve conflicts in **Alerts**, review **Qualification** fit against your saved **Company Profile**, inspect/edit **BOQ** schedules, track **Checklist** items, and inspect **Audit Log**.
3. **Deadline Calendar (`/calendar`):**
   - View every tender's AD & BS milestones on a monthly grid, filter by tender or milestone type, inspect the chronological agenda, and click **Export `.ics` (Reminders)** for Outlook/Google Calendar.
4. **Pre-Bid Clarification Letter (`/tenders/{id}/clarification`):**
   - Review auto-generated queries derived from open conflicts, warnings, and missing critical fields, then download the formatted Word `.docx` letter.
5. **Auto-Filled Forms Pack (`/tenders/{id}/forms-pack`):**
   - Save your firm details once under **Company Profile** (`/company`), then download a `.zip` of 4 draft `.docx` bidding forms. Any missing item is flagged explicitly as `[VERIFY: ...]`.
6. **Bid Price & Evaluation Simulator (`/tenders/{id}/simulator`):**
   - Test bid prices, VAT, bid-security %, performance security, and optional competitor bids under Lowest Evaluated or Average Bid (30% floor) rules.
7. **Exports:**
   - Download the tender-format Excel BOQ workbook (`Download Excel (.xlsx)`) or canonical JSON (`Download JSON`).
