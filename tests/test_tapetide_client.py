from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from src.config import TapetideConfig, load_settings
from src.ingestion.tapetide_client import (
    StubTapetideClient,
    TapetideError,
    TapetideMCPClient,
    TapetideRESTClient,
    TapetideSubscriptionRequiredError,
    compute_tapetide_liquidity,
    create_tapetide_client,
    parse_company_profile_response,
    parse_price_history_response,
    parse_screen_stocks_response,
    parse_search_stocks_response,
)
from src.ingestion.universe_builder import build_universe
from tests.log_helpers import check, log_gate_result

log = logging.getLogger("tests.tapetide_client")

# Trimmed copies of real Tapetide MCP answers (CAPLIPOINT, December 2026).
REAL_FIXTURES = Path(__file__).parent / "fixtures" / "tapetide"


def _load_real(name: str) -> dict:
    return json.loads((REAL_FIXTURES / name).read_text(encoding="utf-8"))


class _FakeTapetideServer:
    """MockTransport handler that answers MCP tools/call with a per-tool function."""

    def __init__(self, tools: dict) -> None:
        self.tools = tools
        self.tool_calls: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "sess-1"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        name = body["params"]["name"]
        args = body["params"]["arguments"]
        self.tool_calls.append((name, args))
        log.debug("  fake server: %s %s", name, args)
        payload = self.tools[name](args)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            },
        )


def _mcp_client(
    tmp_path: Path, server: _FakeTapetideServer, *, force_refresh: bool = False
) -> TapetideMCPClient:
    cfg = TapetideConfig(mode="mcp", fixture_dir=str(tmp_path), rate_limit_seconds=0.0)
    http_client = httpx.Client(base_url=cfg.mcp_base_url, transport=httpx.MockTransport(server))
    return TapetideMCPClient(
        cfg, token="test-token", client=http_client, force_refresh=force_refresh
    )


def _build_daily_bars(start: date, count: int, price: float = 100.0, volume: int = 1_000_000):
    rows = []
    current = start
    for _ in range(count):
        rows.append(
            {
                "date": current.isoformat(),
                "open": price,
                "high": price + 2,
                "low": price - 2,
                "close": price,
                "raw_close": price,
                "volume": volume,
                "delivery_pct": 55.0,
                "delivered_qty": int(volume * 0.55),
            }
        )
        current += timedelta(days=1)
    log.debug("  built %d daily bars from %s at price=%s volume=%s", count, start, price, volume)
    return {"data": rows}


def test_tapetide_config_defaults_and_factory() -> None:
    log.info("Default config is stub mode, and the factory returns the client for each mode")
    settings = load_settings("config/settings.yaml")
    check("settings.tapetide.mode", settings.tapetide.mode, "stub")
    for cfg, expected_cls in [
        (settings.tapetide, StubTapetideClient),
        (TapetideConfig(mode="mcp"), TapetideMCPClient),
        (TapetideConfig(mode="rest"), TapetideRESTClient),
    ]:
        client = create_tapetide_client(cfg)
        log.info("  mode=%r -> %s", cfg.mode, type(client).__name__)
        check(
            f"isinstance(client, {expected_cls.__name__})",
            isinstance(client, expected_cls),
            True,
        )


def test_parse_screen_stocks_response_skips_numeric_bse_codes() -> None:
    log.info("Screener results: numeric BSE-only codes are skipped when nse_only=True")
    payload = {
        "total_results": 2,
        "results": [
            {
                "company_id": 1,
                "name": "BSE Only Co",
                "symbol": "523222",
                "columns": {"rs._cmp": 24.12, "rs.cr._mar_cap": 22},
            },
            {
                "company_id": 2,
                "name": "Rategain Travel Technologies Ltd",
                "symbol": "RATEGAIN",
                "columns": {"rs._cmp": 700.5, "rs.cr._mar_cap": 8200},
            },
        ],
    }
    rows, total = parse_screen_stocks_response(payload, nse_only=True)
    log.info("  parsed rows: %s", rows)
    check("total_results", total, 2)
    check("rows kept", [r.symbol for r in rows], ["RATEGAIN"])
    log.info("  RATEGAIN mcap_cr=%s cmp=%s", rows[0].mcap_cr, rows[0].cmp)
    assert rows[0].mcap_cr == pytest.approx(8200.0)
    assert rows[0].cmp == pytest.approx(700.5)


def test_parse_search_and_company_profile_responses() -> None:
    log.info("Search response -> metadata, and company profile -> metadata with ISIN/listing")
    search_payload = {
        "data": [
            {
                "symbol": "RATEGAIN",
                "name": "Rategain Travel Technologies Ltd",
                "bse_code": "543417",
                "nse_symbol": "RATEGAIN",
                "sector": "Information Technology",
                "industry": "IT - Software",
                "macro_sector": "Information Technology",
                "is_active": True,
                "stock_type": "EQUITY",
            }
        ]
    }
    meta = parse_search_stocks_response(search_payload, "RATEGAIN")
    log.info("  search metadata: %s", meta)
    assert meta is not None
    check("RATEGAIN sector", meta.sector, "Information Technology")
    check("RATEGAIN industry", meta.industry, "IT - Software")
    check("RATEGAIN bse_code", meta.bse_code, "543417")
    check(
        "unknown ticker in search", parse_search_stocks_response(search_payload, "UNKNOWNCO"), None
    )

    profile_payload = {
        "data": {
            "profile": {
                "symbol": "AUBANK",
                "nse_symbol": "AUBANK",
                "isin": "INE949L01017",
                "name": "AU Small Finance Bank Ltd",
                "sector": "Financial Services",
                "industry": "Private Sector Bank",
                "macro_sector": "Financial Services",
                "listing_date": "2017-07-10",
            }
        }
    }
    profile_meta = parse_company_profile_response(profile_payload, "AUBANK")
    log.info("  profile metadata: %s", profile_meta)
    check("AUBANK industry", profile_meta.industry, "Private Sector Bank")
    check("AUBANK isin", profile_meta.isin, "INE949L01017")
    check("AUBANK listing_date", profile_meta.listing_date, date(2017, 7, 10))


def test_parse_price_history_and_liquidity_computation() -> None:
    log.info("Price history: 65 normal bars + 1 zero-volume bar; liquidity over last 60 days")
    payload = _build_daily_bars(date(2026, 9, 1), count=65, price=200.0, volume=500_000)
    payload["data"].append(
        {
            "date": "2026-11-10",
            "open": 200.0,
            "high": 200.0,
            "low": 200.0,
            "close": 200.0,
            "raw_close": 200.0,
            "volume": 0,
        }
    )
    bars = parse_price_history_response(payload)
    check("bars parsed", len(bars), 66)
    median_cr, days = compute_tapetide_liquidity(bars, lookback_days=60)
    log.info(
        "  median traded value = %.2f Cr over %d days (200 x 500,000 = Rs 10 Cr)", median_cr, days
    )
    check("days observed", days, 60)
    assert median_cr == pytest.approx(10.0)


def test_stub_and_rest_clients_raise_subscription_error(tmp_path: Path) -> None:
    log.info("Stub (no fixtures) and REST clients raise TapetideSubscriptionRequiredError")
    stub = StubTapetideClient(fixture_dir=tmp_path)
    rest = TapetideRESTClient(TapetideConfig(mode="rest"))
    for name, client in [("stub", stub), ("rest", rest)]:
        calls = [
            ("screen_by_mcap(150, 500)", lambda c=client: c.screen_by_mcap(150, 500)),
            ("get_stock_metadata", lambda c=client: c.get_stock_metadata("RATEGAIN")),
            ("get_price_history", lambda c=client: c.get_price_history("RATEGAIN")),
            (
                "get_identifiers_asof",
                lambda c=client: c.get_identifiers_asof("RATEGAIN", date(2026, 12, 21)),
            ),
        ]
        for label, call in calls:
            with pytest.raises(TapetideSubscriptionRequiredError) as exc_info:
                call()
            log.info("  [OK  ] %s.%-25s raised: %s", name, label, exc_info.value)


def test_mcp_client_sse_and_auth_errors(tmp_path: Path) -> None:
    log.info("MCP client: initialize handshake, SSE tool reply, fixture caching, 401 handling")
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        calls.append(method)
        log.debug("  mock server received %s", method)
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "sess-1", "content-type": "application/json"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"serverInfo": {}}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/call":
            payload = {
                "data": [
                    {
                        "symbol": "RATEGAIN",
                        "nse_symbol": "RATEGAIN",
                        "sector": "Information Technology",
                        "industry": "IT - Software",
                    }
                ]
            }
            rpc_reply = {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f"event: message\ndata: {json.dumps(rpc_reply)}\n\n",
            )
        return httpx.Response(400)

    cfg = TapetideConfig(mode="mcp", fixture_dir=str(tmp_path), rate_limit_seconds=0.0)
    http_client = httpx.Client(base_url=cfg.mcp_base_url, transport=httpx.MockTransport(handler))
    mcp = TapetideMCPClient(cfg, token="test-token", client=http_client)
    try:
        meta = mcp.get_stock_metadata("RATEGAIN")
        log.info("  metadata from MCP: %s", meta)
        assert meta is not None
        check("RATEGAIN industry", meta.industry, "IT - Software")
        check(
            "JSON-RPC call order", calls, ["initialize", "notifications/initialized", "tools/call"]
        )
        check(
            "metadata cached to fixture dir",
            (tmp_path / "metadata" / "RATEGAIN.json").exists(),
            True,
        )
    finally:
        http_client.close()

    def auth_fail_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    bad_http = httpx.Client(
        base_url=cfg.mcp_base_url, transport=httpx.MockTransport(auth_fail_handler)
    )
    # A fresh fixture dir, so the answer cached by the first client is not reused.
    bad_cfg = cfg.model_copy(update={"fixture_dir": str(tmp_path / "bad")})
    bad_mcp = TapetideMCPClient(bad_cfg, token="bad", client=bad_http)
    try:
        with pytest.raises(TapetideSubscriptionRequiredError) as exc_info:
            bad_mcp.get_stock_metadata("RATEGAIN")
        log.info("  [OK  ] 401 from server raised: %s", exc_info.value)
    finally:
        bad_http.close()


def test_build_universe_with_tapetide_fixtures(tmp_path: Path) -> None:
    log.info("End-to-end Stage 1 build with source=tapetide from JSON fixtures (AUBANK, CDSL)")
    settings = load_settings("config/settings.yaml")
    fixture_dir = tmp_path / "tapetide"
    (fixture_dir / "metadata").mkdir(parents=True)
    (fixture_dir / "prices").mkdir(parents=True)
    (fixture_dir / "screen_stocks.json").write_text(
        json.dumps(
            {
                "total_results": 2,
                "results": [
                    {
                        "symbol": "AUBANK",
                        "name": "AU Small Finance Bank Ltd",
                        "mcap_rank": 158,
                        "columns": {"rs.cr._mar_cap": 50000, "rs._cmp": 650},
                    },
                    {
                        "symbol": "CDSL",
                        "name": "Central Depository Services Ltd",
                        "mcap_rank": 292,
                        "columns": {"rs.cr._mar_cap": 30000, "rs._cmp": 1500},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    (fixture_dir / "metadata" / "AUBANK.json").write_text(
        json.dumps(
            {
                "data": [
                    {
                        "symbol": "AUBANK",
                        "nse_symbol": "AUBANK",
                        "sector": "Financial Services",
                        "industry": "Private Sector Bank",
                        "macro_sector": "Financial Services",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (fixture_dir / "metadata" / "CDSL.json").write_text(
        json.dumps(
            {
                "data": [
                    {
                        "symbol": "CDSL",
                        "nse_symbol": "CDSL",
                        "sector": "Financial Services",
                        "industry": "Depositories, Clearing Houses",
                        "macro_sector": "Financial Services",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    bars_payload = _build_daily_bars(date(2026, 9, 1), count=60, price=500.0, volume=200_000)
    (fixture_dir / "prices" / "AUBANK.json").write_text(json.dumps(bars_payload), encoding="utf-8")
    (fixture_dir / "prices" / "CDSL.json").write_text(json.dumps(bars_payload), encoding="utf-8")
    log.debug("  fixtures written to %s", fixture_dir)

    local_dir = tmp_path / "nse_local"
    local_dir.mkdir()
    (local_dir / "EQUITY_L.csv").write_text(
        "SYMBOL,NAME OF COMPANY,SERIES,DATE OF LISTING,PAID UP VALUE,MARKET LOT,ISIN NUMBER\n"
        "AUBANK,AU Small Finance Bank Ltd,EQ,10-JUL-2017,10,1,INE949L01017\n"
        "CDSL,Central Depository Services Ltd,EQ,30-JUN-2017,10,1,INE736A01011\n",
        encoding="utf-8",
    )
    (local_dir / "asm.csv").write_text("symbol,stage\n", encoding="utf-8")
    (local_dir / "gsm.csv").write_text("symbol,stage\n", encoding="utf-8")

    result = build_universe(
        quarter_id="FY27_Q3",
        settings=settings,
        source="tapetide",
        as_of_date=date(2026, 12, 21),
        local_dir=local_dir,
        db_path=tmp_path / "test.duckdb",
        tapetide_client=StubTapetideClient(fixture_dir=fixture_dir),
    )
    log_gate_result(result.survivors, result.exclusions, result.total_candidates_in_band)
    check("mcap basis", result.mcap_basis, "TAPETIDE_MCAP")
    by_ticker = {r.ticker: r for r in result.survivors}
    check("survivors", set(by_ticker), {"AUBANK", "CDSL"})
    check("AUBANK is BFSI (lender)", by_ticker["AUBANK"].is_bfsi, True)
    check("CDSL is not BFSI (depository)", by_ticker["CDSL"].is_bfsi, False)


def test_build_universe_hybrid_falls_back_when_stubbed(tmp_path: Path, monkeypatch) -> None:
    log.info("source=hybrid with Tapetide stubbed: falls back to NSE and records why")
    settings = load_settings("config/settings.yaml")
    from src.ingestion import universe_builder as ub

    sample_record = ub.RawEquityRecord(
        ticker="MID150",
        isin="INE001A01010",
        company_name="Mid 150 Ltd",
        series="EQ",
        sector="Capital Goods",
        industry="Capital Goods",
        mcap_rank=150,
        listing_date=date(2015, 1, 1),
        median_60d_traded_val_cr=20.0,
        trading_days_observed=60,
    )
    monkeypatch.setattr(
        ub,
        "_fetch_nse_records",
        lambda *args, **kwargs: ([sample_record], "NSE_FULL_MCAP"),
    )
    result = build_universe(
        quarter_id="FY27_Q3",
        settings=settings,
        source="hybrid",
        as_of_date=date(2026, 12, 21),
        db_path=tmp_path / "hybrid.duckdb",
        tapetide_client=StubTapetideClient(fixture_dir=tmp_path / "empty_fixtures"),
    )
    log.info("  provider notes: %s", result.provider_notes)
    log.info("  validation warnings: %s", result.validation_warnings)
    check("mcap basis", result.mcap_basis, "NSE_FULL_MCAP")
    check("survivors", [r.ticker for r in result.survivors], ["MID150"])
    check(
        "TAPETIDE_STUB_FALLBACK note",
        any("TAPETIDE_STUB_FALLBACK" in note for note in result.provider_notes),
        True,
    )
    check(
        "TAPETIDE_NOT_ACTIVE warning",
        any("TAPETIDE_NOT_ACTIVE" in w for w in result.validation_warnings),
        True,
    )


def test_company_profile_reads_real_company_block() -> None:
    log.info("Real get_company_profile answer nests metadata under data.company")
    payload = _load_real("profile_CAPLIPOINT.json")

    meta = parse_company_profile_response(payload, "CAPLIPOINT")

    log.info("  parsed: %s", meta)
    check("isin", meta.isin, "INE475E01026")
    check("name", meta.name, "Caplin Point Laboratories Ltd")
    check("sector", meta.sector, "Healthcare")
    check("industry", meta.industry, "Pharmaceuticals & Biotechnology")
    check("basic_industry", meta.basic_industry, "Pharmaceuticals")
    check("bse_code", meta.bse_code, "524742")
    check("listing_date", meta.listing_date, date(1994, 11, 16))


def test_price_history_parses_real_rows_layout() -> None:
    log.info("Real get_price_history answer with layout=rows (pipe-delimited bars)")
    payload = _load_real("prices_rows_CAPLIPOINT.json")

    bars = parse_price_history_response(payload)

    log.info("  first=%s last=%s", bars[0], bars[-1])
    check("bars parsed", len(bars), 70)
    check("first date", bars[0].trade_date, date(2026, 9, 8))
    check("last date", bars[-1].trade_date, date(2026, 12, 18))
    check("last close", bars[-1].close, 2042.2)
    check("last raw_close", bars[-1].raw_close, 2042.2)
    check("last volume", bars[-1].volume, 70990)
    check("last delivery_pct", bars[-1].delivery_pct, 57.18)
    check("last delivered_qty", bars[-1].delivered_qty, 40592)


def test_price_history_rows_layout_empty_cell_is_null() -> None:
    log.info("An empty cell in a rows-layout bar means 'not available', not zero")
    payload = {
        "data": ["2026-12-18|10|11|9|10.5||1000||"],
        "meta": {
            "layout": "rows",
            "columns": "date|open|high|low|close|raw_close|volume|delivery_pct|delivered_qty",
        },
    }

    bars = parse_price_history_response(payload)

    check("bars parsed", len(bars), 1)
    check("raw_close", bars[0].raw_close, None)
    check("delivery_pct", bars[0].delivery_pct, None)
    check("delivered_qty", bars[0].delivered_qty, None)
    check("close", bars[0].close, 10.5)


def test_screen_rank_offset_counts_dropped_bse_rows() -> None:
    log.info("Rank is the row's position on the page, so dropping BSE-only rows leaves no shift")
    payload = {
        "results": [
            {"symbol": "AAA", "columns": {"rs.cr._mar_cap": 300}},
            {"symbol": "523222", "columns": {"rs.cr._mar_cap": 290}},
            {"symbol": "BBB", "columns": {"rs.cr._mar_cap": 280}},
        ]
    }

    rows, _ = parse_screen_stocks_response(payload, nse_only=True, rank_offset=25)

    check("ranks", [(r.symbol, r.mcap_rank) for r in rows], [("AAA", 26), ("BBB", 28)])


def _screen_page(page: int, limit: int, numeric_at: int | None = None) -> dict:
    offset = (page - 1) * limit
    results = []
    for pos in range(1, limit + 1):
        rank = offset + pos
        symbol = f"{900000 + rank}" if pos == numeric_at else f"S{rank:03d}"
        results.append({"symbol": symbol, "columns": {"rs.cr._mar_cap": 10_000 - rank}})
    return {"total_results": 5000, "page": page, "results": results}


def test_mcp_screen_uses_25_row_pages_and_stable_ranks(tmp_path: Path) -> None:
    log.info("screen_by_mcap asks for 25-row pages; ranks match Tapetide positions across pages")
    server = _FakeTapetideServer(
        {
            "screen_stocks": lambda a: _screen_page(
                a["page"], a["limit"], numeric_at=3 if a["page"] == 2 else None
            )
        }
    )
    mcp = _mcp_client(tmp_path, server)

    rows = mcp.screen_by_mcap(20, 55)

    limits = sorted({args["limit"] for _, args in server.tool_calls})
    pages = [args["page"] for _, args in server.tool_calls]
    log.info("  pages=%s limits=%s rows=%d", pages, limits, len(rows))
    check("page size requested", limits, [25])
    check("pages requested", pages, [1, 2, 3])
    by_symbol = {r.symbol: r.mcap_rank for r in rows}
    check("rank of S020", by_symbol["S020"], 20)
    check("rank of S029 (after a dropped BSE row)", by_symbol["S029"], 29)
    check("rank of S055", by_symbol["S055"], 55)
    check("BSE-only rank 28 dropped", 28 in by_symbol.values(), False)
    check("row count (36 in band minus 1 BSE-only)", len(rows), 35)


def test_mcp_screen_raises_on_truncated_page(tmp_path: Path) -> None:
    log.info("A page Tapetide cut to fit its size limit must not be used silently")
    truncated = _load_real("screen_truncated_page.json")
    server = _FakeTapetideServer({"screen_stocks": lambda a: truncated})
    mcp = _mcp_client(tmp_path, server)

    with pytest.raises(TapetideError, match="truncated") as exc_info:
        mcp.screen_by_mcap(1, 25)

    log.info("  [OK  ] raised: %s", exc_info.value)


def test_mcp_metadata_uses_company_profile(tmp_path: Path) -> None:
    log.info("MCP metadata comes from get_company_profile, so ISIN/listing/basic_industry arrive")
    server = _FakeTapetideServer(
        {"get_company_profile": lambda a: _load_real("profile_CAPLIPOINT.json")}
    )
    mcp = _mcp_client(tmp_path, server)

    meta = mcp.get_stock_metadata("CAPLIPOINT")

    check("tool calls", server.tool_calls, [("get_company_profile", {"symbol": "CAPLIPOINT"})])
    check("isin", meta.isin if meta else None, "INE475E01026")
    check("basic_industry", meta.basic_industry if meta else None, "Pharmaceuticals")


def test_mcp_price_history_sends_end_date_and_rows_layout(tmp_path: Path) -> None:
    log.info("get_price_history passes end_date (no lookahead) and asks for the rows layout")
    server = _FakeTapetideServer(
        {"get_price_history": lambda a: _load_real("prices_rows_CAPLIPOINT.json")}
    )
    mcp = _mcp_client(tmp_path, server)

    bars = mcp.get_price_history("CAPLIPOINT", days=120, end_date=date(2026, 12, 18))

    check(
        "tool call",
        server.tool_calls,
        [
            (
                "get_price_history",
                {
                    "symbol": "CAPLIPOINT",
                    "days": 120,
                    "interval": "daily",
                    "layout": "rows",
                    "end_date": "2026-12-18",
                },
            )
        ],
    )
    check("bars parsed", len(bars), 70)


def test_mcp_cache_is_read_back_unless_forced(tmp_path: Path) -> None:
    log.info("A cached answer for the same request is reused; force_refresh or new args re-fetch")
    server = _FakeTapetideServer(
        {"get_price_history": lambda a: _load_real("prices_rows_CAPLIPOINT.json")}
    )
    mcp = _mcp_client(tmp_path, server)
    as_of = date(2026, 12, 18)

    first = mcp.get_price_history("CAPLIPOINT", end_date=as_of)
    second = mcp.get_price_history("CAPLIPOINT", end_date=as_of)
    check("calls after repeat request", len(server.tool_calls), 1)
    check("cached bars equal live bars", second, first)

    mcp.get_price_history("CAPLIPOINT", end_date=date(2026, 12, 17))
    check("calls after new end_date", len(server.tool_calls), 2)

    forced = _mcp_client(tmp_path, server, force_refresh=True)
    forced.get_price_history("CAPLIPOINT", end_date=date(2026, 12, 17))
    check("calls after force_refresh", len(server.tool_calls), 3)


def test_stub_price_history_respects_end_date(tmp_path: Path) -> None:
    log.info("Stub fixtures are cut at end_date too, so --as-of runs see no later bars")
    (tmp_path / "prices").mkdir()
    payload = _build_daily_bars(date(2026, 12, 1), count=10)
    (tmp_path / "prices" / "AAA.json").write_text(json.dumps(payload), encoding="utf-8")
    stub = StubTapetideClient(fixture_dir=tmp_path)

    bars = stub.get_price_history("AAA", end_date=date(2026, 12, 5))

    check("last bar date", bars[-1].trade_date, date(2026, 12, 5))
    check("bars kept", len(bars), 5)


def test_build_universe_tapetide_uses_basic_industry_and_as_of(tmp_path: Path) -> None:
    log.info("Builder keeps Tapetide basic_industry and only uses bars up to --as-of")
    settings = load_settings("config/settings.yaml")
    fixture_dir = tmp_path / "tapetide"
    (fixture_dir / "metadata").mkdir(parents=True)
    (fixture_dir / "prices").mkdir(parents=True)
    (fixture_dir / "screen_stocks.json").write_text(
        json.dumps(
            {
                "results": [
                    {
                        "symbol": "DEPOCO",
                        "name": "Depo Co Ltd",
                        "mcap_rank": 200,
                        "columns": {"rs.cr._mar_cap": 20000},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (fixture_dir / "metadata" / "DEPOCO.json").write_text(
        json.dumps(
            {
                "data": {
                    "company": {
                        "symbol": "DEPOCO",
                        "isin": "INE000D01010",
                        "name": "Depo Co Ltd",
                        "sector": "Financial Services",
                        "macro_sector": "Financial Services",
                        "industry": "Other Financial Services",
                        "basic_industry": "Depositories, Clearing Houses and Other Intermediaries",
                        "listing_date": "2010-01-04",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    as_of = date(2026, 11, 30)
    quiet = _build_daily_bars(date(2026, 9, 1), count=91, price=100.0, volume=10_000)
    # Bars after as_of trade 1000x more; using them would lift liquidity above the gate.
    loud = _build_daily_bars(date(2026, 12, 1), count=60, price=100.0, volume=10_000_000)
    payload = {"data": quiet["data"] + loud["data"]}
    (fixture_dir / "prices" / "DEPOCO.json").write_text(json.dumps(payload), encoding="utf-8")
    local_dir = tmp_path / "nse_local"
    local_dir.mkdir()
    (local_dir / "EQUITY_L.csv").write_text(
        "SYMBOL,NAME OF COMPANY,SERIES,DATE OF LISTING,PAID UP VALUE,MARKET LOT,ISIN NUMBER\n"
        "DEPOCO,Depo Co Ltd,EQ,04-JAN-2010,10,1,INE000D01010\n",
        encoding="utf-8",
    )
    (local_dir / "asm.csv").write_text("symbol,stage\n", encoding="utf-8")
    (local_dir / "gsm.csv").write_text("symbol,stage\n", encoding="utf-8")

    result = build_universe(
        quarter_id="FY27_Q3",
        settings=settings,
        source="tapetide",
        as_of_date=as_of,
        local_dir=local_dir,
        db_path=tmp_path / "test.duckdb",
        tapetide_client=StubTapetideClient(fixture_dir=fixture_dir),
    )

    log_gate_result(result.survivors, result.exclusions, result.total_candidates_in_band)
    log.info("  provider notes: %s", result.provider_notes)
    check("survivors", [r.ticker for r in result.survivors], [])
    check("excluded tickers", [e.ticker for e in result.exclusions], ["DEPOCO"])
    reasons = result.exclusions[0].exclusion_reasons
    check("excluded for liquidity", any("LIQUIDITY" in r for r in reasons), True)
    check("median traded value (Rs 0.1 Cr)", result.exclusions[0].median_60d_traded_val_cr, 0.1)
    check(
        "mcap not as-of note",
        any("TAPETIDE_MCAP_NOT_ASOF" in n for n in result.provider_notes),
        True,
    )


def test_tapetide_basic_industry_drives_bfsi_exclusion(tmp_path: Path) -> None:
    log.info("A depository not on the ticker list is kept out of BFSI by its basic_industry")
    settings = load_settings("config/settings.yaml")
    fixture_dir = tmp_path / "tapetide"
    (fixture_dir / "metadata").mkdir(parents=True)
    (fixture_dir / "prices").mkdir(parents=True)
    (fixture_dir / "screen_stocks.json").write_text(
        json.dumps(
            {"results": [{"symbol": "DEPOCO", "mcap_rank": 200, "columns": {"rs.cr._mar_cap": 1}}]}
        ),
        encoding="utf-8",
    )
    (fixture_dir / "metadata" / "DEPOCO.json").write_text(
        json.dumps(
            {
                "data": {
                    "company": {
                        "symbol": "DEPOCO",
                        "isin": "INE000D01010",
                        "name": "Depo Co Ltd",
                        "sector": "Financial Services",
                        "industry": "Other Financial Services",
                        "basic_industry": "Depositories, Clearing Houses and Other Intermediaries",
                        "listing_date": "2010-01-04",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    bars = _build_daily_bars(date(2026, 9, 1), count=91, price=500.0, volume=200_000)
    (fixture_dir / "prices" / "DEPOCO.json").write_text(json.dumps(bars), encoding="utf-8")
    local_dir = tmp_path / "nse_local"
    local_dir.mkdir()
    (local_dir / "EQUITY_L.csv").write_text(
        "SYMBOL,NAME OF COMPANY,SERIES,DATE OF LISTING,PAID UP VALUE,MARKET LOT,ISIN NUMBER\n"
        "DEPOCO,Depo Co Ltd,EQ,04-JAN-2010,10,1,INE000D01010\n",
        encoding="utf-8",
    )
    (local_dir / "asm.csv").write_text("symbol,stage\n", encoding="utf-8")
    (local_dir / "gsm.csv").write_text("symbol,stage\n", encoding="utf-8")

    result = build_universe(
        quarter_id="FY27_Q3",
        settings=settings,
        source="tapetide",
        as_of_date=date(2026, 11, 30),
        local_dir=local_dir,
        db_path=tmp_path / "test.duckdb",
        tapetide_client=StubTapetideClient(fixture_dir=fixture_dir),
    )

    log_gate_result(result.survivors, result.exclusions, result.total_candidates_in_band)
    check("survivors", [r.ticker for r in result.survivors], ["DEPOCO"])
    check("DEPOCO sector", result.survivors[0].sector, "Financial Services")
    check("DEPOCO is not BFSI", result.survivors[0].is_bfsi, False)
