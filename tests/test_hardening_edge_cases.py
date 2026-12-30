from __future__ import annotations

import contextlib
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


def test_xbrl_skips_h1_9m_durations_and_shp_preserves_promoter_totals() -> None:
    from src.ingestion.corp_actions import parse_auditor_flags_from_announcements

    xbrl = """<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
        <xbrli:context id="Q3_3M">
            <xbrli:period>
                <xbrli:startDate>2025-10-01</xbrli:startDate>
                <xbrli:endDate>2025-12-31</xbrli:endDate>
            </xbrli:period>
        </xbrli:context>
        <xbrli:context id="H1_6M">
            <xbrli:period>
                <xbrli:startDate>2025-04-01</xbrli:startDate>
                <xbrli:endDate>2025-09-30</xbrli:endDate>
            </xbrli:period>
        </xbrli:context>
        <xbrli:context id="M9_9M">
            <xbrli:period>
                <xbrli:startDate>2025-04-01</xbrli:startDate>
                <xbrli:endDate>2025-12-31</xbrli:endDate>
            </xbrli:period>
        </xbrli:context>
        <xbrli:context id="FY25">
            <xbrli:period>
                <xbrli:startDate>2024-04-01</xbrli:startDate>
                <xbrli:endDate>2025-03-31</xbrli:endDate>
            </xbrli:period>
        </xbrli:context>
        <in-bse-fin:RevenueFromOperations contextRef="Q3_3M">300</in-bse-fin:RevenueFromOperations>
        <in-bse-fin:RevenueFromOperations contextRef="H1_6M">580</in-bse-fin:RevenueFromOperations>
        <in-bse-fin:RevenueFromOperations contextRef="M9_9M">880</in-bse-fin:RevenueFromOperations>
        <in-bse-fin:RevenueFromOperations contextRef="FY25">1200</in-bse-fin:RevenueFromOperations>
    </xbrli:xbrl>
    """
    annual, quarterly, _, _ = parse_financial_xbrl_periods(xbrl, ticker="CUMCO")
    assert [p.revenue for p in annual] == [1200.0]
    assert [p.revenue for p in quarterly] == [300.0]

    shp_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:xbrldi="http://xbrl.org/2006/xbrldi">
        <xbrli:context id="PromoterTotal">
            <xbrli:scenario>
                <xbrldi:explicitMember>PromoterAndPromoterGroupMember</xbrldi:explicitMember>
            </xbrli:scenario>
        </xbrli:context>
        <xbrli:context id="ForeignPromoters">
            <xbrli:scenario>
                <xbrldi:explicitMember>ForeignPromotersMember</xbrldi:explicitMember>
            </xbrli:scenario>
        </xbrli:context>
        <NumberOfEquityShares>10000000</NumberOfEquityShares>
        <PromoterHoldingPct contextRef="PromoterTotal">62.5</PromoterHoldingPct>
        <PromoterPledgePct contextRef="PromoterTotal">28.0</PromoterPledgePct>
        <PromoterHoldingPct contextRef="ForeignPromoters">0.0</PromoterHoldingPct>
        <PromoterPledgePct contextRef="ForeignPromoters">0.0</PromoterPledgePct>
    </xbrli:xbrl>
    """
    shp = parse_shareholding_xbrl_xml(shp_xml, ticker="SHPCO")
    assert shp.promoter_holding_pct == 62.5
    assert shp.promoter_pledge_pct == 28.0
    assert shp.is_zero_promoter is False

    _, has_ndu_release = parse_auditor_flags_from_announcements(
        [{"date": "2026-10-01", "desc": "Release of Non-Disposal Undertaking (NDU) by promoter"}],
        as_of_date=date(2026, 12, 30),
    )
    assert has_ndu_release is False


def test_pr_name_preference_insurance_split_and_doc_classifier(tmp_path: Path) -> None:
    from src.config import load_settings
    from src.ingestion.doc_fetcher import classify_document_type
    from src.ingestion.universe_builder import _merge_raw_records, apply_universe_gates

    settings = load_settings("config/settings.yaml")
    mcap_rows = [
        {"ticker": "GICRE", "company_name": "GENERAL INS CORP OF INDIA", "mcap_rank": 194},
        {"ticker": "NIACL", "company_name": "THE NEW INDIA ASSU CO LTD", "mcap_rank": 346},
        {"ticker": "STARHEALTH", "company_name": "STAR HEALTH & AL INS CO L", "mcap_rank": 249},
        {"ticker": "PNBHOUSING", "company_name": "PNB HOUSING FIN LTD.", "mcap_rank": 300},
    ]
    eq_master = {
        "GICRE": {
            "company_name": "General Insurance Corporation of India",
            "series": "EQ",
            "listing_date": "25-OCT-2017",
            "isin": "INE481Y01014",
        },
        "NIACL": {
            "company_name": "The New India Assurance Company Limited",
            "series": "EQ",
            "listing_date": "13-NOV-2017",
            "isin": "INE470Y01017",
        },
        "STARHEALTH": {
            "company_name": "Star Health and Allied Insurance Company Limited",
            "series": "EQ",
            "listing_date": "10-DEC-2021",
            "isin": "INE575P01011",
        },
        "PNBHOUSING": {
            "company_name": "PNB Housing Finance Limited",
            "series": "EQ",
            "listing_date": "07-NOV-2016",
            "isin": "INE572E01012",
        },
    }
    nifty = {t: {"industry": "Financial Services"} for t in eq_master}
    liq = dict.fromkeys(eq_master, (25.0, 60))
    raw = _merge_raw_records(mcap_rows, eq_master, nifty, liq, {}, {})
    survivors, _, _ = apply_universe_gates(raw, settings.universe, "FY27_Q3", date(2026, 12, 30))
    by_t = {s.ticker: s for s in survivors}
    assert by_t["GICRE"].value_chain_theme == "INSURANCE"
    assert by_t["NIACL"].value_chain_theme == "INSURANCE"
    assert by_t["STARHEALTH"].value_chain_theme == "INSURANCE"
    assert by_t["PNBHOUSING"].value_chain_theme == "LENDING_NBFC_HFC"
    assert by_t["GICRE"].company_name == "General Insurance Corporation of India"

    assert classify_document_type("Intimation of Q2 FY27 Earnings Call Schedule") is None
    assert classify_document_type("Audio Recording of Conference Call for Q2 FY27") is None
    assert classify_document_type("Q2 FY27 Earnings Call Presentation") == "investor_ppt"
    assert classify_document_type("Q2 FY27 Earnings Call Transcript") == "concall"

    seen_calls: list[str] = []

    def ann_handler(request: httpx.Request) -> httpx.Response:
        seen_calls.append(str(request.url))
        return httpx.Response(200, json=[{"an_dt": "2026-12-10", "desc": "Test"}])

    ef = ExchangeFilingsClient(
        rate_limit_seconds=0.0,
        client=httpx.Client(transport=httpx.MockTransport(ann_handler)),
    )
    try:
        ef.fetch_announcements("WINCO", date(2026, 11, 30), date(2026, 12, 30), tmp_path)
        ef.fetch_announcements("WINCO", date(2023, 12, 30), date(2026, 12, 30), tmp_path)
        assert len(seen_calls) == 2
    finally:
        ef.close()


def test_live_company_name_anonymization_partial_ticker_db_and_hysteresis_idempotency(
    tmp_path: Path,
) -> None:
    import sys
    import types

    from run_quarterly import _load_portfolio_file
    from src.db import (
        load_qualitative_dossiers,
        save_portfolio_alerts,
        save_universe_result,
    )
    from src.ingestion.universe_builder import UniverseBuildResult, UniverseSnapshotRow
    from src.portfolio.alerts import CorporateAlert
    from src.qualitative.llm_runner import MLXLocalLLMBackend
    from src.qualitative.pipeline import build_qualitative_dossiers

    db_path = tmp_path / "live_bugs.duckdb"
    conn = get_connection(db_path)
    try:
        save_universe_result(
            conn,
            UniverseBuildResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 30),
                source="local",
                mcap_basis="LOCAL",
                total_candidates_in_band=2,
                survivors=[
                    UniverseSnapshotRow(
                        quarter_id="FY27_Q3",
                        ticker="ASTRAL",
                        isin="INE006I01046",
                        company_name="Astral Poly Technik Limited",
                        mcap_rank=180,
                        sector="Capital Goods",
                        value_chain_theme="BUILDING_MATERIALS_REALTY",
                        is_bfsi=False,
                    ),
                    UniverseSnapshotRow(
                        quarter_id="FY27_Q3",
                        ticker="COFORGE",
                        isin="INE591G01017",
                        company_name="Coforge Limited",
                        mcap_rank=190,
                        sector="IT",
                        value_chain_theme="IT_SERVICES",
                        is_bfsi=False,
                    ),
                ],
                exclusions=[],
            ),
        )
        save_quant_result(
            conn,
            QuantBuildResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 30),
                source="local",
                evaluated_count=2,
                metrics=[
                    QuantMetricRow(
                        quarter_id="FY27_Q3",
                        ticker="ASTRAL",
                        is_bfsi=False,
                        is_demerger_queue=False,
                        in_portfolio=False,
                        sector="Capital Goods",
                        value_chain_theme="BUILDING_MATERIALS_REALTY",
                        basis="CONSOLIDATED",
                        quant_rank=1,
                        selected_for_shortlist=True,
                    ),
                    QuantMetricRow(
                        quarter_id="FY27_Q3",
                        ticker="COFORGE",
                        is_bfsi=False,
                        is_demerger_queue=False,
                        in_portfolio=False,
                        sector="IT",
                        value_chain_theme="IT_SERVICES",
                        basis="CONSOLIDATED",
                        quant_rank=2,
                        selected_for_shortlist=True,
                    ),
                ],
            ),
        )
    finally:
        conn.close()

    docs_root = tmp_path / "docs"
    for sym, body in (
        ("ASTRAL", "Astral Poly Technik Limited reported strong pipe volumes in FY26."),
        ("COFORGE", "Coforge Limited reported strong order intake in FY26."),
    ):
        d = docs_root / sym
        d.mkdir(parents=True)
        (d / "FY26_annual_report.txt").write_text(body, encoding="utf-8")
        (d / "Q2_FY27_concall_transcript.txt").write_text(
            f"Q&A\nManagement: {body} Gross margins remained steady with clean governance.",
            encoding="utf-8",
        )

    settings = PipelineSettings()
    full_prep = build_qualitative_dossiers(
        quarter_id="FY27_Q3",
        settings=settings,
        source="local",
        as_of_date=date(2026, 12, 30),
        local_dir=docs_root,
        db_path=db_path,
        persist=True,
    )
    astral_d = next(d for d in full_prep.dossiers if d.ticker == "ASTRAL")
    assert "Astral Poly Technik Limited" not in astral_d.dossier_markdown
    assert astral_d.leak_count == 0

    subset_prep = build_qualitative_dossiers(
        quarter_id="FY27_Q3",
        settings=settings,
        source="local",
        as_of_date=date(2026, 12, 30),
        local_dir=docs_root,
        db_path=db_path,
        tickers=["ASTRAL"],
        persist=True,
    )
    assert subset_prep.dossiers[0].anon_id == astral_d.anon_id
    conn = get_connection(db_path)
    try:
        persisted_d = load_qualitative_dossiers(conn, "FY27_Q3")
        assert {r["ticker"] for r in persisted_d} == {"ASTRAL", "COFORGE"}
        assert len({r["anon_id"] for r in persisted_d}) == 2
    finally:
        conn.close()

    class _CrashOnSecondBackend(HeuristicDryRunBackend):
        def __init__(self) -> None:
            super().__init__()
            self.seen = 0

        def prepare_prefix_cache(self, prefix_text: str) -> dict[str, Any]:
            self.seen += 1
            if self.seen == 2:
                raise KeyboardInterrupt("simulated mid-run interrupt")
            return super().prepare_prefix_cache(prefix_text)

    with contextlib.suppress(KeyboardInterrupt):
        run_qualitative_evaluation(
            quarter_id="FY27_Q3",
            settings=settings,
            as_of_date=date(2026, 12, 30),
            db_path=db_path,
            backend=_CrashOnSecondBackend(),
            persist=True,
        )
    conn = get_connection(db_path)
    try:
        checkpointed = load_llm_evaluations(conn, "FY27_Q3")
        assert len(checkpointed) == 1
        assert checkpointed[0]["pass1_score"] is not None
    finally:
        conn.close()

    class _PairwiseFailBackend(HeuristicDryRunBackend):
        def generate(self, prompt: str, **kwargs: Any) -> tuple[str, dict[str, Any]]:
            if "candidate a" in prompt.lower() and "candidate b" in prompt.lower():
                raise RuntimeError("transient pairwise failure")
            return super().generate(prompt, **kwargs)

    eval_res = run_qualitative_evaluation(
        quarter_id="FY27_Q3",
        settings=settings,
        as_of_date=date(2026, 12, 30),
        db_path=db_path,
        backend=_PairwiseFailBackend(),
        persist=True,
        resume=True,
    )
    assert eval_res.evaluated_count == 2
    assert eval_res.tournament is not None
    assert eval_res.tournament.total_matches == 1
    assert eval_res.tournament.matches[0].rationale.startswith("MATCH_ERROR:")

    pos_json = tmp_path / "positions.json"
    pos_json.write_text(
        json.dumps(
            [
                {
                    "ticker": "HOLD_SLIP",
                    "entry_date": "2024-01-01",
                    "sector": "IT",
                    "value_chain_theme": "IT_SERVICES",
                    "cost_basis_cr": 1.0,
                    "current_value_cr": 1.1,
                    "unrealized_gain_cr": 0.1,
                    "consecutive_low_rank_quarters": 0,
                }
            ]
        ),
        encoding="utf-8",
    )
    assert _load_portfolio_file(pos_json) == {"HOLD_SLIP"}

    hdb = tmp_path / "hyst_idem.duckdb"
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
                        ticker="HOLD_SLIP",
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
        save_portfolio_alerts(
            conn,
            [
                CorporateAlert(
                    alert_id="stale_old_alert",
                    ticker="HOLD_SLIP",
                    event_date=date(2025, 1, 10),
                    alert_type="SEBI_ORDER",
                    severity="CRITICAL",
                    headline="Old resolved SEBI order from prior year",
                )
            ],
        )
    finally:
        conn.close()

    r1 = run_portfolio_hysteresis_review(
        quarter_id="FY27_Q3",
        settings=settings,
        as_of_date=date(2026, 12, 30),
        db_path=hdb,
        positions_file=pos_json,
        persist=True,
    )
    assert r1.decisions[0].action == "HOLD_HYSTERESIS_WARNING_1Q"
    assert r1.decisions[0].consecutive_low_rank_quarters == 1

    r2 = run_portfolio_hysteresis_review(
        quarter_id="FY27_Q3",
        settings=settings,
        as_of_date=date(2026, 12, 30),
        db_path=hdb,
        persist=True,
    )
    assert r2.decisions[0].action == "HOLD_HYSTERESIS_WARNING_1Q"
    assert r2.decisions[0].consecutive_low_rank_quarters == 1

    captured_prompts: list[Any] = []
    encode_calls: list[tuple[str, bool]] = []

    class _ChatTokenizer:
        def apply_chat_template(
            self,
            messages: list[dict[str, str]],
            *,
            tokenize: bool = False,
            add_generation_prompt: bool = True,
        ) -> str:
            return f"<BOS><USER>{messages[-1]['content']}</USER><ASSISTANT>"

        def encode(self, text: str, *, add_special_tokens: bool = True) -> list[int]:
            encode_calls.append((text, add_special_tokens))
            return [ord(c) for c in text[:8]]

    class _DummyCache:
        def __init__(self) -> None:
            self.state = [[1, 2]]

    class _DummyModel:
        def __call__(self, chunk: Any, cache: Any = None) -> None:
            return None

    class _DummyArr:
        def __init__(self, rows: Any) -> None:
            self.rows = rows
            self.shape = (1, len(rows[0]))

        def __getitem__(self, key: Any) -> Any:
            return self.rows[0][key[1]]

    fake_mx = types.ModuleType("mlx.core")
    fake_mx.array = lambda rows: _DummyArr(rows)
    fake_mx.eval = lambda items: None
    fake_mlx = types.ModuleType("mlx")
    fake_mlx.core = fake_mx
    fake_cache_mod = types.ModuleType("mlx_lm.models.cache")
    fake_cache_mod.make_prompt_cache = lambda model: [_DummyCache()]
    fake_mlx_lm = types.ModuleType("mlx_lm")
    fake_mlx_lm.load = lambda model_id: (_DummyModel(), _ChatTokenizer())

    def _cap_gen(
        model: Any,
        tokenizer: Any,
        prompt: Any = "",
        max_tokens: int = 128,
        temp: float = 0.0,
        prompt_cache: Any = None,
    ) -> str:
        captured_prompts.append(prompt)
        return "{}"

    fake_mlx_lm.generate = _cap_gen

    orig = {
        k: sys.modules.get(k)
        for k in ("mlx", "mlx.core", "mlx_lm", "mlx_lm.models", "mlx_lm.models.cache")
    }
    try:
        sys.modules["mlx"] = fake_mlx
        sys.modules["mlx.core"] = fake_mx
        sys.modules["mlx_lm"] = fake_mlx_lm
        sys.modules["mlx_lm.models"] = types.ModuleType("mlx_lm.models")
        sys.modules["mlx_lm.models.cache"] = fake_cache_mod

        mlx_b = MLXLocalLLMBackend("test-model")
        pc = mlx_b.prepare_prefix_cache("DOSSIER_BODY")
        assert pc["uses_chat_template"] is True
        assert pc["chat_tail"] == "</USER><ASSISTANT>"
        assert encode_calls[0] == ("<BOS><USER>DOSSIER_BODY\n\n", False)
        mlx_b.generate("PASS_1_PROMPT", prefix_cache=pc)
        assert encode_calls[1] == ("PASS_1_PROMPT</USER><ASSISTANT>", False)
        assert isinstance(captured_prompts[0], list)
    finally:
        for k, v in orig.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
