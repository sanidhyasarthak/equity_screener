from __future__ import annotations

import json
import time
from datetime import date
from pathlib import Path
from typing import Any

import httpx

NSE_CORP_ACTIONS_API_URL = "https://www.nseindia.com/api/corporates-corporateActions"
NSE_SHAREHOLDING_API_URL = "https://www.nseindia.com/api/corporate-share-holdings-master"
NSE_FINANCIAL_RESULTS_API_URL = "https://www.nseindia.com/api/corporates-financial-results"
NSE_ANNOUNCEMENTS_API_URL = "https://www.nseindia.com/api/corporate-announcements"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "keep-alive",
}


class ExchangeFilingsError(RuntimeError):
    pass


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


class ExchangeFilingsClient:
    def __init__(
        self,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_seconds: float = 0.8,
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

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ExchangeFilingsClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _request(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> httpx.Response | None:
        last_error: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                resp = self._client.get(url, params=params, headers=DEFAULT_HEADERS)
                if allow_404 and resp.status_code == 404:
                    return None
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
        resp = self._request(xbrl_url, allow_404=True)
        if resp is None:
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
        symbol = ticker.strip().upper()
        basis = "CONSOLIDATED" if consolidated else "STANDALONE"
        cache_path = cache_dir / "xbrl" / f"{symbol}_{basis}.xml"
        if cache_path.exists() and not force_refresh:
            return cache_path.read_text(encoding="utf-8")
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
            return None
        target_token = "consolidated" if consolidated else "standalone"
        fallback_url = ""
        selected_url = ""
        for item in rows:
            if not isinstance(item, dict):
                continue
            candidate = str(item.get("xbrl") or item.get("xbrlUrl") or "").strip()
            if not candidate or candidate.lower() in {"-", "na", "null"}:
                continue
            if not fallback_url:
                fallback_url = candidate
            row_basis = str(item.get("consolidated") or item.get("basis") or "").strip().lower()
            if target_token in row_basis:
                selected_url = candidate
                break
        final_url = selected_url or fallback_url
        if not final_url:
            return None
        resp = self._request(final_url, allow_404=True)
        if resp is None:
            return None
        xml_text = resp.text
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(xml_text, encoding="utf-8")
        return xml_text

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
