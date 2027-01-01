from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from src.config import TapetideConfig, load_settings
from src.ingestion.tapetide_client import (
    StubTapetideClient,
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
    return {"data": rows}


def test_tapetide_config_defaults_and_factory() -> None:
    settings = load_settings("config/settings.yaml")
    configured_client_types = {
        "stub": StubTapetideClient,
        "mcp": TapetideMCPClient,
        "rest": TapetideRESTClient,
    }
    assert isinstance(
        create_tapetide_client(settings.tapetide),
        configured_client_types[settings.tapetide.mode],
    )
    assert isinstance(create_tapetide_client(TapetideConfig()), StubTapetideClient)
    assert isinstance(
        create_tapetide_client(TapetideConfig(mode="mcp")),
        TapetideMCPClient,
    )
    assert isinstance(
        create_tapetide_client(TapetideConfig(mode="rest")),
        TapetideRESTClient,
    )


def test_parse_screen_stocks_response_skips_numeric_bse_codes() -> None:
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
    assert total == 2
    assert len(rows) == 1
    assert rows[0].symbol == "RATEGAIN"
    assert rows[0].mcap_cr == pytest.approx(8200.0)
    assert rows[0].cmp == pytest.approx(700.5)


def test_parse_current_tapetide_screen_response() -> None:
    payload = {
        "data": [
            {
                "symbol": "ASTRAL",
                "name": "Astral Ltd",
                "rank": 180,
                "market_cap_cr": 49000,
                "ltp": 1820,
            }
        ],
        "meta": {"total_matches": 1, "next_cursor": None},
    }

    rows, total = parse_screen_stocks_response(payload)

    assert total == 1
    assert len(rows) == 1
    assert rows[0].symbol == "ASTRAL"
    assert rows[0].mcap_rank == 180
    assert rows[0].mcap_cr == pytest.approx(49000)
    assert rows[0].cmp == pytest.approx(1820)


def test_parse_search_and_company_profile_responses() -> None:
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
    assert meta is not None
    assert meta.sector == "Information Technology"
    assert meta.industry == "IT - Software"
    assert meta.bse_code == "543417"
    assert parse_search_stocks_response(search_payload, "UNKNOWNCO") is None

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
    assert profile_meta.industry == "Private Sector Bank"
    assert profile_meta.isin == "INE949L01017"
    assert profile_meta.listing_date == date(2017, 7, 10)


def test_parse_price_history_and_liquidity_computation() -> None:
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
    assert len(bars) == 66
    median_cr, days = compute_tapetide_liquidity(bars, lookback_days=60)
    assert days == 60
    assert median_cr == pytest.approx(10.0)


def test_stub_and_rest_clients_raise_subscription_error(tmp_path: Path) -> None:
    stub = StubTapetideClient(fixture_dir=tmp_path)
    with pytest.raises(TapetideSubscriptionRequiredError):
        stub.screen_by_mcap(150, 500)
    with pytest.raises(TapetideSubscriptionRequiredError):
        stub.get_stock_metadata("RATEGAIN")
    with pytest.raises(TapetideSubscriptionRequiredError):
        stub.get_price_history("RATEGAIN")

    rest = TapetideRESTClient(TapetideConfig(mode="rest"))
    with pytest.raises(TapetideSubscriptionRequiredError):
        rest.screen_by_mcap(150, 500)
    with pytest.raises(TapetideSubscriptionRequiredError):
        rest.get_stock_metadata("RATEGAIN")
    with pytest.raises(TapetideSubscriptionRequiredError):
        rest.get_price_history("RATEGAIN")


def test_mcp_client_sse_and_auth_errors(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        calls.append(method)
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
        assert meta is not None
        assert meta.industry == "IT - Software"
        assert calls == ["initialize", "notifications/initialized", "tools/call"]
        assert (tmp_path / "metadata" / "RATEGAIN.json").exists()
    finally:
        http_client.close()

    def auth_fail_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    bad_http = httpx.Client(
        base_url=cfg.mcp_base_url, transport=httpx.MockTransport(auth_fail_handler)
    )
    bad_mcp = TapetideMCPClient(cfg, token="bad", client=bad_http)
    try:
        with pytest.raises(TapetideSubscriptionRequiredError):
            bad_mcp.get_stock_metadata("RATEGAIN")
    finally:
        bad_http.close()


def test_build_universe_with_tapetide_fixtures(tmp_path: Path) -> None:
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
    assert result.mcap_basis == "TAPETIDE_MCAP"
    by_ticker = {r.ticker: r for r in result.survivors}
    assert set(by_ticker) == {"AUBANK", "CDSL"}
    assert by_ticker["AUBANK"].is_bfsi is True
    assert by_ticker["CDSL"].is_bfsi is False


def test_build_universe_hybrid_falls_back_when_stubbed(tmp_path: Path, monkeypatch) -> None:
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
        lambda *_args, **_kwargs: ([sample_record], "NSE_FULL_MCAP"),
    )
    result = build_universe(
        quarter_id="FY27_Q3",
        settings=settings,
        source="hybrid",
        as_of_date=date(2026, 12, 21),
        db_path=tmp_path / "hybrid.duckdb",
        tapetide_client=StubTapetideClient(fixture_dir=tmp_path / "empty_fixtures"),
    )
    assert result.mcap_basis == "NSE_FULL_MCAP"
    assert [r.ticker for r in result.survivors] == ["MID150"]
    assert any("TAPETIDE_STUB_FALLBACK" in note for note in result.provider_notes)
    assert any("TAPETIDE_NOT_ACTIVE" in w for w in result.validation_warnings)


def test_rest_client_authenticated_requests_and_cache(tmp_path: Path) -> None:
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        assert request.headers.get("Authorization") == "Bearer rest-token"
        if request.url.path == "/v1/screens/fundamental":
            cursor = request.url.params.get("cursor")
            assert request.url.params.get("query") == "Market Capitalization > 0"
            assert request.url.params.get("sort") == "Market Capitalization"
            assert request.url.params.get("order") == "desc"
            assert request.url.params.get("limit") == "50"
            if cursor is None:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "symbol": "ASTRAL",
                                "name": "Astral Ltd",
                                "rank": 180,
                                "market_cap_cr": 49000,
                                "ltp": 1820,
                            }
                        ],
                        "meta": {"total_matches": 2, "next_cursor": "next-page"},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "symbol": "COFORGE",
                            "name": "Coforge Ltd",
                            "rank": 190,
                            "market_cap_cr": 30000,
                            "ltp": 6500,
                        }
                    ],
                    "meta": {"total_matches": 2, "next_cursor": None},
                },
            )
        if request.url.path == "/v1/stocks":
            assert request.url.params.get("q") == "ASTRAL"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "symbol": "ASTRAL",
                            "nse_symbol": "ASTRAL",
                            "name": "Astral Ltd",
                            "sector": "Industrials",
                            "industry": "Building Materials",
                        }
                    ]
                },
            )
        if request.url.path == "/v1/stocks/ASTRAL/price":
            assert request.url.params.get("days") == "60"
            return httpx.Response(200, json=_build_daily_bars(date(2026, 9, 1), 1))
        if request.url.path == "/v1/stocks/ASTRAL/financials":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    cfg = TapetideConfig(mode="rest", fixture_dir=str(tmp_path), rate_limit_seconds=0.0)
    http_client = httpx.Client(base_url=cfg.rest_base_url, transport=httpx.MockTransport(handler))
    rest = TapetideRESTClient(cfg, token="rest-token", client=http_client)
    try:
        rows = rest.screen_by_mcap(150, 200)
        assert len(rows) == 2
        assert rows[0].symbol == "ASTRAL"
        assert rows[1].symbol == "COFORGE"
        meta = rest.get_stock_metadata("ASTRAL")
        assert meta is not None
        assert meta.name == "Astral Ltd"
        bars = rest.get_price_history("ASTRAL", days=60)
        assert len(bars) == 1
        fin = rest.get_financials("ASTRAL", basis="consolidated")
        assert fin == {"data": []}
        assert (tmp_path / "screen_stocks.json").exists()
        assert (tmp_path / "metadata" / "ASTRAL.json").exists()
        assert (tmp_path / "prices" / "ASTRAL.json").exists()
        assert (tmp_path / "financials" / "ASTRAL_consolidated.json").exists()
        assert seen_paths.count("/v1/screens/fundamental") == 2
        assert "/v1/stocks" in seen_paths
        assert "/v1/stocks/ASTRAL/price" in seen_paths
        assert "/v1/stocks/ASTRAL/financials" in seen_paths
    finally:
        http_client.close()


def test_rest_client_rejects_plan_access_notice() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": None,
                "notice": {
                    "code": "api_access_not_in_plan",
                    "message": "REST access is not included in this plan.",
                },
            },
        )

    cfg = TapetideConfig(mode="rest", rate_limit_seconds=0.0)
    http_client = httpx.Client(base_url=cfg.rest_base_url, transport=httpx.MockTransport(handler))
    rest = TapetideRESTClient(cfg, token="rest-token", client=http_client)
    try:
        with pytest.raises(TapetideSubscriptionRequiredError, match="not included"):
            rest.screen_by_mcap(150, 500)
    finally:
        http_client.close()


def test_exchange_filings_client_fetches_and_caches(tmp_path: Path) -> None:
    from src.ingestion.exchange_filings import ExchangeFilingsClient

    def handler(request: httpx.Request) -> httpx.Response:
        if "corporates-corporateActions" in str(request.url):
            return httpx.Response(
                200,
                json=[{"exDate": "10-May-2025", "subject": "Demerger of Specialty Unit"}],
            )
        if "corporate-share-holdings-master" in str(request.url):
            return httpx.Response(
                200, json=[{"xbrl": "https://nsearchives.nseindia.com/shp/TEST.xml"}]
            )
        if "shp/TEST.xml" in str(request.url):
            return httpx.Response(200, text="<xbrli:xbrl/>")
        if "corporates-financial-results" in str(request.url):
            return httpx.Response(
                200,
                json=[
                    {
                        "consolidated": "Consolidated",
                        "period": "Quarterly",
                        "xbrl": "https://nsearchives.nseindia.com/fin/TEST_Q.xml",
                    },
                    {
                        "consolidated": "Consolidated",
                        "fromDate": "01-Apr-2023",
                        "toDate": "31-Mar-2024",
                        "xbrl": "https://nsearchives.nseindia.com/fin/TEST.xml",
                    },
                ],
            )
        if "fin/TEST.xml" in str(request.url):
            return httpx.Response(200, text="<xbrli:xbrl><Revenue/></xbrli:xbrl>")
        if "fin/TEST_Q.xml" in str(request.url):
            return httpx.Response(200, text="<xbrli:xbrl><QuarterRevenue/></xbrli:xbrl>")
        if "corporate-announcements" in str(request.url):
            return httpx.Response(200, json=[{"an_dt": "2026-01-01", "desc": "Unmodified opinion"}])
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    ef = ExchangeFilingsClient(client=http_client)
    try:
        ca = ef.fetch_corporate_actions("TEST", date(2024, 1, 1), date(2026, 12, 21), tmp_path)
        assert ca[0]["ex_date"] == "10-May-2025"
        assert ca[0]["purpose"] == "Demerger of Specialty Unit"
        assert ef.fetch_shareholding_xbrl("TEST", tmp_path) == "<xbrli:xbrl/>"
        assert ef.fetch_financial_xbrl_files("TEST", tmp_path, max_filings=1) == [
            "<xbrli:xbrl><Revenue/></xbrli:xbrl>"
        ]
        assert (
            ef.fetch_financial_xbrl_files("TEST", tmp_path, consolidated=False, max_filings=1) == []
        )
        files = ef.fetch_financial_xbrl_files(
            "TEST",
            tmp_path,
            consolidated=True,
            max_filings=2,
            force_refresh=True,
        )
        assert files == [
            "<xbrli:xbrl><Revenue/></xbrli:xbrl>",
            "<xbrli:xbrl><QuarterRevenue/></xbrli:xbrl>",
        ]
        anns = ef.fetch_announcements("TEST", date(2024, 1, 1), date(2026, 12, 21), tmp_path)
        assert len(anns) == 1
        assert (tmp_path / "corp_actions" / "TEST_20240101_20261221.json").exists()
        assert (tmp_path / "shareholding_xbrl" / "TEST.xml").exists()
        assert (tmp_path / "xbrl" / "TEST_CONSOLIDATED.xml").exists()
        assert (tmp_path / "xbrl" / "TEST_CONSOLIDATED_1.xml").exists()
        assert (tmp_path / "announcements" / "TEST_20240101_20261221.json").exists()
    finally:
        http_client.close()
