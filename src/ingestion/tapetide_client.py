from __future__ import annotations

import json
import os
import re
import statistics
import time
from datetime import date
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from src.config import TapetideConfig
from src.utils import parse_date, parse_float, parse_int

MCP_PROTOCOL_VERSION = "2025-06-18"
_NUMERIC_SYMBOL_RE = re.compile(r"^\d+$")
_SAFE_DOC_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_doc_id(document_id: str) -> str:
    cleaned = _SAFE_DOC_ID_RE.sub("_", document_id.strip()).strip("_")
    return cleaned or "document"


class TapetideError(RuntimeError):
    pass


class TapetideSubscriptionRequiredError(TapetideError):
    pass


class TapetideScreenerRow(BaseModel):
    company_id: int | None = None
    name: str = ""
    symbol: str
    mcap_cr: float | None = None
    cmp: float | None = None
    mcap_rank: int | None = None


class TapetideStockMetadata(BaseModel):
    symbol: str
    nse_symbol: str = ""
    bse_code: str = ""
    isin: str = ""
    name: str = ""
    sector: str = ""
    industry: str = ""
    macro_sector: str = ""
    is_active: bool = True
    stock_type: str = "EQUITY"
    listing_date: date | None = None


class TapetidePriceBar(BaseModel):
    trade_date: date
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    raw_close: float | None = None
    volume: int = 0
    delivery_pct: float | None = None
    delivered_qty: int | None = None


def parse_screen_stocks_response(
    payload: dict[str, Any],
    *,
    nse_only: bool = True,
) -> tuple[list[TapetideScreenerRow], int]:
    raw_rows = payload.get("results") or []
    total = parse_int(
        payload.get("total_results") or (payload.get("meta") or {}).get("total") or len(raw_rows)
    )
    rows: list[TapetideScreenerRow] = []
    for item in raw_rows:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        if nse_only and _NUMERIC_SYMBOL_RE.match(symbol):
            continue
        raw_cols = item.get("columns")
        cols = raw_cols if isinstance(raw_cols, dict) else {}
        mcap_cr = parse_float(cols.get("rs.cr._mar_cap"))
        if mcap_cr is None:
            mcap_cr = parse_float(item.get("market_cap"))
        cmp_val = parse_float(cols.get("rs._cmp"))
        if cmp_val is None:
            cmp_val = parse_float(item.get("cmp"))
        comp_id_raw = item.get("company_id")
        rows.append(
            TapetideScreenerRow(
                company_id=parse_int(comp_id_raw) if comp_id_raw is not None else None,
                name=str(item.get("name") or "").strip(),
                symbol=symbol,
                mcap_cr=mcap_cr,
                cmp=cmp_val,
                mcap_rank=parse_int(item.get("mcap_rank")) if item.get("mcap_rank") else None,
            )
        )
    return rows, total


def parse_search_stocks_response(
    payload: dict[str, Any],
    ticker: str,
) -> TapetideStockMetadata | None:
    target = ticker.strip().upper()
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    for item in rows:
        if not isinstance(item, dict):
            continue
        sym = str(item.get("symbol") or "").strip().upper()
        nse_sym = str(item.get("nse_symbol") or "").strip().upper()
        if target not in {sym, nse_sym}:
            continue
        return TapetideStockMetadata(
            symbol=sym or nse_sym or target,
            nse_symbol=nse_sym or sym or target,
            bse_code=str(item.get("bse_code") or "").strip(),
            isin=str(item.get("isin") or "").strip().upper(),
            name=str(item.get("name") or "").strip(),
            sector=str(item.get("sector") or "").strip(),
            industry=str(item.get("industry") or "").strip(),
            macro_sector=str(item.get("macro_sector") or "").strip(),
            is_active=bool(item.get("is_active", True)),
            stock_type=str(item.get("stock_type") or "EQUITY").strip().upper(),
            listing_date=parse_date(item.get("listing_date")),
        )
    return None


def parse_company_profile_response(
    payload: dict[str, Any],
    ticker: str,
) -> TapetideStockMetadata:
    raw_data = payload.get("data")
    data = raw_data if isinstance(raw_data, dict) else payload
    raw_profile = data.get("profile")
    profile = raw_profile if isinstance(raw_profile, dict) else data
    sym = str(profile.get("symbol") or data.get("symbol") or ticker).strip().upper()
    nse_sym = str(profile.get("nse_symbol") or data.get("nse_symbol") or sym).strip().upper()
    return TapetideStockMetadata(
        symbol=sym,
        nse_symbol=nse_sym,
        bse_code=str(profile.get("bse_code") or data.get("bse_code") or "").strip(),
        isin=str(profile.get("isin") or data.get("isin") or "").strip().upper(),
        name=str(profile.get("name") or data.get("name") or "").strip(),
        sector=str(profile.get("sector") or data.get("sector") or "").strip(),
        industry=str(profile.get("industry") or data.get("industry") or "").strip(),
        macro_sector=str(profile.get("macro_sector") or data.get("macro_sector") or "").strip(),
        is_active=bool(profile.get("is_active", data.get("is_active", True))),
        stock_type=str(profile.get("stock_type") or data.get("stock_type") or "EQUITY")
        .strip()
        .upper(),
        listing_date=parse_date(profile.get("listing_date") or data.get("listing_date")),
    )


def parse_price_history_response(payload: dict[str, Any]) -> list[TapetidePriceBar]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    bars: list[TapetidePriceBar] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        trade_dt = parse_date(item.get("date"))
        if trade_dt is None:
            continue
        bars.append(
            TapetidePriceBar(
                trade_date=trade_dt,
                open=parse_float(item.get("open")),
                high=parse_float(item.get("high")),
                low=parse_float(item.get("low")),
                close=parse_float(item.get("close")),
                raw_close=parse_float(item.get("raw_close")),
                volume=parse_int(item.get("volume")),
                delivery_pct=parse_float(item.get("delivery_pct")),
                delivered_qty=(
                    parse_int(item.get("delivered_qty"))
                    if item.get("delivered_qty") is not None
                    else None
                ),
            )
        )
    bars.sort(key=lambda b: b.trade_date)
    return bars


def compute_tapetide_liquidity(
    bars: list[TapetidePriceBar],
    lookback_days: int = 60,
) -> tuple[float | None, int]:
    eligible: list[float] = []
    for bar in sorted(bars, key=lambda b: b.trade_date, reverse=True):
        if len(eligible) >= lookback_days:
            break
        price = bar.raw_close if bar.raw_close is not None and bar.raw_close > 0 else bar.close
        if price is None or price <= 0 or bar.volume <= 0:
            continue
        eligible.append((price * bar.volume) / 1e7)
    if not eligible:
        return None, 0
    return float(statistics.median(eligible)), len(eligible)


def _extract_sse_messages(text: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for line in text.splitlines():
        if line.startswith("data:"):
            raw = line[5:].strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                messages.append(parsed)
    return messages


class TapetideClient(Protocol):
    mode: str

    def screen_by_mcap(
        self,
        min_rank: int,
        max_rank: int,
        page_size: int = 50,
    ) -> list[TapetideScreenerRow]: ...

    def get_stock_metadata(self, ticker: str) -> TapetideStockMetadata | None: ...

    def get_price_history(
        self,
        ticker: str,
        days: int = 120,
        interval: str = "daily",
    ) -> list[TapetidePriceBar]: ...

    def get_identifiers_asof(
        self,
        ticker: str,
        as_of_date: date,
    ) -> dict[str, str] | None: ...

    def get_financials(
        self,
        ticker: str,
        *,
        section: str | None = None,
        basis: str = "preferred",
        periods: int = 10,
        as_of: date | None = None,
    ) -> dict[str, Any]: ...

    def get_shareholding(self, ticker: str) -> dict[str, Any]: ...

    def get_promoter_pledge(self, ticker: str, *, quarters: int = 12) -> dict[str, Any]: ...

    def get_corporate_actions(self, ticker: str, *, limit: int = 50) -> dict[str, Any]: ...

    def get_lender_metrics(
        self,
        ticker: str,
        *,
        basis: str | None = None,
        as_of: date | None = None,
    ) -> dict[str, Any]: ...

    def list_company_documents(
        self,
        ticker: str,
        *,
        doc_types: list[str] | None = None,
        limit: int = 20,
    ) -> dict[str, Any]: ...

    def read_document(self, document_id: str) -> dict[str, Any]: ...

    def close(self) -> None: ...


class StubTapetideClient:
    mode = "stub"

    def __init__(self, fixture_dir: Path | str = "data/raw/tapetide") -> None:
        self.fixture_dir = Path(fixture_dir)

    def _require_subscription(self, operation: str, expected_path: Path) -> TapetideError:
        return TapetideSubscriptionRequiredError(
            f"Tapetide '{operation}' is stubbed pending subscription "
            f"(no fixture at {expected_path}). Set TAPETIDE_TOKEN and switch "
            f"tapetide.mode to 'mcp' or 'rest' once subscribed."
        )

    def _load_json(self, path: Path, operation: str) -> dict[str, Any]:
        if not path.exists():
            raise self._require_subscription(operation, path)
        return json.loads(path.read_text(encoding="utf-8"))

    def screen_by_mcap(
        self,
        min_rank: int,
        max_rank: int,
        page_size: int = 50,
    ) -> list[TapetideScreenerRow]:
        path = self.fixture_dir / "screen_stocks.json"
        payload = self._load_json(path, "screen_stocks")
        rows, _ = parse_screen_stocks_response(payload, nse_only=True)
        has_explicit_ranks = all(r.mcap_rank is not None for r in rows)
        if not has_explicit_ranks:
            sorted_rows = sorted(
                rows,
                key=lambda r: (0 if r.mcap_cr is not None else 1, -(r.mcap_cr or 0.0), r.symbol),
            )
            rows = [r.model_copy(update={"mcap_rank": idx}) for idx, r in enumerate(sorted_rows, 1)]
        return [r for r in rows if r.mcap_rank is not None and min_rank <= r.mcap_rank <= max_rank]

    def get_stock_metadata(self, ticker: str) -> TapetideStockMetadata | None:
        symbol = ticker.strip().upper()
        path = self.fixture_dir / "metadata" / f"{symbol}.json"
        payload = self._load_json(path, f"get_stock_metadata({symbol})")
        if isinstance(payload.get("data"), list):
            return parse_search_stocks_response(payload, symbol)
        return parse_company_profile_response(payload, symbol)

    def get_price_history(
        self,
        ticker: str,
        days: int = 120,
        interval: str = "daily",
    ) -> list[TapetidePriceBar]:
        symbol = ticker.strip().upper()
        path = self.fixture_dir / "prices" / f"{symbol}.json"
        payload = self._load_json(path, f"get_price_history({symbol})")
        return parse_price_history_response(payload)

    def get_identifiers_asof(
        self,
        ticker: str,
        as_of_date: date,
    ) -> dict[str, str] | None:
        symbol = ticker.strip().upper()
        path = self.fixture_dir / "identifiers" / f"{symbol}.json"
        payload = self._load_json(path, f"get_identifiers_asof({symbol})")
        if isinstance(payload.get("data"), dict):
            return {str(k): str(v) for k, v in payload["data"].items() if v is not None}
        return {str(k): str(v) for k, v in payload.items() if v is not None}

    def get_financials(
        self,
        ticker: str,
        *,
        section: str | None = None,
        basis: str = "preferred",
        periods: int = 10,
        as_of: date | None = None,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        primary = self.fixture_dir / "financials" / f"{symbol}_{basis}.json"
        if primary.exists():
            return json.loads(primary.read_text(encoding="utf-8"))
        fallback = self.fixture_dir / "financials" / f"{symbol}.json"
        return self._load_json(fallback, f"get_financials({symbol})")

    def get_shareholding(self, ticker: str) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        path = self.fixture_dir / "shareholding" / f"{symbol}.json"
        return self._load_json(path, f"get_shareholding({symbol})")

    def get_promoter_pledge(self, ticker: str, *, quarters: int = 12) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        path = self.fixture_dir / "pledge" / f"{symbol}.json"
        return self._load_json(path, f"get_promoter_pledge({symbol})")

    def get_corporate_actions(self, ticker: str, *, limit: int = 50) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        path = self.fixture_dir / "corp_actions" / f"{symbol}.json"
        return self._load_json(path, f"get_corporate_actions({symbol})")

    def get_lender_metrics(
        self,
        ticker: str,
        *,
        basis: str | None = None,
        as_of: date | None = None,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        path = self.fixture_dir / "lender_metrics" / f"{symbol}.json"
        return self._load_json(path, f"get_lender_metrics({symbol})")

    def list_company_documents(
        self,
        ticker: str,
        *,
        doc_types: list[str] | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        path = self.fixture_dir / "documents" / f"{symbol}_list.json"
        payload = self._load_json(path, f"list_company_documents({symbol})")
        if doc_types is not None and isinstance(payload.get("documents"), list):
            allowed = {dt.strip().lower() for dt in doc_types if dt.strip()}
            filtered = [
                item
                for item in payload["documents"]
                if isinstance(item, dict)
                and str(item.get("doc_type") or item.get("type") or "").strip().lower() in allowed
            ]
            return {**payload, "documents": filtered[:limit]}
        if isinstance(payload.get("documents"), list):
            return {**payload, "documents": payload["documents"][:limit]}
        return payload

    def read_document(self, document_id: str) -> dict[str, Any]:
        safe_id = _safe_doc_id(document_id)
        path = self.fixture_dir / "documents" / f"{safe_id}.json"
        return self._load_json(path, f"read_document({document_id})")

    def close(self) -> None:
        return None


class TapetideMCPClient:
    mode = "mcp"

    def __init__(
        self,
        config: TapetideConfig,
        *,
        token: str | None = None,
        client: httpx.Client | None = None,
        max_retries: int = 3,
        backoff_seconds: float = 0.8,
        use_cache: bool = True,
        force_refresh: bool = False,
    ) -> None:
        self._config = config
        self._token = token if token is not None else os.environ.get(config.token_env, "")
        self._fixture_dir = Path(config.fixture_dir)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=config.mcp_base_url.rstrip("/"),
            timeout=config.timeout_seconds,
            follow_redirects=True,
        )
        self._max_retries = max(1, max_retries)
        self._backoff_seconds = max(0.0, backoff_seconds)
        self._use_cache = use_cache
        self._force_refresh = force_refresh
        self._session_id: str | None = None
        self._request_id = 0
        self._initialized = False
        self._last_call_ts = 0.0

    def _read_cache(self, path: Path) -> dict[str, Any] | None:
        self._ensure_initialized()
        if not self._use_cache or self._force_refresh or not path.exists():
            return None
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _retry_sleep(self, attempt: int, retry_after: str | None = None) -> None:
        if retry_after:
            delay = parse_float(retry_after)
            if delay is not None and delay > 0:
                time.sleep(min(delay, 30.0))
                return
        if self._backoff_seconds > 0:
            time.sleep(self._backoff_seconds * (2**attempt))

    def _require_token(self) -> str:
        if not self._token.strip():
            raise TapetideSubscriptionRequiredError(
                f"Environment variable {self._config.token_env} is not set. "
                "Provide a Tapetide bearer token or keep tapetide.mode='stub'."
            )
        return self._token.strip()

    def _throttle(self) -> None:
        interval = self._config.rate_limit_seconds
        if interval <= 0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if elapsed < interval:
            time.sleep(interval - elapsed)
        self._last_call_ts = time.monotonic()

    def _post_rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        notify: bool = False,
    ) -> dict[str, Any] | None:
        token = self._require_token()
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self._request_id += 1
            msg["id"] = self._request_id

        last_error: Exception | None = None
        resp: httpx.Response | None = None
        for attempt in range(self._max_retries):
            self._throttle()
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
            }
            if self._session_id:
                headers["Mcp-Session-Id"] = self._session_id
            try:
                resp = self._client.post("/mcp", json=msg, headers=headers)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt + 1 < self._max_retries:
                    self._retry_sleep(attempt)
                    continue
                raise TapetideError(f"Tapetide MCP {method} transport error: {exc}") from exc

            if resp.headers.get("mcp-session-id"):
                self._session_id = resp.headers["mcp-session-id"]
            if resp.status_code in {401, 402, 403}:
                raise TapetideSubscriptionRequiredError(
                    f"Tapetide MCP {method} refused (HTTP {resp.status_code}): {resp.text[:200]}"
                )
            if resp.status_code in {429, 500, 502, 503, 504}:
                last_error = TapetideError(
                    f"Tapetide MCP {method} failed (HTTP {resp.status_code}): {resp.text[:200]}"
                )
                if attempt + 1 < self._max_retries:
                    self._retry_sleep(attempt, resp.headers.get("Retry-After"))
                    continue
                raise last_error
            if notify:
                return None
            if resp.status_code >= 400:
                raise TapetideError(
                    f"Tapetide MCP {method} failed (HTTP {resp.status_code}): {resp.text[:200]}"
                )
            break

        if resp is None:
            raise TapetideError(f"Tapetide MCP {method} failed: {last_error}")

        content_type = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in content_type or resp.text.lstrip().startswith("data:"):
            messages = _extract_sse_messages(resp.text)
        else:
            try:
                parsed = resp.json()
            except ValueError as exc:
                raise TapetideError(
                    f"Tapetide MCP {method} returned invalid JSON: {resp.text[:200]}"
                ) from exc
            messages = [parsed] if isinstance(parsed, dict) else []

        reply = next((m for m in messages if m.get("id") == msg["id"]), None)
        if reply is None:
            raise TapetideError(f"Tapetide MCP {method} returned no matching JSON-RPC reply")
        if reply.get("error"):
            err = reply["error"]
            text = str(err.get("message", err)).lower()
            if any(
                kw in text for kw in ("unauthor", "forbidden", "plan", "quota", "limit", "subscri")
            ):
                raise TapetideSubscriptionRequiredError(f"Tapetide MCP {method}: {err}")
            raise TapetideError(f"Tapetide MCP {method}: {err}")
        return reply.get("result")

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        self._post_rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "equity-screener", "version": "0.1.0"},
            },
        )
        self._post_rpc("notifications/initialized", notify=True)
        self._initialized = True

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._ensure_initialized()
        result = self._post_rpc("tools/call", {"name": name, "arguments": arguments}) or {}
        contents = result.get("content") or []
        texts = [
            str(item.get("text", ""))
            for item in contents
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        if result.get("isError"):
            message = " ".join(texts)[:300]
            if any(
                kw in message.lower()
                for kw in ("upgrade", "plan", "quota", "limit reached", "subscribe")
            ):
                raise TapetideSubscriptionRequiredError(f"Tapetide tool '{name}': {message}")
            raise TapetideError(f"Tapetide tool '{name}' error: {message}")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        for text in texts:
            try:
                parsed = json.loads(text)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed
        raise TapetideError(f"Tapetide tool '{name}' returned non-JSON content")

    def _write_cache(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def screen_by_mcap(
        self,
        min_rank: int,
        max_rank: int,
        page_size: int = 50,
    ) -> list[TapetideScreenerRow]:
        collected_nse: list[TapetideScreenerRow] = []
        seen_symbols: set[str] = set()
        raw_fetched = 0
        max_pages = max(2, ((max_rank * 2) // max(1, page_size)) + 3)

        for page in range(1, max_pages + 1):
            payload = self.call_tool(
                "screen_stocks",
                {
                    "query": "Market Capitalization > 0",
                    "sort": "Market Capitalization",
                    "order": "desc",
                    "limit": page_size,
                    "page": page,
                },
            )
            raw_page = payload.get("results") or []
            if not raw_page:
                break
            raw_fetched += len(raw_page)
            page_rows, total_results = parse_screen_stocks_response(payload, nse_only=True)
            for row in page_rows:
                if row.symbol not in seen_symbols:
                    seen_symbols.add(row.symbol)
                    collected_nse.append(row)
            if total_results > 0 and raw_fetched >= total_results:
                break
            if len(raw_page) < page_size:
                break
            if len(collected_nse) >= max_rank:
                break

        if collected_nse and all(r.mcap_rank is not None for r in collected_nse):
            selected = [
                r
                for r in collected_nse
                if r.mcap_rank is not None and min_rank <= r.mcap_rank <= max_rank
            ]
        else:
            ranked = [
                r.model_copy(update={"mcap_rank": idx})
                for idx, r in enumerate(collected_nse, start=1)
            ]
            selected = [
                r for r in ranked if r.mcap_rank is not None and min_rank <= r.mcap_rank <= max_rank
            ]

        self._write_cache(
            self._fixture_dir / "screen_stocks.json",
            {
                "results": [r.model_dump(mode="json") for r in selected],
                "total_results": len(selected),
            },
        )
        return selected

    def get_stock_metadata(self, ticker: str) -> TapetideStockMetadata | None:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "metadata" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        payload = (
            cached if cached is not None else self.call_tool("search_stocks", {"query": symbol})
        )
        if cached is None:
            self._write_cache(cache_path, payload)
        return parse_search_stocks_response(payload, symbol)

    def get_price_history(
        self,
        ticker: str,
        days: int = 120,
        interval: str = "daily",
    ) -> list[TapetidePriceBar]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "prices" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        payload = (
            cached
            if cached is not None
            else self.call_tool(
                "get_price_history",
                {"symbol": symbol, "days": days, "interval": interval},
            )
        )
        if cached is None:
            self._write_cache(cache_path, payload)
        return parse_price_history_response(payload)

    def get_identifiers_asof(
        self,
        ticker: str,
        as_of_date: date,
    ) -> dict[str, str] | None:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "identifiers" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        payload = (
            cached
            if cached is not None
            else self.call_tool(
                "get_identifiers_asof",
                {"symbol": symbol, "date": as_of_date.isoformat()},
            )
        )
        if cached is None:
            self._write_cache(cache_path, payload)
        raw_data = payload.get("data")
        data = raw_data if isinstance(raw_data, dict) else payload
        return {str(k): str(v) for k, v in data.items() if v is not None}

    def get_financials(
        self,
        ticker: str,
        *,
        section: str | None = None,
        basis: str = "preferred",
        periods: int = 10,
        as_of: date | None = None,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_name = (
            f"{symbol}_{basis}.json" if section is None else f"{symbol}_{basis}_{section}.json"
        )
        cache_path = self._fixture_dir / "financials" / cache_name
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        args: dict[str, Any] = {"symbol": symbol, "basis": basis, "periods": periods}
        if section is not None:
            args["section"] = section
        if as_of is not None:
            args["as_of"] = as_of.isoformat()
        payload = self.call_tool("get_financials", args)
        self._write_cache(cache_path, payload)
        return payload

    def get_shareholding(self, ticker: str) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "shareholding" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        payload = self.call_tool("get_shareholding", {"symbol": symbol})
        self._write_cache(cache_path, payload)
        return payload

    def get_promoter_pledge(self, ticker: str, *, quarters: int = 12) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "pledge" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        payload = self.call_tool("get_promoter_pledge", {"symbol": symbol, "quarters": quarters})
        self._write_cache(cache_path, payload)
        return payload

    def get_corporate_actions(self, ticker: str, *, limit: int = 50) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "corp_actions" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        payload = self.call_tool("get_corporate_actions", {"symbol": symbol, "limit": limit})
        self._write_cache(cache_path, payload)
        return payload

    def get_lender_metrics(
        self,
        ticker: str,
        *,
        basis: str | None = None,
        as_of: date | None = None,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "lender_metrics" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        args: dict[str, Any] = {"symbol": symbol}
        if basis is not None:
            args["basis"] = basis
        if as_of is not None:
            args["as_of"] = as_of.isoformat()
        payload = self.call_tool("get_lender_metrics", args)
        self._write_cache(cache_path, payload)
        return payload

    def list_company_documents(
        self,
        ticker: str,
        *,
        doc_types: list[str] | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "documents" / f"{symbol}_list.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        args: dict[str, Any] = {"symbol": symbol, "limit": limit}
        if doc_types is not None:
            args["doc_types"] = doc_types
        payload = self.call_tool("list_company_documents", args)
        self._write_cache(cache_path, payload)
        return payload

    def read_document(self, document_id: str) -> dict[str, Any]:
        cache_path = self._fixture_dir / "documents" / f"{_safe_doc_id(document_id)}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        payload = self.call_tool("read_document", {"document_id": document_id})
        self._write_cache(cache_path, payload)
        return payload

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


class TapetideRESTClient:
    mode = "rest"

    def __init__(
        self,
        config: TapetideConfig,
        *,
        token: str | None = None,
        client: httpx.Client | None = None,
        max_retries: int = 3,
        backoff_seconds: float = 0.8,
        use_cache: bool = True,
        force_refresh: bool = False,
    ) -> None:
        self._config = config
        self._token = token if token is not None else os.environ.get(config.token_env, "")
        self._fixture_dir = Path(config.fixture_dir)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=config.rest_base_url.rstrip("/"),
            timeout=config.timeout_seconds,
            follow_redirects=True,
        )
        self._max_retries = max(1, max_retries)
        self._backoff_seconds = max(0.0, backoff_seconds)
        self._use_cache = use_cache
        self._force_refresh = force_refresh
        self._last_call_ts = 0.0

    def _require_token(self) -> str:
        if not self._token.strip():
            raise TapetideSubscriptionRequiredError(
                f"Environment variable {self._config.token_env} is not set. "
                "Provide a Tapetide Pro+ bearer token or keep tapetide.mode='stub'."
            )
        return self._token.strip()

    def _throttle(self) -> None:
        interval = self._config.rate_limit_seconds
        if interval <= 0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if elapsed < interval:
            time.sleep(interval - elapsed)
        self._last_call_ts = time.monotonic()

    def _retry_sleep(self, attempt: int, retry_after: str | None = None) -> None:
        if retry_after:
            delay = parse_float(retry_after)
            if delay is not None and delay > 0:
                time.sleep(min(delay, 30.0))
                return
        if self._backoff_seconds > 0:
            time.sleep(self._backoff_seconds * (2**attempt))

    def _read_cache(self, path: Path) -> dict[str, Any] | None:
        self._require_token()
        if not self._use_cache or self._force_refresh or not path.exists():
            return None
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _write_cache(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        token = self._require_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        last_error: Exception | None = None
        for attempt in range(self._max_retries):
            self._throttle()
            try:
                resp = self._client.get(path, params=params, headers=headers)
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt + 1 < self._max_retries:
                    self._retry_sleep(attempt)
                    continue
                raise TapetideError(f"Tapetide REST GET {path} transport error: {exc}") from exc

            if resp.status_code in {401, 402, 403}:
                raise TapetideSubscriptionRequiredError(
                    f"Tapetide REST GET {path} refused (HTTP {resp.status_code}): {resp.text[:200]}"
                )
            if resp.status_code in {429, 500, 502, 503, 504}:
                last_error = TapetideError(
                    f"Tapetide REST GET {path} failed (HTTP {resp.status_code}): {resp.text[:200]}"
                )
                if attempt + 1 < self._max_retries:
                    self._retry_sleep(attempt, resp.headers.get("Retry-After"))
                    continue
                raise last_error
            if resp.status_code >= 400:
                raise TapetideError(
                    f"Tapetide REST GET {path} failed (HTTP {resp.status_code}): {resp.text[:200]}"
                )
            try:
                parsed = resp.json()
            except ValueError as exc:
                raise TapetideError(
                    f"Tapetide REST GET {path} returned invalid JSON: {resp.text[:200]}"
                ) from exc
            if not isinstance(parsed, dict):
                raise TapetideError(f"Tapetide REST GET {path} returned non-object JSON payload")
            return parsed
        raise TapetideError(f"Tapetide REST GET {path} failed: {last_error}")

    def screen_by_mcap(
        self,
        min_rank: int,
        max_rank: int,
        page_size: int = 50,
    ) -> list[TapetideScreenerRow]:
        collected_nse: list[TapetideScreenerRow] = []
        seen_symbols: set[str] = set()
        raw_fetched = 0
        max_pages = max(2, ((max_rank * 2) // max(1, page_size)) + 3)

        for page in range(1, max_pages + 1):
            payload = self._get(
                "/v1/screener",
                params={
                    "query": "Market Capitalization > 0",
                    "sort": "Market Capitalization",
                    "order": "desc",
                    "limit": page_size,
                    "page": page,
                },
            )
            raw_page = payload.get("results") or []
            if not raw_page:
                break
            raw_fetched += len(raw_page)
            page_rows, total_results = parse_screen_stocks_response(payload, nse_only=True)
            for row in page_rows:
                if row.symbol not in seen_symbols:
                    seen_symbols.add(row.symbol)
                    collected_nse.append(row)
            if total_results > 0 and raw_fetched >= total_results:
                break
            if len(raw_page) < page_size:
                break
            if len(collected_nse) >= max_rank:
                break

        if collected_nse and all(r.mcap_rank is not None for r in collected_nse):
            selected = [
                r
                for r in collected_nse
                if r.mcap_rank is not None and min_rank <= r.mcap_rank <= max_rank
            ]
        else:
            ranked = [
                r.model_copy(update={"mcap_rank": idx})
                for idx, r in enumerate(collected_nse, start=1)
            ]
            selected = [
                r for r in ranked if r.mcap_rank is not None and min_rank <= r.mcap_rank <= max_rank
            ]

        self._write_cache(
            self._fixture_dir / "screen_stocks.json",
            {
                "results": [r.model_dump(mode="json") for r in selected],
                "total_results": len(selected),
            },
        )
        return selected

    def get_stock_metadata(self, ticker: str) -> TapetideStockMetadata | None:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "metadata" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        payload = (
            cached
            if cached is not None
            else self._get("/v1/stocks/search", params={"query": symbol})
        )
        if cached is None:
            self._write_cache(cache_path, payload)
        if isinstance(payload.get("data"), list):
            return parse_search_stocks_response(payload, symbol)
        return parse_company_profile_response(payload, symbol)

    def get_price_history(
        self,
        ticker: str,
        days: int = 120,
        interval: str = "daily",
    ) -> list[TapetidePriceBar]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "prices" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return parse_price_history_response(cached)
        payload = self._get(
            f"/v1/stocks/{quote(symbol, safe='')}/prices",
            params={"days": days, "interval": interval},
        )
        self._write_cache(cache_path, payload)
        return parse_price_history_response(payload)

    def get_identifiers_asof(
        self,
        ticker: str,
        as_of_date: date,
    ) -> dict[str, str] | None:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "identifiers" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        payload = (
            cached
            if cached is not None
            else self._get(
                f"/v1/stocks/{quote(symbol, safe='')}/identifiers",
                params={"date": as_of_date.isoformat()},
            )
        )
        if cached is None:
            self._write_cache(cache_path, payload)
        raw_data = payload.get("data")
        data = raw_data if isinstance(raw_data, dict) else payload
        return {str(k): str(v) for k, v in data.items() if v is not None}

    def get_financials(
        self,
        ticker: str,
        *,
        section: str | None = None,
        basis: str = "preferred",
        periods: int = 10,
        as_of: date | None = None,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_name = (
            f"{symbol}_{basis}.json" if section is None else f"{symbol}_{basis}_{section}.json"
        )
        cache_path = self._fixture_dir / "financials" / cache_name
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        params: dict[str, Any] = {"basis": basis, "periods": periods}
        if section is not None:
            params["section"] = section
        if as_of is not None:
            params["as_of"] = as_of.isoformat()
        payload = self._get(f"/v1/stocks/{quote(symbol, safe='')}/financials", params=params)
        self._write_cache(cache_path, payload)
        return payload

    def get_shareholding(self, ticker: str) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "shareholding" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        payload = self._get(f"/v1/stocks/{quote(symbol, safe='')}/shareholding")
        self._write_cache(cache_path, payload)
        return payload

    def get_promoter_pledge(self, ticker: str, *, quarters: int = 12) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "pledge" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        payload = self._get(
            f"/v1/stocks/{quote(symbol, safe='')}/pledge",
            params={"quarters": quarters},
        )
        self._write_cache(cache_path, payload)
        return payload

    def get_corporate_actions(self, ticker: str, *, limit: int = 50) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "corp_actions" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        payload = self._get(
            f"/v1/stocks/{quote(symbol, safe='')}/corporate-actions",
            params={"limit": limit},
        )
        self._write_cache(cache_path, payload)
        return payload

    def get_lender_metrics(
        self,
        ticker: str,
        *,
        basis: str | None = None,
        as_of: date | None = None,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "lender_metrics" / f"{symbol}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        params: dict[str, Any] = {}
        if basis is not None:
            params["basis"] = basis
        if as_of is not None:
            params["as_of"] = as_of.isoformat()
        payload = self._get(f"/v1/stocks/{quote(symbol, safe='')}/lender-metrics", params=params)
        self._write_cache(cache_path, payload)
        return payload

    def list_company_documents(
        self,
        ticker: str,
        *,
        doc_types: list[str] | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        symbol = ticker.strip().upper()
        cache_path = self._fixture_dir / "documents" / f"{symbol}_list.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        params: dict[str, Any] = {"limit": limit}
        if doc_types:
            params["doc_types"] = ",".join(doc_types)
        payload = self._get(f"/v1/stocks/{quote(symbol, safe='')}/documents", params=params)
        self._write_cache(cache_path, payload)
        return payload

    def read_document(self, document_id: str) -> dict[str, Any]:
        cache_path = self._fixture_dir / "documents" / f"{_safe_doc_id(document_id)}.json"
        cached = self._read_cache(cache_path)
        if cached is not None:
            return cached
        payload = self._get(f"/v1/documents/{quote(document_id, safe='')}")
        self._write_cache(cache_path, payload)
        return payload

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


def create_tapetide_client(
    config: TapetideConfig,
    *,
    force_refresh: bool = False,
) -> TapetideClient:
    if config.mode == "stub":
        return StubTapetideClient(fixture_dir=config.fixture_dir)
    if config.mode == "mcp":
        return TapetideMCPClient(config, force_refresh=force_refresh)
    if config.mode == "rest":
        return TapetideRESTClient(config, force_refresh=force_refresh)
    raise ValueError(f"Unsupported tapetide mode: {config.mode!r}")
