from __future__ import annotations

import io
import json
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from src.config import PipelineSettings, PortfolioConfig, TapetideConfig
from src.db import (
    get_connection,
    load_llm_evaluations,
    save_portfolio_positions,
    save_qualitative_result,
    save_quant_result,
)
from src.ingestion.corp_actions import (
    load_corp_actions_for_universe,
    parse_shareholding_xbrl_xml,
)
from src.ingestion.exchange_filings import ExchangeFilingsClient
from src.ingestion.fundamentals import (
    load_fundamentals_for_universe,
    load_fundamentals_from_local,
    parse_financial_xbrl_periods,
)
from src.ingestion.nse_client import NSEClient
from src.ingestion.tapetide_client import StubTapetideClient, TapetideRESTClient
from src.ingestion.universe_builder import build_universe
from src.portfolio.hysteresis import (
    PortfolioPosition,
    evaluate_portfolio_hysteresis,
    run_portfolio_hysteresis_review,
)
from src.qualitative.doc_extractor import extract_annual_report_sections
from src.qualitative.eval_pipeline import run_qualitative_evaluation
from src.qualitative.llm_runner import HeuristicDryRunBackend
from src.qualitative.pipeline import QualitativeDossierRecord, QualitativePrepResult
from src.quant.pipeline import QuantBuildResult
from src.quant.ranker import QuantMetricRow


def test_tapetide_retry_url_encoding_cache_and_bse_rank_pagination(tmp_path: Path) -> None:
    call_counts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        raw_path = request.url.raw_path.decode("ascii")
        call_counts[raw_path] = call_counts.get(raw_path, 0) + 1
        if raw_path.startswith("/v1/screener"):
            page = int(request.url.params.get("page", "1"))
            if page == 1:
                return httpx.Response(
                    200,
                    json={
                        "total_results": 6,
                        "results": [
                            {
                                "symbol": "500112",
                                "name": "BSE1",
                                "columns": {"rs.cr._mar_cap": 900},
                            },
                            {"symbol": "NSE1", "name": "NSE1", "columns": {"rs.cr._mar_cap": 800}},
                            {
                                "symbol": "500113",
                                "name": "BSE2",
                                "columns": {"rs.cr._mar_cap": 700},
                            },
                        ],
                    },
                )
            if page == 2:
                return httpx.Response(
                    200,
                    json={
                        "total_results": 6,
                        "results": [
                            {"symbol": "NSE2", "name": "NSE2", "columns": {"rs.cr._mar_cap": 600}},
                            {"symbol": "NSE3", "name": "NSE3", "columns": {"rs.cr._mar_cap": 500}},
                            {"symbol": "NSE4", "name": "NSE4", "columns": {"rs.cr._mar_cap": 400}},
                        ],
                    },
                )
            return httpx.Response(200, json={"total_results": 6, "results": []})

        if raw_path.startswith("/v1/stocks/M%26M/financials"):
            if call_counts[raw_path] == 1:
                return httpx.Response(429, text="Rate limited")
            return httpx.Response(200, json={"data": [{"section": "profit_loss", "data": {}}]})

        if raw_path == "/v1/documents/doc%3Aar%2F26":
            return httpx.Response(200, json={"content": "Encoded doc body"})

        return httpx.Response(404)

    cfg = TapetideConfig(mode="rest", fixture_dir=str(tmp_path), rate_limit_seconds=0.0)
    http = httpx.Client(base_url=cfg.rest_base_url, transport=httpx.MockTransport(handler))
    client = TapetideRESTClient(cfg, token="tok", client=http, backoff_seconds=0.0)
    try:
        rows = client.screen_by_mcap(2, 4, page_size=3)
        assert [(r.symbol, r.mcap_rank) for r in rows] == [("NSE2", 2), ("NSE3", 3), ("NSE4", 4)]

        fin1 = client.get_financials("M&M", basis="consolidated")
        assert fin1["data"][0]["section"] == "profit_loss"
        fin_key = next(k for k in call_counts if k.startswith("/v1/stocks/M%26M/financials"))
        assert call_counts[fin_key] == 2

        fin2 = client.get_financials("M&M", basis="consolidated")
        assert fin2 == fin1
        assert call_counts[fin_key] == 2

        doc = client.read_document("doc:ar/26")
        assert doc["content"] == "Encoded doc body"
    finally:
        http.close()


def test_tapetide_standalone_only_fallback_and_portfolio_out_of_band_carryover(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/stocks/SOLOCO/financials":
            if request.url.params.get("basis") == "consolidated":
                return httpx.Response(404, text="No consolidated statements")
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "section": "profit_loss",
                            "data": {
                                "Sales": {"Mar 2024": 1000, "Mar 2025": 1200},
                                "Operating Profit": {"Mar 2024": 200, "Mar 2025": 250},
                                "Net Profit": {"Mar 2024": 120, "Mar 2025": 150},
                            },
                        }
                    ]
                },
            )
        if path == "/v1/stocks/SOLOCO/prices":
            return httpx.Response(
                200,
                json={"data": [{"date": "2026-12-20", "close": 500.0, "volume": 100000}]},
            )
        return httpx.Response(404)

    cfg = TapetideConfig(mode="rest", fixture_dir=str(tmp_path / "tt"), rate_limit_seconds=0.0)
    http = httpx.Client(base_url=cfg.rest_base_url, transport=httpx.MockTransport(handler))
    rest = TapetideRESTClient(cfg, token="tok", client=http, backoff_seconds=0.0)
    try:
        comps, notes = load_fundamentals_for_universe(
            [{"ticker": "SOLOCO", "sector": "Industrials", "is_bfsi": False}],
            source="tapetide",
            as_of_date=date(2026, 12, 30),
            settings=PipelineSettings(),
            tapetide_client=rest,
        )
    finally:
        http.close()

    assert len(comps) == 1
    assert comps[0].consolidated_periods == []
    assert len(comps[0].standalone_periods) == 2
    assert any("CONSOLIDATED_MISS:SOLOCO" in n for n in notes)

    fixture_dir = tmp_path / "tapetide_univ"
    (fixture_dir / "metadata").mkdir(parents=True)
    (fixture_dir / "prices").mkdir(parents=True)
    (fixture_dir / "screen_stocks.json").write_text(
        json.dumps(
            {
                "total_results": 1,
                "results": [
                    {
                        "symbol": "INBAND",
                        "name": "In Band Co",
                        "mcap_rank": 180,
                        "columns": {"rs.cr._mar_cap": 20000, "rs._cmp": 500},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    for sym in ("INBAND", "OUTSIDE_HOLD"):
        (fixture_dir / "metadata" / f"{sym}.json").write_text(
            json.dumps(
                {
                    "data": [
                        {
                            "symbol": sym,
                            "nse_symbol": sym,
                            "sector": "Capital Goods",
                            "industry": "Electrical Equipment",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        bars = [
            {"date": f"2026-10-{d:02d}", "close": 500.0, "volume": 200000} for d in range(1, 31)
        ] + [{"date": f"2026-11-{d:02d}", "close": 500.0, "volume": 200000} for d in range(1, 31)]
        (fixture_dir / "prices" / f"{sym}.json").write_text(
            json.dumps({"data": bars}), encoding="utf-8"
        )

    local_nse = tmp_path / "nse_local"
    local_nse.mkdir()
    (local_nse / "EQUITY_L.csv").write_text(
        "SYMBOL,NAME OF COMPANY,SERIES,DATE OF LISTING,PAID UP VALUE,MARKET LOT,ISIN NUMBER\n"
        "INBAND,In Band Co,EQ,10-JUL-2017,10,1,INE001A01010\n"
        "OUTSIDE_HOLD,Outside Holding Co,EQ,10-JUL-2017,10,1,INE002A01018\n",
        encoding="utf-8",
    )
    (local_nse / "asm.csv").write_text("symbol,stage\n", encoding="utf-8")
    (local_nse / "gsm.csv").write_text("symbol,stage\n", encoding="utf-8")

    univ = build_universe(
        quarter_id="FY27_Q3",
        settings=PipelineSettings(),
        source="tapetide",
        as_of_date=date(2026, 12, 30),
        local_dir=local_nse,
        db_path=tmp_path / "u.duckdb",
        portfolio_tickers={"OUTSIDE_HOLD"},
        tapetide_client=StubTapetideClient(fixture_dir=fixture_dir),
    )
    by_t = {r.ticker: r for r in univ.survivors}
    assert "OUTSIDE_HOLD" in by_t
    assert by_t["OUTSIDE_HOLD"].in_portfolio is True


def test_nse_corrupt_zip_and_relative_exchange_urls(tmp_path: Path) -> None:
    seen_urls: list[str] = []

    def ef_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "AR%202026.pdf" in str(request.url):
            return httpx.Response(200, content=b"%PDF-1.4 valid")
        if "bad_html.pdf" in str(request.url):
            return httpx.Response(200, content=b"<!DOCTYPE html><html>Blocked</html>")
        if "corporate-share-holdings-master" in str(request.url):
            return httpx.Response(200, json=[{"xbrl": "/corporate/shp_html.xml"}])
        if "shp_html.xml" in str(request.url):
            return httpx.Response(200, text="<html>Akamai Challenge</html>")
        return httpx.Response(404)

    ef = ExchangeFilingsClient(
        rate_limit_seconds=0.0,
        client=httpx.Client(transport=httpx.MockTransport(ef_handler)),
    )
    try:
        saved = ef.download_document("/content/annual_reports/AR 2026.pdf", tmp_path / "ar.pdf")
        assert saved is not None and saved.exists()
        assert any(
            u == "https://nsearchives.nseindia.com/content/annual_reports/AR%202026.pdf"
            for u in seen_urls
        )
        blocked = ef.download_document("/content/bad_html.pdf", tmp_path / "bad.pdf")
        assert blocked is None
        assert not (tmp_path / "bad.pdf").exists()
        assert ef.fetch_shareholding_xbrl("TESTCO", tmp_path) is None
    finally:
        ef.close()

    good_zip_buf = io.BytesIO()
    with zipfile.ZipFile(good_zip_buf, "w") as zf:
        zf.writestr(
            "mcap2026.csv",
            "SYMBOL,SECURITY NAME,SERIES,CATEGORY,MARKET CAP(RS.)\n"
            "VALIDCO,Valid Ltd,EQ,Listed,10000000000\n",
        )
    good_zip_bytes = good_zip_buf.getvalue()
    call_idx = {"n": 0}

    def nse_handler(_: httpx.Request) -> httpx.Response:
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return httpx.Response(200, content=b"<html>Not a zip</html>")
        return httpx.Response(200, content=good_zip_bytes)

    nse = NSEClient(client=httpx.Client(transport=httpx.MockTransport(nse_handler)))
    try:
        rows, basis = nse.fetch_mcap_rankings(tmp_path / "nse_cache", as_of_date=date(2026, 12, 29))
        assert basis == "NSE_FULL_MCAP"
        assert rows[0]["ticker"] == "VALIDCO"
    finally:
        nse.close()


def test_bom_xml_zero_pledge_and_corrupt_local_file_isolation(tmp_path: Path) -> None:
    shp_xml = (
        "\ufeff<?xml version='1.0' encoding='UTF-8'?>"
        "<xbrli:xbrl xmlns:xbrli='http://www.xbrl.org/2003/instance'>"
        "<NumberOfEquityShares>10000000</NumberOfEquityShares>"
        "<NumberOfSharesHeldByPromoterAndPromoterGroup>5000000</NumberOfSharesHeldByPromoterAndPromoterGroup>"
        "<NumberOfSharesPledgedOrOtherwiseEncumberedByPromoter>0</NumberOfSharesPledgedOrOtherwiseEncumberedByPromoter>"
        "</xbrli:xbrl>"
    )
    info = parse_shareholding_xbrl_xml(shp_xml, ticker="CLEANCO")
    assert info.promoter_pledge_pct == 0.0

    fin_xml = (
        "\ufeff<?xml version='1.0' encoding='UTF-8'?>"
        "<xbrli:xbrl xmlns:xbrli='http://www.xbrl.org/2003/instance'>"
        "<RevenueFromOperations>1500</RevenueFromOperations>"
        "</xbrli:xbrl>"
    )
    annual, _, _, _ = parse_financial_xbrl_periods(fin_xml, ticker="CLEANCO")
    assert len(annual) == 1 and annual[0].revenue == 1500.0

    (tmp_path / "xbrl").mkdir()
    (tmp_path / "xbrl" / "BADCO_CONSOLIDATED.xml").write_text("<<<corrupt xml", encoding="utf-8")
    (tmp_path / "xbrl" / "GOODCO_CONSOLIDATED.xml").write_text(fin_xml, encoding="utf-8")
    loaded = load_fundamentals_from_local(tmp_path)
    assert "GOODCO" in loaded and "BADCO" not in loaded

    (tmp_path / "shareholding_xbrl").mkdir()
    (tmp_path / "shareholding_xbrl" / "BADCO.xml").write_text("not xml", encoding="utf-8")
    summaries, notes = load_corp_actions_for_universe(
        ["BADCO"],
        source="local",
        as_of_date=date(2026, 12, 30),
        local_dir=tmp_path,
    )
    assert "BADCO" in summaries
    assert any("LOCAL_SHP_XBRL_CORRUPT:BADCO" in n for n in notes)


def test_doc_extractor_preserves_mda_subheadings_and_skips_toc_lines() -> None:
    ar = """
Table of Contents
Management Discussion and Analysis ........ 18
Independent Auditor's Report .............. 64

Management Discussion and Analysis
## Industry Overview
Domestic demand expanded 18 percent year on year.

### Segment Performance
Branded exports grew 24 percent with strong pricing power.

Corporate Governance Report
Board meeting attendance details.
"""
    sections = extract_annual_report_sections(ar, "FY26 AR")
    mda = next(s for s in sections if s.section_name == "MD&A")
    assert "Domestic demand expanded 18 percent" in mda.text
    assert "Branded exports grew 24 percent" in mda.text
    assert "Board meeting attendance" not in mda.text
    assert "........ 18" not in mda.text


def test_llm_eval_fault_tolerance_resume_and_early_ramp_hysteresis_streak(tmp_path: Path) -> None:
    db_path = tmp_path / "resilience.duckdb"
    dossiers = [
        QualitativeDossierRecord(
            quarter_id="FY27_Q3",
            ticker="GOODCO",
            anon_id="COMPANY_01",
            disclosure_tier="FULL",
            budget_status="WITHIN_BUDGET",
            total_tokens=100,
            dossier_markdown=(
                "[DOC: Q2 FY27 Concall | SECTION: Q&A]\n"
                "COMPANY_01 maintained gross margins with strong pricing power and clean RPTs."
            ),
        ),
        QualitativeDossierRecord(
            quarter_id="FY27_Q3",
            ticker="FAILCO",
            anon_id="COMPANY_02",
            disclosure_tier="FULL",
            budget_status="WITHIN_BUDGET",
            total_tokens=100,
            dossier_markdown="TRIGGER_FAILURE_DOSSIER",
        ),
    ]
    conn = get_connection(db_path)
    try:
        save_qualitative_result(
            conn,
            QualitativePrepResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 30),
                source="local",
                evaluated_count=2,
                dossiers=dossiers,
            ),
        )
    finally:
        conn.close()

    class _PartialFailBackend(HeuristicDryRunBackend):
        def __init__(self) -> None:
            super().__init__()
            self.prepared: list[str] = []

        def prepare_prefix_cache(self, prefix_text: str) -> dict[str, Any]:
            self.prepared.append(prefix_text)
            if "TRIGGER_FAILURE_DOSSIER" in prefix_text:
                raise RuntimeError("Simulated malformed model crash")
            return super().prepare_prefix_cache(prefix_text)

    b1 = _PartialFailBackend()
    settings = PipelineSettings()
    res1 = run_qualitative_evaluation(
        quarter_id="FY27_Q3",
        settings=settings,
        as_of_date=date(2026, 12, 30),
        db_path=db_path,
        backend=b1,
        persist=True,
    )
    by_t = {e.ticker: e for e in res1.evaluations}
    assert by_t["GOODCO"].passed_pass1 is True
    assert by_t["FAILCO"].rejection_reason.startswith("LLM_EVAL_ERROR:")
    assert len(b1.prepared) == 2

    b2 = _PartialFailBackend()
    res2 = run_qualitative_evaluation(
        quarter_id="FY27_Q3",
        settings=settings,
        as_of_date=date(2026, 12, 30),
        db_path=db_path,
        backend=b2,
        persist=True,
        resume=True,
    )
    assert any("RESUMED_FROM_DB:GOODCO" in n for n in res2.notes)
    assert len(b2.prepared) == 1
    conn = get_connection(db_path)
    try:
        assert len(load_llm_evaluations(conn, "FY27_Q3")) == 2
    finally:
        conn.close()

    starter_pos = [
        PortfolioPosition(
            ticker="HOLD_CG",
            entry_date=date(2025, 1, 1),
            sector="Capital Goods",
            value_chain_theme="POWER_T_AND_D",
            cost_basis_cr=1.0,
            current_value_cr=1.2,
            unrealized_gain_cr=0.2,
            consecutive_low_rank_quarters=0,
        )
    ]
    rev = evaluate_portfolio_hysteresis(
        quarter_id="FY27_Q3",
        as_of_date=date(2026, 12, 30),
        positions=starter_pos,
        quant_rows=[
            {
                "ticker": "HOLD_CG",
                "sector": "Capital Goods",
                "value_chain_theme": "POWER_T_AND_D",
                "quant_rank": 5,
                "disqualified": False,
            },
            {
                "ticker": "NEW_HC",
                "sector": "Healthcare",
                "value_chain_theme": "CDMO_API_PHARMA",
                "quant_rank": 2,
                "disqualified": False,
            },
            {
                "ticker": "SECOND_CG",
                "sector": "Capital Goods",
                "value_chain_theme": "EMS_ELECTRONICS",
                "quant_rank": 3,
                "disqualified": False,
            },
        ],
        llm_rows=[
            {"ticker": "NEW_HC", "final_rank": 1, "is_finalist": True},
            {"ticker": "SECOND_CG", "final_rank": 2, "is_finalist": True},
        ],
        cfg=PortfolioConfig(max_sector_weight_pct=25.0),
    )
    dec_by_t = {d.ticker: d for d in rev.decisions}
    assert dec_by_t["NEW_HC"].action == "ENTER_PENDING_MANUAL_10Y_REVIEW"
    assert dec_by_t["SECOND_CG"].action == "BLOCKED_SECTOR_CAP"

    hdb = tmp_path / "hyst.duckdb"
    conn = get_connection(hdb)
    try:
        save_quant_result(
            conn,
            QuantBuildResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 30),
                source="local",
                evaluated_count=1,
                metrics=[
                    QuantMetricRow(
                        quarter_id="FY27_Q3",
                        ticker="SLIPCO",
                        is_bfsi=False,
                        is_demerger_queue=False,
                        in_portfolio=True,
                        sector="IT",
                        value_chain_theme="IT_SERVICES",
                        basis="STANDALONE",
                        quant_rank=70,
                        selected_for_shortlist=True,
                    )
                ],
            ),
        )
        save_portfolio_positions(
            conn,
            [
                PortfolioPosition(
                    ticker="SLIPCO",
                    entry_date=date(2024, 1, 1),
                    sector="IT",
                    value_chain_theme="IT_SERVICES",
                    cost_basis_cr=1.0,
                    current_value_cr=1.1,
                    unrealized_gain_cr=0.1,
                    consecutive_low_rank_quarters=1,
                )
            ],
        )
    finally:
        conn.close()

    pos_csv = tmp_path / "pos_no_streak.csv"
    pos_csv.write_text(
        "ticker,entry_date,sector,value_chain_theme,cost_basis_cr,current_value_cr\n"
        "SLIPCO,2024-01-01,IT,IT_SERVICES,1.0,1.1\n",
        encoding="utf-8",
    )
    review_with_csv = run_portfolio_hysteresis_review(
        quarter_id="FY27_Q3",
        settings=settings,
        as_of_date=date(2026, 12, 30),
        db_path=hdb,
        positions_file=pos_csv,
        persist=False,
    )
    assert review_with_csv.decisions[0].consecutive_low_rank_quarters == 2
    assert review_with_csv.decisions[0].action == "EXIT_RANK_HYSTERESIS"
