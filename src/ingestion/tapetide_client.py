from __future__ import annotations

import json
import os
import re
import statistics
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel

from src.config import TapetideConfig

MCP_PROTOCOL_VERSION = "2025-06-18"
_NUMERIC_SYMBOL_RE = re.compile(r"^\d+$")
# screen_stocks clamps limit to 50, then cuts a 50-row page to ~34 rows to fit its ~25 KB
# answer limit; 25-row pages arrive whole.
SCREEN_PAGE_SIZE = 25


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
    basic_industry: str = ""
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


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("₹", "")
    if not text or text in {"-", "--", "NA", "N/A", "null", "None"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _to_int(value: Any, default: int = 0) -> int:
    num = _to_float(value)
    return int(round(num)) if num is not None else default


def _to_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text in {"-", "NA", "N/A", "null", "None"}:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt).date()
        except ValueError:
            continue
    return None


def parse_screen_stocks_response(
    payload: dict[str, Any],
    *,
    nse_only: bool = True,
    rank_offset: int | None = None,
) -> tuple[list[TapetideScreenerRow], int]:
    """With rank_offset, mcap_rank is rank_offset plus the row's 1-based position in the raw
    page, counted before BSE-only rows are dropped, so ranks stay aligned across pages."""
    raw_rows = payload.get("results") or []
    total = _to_int(
        payload.get("total_results") or (payload.get("meta") or {}).get("total") or len(raw_rows)
    )
    rows: list[TapetideScreenerRow] = []
    for position, item in enumerate(raw_rows, start=1):
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        if nse_only and _NUMERIC_SYMBOL_RE.match(symbol):
            continue
        cols = item.get("columns") if isinstance(item.get("columns"), dict) else {}
        mcap_cr = _to_float(cols.get("rs.cr._mar_cap"))
        if mcap_cr is None:
            mcap_cr = _to_float(item.get("market_cap"))
        cmp_val = _to_float(cols.get("rs._cmp"))
        if cmp_val is None:
            cmp_val = _to_float(item.get("cmp"))
        comp_id_raw = item.get("company_id")
        if rank_offset is not None:
            mcap_rank: int | None = rank_offset + position
        elif item.get("mcap_rank"):
            mcap_rank = _to_int(item.get("mcap_rank"))
        else:
            mcap_rank = None
        rows.append(
            TapetideScreenerRow(
                company_id=_to_int(comp_id_raw) if comp_id_raw is not None else None,
                name=str(item.get("name") or "").strip(),
                symbol=symbol,
                mcap_cr=mcap_cr,
                cmp=cmp_val,
                mcap_rank=mcap_rank,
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
            listing_date=_to_date(item.get("listing_date")),
        )
    return None


def parse_company_profile_response(
    payload: dict[str, Any],
    ticker: str,
) -> TapetideStockMetadata:
    raw_data = payload.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else payload
    # Live get_company_profile answers nest metadata under "company"; "profile" is the
    # older fixture shape.
    nested = data.get("company") or data.get("profile")
    profile: dict[str, Any] = nested if isinstance(nested, dict) else data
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
        basic_industry=str(
            profile.get("basic_industry") or data.get("basic_industry") or ""
        ).strip(),
        macro_sector=str(profile.get("macro_sector") or data.get("macro_sector") or "").strip(),
        is_active=bool(profile.get("is_active", data.get("is_active", True))),
        stock_type=str(profile.get("stock_type") or data.get("stock_type") or "EQUITY")
        .strip()
        .upper(),
        listing_date=_to_date(profile.get("listing_date") or data.get("listing_date")),
    )


def parse_stock_metadata_payload(
    payload: dict[str, Any],
    ticker: str,
) -> TapetideStockMetadata | None:
    if isinstance(payload.get("data"), list):
        return parse_search_stocks_response(payload, ticker)
    return parse_company_profile_response(payload, ticker)


def _rows_layout_columns(payload: dict[str, Any]) -> list[str] | None:
    meta = payload.get("meta")
    if not isinstance(meta, dict) or meta.get("layout") != "rows":
        return None
    return str(meta.get("columns") or "").split("|")


def parse_price_history_response(payload: dict[str, Any]) -> list[TapetidePriceBar]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    columns = _rows_layout_columns(payload)
    bars: list[TapetidePriceBar] = []
    for raw in rows:
        if isinstance(raw, str) and columns:
            # An empty cell means "not available", so it must become None, not 0.
            cells = [cell if cell != "" else None for cell in raw.split("|")]
            item: dict[str, Any] = dict(zip(columns, cells, strict=False))
        elif isinstance(raw, dict):
            item = raw
        else:
            continue
        trade_dt = _to_date(item.get("date"))
        if trade_dt is None:
            continue
        bars.append(
            TapetidePriceBar(
                trade_date=trade_dt,
                open=_to_float(item.get("open")),
                high=_to_float(item.get("high")),
                low=_to_float(item.get("low")),
                close=_to_float(item.get("close")),
                raw_close=_to_float(item.get("raw_close")),
                volume=_to_int(item.get("volume")),
                delivery_pct=_to_float(item.get("delivery_pct")),
                delivered_qty=(
                    _to_int(item.get("delivered_qty"))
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
        page_size: int = SCREEN_PAGE_SIZE,
    ) -> list[TapetideScreenerRow]: ...

    def get_stock_metadata(self, ticker: str) -> TapetideStockMetadata | None: ...

    def get_price_history(
        self,
        ticker: str,
        days: int = 120,
        interval: str = "daily",
        end_date: date | None = None,
    ) -> list[TapetidePriceBar]: ...

    def get_identifiers_asof(
        self,
        ticker: str,
        as_of_date: date,
    ) -> dict[str, str] | None: ...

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
        page_size: int = SCREEN_PAGE_SIZE,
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
        return parse_stock_metadata_payload(payload, symbol)

    def get_price_history(
        self,
        ticker: str,
        days: int = 120,
        interval: str = "daily",
        end_date: date | None = None,
    ) -> list[TapetidePriceBar]:
        symbol = ticker.strip().upper()
        path = self.fixture_dir / "prices" / f"{symbol}.json"
        payload = self._load_json(path, f"get_price_history({symbol})")
        bars = parse_price_history_response(payload)
        if end_date is None:
            return bars
        return [bar for bar in bars if bar.trade_date <= end_date]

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
        return {str(k): str(v) for k, v in payload.items() if v is not None and k != "_request"}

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
        force_refresh: bool = False,
    ) -> None:
        self._config = config
        self._force_refresh = force_refresh
        self._token = token if token is not None else os.environ.get(config.token_env, "")
        self._fixture_dir = Path(config.fixture_dir)
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=config.mcp_base_url.rstrip("/"),
            timeout=config.timeout_seconds,
            follow_redirects=True,
        )
        self._session_id: str | None = None
        self._request_id = 0
        self._initialized = False
        self._last_call_ts = 0.0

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
        self._throttle()

        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self._request_id += 1
            msg["id"] = self._request_id

        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id

        resp = self._client.post("/mcp", json=msg, headers=headers)
        if resp.headers.get("mcp-session-id"):
            self._session_id = resp.headers["mcp-session-id"]
        if resp.status_code in {401, 402, 403}:
            raise TapetideSubscriptionRequiredError(
                f"Tapetide MCP {method} refused (HTTP {resp.status_code}): {resp.text[:200]}"
            )
        if notify:
            return None
        if resp.status_code >= 400:
            raise TapetideError(
                f"Tapetide MCP {method} failed (HTTP {resp.status_code}): {resp.text[:200]}"
            )

        content_type = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in content_type or resp.text.lstrip().startswith("data:"):
            messages = _extract_sse_messages(resp.text)
        else:
            parsed = resp.json()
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
                "clientInfo": {"name": "equity-screener-phase1", "version": "0.1.0"},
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

    def _cached_tool_call(self, name: str, arguments: dict[str, Any], path: Path) -> dict[str, Any]:
        """Reuse the answer saved at path when it was made for the same tool and arguments.

        The request is stored inside the cached file so a fixture saved for one end_date or
        as-of date is never served for another. force_refresh always calls the server.
        """
        request = {"tool": name, "arguments": arguments}
        if not self._force_refresh and path.exists():
            cached = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and cached.get("_request") == request:
                return cached
        payload = self.call_tool(name, arguments)
        self._write_cache(path, {**payload, "_request": request})
        return payload

    def screen_by_mcap(
        self,
        min_rank: int,
        max_rank: int,
        page_size: int = SCREEN_PAGE_SIZE,
    ) -> list[TapetideScreenerRow]:
        collected: list[TapetideScreenerRow] = []
        start_page = max(1, ((min_rank - 1) // page_size) + 1)
        end_page = ((max_rank - 1) // page_size) + 1
        for page in range(start_page, end_page + 1):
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
            if payload.get("_truncated"):
                raise TapetideError(
                    f"Tapetide screen_stocks page {page} (limit {page_size}) was truncated: "
                    f"{payload.get('_truncation_note') or 'rows missing'}"
                )
            offset = (page - 1) * page_size
            page_rows, _ = parse_screen_stocks_response(payload, nse_only=True, rank_offset=offset)
            collected.extend(
                row
                for row in page_rows
                if row.mcap_rank is not None and min_rank <= row.mcap_rank <= max_rank
            )
        self._write_cache(
            self._fixture_dir / "screen_stocks.json",
            {
                "results": [r.model_dump(mode="json") for r in collected],
                "total_results": len(collected),
            },
        )
        return collected

    def get_stock_metadata(self, ticker: str) -> TapetideStockMetadata | None:
        # get_company_profile, unlike search_stocks, returns isin, listing_date and
        # basic_industry.
        symbol = ticker.strip().upper()
        payload = self._cached_tool_call(
            "get_company_profile",
            {"symbol": symbol},
            self._fixture_dir / "metadata" / f"{symbol}.json",
        )
        return parse_stock_metadata_payload(payload, symbol)

    def get_price_history(
        self,
        ticker: str,
        days: int = 120,
        interval: str = "daily",
        end_date: date | None = None,
    ) -> list[TapetidePriceBar]:
        symbol = ticker.strip().upper()
        # An explicit end_date keeps --as-of runs free of later bars and keys the cache by day.
        window_end = end_date or date.today()
        payload = self._cached_tool_call(
            "get_price_history",
            {
                "symbol": symbol,
                "days": days,
                "interval": interval,
                "layout": "rows",
                "end_date": window_end.isoformat(),
            },
            self._fixture_dir / "prices" / f"{symbol}.json",
        )
        return parse_price_history_response(payload)

    def get_identifiers_asof(
        self,
        ticker: str,
        as_of_date: date,
    ) -> dict[str, str] | None:
        symbol = ticker.strip().upper()
        payload = self._cached_tool_call(
            "get_identifiers_asof",
            {"symbol": symbol, "date": as_of_date.isoformat()},
            self._fixture_dir / "identifiers" / f"{symbol}.json",
        )
        payload = {k: v for k, v in payload.items() if k != "_request"}
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        return {str(k): str(v) for k, v in data.items() if v is not None}

    def close(self) -> None:
        if self._owns_client:
            self._client.close()


class TapetideRESTClient:
    mode = "rest"

    def __init__(self, config: TapetideConfig) -> None:
        self._config = config

    def _raise_stub(self, operation: str) -> TapetideSubscriptionRequiredError:
        return TapetideSubscriptionRequiredError(
            f"Tapetide REST '{operation}' requires a Pro+ subscription "
            f"(base URL {self._config.rest_base_url}); wire endpoints after purchase."
        )

    def screen_by_mcap(
        self,
        min_rank: int,
        max_rank: int,
        page_size: int = SCREEN_PAGE_SIZE,
    ) -> list[TapetideScreenerRow]:
        raise self._raise_stub("screen_by_mcap")

    def get_stock_metadata(self, ticker: str) -> TapetideStockMetadata | None:
        raise self._raise_stub(f"get_stock_metadata({ticker})")

    def get_price_history(
        self,
        ticker: str,
        days: int = 120,
        interval: str = "daily",
        end_date: date | None = None,
    ) -> list[TapetidePriceBar]:
        raise self._raise_stub(f"get_price_history({ticker})")

    def get_identifiers_asof(
        self,
        ticker: str,
        as_of_date: date,
    ) -> dict[str, str] | None:
        raise self._raise_stub(f"get_identifiers_asof({ticker})")

    def close(self) -> None:
        return None


def create_tapetide_client(
    config: TapetideConfig, *, force_refresh: bool = False
) -> TapetideClient:
    if config.mode == "stub":
        return StubTapetideClient(fixture_dir=config.fixture_dir)
    if config.mode == "mcp":
        return TapetideMCPClient(config, force_refresh=force_refresh)
    if config.mode == "rest":
        return TapetideRESTClient(config)
    raise ValueError(f"Unsupported tapetide mode: {config.mode!r}")
