"""Dual-pass OpenAI Structured Outputs extractor with quote/bbox grounding."""
from __future__ import annotations

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from tender_app.checklist import normalize_checklist_name
from tender_app.config import Settings
from tender_app.cost_meter import ensure_within_budget, record_api_usage
from tender_app.coverage import record_coverage
from tender_app.db import log_audit, utc_now_iso
from tender_app.grounding import classify_tender_meta, ground_quote_in_pages
from tender_app.llm_client import call_structured_json, make_openai_client
from tender_app.normalizers import norm_values_equal, normalize_field_value
from tender_app.section_router import build_section_index, select_extraction_pages


class ExtractedFieldEntry(BaseModel):
    field_key: str
    value: str | None = None
    unit: str | None = None
    quote: str | None = None
    file_id: int | None = None
    page_no: int | None = None
    clause: str | None = None
    confidence: float = 0.0


class QualificationEntry(BaseModel):
    criterion: str
    description: str
    threshold_npr: str | None = None
    years: int | None = None
    contracts: int | None = None
    jv_rule: str | None = None
    form_name: str | None = None
    quote: str | None = None
    file_id: int | None = None
    page_no: int | None = None


class RequiredFormEntry(BaseModel):
    name: str
    category: str = "form"
    mandatory: bool = True
    clause: str | None = None
    file_id: int | None = None
    page_no: int | None = None
    quote: str | None = None


class TenderExtractionPayload(BaseModel):
    fields: list[ExtractedFieldEntry] = Field(default_factory=list)
    qualification: list[QualificationEntry] = Field(default_factory=list)
    required_forms: list[RequiredFormEntry] = Field(default_factory=list)


@dataclass(frozen=True)
class ExtractionSummary:
    tender_id: int
    version_no: int
    routed_pages_count: int
    fields_saved: int
    verified_count: int
    needs_review_count: int
    qualification_count: int
    checklist_count: int
    total_cost_usd: float


def _load_schema_field_flags(schema_path: Path) -> tuple[list[str], set[str]]:
    raw = json.loads(schema_path.read_text(encoding="utf-8"))
    props = raw.get("properties", {}).get("fields", {}).get("properties", {})
    all_keys = list(props.keys())
    critical_keys = {k for k, v in props.items() if isinstance(v, dict) and v.get("x-critical")}
    return all_keys, critical_keys


def _strict_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Ensure Pydantic JSON schema conforms to OpenAI Structured Outputs strict rules."""
    out = dict(schema)
    if "$defs" in out:
        out["$defs"] = {k: _strict_json_schema(v) for k, v in out["$defs"].items()}
    if out.get("type") == "object":
        out["additionalProperties"] = False
        props = out.get("properties", {})
        out["properties"] = {k: _strict_json_schema(v) for k, v in props.items()}
        out["required"] = list(props.keys())
    elif out.get("type") == "array" and isinstance(out.get("items"), dict):
        out["items"] = _strict_json_schema(out["items"])
    elif "anyOf" in out:
        out["anyOf"] = [_strict_json_schema(sub) for sub in out["anyOf"]]
    return out


def _normalize_field_value(field_key: str, raw_val: str | None) -> str | None:
    try:
        return normalize_field_value(field_key, raw_val)
    except ValueError:
        if raw_val is None:
            return None
        return re.sub(r"\s+", " ", str(raw_val)).strip().lower()


def _build_context_text(pages: list[dict[str, Any]], field_keys: list[str]) -> str:
    chunks = []
    for p in pages:
        chunks.append(
            f"[FILE_ID={p['file_id']} PAGE={p['page_no']} SECTION={p['section_code']}]\n"
            f"{p['text_content']}"
        )
    joined = "\n\n---\n\n".join(chunks)
    return (
        f"Target field keys to extract when present: {', '.join(field_keys)}.\n\n"
        f"Pages:\n{joined}"
    )


def _call_structured_extractor(
    client: Any,
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    json_schema: dict[str, Any],
) -> tuple[TenderExtractionPayload, int, int, int]:
    content, in_tok, out_tok, cached_tok = call_structured_json(
        client,
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        schema_name="nepal_ncb_tender_extraction",
        json_schema=json_schema,
    )
    payload = TenderExtractionPayload.model_validate_json(content)
    return payload, in_tok, out_tok, cached_tok


def extract_tender_version(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    tender_id: int,
    version_no: int | None = None,
    openai_client: Any = None,
    max_context_chars: int = 16_000,
) -> ExtractionSummary:
    """Run deterministic classification + dual-pass OpenAI extraction + quote/bbox grounding."""
    tender_row = conn.execute(
        "SELECT id, current_version FROM tenders WHERE id = ?",
        (tender_id,),
    ).fetchone()
    if tender_row is None:
        raise ValueError(f"Tender id={tender_id} not found")
    target_ver = version_no or int(tender_row["current_version"])

    page_rows = conn.execute(
        """
        SELECT p.id, p.file_id, p.page_no, p.source_type, p.section_code, p.text_content, p.blocks_json
        FROM pages p
        JOIN tender_files tf ON tf.id = p.file_id
        WHERE p.tender_id = ? AND tf.version_no <= ?
        ORDER BY p.file_id ASC, p.page_no ASC
        """,
        (tender_id, target_ver),
    ).fetchall()
    if not page_rows:
        raise ValueError(f"No parsed pages found for tender_id={tender_id}")

    all_pages = [dict(r) for r in page_rows]

    # Deterministic SBD/regime classification
    cls_res = classify_tender_meta(all_pages, rules_dir=settings.rules_dir)
    conn.execute(
        """
        UPDATE tenders
        SET procurement_category = ?, sbd_variant = ?, regime = ?, updated_at = ?
        WHERE id = ?
        """,
        (
            cls_res.procurement_category,
            cls_res.sbd_variant,
            cls_res.regime,
            utc_now_iso(),
            tender_id,
        ),
    )

    # Route high-signal pages per file
    routed_pages: list[dict[str, Any]] = []
    by_file: dict[int, list[dict[str, Any]]] = {}
    for p in all_pages:
        by_file.setdefault(int(p["file_id"]), []).append(p)
    for _fid, f_pages in by_file.items():
        sec_idx = build_section_index((int(p["page_no"]), str(p["section_code"])) for p in f_pages)
        selected_nums = set(select_extraction_pages(sec_idx))
        for p in f_pages:
            if int(p["page_no"]) in selected_nums:
                routed_pages.append(p)
    if not routed_pages:
        routed_pages = all_pages[:20]

    # Prioritize dense data sections (IFB/BDS/EQC/SCC/ITB) ahead of verbose Bidding Forms templates
    _priority_rank = {"IFB": 0, "BDS": 1, "EQC": 2, "SCC": 3, "ITB": 4, "OTHER": 5, "ELIGIBLE_COUNTRIES": 6, "FORMS": 7}
    routed_pages.sort(key=lambda p: (_priority_rank.get(str(p.get("section_code") or ""), 8), int(p["file_id"]), int(p["page_no"])))

    # Trim safely if an oversized SBD has huge FORMS sections
    selected_for_prompt: list[dict[str, Any]] = []
    running_chars = 0
    for p in routed_pages:
        txt_len = len(str(p["text_content"]))
        if running_chars + txt_len > max_context_chars and selected_for_prompt:
            continue
        selected_for_prompt.append(p)
        running_chars += txt_len
    selected_for_prompt.sort(key=lambda p: (int(p["file_id"]), int(p["page_no"])))
    selected_keys = {(int(p["file_id"]), int(p["page_no"])) for p in selected_for_prompt}
    routed_keys = {(int(p["file_id"]), int(p["page_no"])) for p in routed_pages}
    record_coverage(
        conn,
        tender_id=tender_id,
        version_no=target_ver,
        pages=all_pages,
        included_keys=selected_keys,
        included_reason="selected",
        skipped_reason_for={k: "context_cap" for k in routed_keys - selected_keys},
        default_skipped_reason="section_not_routed",
    )

    if openai_client is None:
        if not settings.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is required for structured extraction")
        openai_client = make_openai_client(settings)

    field_keys, critical_keys = _load_schema_field_flags(settings.schemas_dir / "tender_schema_v2.json")
    strict_schema = _strict_json_schema(TenderExtractionPayload.model_json_schema())
    user_prompt = _build_context_text(selected_for_prompt, field_keys)

    sys_pass1 = (
        "You are a public procurement analyst. Extract exact values from the provided "
        "tender clauses. Use ONLY exact field_key names from the Target field keys list. "
        "Every entry MUST include an exact verbatim quote copied from the page, "
        "its file_id, and page_no. Never invent or infer unstated numbers. "
        "Omit any field whose value is not explicitly stated (do NOT output 'None' or 'null'). "
        "NEVER put Average Annual Turnover, cash flow, liquid assets, bid capacity, or similar experience into cost_estimate_npr."
    )
    sys_pass2 = (
        "You are an independent procurement auditor verifying a tender extraction. Read the "
        "IFB, BDS, EQC, and SCC carefully and extract every key field, qualification requirement, "
        "and mandatory bidding form using ONLY Target field_key names with exact verbatim quotes, file_id, and page_no. "
        "Omit any field whose value is not stated (do NOT output 'None' or 'null'). "
        "NEVER put Average Annual Turnover, cash flow, liquid assets, bid capacity, or similar experience into cost_estimate_npr."
    )

    total_cost = 0.0
    # Prepare optional focused supplementary EQC pass upfront so real API calls can run concurrently
    selected_ids = {(int(p["file_id"]), int(p["page_no"])) for p in selected_for_prompt}
    remaining_eqc = [
        p for p in routed_pages
        if str(p.get("section_code") or "") == "EQC"
        and (int(p["file_id"]), int(p["page_no"])) not in selected_ids
    ]
    eqc_pages_prompt: list[dict[str, Any]] = []
    if remaining_eqc:
        def _eqc_score(p: dict[str, Any]) -> tuple[int, int, int]:
            low = str(p.get("text_content") or "").lower()
            hits = sum(1 for k in ("turnover", "cash", "liquid", "similar", "experience", "million", "fin-", "exp-") if k in low)
            return (-hits, int(p["file_id"]), int(p["page_no"]))

        remaining_eqc.sort(key=_eqc_score)
        eqc_chars = 0
        for p in remaining_eqc[:8]:
            t_len = len(str(p.get("text_content") or ""))
            if eqc_chars + t_len > max_context_chars and eqc_pages_prompt:
                continue
            eqc_pages_prompt.append(p)
            eqc_chars += t_len

    eqc_ctx = _build_context_text(eqc_pages_prompt, ["qualification", "required_forms"]) if eqc_pages_prompt else ""
    eqc_sys = (
        "Extract ALL Qualification Criteria (average annual construction turnover threshold_npr, "
        "years, liquid assets / cash flow, similar experience contracts, technical staff/equipment) "
        "and Required Forms from these Section III EQC pages with verbatim quote, file_id, and page_no. "
        "Return fields=[] unless an IFB/BDS field appears."
    )

    # Prepare optional focused supplementary SCC pass so contract terms (payment, LD, warranty, PS, completion) are never truncated
    remaining_scc = [
        p for p in all_pages
        if str(p.get("section_code") or "") == "SCC"
        and (int(p["file_id"]), int(p["page_no"])) not in selected_ids
    ]
    scc_pages_prompt: list[dict[str, Any]] = []
    if remaining_scc:
        def _scc_score(p: dict[str, Any]) -> tuple[int, int, int]:
            low = str(p.get("text_content") or "").lower()
            hits = sum(
                1 for k in (
                    "liquidated", "payment", "defect", "warranty", "performance security",
                    "completion", "delivery", "variation", "advance", "retention", "price adjustment",
                )
                if k in low
            )
            return (-hits, int(p["file_id"]), int(p["page_no"]))

        remaining_scc.sort(key=_scc_score)
        scc_chars = 0
        for p in remaining_scc[:8]:
            t_len = len(str(p.get("text_content") or ""))
            if scc_chars + t_len > max_context_chars and scc_pages_prompt:
                continue
            scc_pages_prompt.append(p)
            scc_chars += t_len

    scc_target_keys = [
        "payment_terms",
        "warranty_or_defects_liability",
        "liquidated_damages",
        "performance_security",
        "delivery_or_completion_schedule",
        "quantity_variation_pct",
        "price_adjustable",
        "local_agent_required",
        "domestic_preference_method",
        "evaluation_adjustments",
    ]
    scc_ctx = _build_context_text(scc_pages_prompt, scc_target_keys) if scc_pages_prompt else ""
    scc_sys = (
        "Extract ONLY explicitly stated contract terms from these Special Conditions of Contract (SCC) pages: "
        + ", ".join(scc_target_keys)
        + ". Every entry MUST include verbatim quote, file_id, and page_no. "
        "Omit any field not stated (do NOT output 'None' or 'null')."
    )

    extra_budget = (0.03 if eqc_pages_prompt else 0.0) + (0.03 if scc_pages_prompt else 0.0)
    ensure_within_budget(
        conn,
        monthly_cap_usd=settings.openai_monthly_cap_usd,
        projected_cost_usd=0.10 + extra_budget,
    )

    is_real_client = type(openai_client).__module__.startswith("openai")
    eqc_res: tuple[TenderExtractionPayload, int, int, int] | None = None
    scc_res: tuple[TenderExtractionPayload, int, int, int] | None = None
    if is_real_client:
        workers = 2 + (1 if eqc_pages_prompt else 0) + (1 if scc_pages_prompt else 0)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            f1 = pool.submit(
                _call_structured_extractor,
                openai_client,
                model=settings.openai_model_fast,
                system_prompt=sys_pass1,
                user_prompt=user_prompt,
                json_schema=strict_schema,
            )
            f2 = pool.submit(
                _call_structured_extractor,
                openai_client,
                model=settings.openai_model_strong,
                system_prompt=sys_pass2,
                user_prompt=user_prompt,
                json_schema=strict_schema,
            )
            f3 = (
                pool.submit(
                    _call_structured_extractor,
                    openai_client,
                    model=settings.openai_model_fast,
                    system_prompt=eqc_sys,
                    user_prompt=eqc_ctx,
                    json_schema=strict_schema,
                )
                if eqc_pages_prompt
                else None
            )
            f4 = (
                pool.submit(
                    _call_structured_extractor,
                    openai_client,
                    model=settings.openai_model_fast,
                    system_prompt=scc_sys,
                    user_prompt=scc_ctx,
                    json_schema=strict_schema,
                )
                if scc_pages_prompt
                else None
            )
            p1_payload, in1, out1, c1 = f1.result()
            p2_payload, in2, out2, c2 = f2.result()
            if f3 is not None:
                try:
                    eqc_res = f3.result()
                except Exception:
                    eqc_res = None
            if f4 is not None:
                try:
                    scc_res = f4.result()
                except Exception:
                    scc_res = None
    else:
        p1_payload, in1, out1, c1 = _call_structured_extractor(
            openai_client,
            model=settings.openai_model_fast,
            system_prompt=sys_pass1,
            user_prompt=user_prompt,
            json_schema=strict_schema,
        )
        p2_payload, in2, out2, c2 = _call_structured_extractor(
            openai_client,
            model=settings.openai_model_strong,
            system_prompt=sys_pass2,
            user_prompt=user_prompt,
            json_schema=strict_schema,
        )
        if eqc_pages_prompt:
            try:
                eqc_res = _call_structured_extractor(
                    openai_client,
                    model=settings.openai_model_fast,
                    system_prompt=eqc_sys,
                    user_prompt=eqc_ctx,
                    json_schema=strict_schema,
                )
            except Exception:
                eqc_res = None
        if scc_pages_prompt:
            try:
                scc_res = _call_structured_extractor(
                    openai_client,
                    model=settings.openai_model_fast,
                    system_prompt=scc_sys,
                    user_prompt=scc_ctx,
                    json_schema=strict_schema,
                )
            except Exception:
                scc_res = None

    total_cost += record_api_usage(
        conn,
        tender_id=tender_id,
        model=settings.openai_model_fast,
        purpose="extract_pass1",
        input_tokens=in1,
        output_tokens=out1,
        cached_tokens=c1,
    )
    total_cost += record_api_usage(
        conn,
        tender_id=tender_id,
        model=settings.openai_model_strong,
        purpose="extract_pass2",
        input_tokens=in2,
        output_tokens=out2,
        cached_tokens=c2,
    )

    eqc_extra_qual: list[QualificationEntry] = []
    eqc_extra_forms: list[RequiredFormEntry] = []
    if eqc_res is not None:
        eqc_payload, in_e, out_e, c_e = eqc_res
        total_cost += record_api_usage(
            conn,
            tender_id=tender_id,
            model=settings.openai_model_fast,
            purpose="extract_eqc_extra",
            input_tokens=in_e,
            output_tokens=out_e,
            cached_tokens=c_e,
        )
        eqc_extra_qual = list(eqc_payload.qualification)
        eqc_extra_forms = list(eqc_payload.required_forms)

    scc_extra_fields: list[FieldEntry] = []
    if scc_res is not None:
        scc_payload, in_s, out_s, c_s = scc_res
        total_cost += record_api_usage(
            conn,
            tender_id=tender_id,
            model=settings.openai_model_fast,
            purpose="extract_scc_extra",
            input_tokens=in_s,
            output_tokens=out_s,
            cached_tokens=c_s,
        )
        scc_extra_fields = list(scc_payload.fields)

    # Carry-forward: prior human decisions survive reprocessing or a corrigendum unless the source value changes.
    # Prefer the current version's existing rows (same-version reprocess); on a first corrigendum run use v(n-1).
    prev_fields: dict[str, dict[str, Any]] = {}
    prev_checklist_status: dict[str, str] = {}
    has_current_rows = conn.execute(
        "SELECT 1 FROM extracted_fields WHERE tender_id = ? AND version_no = ? LIMIT 1",
        (tender_id, target_ver),
    ).fetchone() is not None
    source_ver: int | None = target_ver if has_current_rows else (target_ver - 1 if target_ver > 1 else None)
    if source_ver is not None:
        prev_fields = {
            r["field_key"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM extracted_fields WHERE tender_id = ? AND version_no = ?",
                (tender_id, source_ver),
            ).fetchall()
        }
        prev_checklist_status = {
            normalize_checklist_name(r["name"]): str(r["status"] or "pending")
            for r in conn.execute(
                "SELECT name, status FROM checklist_items WHERE tender_id = ? AND version_no = ?",
                (tender_id, source_ver),
            ).fetchall()
        }

    # Clear prior extraction rows for this tender+version before writing fresh results
    conn.execute("DELETE FROM extracted_fields WHERE tender_id = ? AND version_no = ?", (tender_id, target_ver))
    conn.execute("DELETE FROM qualification_criteria WHERE tender_id = ? AND version_no = ?", (tender_id, target_ver))
    conn.execute("DELETE FROM checklist_items WHERE tender_id = ? AND version_no = ?", (tender_id, target_ver))
    conn.execute(
        "DELETE FROM alerts WHERE tender_id = ? AND version_no = ? AND alert_type IN ('quote_ungrounded', 'dual_pass_disagreement', 'value_quote_mismatch')",
        (tender_id, target_ver),
    )

    def _is_empty_val(val: Any) -> bool:
        return val is None or str(val).strip().lower() in {"", "none", "null", "n/a", "not stated", "not applicable"}

    p1_map = {item.field_key: item for item in p1_payload.fields if not _is_empty_val(item.value)}
    p2_map = {item.field_key: item for item in p2_payload.fields if not _is_empty_val(item.value)}
    for item in scc_extra_fields:
        if item.field_key not in p1_map and item.field_key not in p2_map and not _is_empty_val(item.value):
            p2_map[item.field_key] = item
    ordered_keys = list(dict.fromkeys([*p1_map.keys(), *p2_map.keys()]))

    verified_count = 0
    needs_review_count = 0
    now = utc_now_iso()
    carried_keys: list[str] = []

    for key in ordered_keys:
        e1 = p1_map.get(key)
        e2 = p2_map.get(key)
        primary = e2 or e1
        assert primary is not None

        n1 = _normalize_field_value(key, e1.value) if e1 else None
        n2 = _normalize_field_value(key, e2.value) if e2 else None
        is_crit = key in critical_keys

        grounding = ground_quote_in_pages(
            primary.quote,
            all_pages,
            preferred_file_id=primary.file_id,
            preferred_page=primary.page_no,
        )
        # Fallback to pass 1 quote if pass 2 quote failed grounding and values agree
        if not grounding.grounded and e1 is not None and e1 is not primary:
            alt_ground = ground_quote_in_pages(
                e1.quote,
                all_pages,
                preferred_file_id=e1.file_id,
                preferred_page=e1.page_no,
            )
            if alt_ground.grounded:
                grounding = alt_ground
                primary = e1

        passes_agree = (n1 is not None and n2 is not None and n1 == n2)
        if not grounding.grounded:
            status = "NEEDS_REVIEW"
            conn.execute(
                """
                INSERT INTO alerts (tender_id, version_no, severity, alert_type, field_key, title, detail, created_at)
                VALUES (?, ?, 'warning', 'quote_ungrounded', ?, ?, ?, ?)
                """,
                (
                    tender_id,
                    target_ver,
                    key,
                    f"Ungrounded quote for {key}",
                    f"Extracted value '{primary.value}' could not be verified verbatim in parsed pages.",
                    now,
                ),
            )
        elif is_crit and not passes_agree:
            status = "NEEDS_REVIEW"
            conn.execute(
                """
                INSERT INTO alerts (tender_id, version_no, severity, alert_type, field_key, title, detail, created_at)
                VALUES (?, ?, 'warning', 'dual_pass_disagreement', ?, ?, ?, ?)
                """,
                (
                    tender_id,
                    target_ver,
                    key,
                    f"Dual-pass disagreement on {key}",
                    f"Pass 1='{e1.value if e1 else None}' vs Pass 2='{e2.value if e2 else None}'",
                    now,
                ),
            )
        else:
            status = "VERIFIED"

        chosen_norm = n2 if n2 is not None else n1
        prev = prev_fields.get(key)
        preserve_prev = False
        if prev is not None:
            prev_norm = str(prev.get("normalized_value") or "").strip()
            new_norm = str(chosen_norm or "").strip()
            if norm_values_equal(prev_norm, new_norm) and prev.get("reviewed_by_human"):
                preserve_prev = True
            elif not norm_values_equal(prev_norm, new_norm):
                status = "AMENDED"

        if preserve_prev and prev is not None:
            status = str(prev["status"])
            conn.execute(
                """
                INSERT INTO extracted_fields (
                    tender_id, version_no, field_key, is_critical, value_json,
                    normalized_value, quote, file_id, page_no, bbox_json, clause,
                    pass1_value, pass2_value, confidence, status, reviewed_by_human, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tender_id,
                    target_ver,
                    key,
                    int(prev.get("is_critical") or 0),
                    prev.get("value_json"),
                    prev.get("normalized_value"),
                    prev.get("quote"),
                    prev.get("file_id"),
                    prev.get("page_no"),
                    prev.get("bbox_json"),
                    prev.get("clause"),
                    prev.get("pass1_value"),
                    prev.get("pass2_value"),
                    prev.get("confidence"),
                    status,
                    1,
                    now,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO extracted_fields (
                    tender_id, version_no, field_key, is_critical, value_json,
                    normalized_value, quote, file_id, page_no, bbox_json, clause,
                    pass1_value, pass2_value, confidence, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tender_id,
                    target_ver,
                    key,
                    1 if is_crit else 0,
                    json.dumps(primary.value, ensure_ascii=False),
                    chosen_norm,
                    primary.quote,
                    grounding.file_id or primary.file_id,
                    grounding.page_no or primary.page_no,
                    json.dumps(grounding.bbox) if grounding.bbox else None,
                    primary.clause,
                    e1.value if e1 else None,
                    e2.value if e2 else None,
                    primary.confidence,
                    status,
                    now,
                ),
            )

        if status in {"VERIFIED", "EDITED"}:
            verified_count += 1
        else:
            needs_review_count += 1

    # Fields not returned by the new extraction are carried forward from the previous version.
    if prev_fields:
        for key, prev in prev_fields.items():
            if key in p1_map or key in p2_map:
                continue
            conn.execute(
                """
                INSERT INTO extracted_fields (
                    tender_id, version_no, field_key, is_critical, value_json,
                    normalized_value, quote, file_id, page_no, bbox_json, clause,
                    pass1_value, pass2_value, confidence, status, reviewed_by_human, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tender_id,
                    target_ver,
                    key,
                    int(prev.get("is_critical") or 0),
                    prev.get("value_json"),
                    prev.get("normalized_value"),
                    prev.get("quote"),
                    prev.get("file_id"),
                    prev.get("page_no"),
                    prev.get("bbox_json"),
                    prev.get("clause"),
                    prev.get("pass1_value"),
                    prev.get("pass2_value"),
                    prev.get("confidence"),
                    prev.get("status") or "NEEDS_REVIEW",
                    int(prev.get("reviewed_by_human") or 0),
                    now,
                ),
            )
            carried_keys.append(key)
            if str(prev.get("status")) in {"VERIFIED", "EDITED"}:
                verified_count += 1
            else:
                needs_review_count += 1

    # Qualification criteria (prefer pass 2, supplement with pass 1)
    qual_entries = list(p2_payload.qualification or p1_payload.qualification)
    seen_q_keys = {(q.criterion.strip().lower(), q.page_no) for q in qual_entries}
    for eq in eqc_extra_qual:
        qk = (eq.criterion.strip().lower(), eq.page_no)
        if qk not in seen_q_keys:
            qual_entries.append(eq)
            seen_q_keys.add(qk)
    for q in qual_entries:
        g_q = ground_quote_in_pages(
            q.quote, all_pages, preferred_file_id=q.file_id, preferred_page=q.page_no
        )
        conn.execute(
            """
            INSERT INTO qualification_criteria (
                tender_id, version_no, criterion, description, threshold_npr,
                years, contracts, jv_rule, form_name, quote, file_id, page_no, bbox_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tender_id,
                target_ver,
                q.criterion,
                q.description,
                q.threshold_npr,
                q.years,
                q.contracts,
                q.jv_rule,
                q.form_name,
                q.quote,
                g_q.file_id or q.file_id,
                g_q.page_no or q.page_no,
                json.dumps(g_q.bbox) if g_q.bbox else None,
            ),
        )

    # Required forms checklist
    form_entries = list(p2_payload.required_forms or p1_payload.required_forms)
    seen_f_names = {f.name.strip().lower() for f in form_entries}
    for ef in eqc_extra_forms:
        if ef.name.strip().lower() not in seen_f_names:
            form_entries.append(ef)
            seen_f_names.add(ef.name.strip().lower())
    for f_item in form_entries:
        g_f = ground_quote_in_pages(
            f_item.quote, all_pages, preferred_file_id=f_item.file_id, preferred_page=f_item.page_no
        )
        conn.execute(
            """
            INSERT INTO checklist_items (
                tender_id, version_no, name, category, mandatory,
                clause, file_id, page_no, quote, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tender_id,
                target_ver,
                f_item.name,
                f_item.category,
                1 if f_item.mandatory else 0,
                f_item.clause,
                g_f.file_id or f_item.file_id,
                g_f.page_no or f_item.page_no,
                f_item.quote,
                prev_checklist_status.get(normalize_checklist_name(f_item.name), "pending"),
            ),
        )

    # Update tender summary fields if extracted cleanly
    ifb_val = next((e.value for e in (p2_payload.fields or p1_payload.fields) if e.field_key == "ifb_number" and e.value), None)
    purchaser_val = next((e.value for e in (p2_payload.fields or p1_payload.fields) if e.field_key == "purchaser" and e.value), None)
    deadline_norm = None
    if "submission_deadline" in p2_map or "submission_deadline" in p1_map:
        d_ent = p2_map.get("submission_deadline") or p1_map.get("submission_deadline")
        deadline_norm = _normalize_field_value("submission_deadline", d_ent.value if d_ent else None)

    review_status = "needs_review" if needs_review_count > 0 else "pending"
    conn.execute(
        """
        UPDATE tenders
        SET ifb_number = COALESCE(?, ifb_number),
            purchaser = COALESCE(?, purchaser),
            submission_deadline = COALESCE(?, submission_deadline),
            review_status = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (ifb_val, purchaser_val, deadline_norm, review_status, now, tender_id),
    )

    log_audit(
        conn,
        tender_id=tender_id,
        action="extract_tender_version",
        entity_type="tender",
        entity_id=str(tender_id),
        new_value={
            "version_no": target_ver,
            "routed_pages": len(selected_for_prompt),
            "fields_saved": len(ordered_keys) + len(carried_keys),
            "carried_forward": len(carried_keys),
            "verified": verified_count,
            "needs_review": needs_review_count,
            "cost_usd": round(total_cost, 6),
        },
        actor="extractor",
    )

    return ExtractionSummary(
        tender_id=tender_id,
        version_no=target_ver,
        routed_pages_count=len(selected_for_prompt),
        fields_saved=len(ordered_keys) + len(carried_keys),
        verified_count=verified_count,
        needs_review_count=needs_review_count,
        qualification_count=len(qual_entries),
        checklist_count=len(form_entries),
        total_cost_usd=round(total_cost, 6),
    )
