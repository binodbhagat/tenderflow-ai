# Procurement Rules Verification Register (`VERIFY.md`)

Every rule marked `VERIFY` in `rules/*.yaml` must be checked against the official Public Procurement Act 2063 (including 2nd Amendment 2083) and Public Procurement Regulations 2064 (including 16th Amendment 2083) or the latest PPMO Standard Bidding Documents before relying on it in live bidding.

| Rule File | Rule Path / Key | Summary | Status | Verified By | Source | Date |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `rules_goods_ncb.yaml` | `regimes.legacy_lowest_evaluated` | Verify latest PPMO "With Qualification Requirement" SBD revision (25 Bhadau 2083) | PENDING | - | - | - |
| `rules_goods_ncb.yaml` | `selection.average_bid_2083` | Confirm whether 30%-below-estimate rejection happens before computing Average Bid Price | PENDING | - | - | - |
| `rules_goods_ncb.yaml` | `selection.average_bid_2083` | Confirm numeric threshold (if any) for "substantially higher than cost estimate" | PENDING | - | - | - |
| `rules_goods_ncb.yaml` | `bid_validity.allowed_days` | Verify 90 days (<= NPR 50 crore) vs. 120 days (> NPR 50 crore) under 2083 amendment | PENDING | - | - | - |
| `rules_goods_ncb.yaml` | `timeline.notice_period_days` | Verify NCB first (21d), rebid (7d), third call (3d), ICB (30d/15d) against Act PDF | PENDING | - | - | - |
| `rules_goods_ncb.yaml` | `arithmetic.digits_vs_words` | Verify exact ITB wording for words-vs-digits precedence in current SBD | PENDING | - | - | - |
| `rules_works_ncb.yaml` | `selection.works_1s2e` | Verify whether Works/Plant 1S2E SBD follows lowest evaluated or average-bid after 2083 amendment | PENDING | - | - | - |
| `rules_works_ncb.yaml` | `performance_security.works` | Verify Works/Plant PS formula (5% flat vs. <85% CE additional security) in latest PPMO/NEA SBD | PENDING | - | - | - |
