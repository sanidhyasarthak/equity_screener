from __future__ import annotations

import json
import time
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from src.utils import parse_date

NSE_HOME_URL = "https://www.nseindia.com"
NSE_ARCHIVES_BASE_URL = "https://nsearchives.nseindia.com"
NSE_CORP_ACTIONS_API_URL = "https://www.nseindia.com/api/corporates-corporateActions"
NSE_SHAREHOLDING_API_URL = "https://www.nseindia.com/api/corporate-share-holdings-master"
NSE_FINANCIAL_RESULTS_API_URL = "https://www.nseindia.com/api/corporates-financial-results"
NSE_ANNOUNCEMENTS_API_URL = "https://www.nseindia.com/api/corporate-announcements"
NSE_ANNUAL_REPORTS_API_URL = "https://www.nseindia.com/api/annual-reports"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
    "Connection": "keep-alive",
}


class ExchangeFilingsError(RuntimeError):
    pass


def _normalize_nse_url(raw_url: str) -> str:
    clean = (raw_url or "").strip()
    if not clean or clean.lower() in {"-", "na", "null"}:
        return ""
    if clean.startswith("//"):
        clean = f"https:{clean}"
    elif clean.startswith("/"):
        clean = f"{NSE_ARCHIVES_BASE_URL}{clean}"
    elif not clean.lower().startswith(("http://", "https://")):
        clean = f"{NSE_ARCHIVES_BASE_URL}/{clean.lstrip('/')}"
    parts = urlsplit(clean)
    encoded_path = quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    return urlunsplit((parts.scheme, parts.netloc, encoded_path, parts.query, parts.fragment))


def _looks_like_html(text: str) -> bool:
    head = text.lstrip("\ufeff \t\r\n")[:200].lower()
    return head.startswith(("<!doctype html", "<html"))


def _normalize_corp_action_rows(payload: Any) -> list[dict[str, Any]]:
    rows = (
        payload
        if isinstance(payload, list)
        else (payload.get("data") if isinstance(payload, dict) else [])
    )
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        if "exDate" in entry and "ex_date" not in entry:
            entry["ex_date"] = entry["exDate"]
        if "subject" in entry and "purpose" not in entry:
            entry["purpose"] = entry["subject"]
        out.append(entry)
    return out


def _is_annual_filing_row(item: dict[str, Any]) -> bool:
    from_dt = parse_date(item.get("fromDate") or item.get("from_date"))
    to_dt = parse_date(item.get("toDate") or item.get("to_date"))
    if from_dt is not None and to_dt is not None and (to_dt - from_dt).days >= 300:
        return True
    period_text = (
        f"{item.get('period') or ''} {item.get('filingType') or ''} {item.get('periodType') or ''}"
    ).lower()
    if any(tok in period_text for tok in ("annual", "yearly", "12 month", "12m")):
        return True
    audited = str(item.get("audited") or "").strip().lower()
    return audited in {"audited", "true", "yes"} and "quarter" not in period_text


def _select_xbrl_urls(
    rows: list[Any],
    *,
    consolidated: bool,
    max_filings: int = 1,
) -> list[str]:
    target_token = "consolidated" if consolidated else "standalone"
    explicit_annual: list[str] = []
    explicit_other: list[str] = []
    unlabeled_annual: list[str] = []
    unlabeled_other: list[str] = []

    for item in rows:
        if not isinstance(item, dict):
            continue
        candidate = str(item.get("xbrl") or item.get("xbrlUrl") or "").strip()
        if not candidate or candidate.lower() in {"-", "na", "null"}:
            continue
        row_basis = str(item.get("consolidated") or item.get("basis") or "").strip().lower()
        is_annual = _is_annual_filing_row(item)
        if target_token in row_basis:
            (explicit_annual if is_annual else explicit_other).append(candidate)
        elif row_basis == "":
            (unlabeled_annual if is_annual else unlabeled_other).append(candidate)

    ordered = (
        [*explicit_annual, *explicit_other]
        if (explicit_annual or explicit_other)
        else [*unlabeled_annual, *unlabeled_other]
    )
    deduped = list(dict.fromkeys(ordered))
    return deduped[: max(0, max_filings)]


class ExchangeFilingsClient:
    def __init__(
        self,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_seconds: float = 0.8,
        rate_limit_seconds: float | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers=DEFAULT_HEADERS,
        )
        self._max_retries = max_retries
        self._backoff_seconds = backoff_seconds
        self._rate_limit_seconds = (
            (0.4 if client is None else 0.0) if rate_limit_seconds is None else rate_limit_seconds
        )
        self._last_call_ts = 0.0
        self._session_warmed = not self._owns_client

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ExchangeFilingsClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _throttle(self) -> None:
        if self._rate_limit_seconds <= 0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if elapsed < self._rate_limit_seconds:
            time.sleep(self._rate_limit_seconds - elapsed)
        self._last_call_ts = time.monotonic()

    def _ensure_session(self, *, force: bool = False) -> None:
        if not self._owns_client or (self._session_warmed and not force):
            return
        self._throttle()
        try:
            self._client.get(NSE_HOME_URL, headers=DEFAULT_HEADERS)
        except httpx.HTTPError:
            return
        self._session_warmed = True

    def _request(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> httpx.Response | None:
        self._ensure_session()
        last_error: Exception | None = None
        rewarmed = False
        for attempt in range(self._max_retries):
            self._throttle()
            try:
                resp = self._client.get(url, params=params, headers=DEFAULT_HEADERS)
                if allow_404 and resp.status_code == 404:
                    return None
                if resp.status_code in {401, 403} and self._owns_client and not rewarmed:
                    rewarmed = True
                    self._ensure_session(force=True)
                    continue
                if resp.status_code in {429, 500, 502, 503, 504}:
                    last_error = ExchangeFilingsError(f"HTTP {resp.status_code} for {url}")
                    time.sleep(self._backoff_seconds * (2**attempt))
                    continue
                if resp.status_code >= 400:
                    raise ExchangeFilingsError(
                        f"HTTP {resp.status_code} for {url}: {resp.text[:200]}"
                    )
                return resp
            except httpx.HTTPError as exc:
                last_error = exc
                time.sleep(self._backoff_seconds * (2**attempt))
        raise ExchangeFilingsError(f"Failed to fetch {url}: {last_error}")

    def _get_json(self, url: str, params: dict[str, Any]) -> Any:
        resp = self._request(url, params=params)
        if resp is None:
            raise ExchangeFilingsError(f"Empty response for {url}")
        try:
            return resp.json()
        except ValueError as exc:
            raise ExchangeFilingsError(f"Non-JSON response from {url}: {resp.text[:200]}") from exc

    def fetch_corporate_actions(
        self,
        ticker: str,
        from_date: date,
        to_date: date,
        cache_dir: Path,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        symbol = ticker.strip().upper()
        cache_path = cache_dir / "corp_actions" / f"{symbol}.json"
        if cache_path.exists() and not force_refresh:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            return _normalize_corp_action_rows(payload)
        payload = self._get_json(
            NSE_CORP_ACTIONS_API_URL,
            {
                "index": "equities",
                "symbol": symbol,
                "from_date": from_date.strftime("%d-%m-%Y"),
                "to_date": to_date.strftime("%d-%m-%Y"),
            },
        )
        normalized = _normalize_corp_action_rows(payload)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(normalized), encoding="utf-8")
        return normalized

    def fetch_shareholding_xbrl(
        self,
        ticker: str,
        cache_dir: Path,
        *,
        force_refresh: bool = False,
    ) -> str | None:
        symbol = ticker.strip().upper()
        cache_path = cache_dir / "shareholding_xbrl" / f"{symbol}.xml"
        if cache_path.exists() and not force_refresh:
            return cache_path.read_text(encoding="utf-8")
        payload = self._get_json(
            NSE_SHAREHOLDING_API_URL,
            {"index": "equities", "symbol": symbol},
        )
        rows = (
            payload
            if isinstance(payload, list)
            else (payload.get("data") if isinstance(payload, dict) else [])
        )
        if not isinstance(rows, list):
            return None
        xbrl_url = ""
        for item in rows:
            if isinstance(item, dict):
                candidate = str(item.get("xbrl") or item.get("xbrlUrl") or "").strip()
                if candidate and candidate.lower() not in {"-", "na", "null"}:
                    xbrl_url = candidate
                    break
        if not xbrl_url:
            return None
        normalized_url = _normalize_nse_url(xbrl_url)
        if not normalized_url:
            return None
        resp = self._request(normalized_url, allow_404=True)
        if resp is None or not resp.text.strip() or _looks_like_html(resp.text):
            return None
        xml_text = resp.text
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(xml_text, encoding="utf-8")
        return xml_text

    def fetch_financial_xbrl(
        self,
        ticker: str,
        cache_dir: Path,
        *,
        consolidated: bool = True,
        force_refresh: bool = False,
    ) -> str | None:
        files = self.fetch_financial_xbrl_files(
            ticker,
            cache_dir,
            consolidated=consolidated,
            max_filings=1,
            force_refresh=force_refresh,
        )
        return files[0] if files else None

    def fetch_financial_xbrl_files(
        self,
        ticker: str,
        cache_dir: Path,
        *,
        consolidated: bool = True,
        max_filings: int = 4,
        force_refresh: bool = False,
    ) -> list[str]:
        symbol = ticker.strip().upper()
        basis = "CONSOLIDATED" if consolidated else "STANDALONE"
        xbrl_dir = cache_dir / "xbrl"
        primary_path = xbrl_dir / f"{symbol}_{basis}.xml"

        if not force_refresh:
            cached: list[str] = []
            for idx in range(max_filings):
                path = primary_path if idx == 0 else xbrl_dir / f"{symbol}_{basis}_{idx}.xml"
                if path.exists():
                    cached.append(path.read_text(encoding="utf-8"))
                elif idx == 0:
                    break
            if cached:
                return cached

        payload = self._get_json(
            NSE_FINANCIAL_RESULTS_API_URL,
            {"index": "equities", "symbol": symbol},
        )
        rows = (
            payload
            if isinstance(payload, list)
            else (payload.get("data") if isinstance(payload, dict) else [])
        )
        if not isinstance(rows, list):
            return []
        urls = _select_xbrl_urls(rows, consolidated=consolidated, max_filings=max_filings)
        if not urls:
            return []

        results: list[str] = []
        xbrl_dir.mkdir(parents=True, exist_ok=True)
        for idx, url in enumerate(urls):
            normalized_url = _normalize_nse_url(url)
            if not normalized_url:
                continue
            resp = self._request(normalized_url, allow_404=True)
            if resp is None or not resp.text.strip() or _looks_like_html(resp.text):
                continue
            xml_text = resp.text
            out_path = primary_path if idx == 0 else xbrl_dir / f"{symbol}_{basis}_{idx}.xml"
            out_path.write_text(xml_text, encoding="utf-8")
            results.append(xml_text)
        return results

    def fetch_announcements(
        self,
        ticker: str,
        from_date: date,
        to_date: date,
        cache_dir: Path,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        symbol = ticker.strip().upper()
        cache_path = cache_dir / "announcements" / f"{symbol}.json"
        if cache_path.exists() and not force_refresh:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            return (
                [item for item in payload if isinstance(item, dict)]
                if isinstance(payload, list)
                else []
            )
        payload = self._get_json(
            NSE_ANNOUNCEMENTS_API_URL,
            {
                "index": "equities",
                "symbol": symbol,
                "from_date": from_date.strftime("%d-%m-%Y"),
                "to_date": to_date.strftime("%d-%m-%Y"),
            },
        )
        rows = (
            payload
            if isinstance(payload, list)
            else (payload.get("data") if isinstance(payload, dict) else [])
        )
        out = [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(out), encoding="utf-8")
        return out

    def fetch_annual_reports(
        self,
        ticker: str,
        cache_dir: Path,
        *,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        symbol = ticker.strip().upper()
        cache_path = cache_dir / "annual_reports" / f"{symbol}.json"
        if cache_path.exists() and not force_refresh:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            return (
                [item for item in payload if isinstance(item, dict)]
                if isinstance(payload, list)
                else []
            )
        payload = self._get_json(
            NSE_ANNUAL_REPORTS_API_URL,
            {"index": "equities", "symbol": symbol},
        )
        rows = (
            payload
            if isinstance(payload, list)
            else (payload.get("data") if isinstance(payload, dict) else [])
        )
        out = [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(out), encoding="utf-8")
        return out

    def download_document(
        self,
        url: str,
        dest_path: Path,
        *,
        force_refresh: bool = False,
    ) -> Path | None:
        if dest_path.exists() and not force_refresh:
            return dest_path
        clean_url = _normalize_nse_url(url)
        if not clean_url:
            return None
        resp = self._request(clean_url, allow_404=True)
        if resp is None or not resp.content:
            return None
        if dest_path.suffix.lower() == ".pdf" and _looks_like_html(
            resp.content[:256].decode("utf-8", errors="ignore")
        ):
            return None
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(resp.content)
        return dest_path
