# Security & Privacy Policy

- **Secrets & API Keys:** Never commit `.env` or hardcode API keys/tokens in source files. Use `.env.example` as a template; `.env` is excluded by `.gitignore`.
- **Local Tender Data:** Uploaded PDFs, SQLite databases (`data/`), backups (`backups/`), and sample reference PDFs (`Sample Tender/`, `Plan files for just reference/`) are excluded from Git by default.
- **Public Documents Only:** When Hybrid LLM mode is enabled, only extracted text/images from tender documents you upload are sent to the configured OpenAI-compatible endpoint. Do not upload confidential company secrets unless you use an approved private/local endpoint.
- **Company Profile Handling:** Company PAN/VAT and financial figures stored in `Company Profile` are never logged in full inside the audit trail.
