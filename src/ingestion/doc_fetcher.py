from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.ingestion.exchange_filings import ExchangeFilingsClient, ExchangeFilingsError
from src.ingestion.tapetide_client import (
    TapetideClient,
    TapetideError,
    TapetideSubscriptionRequiredError,
)
from src.utils import parse_date

DocType = Literal["annual_report", "concall", "investor_ppt", "credit_rating"]
DisclosureTier = Literal["FULL", "PARTIAL", "QUANT_ONLY_WATCH"]

_SUPPORTED_SUFFIXES = frozenset({".md", ".txt", ".pdf", ".json"})
_FY_Q_RE = re.compile(r"\bQ([1-4])\s*[-_/]?\s*FY\s*(\d{2,4})\b", re.IGNORECASE)
_FY_Q_REV_RE = re.compile(r"\bFY\s*(\d{2,4})\s*[-_/]?\s*Q([1-4])\b", re.IGNORECASE)
_FY_ONLY_RE = re.compile(r"\bFY\s*(\d{2,4})\b", re.IGNORECASE)
_YEAR_RANGE_RE = re.compile(r"\b(20\d{2})\s*[-/]\s*(\d{2,4})\b")
_SAFE_FILE_RE = re.compile(r"[^A-Za-z0-9._-]+")

_TYPE_DISPLAY: dict[str, str] = {
    "annual_report": "AR",
    "concall": "Concall",
    "investor_ppt": "Investor PPT",
    "credit_rating": "Credit Rating",
}
_VALID_DOC_TYPES: dict[str, DocType] = {
    "annual_report": "annual_report",
    "concall": "concall",
    "investor_ppt": "investor_ppt",
    "credit_rating": "credit_rating",
}


class FetchedDocument(BaseModel):
    ticker: str
    doc_id: str
    doc_type: DocType
    period_label: str
    doc_date: date | None = None
    source: str
    file_path: Path | None = None
    raw_text: str | None = None
    url: str | None = None
    title: str = ""


class DisclosureCoverage(BaseModel):
    ticker: str
    has_annual_report: bool
    concall_count: int
    has_investor_ppt: bool
    has_credit_rating: bool
    disclosure_tier: DisclosureTier
    coverage_flags: list[str] = Field(default_factory=list)


class CompanyDocumentBundle(BaseModel):
    ticker: str
    company_name: str = ""
    isin: str = ""
    promoters: list[str] = Field(default_factory=list)
    brands: list[str] = Field(default_factory=list)
    subsidiaries: list[str] = Field(default_factory=list)
    domains: list[str] = Field(default_factory=list)
    documents: list[FetchedDocument] = Field(default_factory=list)
    coverage: DisclosureCoverage
    notes: list[str] = Field(default_factory=list)


_NON_TRANSCRIPT_NOTICE_TOKENS = (
    "intimation of",
    "schedule of",
    "invitation",
    "call invite",
    "conference call invite",
    "earnings call invite",
    "audio recording",
    "video recording",
    "audio link",
    "link of audio",
    "link to audio",
    "webcast link",
    "analyst/investor meet",
    "analysts/investors meet",
    "investors meet",
    "investor meet",
)


def classify_document_type(label: str) -> DocType | None:
    text = (label or "").strip().lower().replace("_", " ").replace("-", " ")
    if not text:
        return None
    if "transcript" in text:
        return "concall"
    if any(
        tok in text
        for tok in (
            "investor presentation",
            "investor ppt",
            "earnings presentation",
            "earnings call presentation",
            "conference call presentation",
            "quarterly presentation",
            "corporate presentation",
            "results presentation",
            "presentation",
            "ppt",
            "slide deck",
        )
    ):
        return "investor_ppt"
    if any(tok in text for tok in _NON_TRANSCRIPT_NOTICE_TOKENS):
        return None
    if any(
        tok in text
        for tok in (
            "concall",
            "con call",
            "conference call",
            "earnings call",
            "analyst call",
        )
    ):
        return "concall"
    if any(
        tok in text
        for tok in (
            "credit rating",
            "rating rationale",
            "rating action",
            "crisil",
            "icra",
            "care rating",
            "india ratings",
            "acuite",
        )
    ):
        return "credit_rating"
    if any(tok in text for tok in ("annual report", "integrated report")) or re.search(
        r"\bar\b", text
    ):
        return "annual_report"
    return None


def _short_fy(raw_year: str) -> str:
    yr = int(raw_year)
    if yr >= 2000:
        yr -= 2000
    return f"FY{yr:02d}"


def infer_period_label(
    text: str,
    doc_type: str,
    doc_date: date | None = None,
) -> str:
    suffix = _TYPE_DISPLAY.get(doc_type, doc_type.replace("_", " ").title())
    raw = text or ""

    match = _FY_Q_RE.search(raw)
    if match:
        return f"Q{match.group(1)} {_short_fy(match.group(2))} {suffix}"

    match = _FY_Q_REV_RE.search(raw)
    if match:
        return f"Q{match.group(2)} {_short_fy(match.group(1))} {suffix}"

    match = _YEAR_RANGE_RE.search(raw)
    if match:
        end_part = match.group(2)
        if len(end_part) == 2:
            return f"FY{end_part} {suffix}"
        return f"{_short_fy(end_part)} {suffix}"

    match = _FY_ONLY_RE.search(raw)
    if match:
        return f"{_short_fy(match.group(1))} {suffix}"

    if doc_date is not None:
        fy_end = doc_date.year + 1 if doc_date.month >= 4 else doc_date.year
        fy_label = f"FY{fy_end % 100:02d}"
        if doc_type == "annual_report":
            return f"{fy_label} {suffix}"
        if 4 <= doc_date.month <= 6:
            q_num = 1
        elif 7 <= doc_date.month <= 9:
            q_num = 2
        elif 10 <= doc_date.month <= 12:
            q_num = 3
        else:
            q_num = 4
        if doc_type in {"concall", "investor_ppt"}:
            return f"Q{q_num} {fy_label} {suffix}"
        return f"{fy_label} {suffix}"

    return suffix


def _doc_recency_key(doc: FetchedDocument) -> tuple[int, str, str]:
    if doc.doc_date is not None:
        return (1, doc.doc_date.isoformat(), doc.period_label)
    match = _FY_Q_RE.search(doc.period_label)
    if match:
        fy_str = match.group(2)
        fy = int(fy_str) + (2000 if len(fy_str) == 2 else 0)
        return (0, f"{fy:04d}Q{match.group(1)}", doc.period_label)
    match = _FY_ONLY_RE.search(doc.period_label)
    if match:
        fy_str = match.group(1)
        fy = int(fy_str) + (2000 if len(fy_str) == 2 else 0)
        return (0, f"{fy:04d}Q4", doc.period_label)
    return (0, "", doc.doc_id)


def select_latest_documents(
    docs: list[FetchedDocument],
    *,
    max_concalls: int = 4,
) -> list[FetchedDocument]:
    by_type: dict[str, list[FetchedDocument]] = {
        "annual_report": [],
        "concall": [],
        "investor_ppt": [],
        "credit_rating": [],
    }
    for doc in docs:
        by_type.setdefault(doc.doc_type, []).append(doc)

    selected: list[FetchedDocument] = []
    for doc_type in ("annual_report", "credit_rating", "investor_ppt"):
        items = sorted(by_type.get(doc_type, []), key=_doc_recency_key, reverse=True)
        if items:
            selected.append(items[0])

    concalls = sorted(by_type.get("concall", []), key=_doc_recency_key, reverse=True)
    selected.extend(concalls[: max(0, max_concalls)])
    return selected


def compute_disclosure_coverage(
    ticker: str,
    docs: list[FetchedDocument],
    *,
    min_concalls_for_full: int = 2,
    max_concalls: int = 4,
) -> DisclosureCoverage:
    has_ar = any(d.doc_type == "annual_report" for d in docs)
    concall_count = sum(1 for d in docs if d.doc_type == "concall")
    has_ppt = any(d.doc_type == "investor_ppt" for d in docs)
    has_rating = any(d.doc_type == "credit_rating" for d in docs)

    flags: list[str] = []
    if not has_ar:
        flags.append("MISSING_ANNUAL_REPORT")
    if concall_count == 0:
        flags.append("MISSING_CONCALL_TRANSCRIPTS")
    elif concall_count < max_concalls:
        flags.append("FEWER_THAN_4_CONCALLS")
    if not has_ppt:
        flags.append("MISSING_INVESTOR_PPT")

    if not docs or (concall_count == 0 and (not has_ar or not has_ppt)):
        tier: DisclosureTier = "QUANT_ONLY_WATCH"
        flags.append("THIN_DISCLOSURE_QUANT_ONLY_WATCH")
    elif has_ar and concall_count >= min_concalls_for_full:
        tier = "FULL"
    else:
        tier = "PARTIAL"

    return DisclosureCoverage(
        ticker=ticker.strip().upper(),
        has_annual_report=has_ar,
        concall_count=concall_count,
        has_investor_ppt=has_ppt,
        has_credit_rating=has_rating,
        disclosure_tier=tier,
        coverage_flags=flags,
    )


def _str_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def _extract_json_doc_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    if not isinstance(payload, dict):
        return ""
    for key in ("text", "content", "markdown", "body"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val
    data = payload.get("data")
    if isinstance(data, dict):
        return _extract_json_doc_text(data)
    pages = payload.get("pages")
    if isinstance(pages, list):
        chunks = [
            p.get("text", "") if isinstance(p, dict) else str(p) for p in pages if p is not None
        ]
        return "\n\n".join(c for c in chunks if c.strip())
    return ""


def _resolve_local_ticker_dir(ticker: str, local_dir: Path) -> Path | None:
    symbol = ticker.strip().upper()
    for candidate in (local_dir / "docs" / symbol, local_dir / symbol):
        if candidate.is_dir():
            return candidate
    return None


def load_local_documents(
    ticker: str,
    local_dir: Path,
    *,
    max_concalls: int = 4,
    min_concalls_for_full: int = 2,
) -> CompanyDocumentBundle:
    symbol = ticker.strip().upper()
    target_dir = _resolve_local_ticker_dir(symbol, local_dir)
    if target_dir is None:
        return CompanyDocumentBundle(
            ticker=symbol,
            coverage=compute_disclosure_coverage(
                symbol,
                [],
                min_concalls_for_full=min_concalls_for_full,
                max_concalls=max_concalls,
            ),
            notes=[f"LOCAL_DOCS_NOT_FOUND:{symbol}"],
        )

    company_name = ""
    isin = ""
    promoters: list[str] = []
    brands: list[str] = []
    subsidiaries: list[str] = []
    domains: list[str] = []
    docs: list[FetchedDocument] = []
    manifest_files: set[Path] = set()
    notes: list[str] = []

    manifest_path = target_dir / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(manifest, dict):
            company_name = str(manifest.get("company_name") or "").strip()
            isin = str(manifest.get("isin") or "").strip().upper()
            promoters = _str_list(manifest.get("promoters"))
            brands = _str_list(manifest.get("brands"))
            subsidiaries = _str_list(manifest.get("subsidiaries"))
            domains = _str_list(manifest.get("domains"))
            raw_docs = manifest.get("documents")
            if isinstance(raw_docs, list):
                for idx, entry in enumerate(raw_docs):
                    if not isinstance(entry, dict):
                        continue
                    rel_file = str(entry.get("file") or entry.get("path") or "").strip()
                    raw_text = entry.get("text") if isinstance(entry.get("text"), str) else None
                    file_path = (target_dir / rel_file) if rel_file else None
                    if file_path is not None and not file_path.exists():
                        notes.append(f"MISSING_MANIFEST_FILE:{rel_file}")
                        continue
                    if file_path is not None:
                        manifest_files.add(file_path.resolve())
                    raw_type = str(entry.get("doc_type") or "").strip().lower()
                    doc_type = _VALID_DOC_TYPES.get(raw_type) or classify_document_type(
                        f"{entry.get('title') or ''} {rel_file} {raw_type}"
                    )
                    if doc_type is None:
                        continue
                    doc_date = parse_date(entry.get("doc_date") or entry.get("date"))
                    period_label = str(entry.get("period_label") or "").strip() or (
                        infer_period_label(
                            f"{entry.get('title') or ''} {rel_file}", doc_type, doc_date
                        )
                    )
                    doc_id = (
                        str(entry.get("doc_id") or "").strip() or f"{symbol}_{doc_type}_{idx + 1}"
                    )
                    docs.append(
                        FetchedDocument(
                            ticker=symbol,
                            doc_id=doc_id,
                            doc_type=doc_type,
                            period_label=period_label,
                            doc_date=doc_date,
                            source="local",
                            file_path=file_path,
                            raw_text=raw_text,
                            title=str(entry.get("title") or rel_file or doc_id),
                        )
                    )

    for path in sorted(target_dir.iterdir()):
        if not path.is_file() or path.name.lower() == "manifest.json":
            continue
        if path.suffix.lower() not in _SUPPORTED_SUFFIXES:
            continue
        if path.resolve() in manifest_files:
            continue
        doc_type = classify_document_type(path.stem)
        if doc_type is None:
            continue
        doc_date = parse_date(path.stem)
        period_label = infer_period_label(path.stem, doc_type, doc_date)
        docs.append(
            FetchedDocument(
                ticker=symbol,
                doc_id=f"{symbol}_{path.stem}",
                doc_type=doc_type,
                period_label=period_label,
                doc_date=doc_date,
                source="local",
                file_path=path,
                title=path.name,
            )
        )

    selected = select_latest_documents(docs, max_concalls=max_concalls)
    coverage = compute_disclosure_coverage(
        symbol,
        selected,
        min_concalls_for_full=min_concalls_for_full,
        max_concalls=max_concalls,
    )
    return CompanyDocumentBundle(
        ticker=symbol,
        company_name=company_name,
        isin=isin,
        promoters=promoters,
        brands=brands,
        subsidiaries=subsidiaries,
        domains=domains,
        documents=selected,
        coverage=coverage,
        notes=notes,
    )


def _fetch_from_tapetide(
    ticker: str,
    client: TapetideClient,
    *,
    max_concalls: int,
) -> tuple[list[FetchedDocument], list[str]]:
    symbol = ticker.strip().upper()
    notes: list[str] = []
    payload = client.list_company_documents(
        symbol,
        doc_types=["annual_report", "concall", "investor_ppt", "credit_rating"],
        limit=20,
    )
    raw_items = (
        payload.get("documents")
        if isinstance(payload.get("documents"), list)
        else (payload.get("data") if isinstance(payload.get("data"), list) else [])
    )
    if not isinstance(raw_items, list):
        return [], notes

    candidates: list[FetchedDocument] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        raw_type = str(item.get("doc_type") or item.get("type") or "").strip().lower()
        title = str(item.get("title") or item.get("name") or "").strip()
        doc_type = _VALID_DOC_TYPES.get(raw_type) or classify_document_type(f"{title} {raw_type}")
        if doc_type is None:
            continue
        doc_id = str(item.get("document_id") or item.get("id") or f"{symbol}_{doc_type}_{idx + 1}")
        doc_date = parse_date(item.get("doc_date") or item.get("date") or item.get("period_end"))
        period_label = str(item.get("period_label") or "").strip() or infer_period_label(
            title, doc_type, doc_date
        )
        raw_text = _extract_json_doc_text(item) or None
        candidates.append(
            FetchedDocument(
                ticker=symbol,
                doc_id=doc_id,
                doc_type=doc_type,
                period_label=period_label,
                doc_date=doc_date,
                source="tapetide",
                raw_text=raw_text,
                url=str(item.get("url") or "").strip() or None,
                title=title or doc_id,
            )
        )

    selected = select_latest_documents(candidates, max_concalls=max_concalls)
    hydrated: list[FetchedDocument] = []
    for doc in selected:
        if doc.raw_text:
            hydrated.append(doc)
            continue
        try:
            content_payload = client.read_document(doc.doc_id)
            text = _extract_json_doc_text(content_payload)
            if text:
                hydrated.append(doc.model_copy(update={"raw_text": text}))
            else:
                notes.append(f"TAPETIDE_EMPTY_DOC:{symbol}:{doc.doc_id}")
        except TapetideSubscriptionRequiredError:
            raise
        except TapetideError as exc:
            notes.append(f"TAPETIDE_READ_ERROR:{symbol}:{doc.doc_id}:{exc}")
    return hydrated, notes


def _fetch_from_nse(
    ticker: str,
    exchange_client: ExchangeFilingsClient,
    cache_dir: Path,
    as_of_date: date,
    *,
    max_concalls: int,
    force_refresh: bool,
) -> tuple[list[FetchedDocument], list[str]]:
    symbol = ticker.strip().upper()
    notes: list[str] = []
    candidates: list[FetchedDocument] = []
    docs_cache = cache_dir / "documents" / symbol

    try:
        ar_rows = exchange_client.fetch_annual_reports(
            symbol, cache_dir, force_refresh=force_refresh
        )
    except ExchangeFilingsError as exc:
        ar_rows = []
        notes.append(f"NSE_AR_FETCH_ERROR:{symbol}:{exc}")

    for idx, row in enumerate(ar_rows):
        url = str(row.get("fileName") or row.get("url") or row.get("pdfUrl") or "").strip()
        if not url or url.lower() in {"-", "na", "null"}:
            continue
        to_yr = str(row.get("toYr") or row.get("toYear") or "").strip()
        from_yr = str(row.get("fromYr") or row.get("fromYear") or "").strip()
        label_hint = f"Annual Report {from_yr}-{to_yr}" if (from_yr or to_yr) else "Annual Report"
        doc_date = parse_date(row.get("broadcast_dttm") or row.get("attchmntDate"))
        if doc_date is None and to_yr.isdigit() and len(to_yr) in {2, 4}:
            yr_num = int(to_yr) + (2000 if len(to_yr) == 2 else 0)
            if 1900 <= yr_num <= 2100:
                doc_date = date(yr_num, 3, 31)
        period_label = infer_period_label(label_hint, "annual_report", doc_date)
        suffix = Path(url.split("?")[0]).suffix.lower() or ".pdf"
        safe_name = _SAFE_FILE_RE.sub("_", f"ar_{period_label}_{idx + 1}") + suffix
        dest_path = docs_cache / safe_name
        candidates.append(
            FetchedDocument(
                ticker=symbol,
                doc_id=f"{symbol}_nse_ar_{idx + 1}",
                doc_type="annual_report",
                period_label=period_label,
                doc_date=doc_date,
                source="nse",
                file_path=dest_path,
                url=url,
                title=label_hint,
            )
        )

    from_date = date(as_of_date.year - 2, as_of_date.month, min(as_of_date.day, 28))
    try:
        ann_rows = exchange_client.fetch_announcements(
            symbol,
            from_date=from_date,
            to_date=as_of_date,
            cache_dir=cache_dir,
            force_refresh=force_refresh,
        )
    except ExchangeFilingsError as exc:
        ann_rows = []
        notes.append(f"NSE_ANN_FETCH_ERROR:{symbol}:{exc}")

    for idx, row in enumerate(ann_rows):
        url = str(row.get("attchmntFile") or row.get("attachment") or row.get("url") or "").strip()
        if not url or url.lower() in {"-", "na", "null"}:
            continue
        desc = f"{row.get('desc') or ''} {row.get('attchmntText') or ''} {row.get('subject') or ''}"
        doc_type = classify_document_type(desc)
        if doc_type not in {"concall", "investor_ppt", "credit_rating"}:
            continue
        doc_date = parse_date(row.get("an_dt") or row.get("sort_date") or row.get("date"))
        period_label = infer_period_label(desc, doc_type, doc_date)
        suffix = Path(url.split("?")[0]).suffix.lower() or ".pdf"
        safe_name = _SAFE_FILE_RE.sub("_", f"{doc_type}_{period_label}_{idx + 1}") + suffix
        dest_path = docs_cache / safe_name
        candidates.append(
            FetchedDocument(
                ticker=symbol,
                doc_id=f"{symbol}_nse_{doc_type}_{idx + 1}",
                doc_type=doc_type,
                period_label=period_label,
                doc_date=doc_date,
                source="nse",
                file_path=dest_path,
                url=url,
                title=desc.strip()[:160] or period_label,
            )
        )

    selected = select_latest_documents(candidates, max_concalls=max_concalls)
    downloaded: list[FetchedDocument] = []
    for doc in selected:
        if doc.url is None or doc.file_path is None:
            continue
        try:
            saved = exchange_client.download_document(
                doc.url, doc.file_path, force_refresh=force_refresh
            )
            if saved is not None:
                downloaded.append(doc.model_copy(update={"file_path": saved}))
            else:
                notes.append(f"NSE_DOC_NOT_FOUND:{symbol}:{doc.doc_id}")
        except ExchangeFilingsError as exc:
            notes.append(f"NSE_DOC_DOWNLOAD_ERROR:{symbol}:{doc.doc_id}:{exc}")
    return downloaded, notes


def fetch_documents_for_company(
    ticker: str,
    *,
    source: str = "hybrid",
    as_of_date: date | None = None,
    tapetide_client: TapetideClient | None = None,
    exchange_client: ExchangeFilingsClient | None = None,
    local_dir: Path | None = None,
    cache_dir: Path = Path("data/raw"),
    max_concalls: int = 4,
    min_concalls_for_full: int = 2,
    force_refresh: bool = False,
) -> CompanyDocumentBundle:
    if source not in {"hybrid", "nse", "tapetide", "local"}:
        raise ValueError(
            f"Unsupported source: {source!r} (expected 'hybrid', 'nse', 'tapetide', or 'local')"
        )
    symbol = ticker.strip().upper()
    effective_date = as_of_date or date.today()
    notes: list[str] = []

    if source == "local":
        if local_dir is None:
            return CompanyDocumentBundle(
                ticker=symbol,
                coverage=compute_disclosure_coverage(
                    symbol,
                    [],
                    min_concalls_for_full=min_concalls_for_full,
                    max_concalls=max_concalls,
                ),
                notes=[f"LOCAL_DIR_NOT_PROVIDED:{symbol}"],
            )
        return load_local_documents(
            symbol,
            local_dir,
            max_concalls=max_concalls,
            min_concalls_for_full=min_concalls_for_full,
        )

    docs: list[FetchedDocument] = []
    company_name = ""
    isin = ""
    promoters: list[str] = []
    brands: list[str] = []
    subsidiaries: list[str] = []
    domains: list[str] = []
    tried_fallback = False

    if source in {"hybrid", "tapetide"} and tapetide_client is not None:
        try:
            tt_docs, tt_notes = _fetch_from_tapetide(
                symbol, tapetide_client, max_concalls=max_concalls
            )
            docs.extend(tt_docs)
            notes.extend(tt_notes)
        except TapetideSubscriptionRequiredError as exc:
            if source == "tapetide":
                notes.append(f"TAPETIDE_STUB_SKIPPED:{symbol}:{exc}")
            else:
                notes.append(f"TAPETIDE_STUB_FALLBACK:{symbol}:using NSE/local document fallback")
                tried_fallback = True
        except TapetideError as exc:
            notes.append(f"TAPETIDE_DOC_ERROR:{symbol}:{exc}")
            if source == "hybrid":
                tried_fallback = True

    need_fallback = source == "nse" or (source == "hybrid" and (tried_fallback or not docs))
    if need_fallback and local_dir is not None:
        local_bundle = load_local_documents(
            symbol,
            local_dir,
            max_concalls=max_concalls,
            min_concalls_for_full=min_concalls_for_full,
        )
        if local_bundle.documents:
            docs.extend(local_bundle.documents)
            company_name = local_bundle.company_name
            isin = local_bundle.isin
            promoters = local_bundle.promoters
            brands = local_bundle.brands
            subsidiaries = local_bundle.subsidiaries
            domains = local_bundle.domains
        notes.extend(local_bundle.notes)

    if need_fallback and exchange_client is not None and not docs:
        nse_docs, nse_notes = _fetch_from_nse(
            symbol,
            exchange_client,
            cache_dir,
            effective_date,
            max_concalls=max_concalls,
            force_refresh=force_refresh,
        )
        docs.extend(nse_docs)
        notes.extend(nse_notes)

    selected = select_latest_documents(docs, max_concalls=max_concalls)
    coverage = compute_disclosure_coverage(
        symbol,
        selected,
        min_concalls_for_full=min_concalls_for_full,
        max_concalls=max_concalls,
    )
    return CompanyDocumentBundle(
        ticker=symbol,
        company_name=company_name,
        isin=isin,
        promoters=promoters,
        brands=brands,
        subsidiaries=subsidiaries,
        domains=domains,
        documents=selected,
        coverage=coverage,
        notes=notes,
    )


def fetch_documents_for_universe(
    tickers: list[str],
    *,
    source: str = "hybrid",
    as_of_date: date | None = None,
    tapetide_client: TapetideClient | None = None,
    exchange_client: ExchangeFilingsClient | None = None,
    local_dir: Path | None = None,
    cache_dir: Path = Path("data/raw"),
    max_concalls: int = 4,
    min_concalls_for_full: int = 2,
    force_refresh: bool = False,
) -> tuple[dict[str, CompanyDocumentBundle], list[str]]:
    bundles: dict[str, CompanyDocumentBundle] = {}
    all_notes: list[str] = []
    for raw_ticker in tickers:
        symbol = raw_ticker.strip().upper()
        if not symbol:
            continue
        bundle = fetch_documents_for_company(
            symbol,
            source=source,
            as_of_date=as_of_date,
            tapetide_client=tapetide_client,
            exchange_client=exchange_client,
            local_dir=local_dir,
            cache_dir=cache_dir,
            max_concalls=max_concalls,
            min_concalls_for_full=min_concalls_for_full,
            force_refresh=force_refresh,
        )
        bundles[symbol] = bundle
        all_notes.extend(bundle.notes)
    return bundles, all_notes
