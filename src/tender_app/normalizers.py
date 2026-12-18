"""Deterministic normalization helpers for Nepali/English numerals, NPR currency, BS/AD dates, and quotes."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import nepali_datetime

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
_CURRENCY_PREFIX_RE = re.compile(r"(?i)\b(?:nrs|npr|rs\.?|रु\.?)\s*")
_NUM_WITH_UNIT_RE = re.compile(r"([-+]?\d[\d,]*\.?\d*)\s*(crores?|lakhs?|millions?|thousands?)?", re.IGNORECASE)
_BS_DATE_RE = re.compile(r"\b(20\d{2}|21\d{2})\s*[/\-\.]\s*(\d{1,2})\s*[/\-\.]\s*(\d{1,2})\b")

_SCALE_FACTORS = {
    "thousand": Decimal("1000"),
    "thousands": Decimal("1000"),
    "lakh": Decimal("100000"),
    "lakhs": Decimal("100000"),
    "million": Decimal("1000000"),
    "millions": Decimal("1000000"),
    "crore": Decimal("10000000"),
    "crores": Decimal("10000000"),
}

_AD_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%B %d, %Y",
    "%b %d, %Y",
    "%d %B, %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%d %b, %Y",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
)

_AD_SUBSTRING_RE = re.compile(
    r"\b(\d{4}\s*[/\-\.]\s*\d{1,2}\s*[/\-\.]\s*\d{1,2}"
    r"|\d{1,2}\s*[/\-\.]\s*\d{1,2}\s*[/\-\.]\s*\d{4}"
    r"|\d{1,2}\s+[A-Za-z]{3,9},?\s+\d{4}"
    r"|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b"
)
_EXPLICIT_BS_RE = re.compile(r"(?i)(?:\bb\.?\s*s\.?\b|वि\.?\s*सं)")


def devanagari_to_ascii(text: str) -> str:
    """Convert Devanagari digits (०-९) to ASCII digits (0-9), leaving other characters intact."""
    return text.translate(_DEVANAGARI_DIGITS)


def parse_npr_amount(raw: str | int | float | Decimal) -> Decimal:
    """Parse NPR amounts including South Asian lakh/crore grouping (e.g., 'NRs. 1,90,00,000.00')."""
    if isinstance(raw, Decimal):
        return raw
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, float):
        return Decimal(str(raw))

    cleaned = devanagari_to_ascii(str(raw)).strip()
    cleaned = _CURRENCY_PREFIX_RE.sub("", cleaned)
    match = _NUM_WITH_UNIT_RE.search(cleaned)
    if not match:
        raise ValueError(f"Could not parse NPR amount from {raw!r}")

    num_str = match.group(1).replace(",", "")
    unit_word = (match.group(2) or "").lower()
    try:
        val = Decimal(num_str)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric amount {num_str!r} from {raw!r}") from exc

    if unit_word in _SCALE_FACTORS:
        val = val * _SCALE_FACTORS[unit_word]
    return val


def parse_bs_date(raw: str) -> tuple[str, date]:
    """Parse a Bikram Sambat date (e.g., '2083/03/31' or '२०८३/०३/३१') and convert to AD date."""
    ascii_text = devanagari_to_ascii(raw).strip()
    match = _BS_DATE_RE.search(ascii_text)
    if not match:
        raise ValueError(f"Could not find BS date in {raw!r}")

    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    bs_obj = nepali_datetime.date(year, month, day)
    ad_obj = bs_obj.to_datetime_date()
    return f"{year:04d}-{month:02d}-{day:02d}", ad_obj


def parse_ad_date(raw: str) -> date:
    """Parse common Gregorian (AD) date strings (with optional trailing time/timezone text) into datetime.date."""
    cleaned = devanagari_to_ascii(raw).strip()
    # Remove ordinal suffixes like '15th July 2026' or '9th June 2026, 12:15 Hrs'
    cleaned = re.sub(r"\b(\d{1,2})(st|nd|rd|th)\b", r"\1", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.")

    candidates = [cleaned]
    for m in _AD_SUBSTRING_RE.finditer(cleaned):
        sub = re.sub(r"\s*([/\-\.])\s*", r"\1", m.group(1)).strip(" ,.")
        if sub not in candidates:
            candidates.append(sub)

    for cand in candidates:
        for fmt in _AD_FORMATS:
            try:
                return datetime.strptime(cand, fmt).date()
            except ValueError:
                continue
    raise ValueError(f"Could not parse AD date from {raw!r}")


def parse_flexible_date(raw: str) -> date:
    """Parse a BS or AD date; years 2060-2199 (or explicit BS markers) are treated as BS, earlier years as AD."""
    cleaned = devanagari_to_ascii(str(raw or "")).strip()
    if not cleaned:
        raise ValueError("Empty date")
    has_bs_marker = bool(_EXPLICIT_BS_RE.search(cleaned))
    years = [int(y) for y in re.findall(r"\b(19\d{2}|20\d{2}|21\d{2})\b", cleaned)]
    has_bs_year = any(2060 <= y <= 2199 for y in years)
    has_ad_year = any(1950 <= y <= 2059 for y in years)

    if has_bs_year or has_bs_marker:
        try:
            return parse_bs_date(cleaned)[1]
        except ValueError:
            pass
    try:
        return parse_ad_date(cleaned)
    except ValueError:
        if has_ad_year and not has_bs_marker:
            raise
        return parse_bs_date(cleaned)[1]


_NORM_DATE_FIELDS = {"bid_security_valid_until", "submission_deadline", "opening_datetime"}


def normalize_field_value(field_key: str, raw_val: str | None) -> str | None:
    """Normalize a typed/extracted field value for deterministic checks. Raises ValueError on bad amounts."""
    if raw_val is None:
        return None
    val = devanagari_to_ascii(str(raw_val)).strip()
    if not val:
        return None

    if field_key.endswith("_npr"):
        return str(parse_npr_amount(val))

    if field_key.endswith("_days"):
        m = re.search(r"\d+", val)
        return m.group(0) if m else None

    if field_key in _NORM_DATE_FIELDS:
        try:
            return parse_flexible_date(val).isoformat()
        except ValueError:
            return None

    return re.sub(r"\s+", " ", val).lower()


def norm_values_equal(a: object, b: object) -> bool:
    """Compare two normalized strings, treating numerically equal decimals (e.g. 19000000 vs 19000000.00) as equal."""
    sa = str(a or "").strip()
    sb = str(b or "").strip()
    if sa == sb:
        return True
    try:
        return Decimal(sa.replace(",", "")) == Decimal(sb.replace(",", ""))
    except (InvalidOperation, ValueError):
        return False


def normalize_for_quote_match(text: str) -> str:
    """Normalize whitespace, dashes, quotes, and Devanagari digits for verbatim quote verification."""
    out = devanagari_to_ascii(text)
    out = (
        out.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u00a0", " ")
    )
    return re.sub(r"\s+", " ", out).strip().lower()
