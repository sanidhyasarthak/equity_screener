from __future__ import annotations

import hashlib
import re

from pydantic import BaseModel, Field

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:private\s+limited|pvt\.?\s*ltd\.?|public\s+limited|limited|ltd\.?|"
    r"corporation|corp\.?|incorporated|inc\.?|company|co\.?|plc|llp)\s*$",
    re.IGNORECASE,
)
_GENERIC_WORDS = frozenset(
    {
        "india",
        "indian",
        "industries",
        "industry",
        "power",
        "bank",
        "banking",
        "finance",
        "financial",
        "services",
        "capital",
        "markets",
        "holdings",
        "holding",
        "group",
        "enterprises",
        "enterprise",
        "international",
        "global",
        "national",
        "technologies",
        "technology",
        "systems",
        "solutions",
        "products",
        "energy",
        "infra",
        "infrastructure",
        "pharma",
        "pharmaceuticals",
        "chemicals",
        "chemical",
        "engineering",
        "motors",
        "steel",
        "metals",
        "auto",
        "foods",
        "consumer",
        "life",
        "insurance",
        "general",
        "housing",
        "home",
        "health",
        "healthcare",
        "hospitals",
        "care",
        "labs",
        "laboratories",
        "limited",
        "ltd",
        "corp",
        "company",
        "the",
        "and",
        "of",
    }
)
_TITLES_RE = re.compile(r"^(?:mr|mrs|ms|dr|shri|smt|prof|late)\.?\s+", re.IGNORECASE)
_ISIN_RE = re.compile(r"\bIN[EF]\d[A-Z0-9]{9}\b")
_CIN_RE = re.compile(r"\b[LU]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s)\]>\"']+", re.IGNORECASE)
_DOC_HEADER_LINE_RE = re.compile(r"^\[DOC:[^\n]*\]$")


class EntitySpec(BaseModel):
    ticker: str
    company_name: str = ""
    isin: str = ""
    promoters: list[str] = Field(default_factory=list)
    brands: list[str] = Field(default_factory=list)
    subsidiaries: list[str] = Field(default_factory=list)
    domains: list[str] = Field(default_factory=list)


class EntityAnonymizationMap(BaseModel):
    quarter_id: str
    ticker: str
    anon_id: str
    company_name: str = ""
    forward_map: dict[str, str] = Field(default_factory=dict)
    reverse_map: dict[str, str] = Field(default_factory=dict)


def assign_anonymous_ids(quarter_id: str, tickers: list[str]) -> dict[str, str]:
    unique = sorted({t.strip().upper() for t in tickers if t.strip()})
    if not unique:
        return {}
    ordered = sorted(
        unique,
        key=lambda t: hashlib.sha256(f"{quarter_id.strip().upper()}:{t}".encode()).hexdigest(),
    )
    width = max(2, len(str(len(ordered))))
    return {ticker: f"COMPANY_{idx:0{width}d}" for idx, ticker in enumerate(ordered, start=1)}


def _strip_legal_suffix(name: str) -> str:
    curr = name.strip()
    while True:
        updated = _LEGAL_SUFFIX_RE.sub("", curr).strip(" ,.-")
        if updated == curr:
            break
        curr = updated
    return curr


def _is_distinctive_term(term: str) -> bool:
    cleaned = term.strip()
    if len(cleaned) < 4:
        return False
    tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9]+", cleaned)]
    if not tokens:
        return False
    return not all(tok in _GENERIC_WORDS for tok in tokens)


def _register_mapping(
    forward: dict[str, str],
    reverse: dict[str, str],
    raw: str,
    placeholder: str,
) -> None:
    key = raw.strip()
    if not key:
        return
    if key not in forward:
        forward[key] = placeholder
    if placeholder not in reverse:
        reverse[placeholder] = key


def build_anonymization_map(
    quarter_id: str,
    anon_id: str,
    spec: EntitySpec,
) -> EntityAnonymizationMap:
    forward: dict[str, str] = {}
    reverse: dict[str, str] = {}
    symbol = spec.ticker.strip().upper()

    if spec.company_name.strip():
        full_name = spec.company_name.strip()
        _register_mapping(forward, reverse, full_name, anon_id)
        core_name = _strip_legal_suffix(full_name)
        if core_name and core_name.lower() != full_name.lower() and _is_distinctive_term(core_name):
            _register_mapping(forward, reverse, core_name, anon_id)
        first_token = core_name.split()[0] if core_name else ""
        if len(first_token) >= 5 and _is_distinctive_term(first_token):
            _register_mapping(forward, reverse, first_token, anon_id)

    if symbol:
        _register_mapping(forward, reverse, symbol, anon_id)

    for idx, promoter in enumerate(spec.promoters, start=1):
        clean_full = _TITLES_RE.sub("", promoter.strip()).strip()
        if not clean_full:
            continue
        placeholder = f"PROMOTER_{idx}"
        _register_mapping(forward, reverse, promoter.strip(), placeholder)
        _register_mapping(forward, reverse, clean_full, placeholder)
        parts = clean_full.split()
        if len(parts) >= 2:
            surname = parts[-1].strip(".,")
            if len(surname) >= 4 and _is_distinctive_term(surname):
                _register_mapping(forward, reverse, surname, placeholder)

    for idx, brand in enumerate(spec.brands, start=1):
        clean_brand = brand.strip()
        if clean_brand and _is_distinctive_term(clean_brand):
            _register_mapping(forward, reverse, clean_brand, f"BRAND_{idx}")

    for idx, sub in enumerate(spec.subsidiaries, start=1):
        clean_sub = sub.strip()
        if not clean_sub:
            continue
        placeholder = f"SUBSIDIARY_{idx}"
        _register_mapping(forward, reverse, clean_sub, placeholder)
        core_sub = _strip_legal_suffix(clean_sub)
        if core_sub and core_sub.lower() != clean_sub.lower() and _is_distinctive_term(core_sub):
            _register_mapping(forward, reverse, core_sub, placeholder)

    return EntityAnonymizationMap(
        quarter_id=quarter_id,
        ticker=symbol,
        anon_id=anon_id,
        company_name=spec.company_name.strip(),
        forward_map=forward,
        reverse_map=reverse,
    )


def _term_pattern(term: str, *, ticker: str) -> re.Pattern[str]:
    is_short_ticker = len(term) <= 3 and term.upper() == ticker.upper()
    flags = 0 if is_short_ticker else re.IGNORECASE
    escaped = re.escape(term)
    return re.compile(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])", flags)


def anonymize_text(
    text: str,
    amap: EntityAnonymizationMap,
    spec: EntitySpec,
) -> str:
    if not text:
        return ""
    symbol = spec.ticker.strip().upper()
    sorted_terms = sorted(amap.forward_map.items(), key=lambda kv: (-len(kv[0]), kv[0]))
    compiled_terms = [(_term_pattern(raw, ticker=symbol), ph) for raw, ph in sorted_terms]
    domain_patterns = [
        re.compile(rf"(?<![A-Za-z0-9]){re.escape(dom.strip())}(?![A-Za-z0-9])", re.IGNORECASE)
        for dom in spec.domains
        if dom.strip()
    ]
    isin_clean = spec.isin.strip().upper()

    out_lines: list[str] = []
    for line in text.split("\n"):
        if _DOC_HEADER_LINE_RE.match(line.strip()):
            out_lines.append(line)
            continue
        redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", line)
        redacted = _URL_RE.sub("[REDACTED_URL]", redacted)
        for dom_pat in domain_patterns:
            redacted = dom_pat.sub("[REDACTED_URL]", redacted)
        if isin_clean:
            redacted = re.sub(
                re.escape(isin_clean), "[REDACTED_ISIN]", redacted, flags=re.IGNORECASE
            )
        redacted = _ISIN_RE.sub("[REDACTED_ISIN]", redacted)
        redacted = _CIN_RE.sub("[REDACTED_CIN]", redacted)
        for pat, placeholder in compiled_terms:
            redacted = pat.sub(placeholder, redacted)
        out_lines.append(redacted)
    return "\n".join(out_lines)


def deanonymize_text(text: str, amap: EntityAnonymizationMap) -> str:
    if not text or not amap.reverse_map:
        return text
    out = text
    for placeholder, original in sorted(
        amap.reverse_map.items(), key=lambda kv: (-len(kv[0]), kv[0])
    ):
        pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(placeholder)}(?![A-Za-z0-9_])")
        out = pattern.sub(original, out)
    return out


def audit_anonymization_leakage(text: str, spec: EntitySpec) -> list[str]:
    if not text:
        return []
    leaks: list[str] = []
    symbol = spec.ticker.strip().upper()

    def _check(term: str, label: str, *, case_sensitive: bool = False) -> None:
        cleaned = term.strip()
        if not cleaned:
            return
        flags = 0 if case_sensitive else re.IGNORECASE
        pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(cleaned)}(?![A-Za-z0-9])", flags)
        if pat.search(text):
            leaks.append(f"{label}:{cleaned}")

    if symbol:
        _check(symbol, "TICKER", case_sensitive=len(symbol) <= 3)

    if spec.company_name.strip():
        _check(spec.company_name, "COMPANY_NAME")
        core = _strip_legal_suffix(spec.company_name)
        if (
            core
            and core.lower() != spec.company_name.strip().lower()
            and _is_distinctive_term(core)
        ):
            _check(core, "COMPANY_CORE_NAME")

    if spec.isin.strip():
        _check(spec.isin, "ISIN")

    for promoter in spec.promoters:
        clean_full = _TITLES_RE.sub("", promoter.strip()).strip()
        if clean_full:
            _check(clean_full, "PROMOTER")

    for brand in spec.brands:
        if _is_distinctive_term(brand):
            _check(brand, "BRAND")

    for sub in spec.subsidiaries:
        if _is_distinctive_term(sub):
            _check(sub, "SUBSIDIARY")
        core_sub = _strip_legal_suffix(sub)
        if core_sub and core_sub.lower() != sub.strip().lower() and _is_distinctive_term(core_sub):
            _check(core_sub, "SUBSIDIARY")

    for dom in spec.domains:
        _check(dom, "DOMAIN")

    return list(dict.fromkeys(leaks))
