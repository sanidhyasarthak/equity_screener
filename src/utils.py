from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Any, Protocol

_NULL_TOKENS = frozenset({"-", "--", "NA", "N/A", "null", "None"})
_SURVEILLANCE_NULL_TOKENS = frozenset({"-", "--", "NA", "N/A", "NONE", "NULL", "NO", "FALSE"})
_DATE_FORMATS = (
    "%Y-%m-%d",
    "%d-%b-%Y",
    "%d-%B-%Y",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%Y/%m/%d",
)
_ROMAN_TOKEN_RE = re.compile(r"\b([IVXLCDM]+)\b")
_ROMAN_VALUES: dict[str, int] = {
    "I": 1,
    "V": 5,
    "X": 10,
    "L": 50,
    "C": 100,
    "D": 500,
    "M": 1000,
}
_VALID_ROMAN_RE = re.compile(r"^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")
_DIGIT_STAGE_RE = re.compile(r"\b(\d+)\b")


class _PeriodLike(Protocol):
    period_end: date | None
    period_label: str


def parse_float(value: Any, *, strip_percent: bool = False) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    text = str(value).strip().replace(",", "").replace("₹", "")
    if strip_percent:
        text = text.replace("%", "")
    if not text or text in _NULL_TOKENS:
        return None
    try:
        num = float(text)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def parse_int(value: Any, default: int = 0) -> int:
    num = parse_float(value)
    return round(num) if num is not None else default


def parse_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text in _NULL_TOKENS:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt).date()
        except ValueError:
            continue
    return None


def strip_xml_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _roman_to_int(token: str) -> int | None:
    if not token or not _VALID_ROMAN_RE.match(token):
        return None
    total = 0
    prev = 0
    for ch in reversed(token):
        val = _ROMAN_VALUES[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total if total > 0 else None


def parse_surveillance_stage(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return 1 if raw else None
    if isinstance(raw, int):
        return raw if raw >= 0 else None

    text = str(raw).strip().upper()
    if not text or text in _SURVEILLANCE_NULL_TOKENS:
        return None

    for token in _ROMAN_TOKEN_RE.findall(text):
        val = _roman_to_int(token)
        if val is not None:
            return val

    match = _DIGIT_STAGE_RE.search(text)
    if match:
        return int(match.group(1))

    return 1


def sort_periods[T: _PeriodLike](periods: list[T]) -> list[T]:
    def _key(p: T) -> tuple[int, str, str]:
        if p.period_end is not None:
            return (0, p.period_end.isoformat(), p.period_label)
        return (1, p.period_label, p.period_label)

    return sorted(periods, key=_key)
