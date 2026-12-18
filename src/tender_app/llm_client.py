"""Shared OpenAI / OpenAI-compatible client factory and resilient JSON completion helpers."""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from tender_app.config import Settings


def make_openai_client(settings: Settings) -> Any:
    """Create an OpenAI client honoring optional OPENAI_BASE_URL without system proxy interference."""
    from openai import OpenAI

    kwargs: dict[str, Any] = {
        "api_key": settings.openai_api_key,
        "max_retries": 0,
        "http_client": httpx.Client(trust_env=False, timeout=90.0),
    }
    base_url = (getattr(settings, "openai_base_url", "") or "").strip()
    if base_url:
        kwargs["base_url"] = base_url
    return OpenAI(**kwargs)


def extract_json_text(raw: str | None) -> str:
    """Strip markdown code fences or leading commentary and isolate the JSON payload."""
    text = (raw or "").strip()
    if not text:
        return "{}"
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return text


def call_structured_json(
    client: Any,
    *,
    model: str,
    messages: list[dict[str, Any]],
    schema_name: str,
    json_schema: dict[str, Any] | None = None,
    temperature: float = 0.0,
    max_tokens: int | None = None,
) -> tuple[str, int, int, int]:
    """Call chat.completions with strict JSON schema and automatic gateway fallback."""
    common: dict[str, Any] = {
        "model": model,
        "temperature": temperature,
        "messages": messages,
    }
    if max_tokens is not None:
        common["max_tokens"] = max_tokens

    attempts: list[dict[str, Any]] = []
    if json_schema is not None:
        attempts.append(
            {
                **common,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "strict": True,
                        "schema": json_schema,
                    },
                },
            }
        )
        attempts.append(
            {
                **common,
                "messages": [
                    *messages,
                    {
                        "role": "system",
                        "content": f"Return valid JSON strictly matching this schema:\n{json.dumps(json_schema)}",
                    },
                ],
                "response_format": {"type": "json_object"},
            }
        )
    attempts.append(common)

    last_exc: Exception | None = None
    resp: Any = None
    for idx, kwargs in enumerate(attempts):
        try:
            resp = client.chat.completions.create(**kwargs)
            break
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            is_format_err = any(k in msg for k in ("response_format", "json_schema", "structured", "unsupported", "400", "422"))
            if idx < len(attempts) - 1 and is_format_err:
                continue
            raise
    if resp is None:
        assert last_exc is not None
        raise last_exc

    content = extract_json_text(resp.choices[0].message.content)
    usage = getattr(resp, "usage", None)
    in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
    out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
    cached_tok = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        cached_tok = int(getattr(details, "cached_tokens", 0) or 0)
    return content, in_tok, out_tok, cached_tok
