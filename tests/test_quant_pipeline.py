from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from src.config import PipelineSettings, TapetideConfig, load_settings
from src.db import get_connection, load_quant_metrics, save_universe_result
from src.ingestion.corp_actions import parse_tapetide_shareholding_and_pledge
from src.ingestion.fundamentals import (
    AnnualFinancialPeriod,
    CompanyFundamentals,
    LenderPeriodMetrics,
    parse_financial_xbrl_periods,
    parse_tapetide_financials,
    parse_tapetide_lender_metrics,
)
from src.ingestion.tapetide_client import StubTapetideClient, TapetideSubscriptionRequiredError
from src.ingestion.universe_builder import UniverseBuildResult, UniverseSnapshotRow
from src.quant.accounting_guards import evaluate_accounting_guards
from src.quant.disqualifiers import evaluate_disqualifiers
from src.quant.pipeline import run_quant_screen, score_fundamentals
from src.quant.ranker import QuantMetricRow
from src.quant.sector_caps import apply_sector_caps


def _make_clean_non_bfsi(
    ticker: str,
    sector: str,
    *,
    roce: float = 22.0,
    rev_growth: float = 1.2,
    cwip: float = 20.0,
    gross_block: float = 1000.0,
    cmp: float = 1000.0,
    in_portfolio: bool = False,
    is_demerger: bool = False,
    promoter_holding_pct: float | None = 55.0,
    promoter_pledge_pct: float | None = 0.0,
) -> CompanyFundamentals:
    return CompanyFundamentals(
        ticker=ticker,
        sector=sector,
        value_chain_theme="THEME_A",
        is_bfsi=False,
        in_portfolio=in_portfolio,
        is_demerger_queue=is_demerger,
        cmp=cmp,
        basic_shares=10_000_000.0,
        promoter_holding_pct=promoter_holding_pct,
        promoter_pledge_pct=promoter_pledge_pct,
        standalone_periods=[
            AnnualFinancialPeriod(
                period_label="FY22",
                period_end=date(2022, 3, 31),
                revenue=1000.0,
                ebitda=200.0,
                pat=120.0,
                cfo=160.0,
                capex=80.0,
                debt=50.0,
                cash=100.0,
                equity=800.0,
                gross_block=800.0,
                cwip=10.0,
                receivable_days=50.0,
                roce_pct=roce - 2.0,
                roe_pct=18.0,
                diluted_eps=12.0,
            ),
            AnnualFinancialPeriod(
                period_label="FY23",
                period_end=date(2023, 3, 31),
                revenue=1000.0 * rev_growth,
                ebitda=220.0 * rev_growth,
                pat=135.0 * rev_growth,
                cfo=185.0 * rev_growth,
                capex=95.0,
                debt=40.0,
                cash=130.0,
                equity=920.0,
                gross_block=900.0,
                cwip=15.0,
                receivable_days=50.0,
                roce_pct=roce - 1.0,
                roe_pct=19.0,
                diluted_eps=13.5 * rev_growth,
            ),
            AnnualFinancialPeriod(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                revenue=1000.0 * (rev_growth**2),
                ebitda=240.0 * (rev_growth**2),
                pat=155.0 * (rev_growth**2),
                cfo=210.0 * (rev_growth**2),
                capex=110.0,
                debt=35.0,
                cash=165.0,
                equity=1060.0,
                gross_block=gross_block,
                cwip=cwip,
                receivable_days=50.0,
                roce_pct=roce,
                roe_pct=20.0,
                diluted_eps=15.5 * (rev_growth**2),
            ),
        ],
    )


def test_zero_promoter_exempt_from_pledge_filter() -> None:
    settings = load_settings("config/settings.yaml")
    comp = _make_clean_non_bfsi(
        "PROFCO",
        "IT",
        promoter_holding_pct=0.0,
        promoter_pledge_pct=40.0,
    )
    guard = evaluate_accounting_guards(comp, settings.quant)
    disq = evaluate_disqualifiers(comp, guard, settings.quant)
    assert disq.disqualified is False


def test_sector_feeder_cap_and_portfolio_carryover() -> None:
    cfg = load_settings("config/settings.yaml").quant.model_copy(update={"sector_feeder_cap": 2})
    rows = [
        QuantMetricRow(
            quarter_id="FY27_Q3",
            ticker=f"CG{i}",
            is_bfsi=False,
            is_demerger_queue=False,
            in_portfolio=False,
            sector="Capital Goods",
            value_chain_theme="POWER_T_AND_D",
            basis="STANDALONE",
            quant_rank=i,
            blended_rank_score=100.0 - i,
        )
        for i in range(1, 5)
    ]
    rows.append(
        QuantMetricRow(
            quarter_id="FY27_Q3",
            ticker="HOLD1",
            is_bfsi=False,
            is_demerger_queue=False,
            in_portfolio=True,
            sector="Capital Goods",
            value_chain_theme="POWER_T_AND_D",
            basis="STANDALONE",
            quant_rank=99,
            blended_rank_score=10.0,
        )
    )
    rows.append(
        QuantMetricRow(
            quarter_id="FY27_Q3",
            ticker="IT1",
            is_bfsi=False,
            is_demerger_queue=False,
            in_portfolio=False,
            sector="Information Technology",
            value_chain_theme="IT_SERVICES",
            basis="STANDALONE",
            quant_rank=5,
            blended_rank_score=80.0,
        )
    )

    capped = apply_sector_caps(rows, cfg, target_pool_size=10)
    by_t = {r.ticker: r for r in capped}

    assert by_t["HOLD1"].selected_for_shortlist is True
    assert by_t["HOLD1"].selection_reason == "PORTFOLIO_CARRYOVER"
    assert by_t["CG1"].selected_for_shortlist is True
    assert by_t["CG2"].selected_for_shortlist is False
    assert by_t["CG2"].selection_reason == "SECTOR_CAP_EXCEEDED"
    assert by_t["IT1"].selected_for_shortlist is True


def test_cwip_exemption_and_blended_ranking() -> None:
    settings = load_settings("config/settings.yaml")
    companies = [
        _make_clean_non_bfsi("HIGH_ROCE", "Capital Goods", roce=30.0, rev_growth=1.25),
        _make_clean_non_bfsi("MID_ROCE", "Capital Goods", roce=18.0, rev_growth=1.15),
        _make_clean_non_bfsi(
            "CWIP_HEAVY",
            "Capital Goods",
            roce=6.0,
            rev_growth=1.15,
            cwip=300.0,
            gross_block=1000.0,
        ),
    ]
    rows = score_fundamentals("FY27_Q3", companies, settings, target_pool_size=10)
    by_t = {r.ticker: r for r in rows}
    assert by_t["CWIP_HEAVY"].cwip_roce_exempt is True
    assert by_t["CWIP_HEAVY"].quality_score is not None
    assert by_t["CWIP_HEAVY"].blended_rank_score is not None
    assert by_t["HIGH_ROCE"].quant_rank == 1


def test_bfsi_disqualifiers_pcr_and_credit_cost() -> None:
    settings = load_settings("config/settings.yaml")
    bad_bank = CompanyFundamentals(
        ticker="BADBANK",
        sector="Financial Services",
        is_bfsi=True,
        lender_periods=[
            LenderPeriodMetrics(
                period_label="FY23",
                period_end=date(2023, 3, 31),
                gnpa_pct=2.0,
                nnpa_pct=0.8,
                pcr_pct=60.0,
                credit_cost_pct=0.6,
            ),
            LenderPeriodMetrics(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                gnpa_pct=3.1,
                nnpa_pct=1.4,
                pcr_pct=52.0,
                credit_cost_pct=1.9,
            ),
        ],
    )
    good_bank = CompanyFundamentals(
        ticker="GOODBANK",
        sector="Financial Services",
        is_bfsi=True,
        lender_periods=[
            LenderPeriodMetrics(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                gnpa_pct=1.5,
                nnpa_pct=0.4,
                pcr_pct=75.0,
                credit_cost_pct=0.5,
            )
        ],
    )
    rows = score_fundamentals("FY27_Q3", [bad_bank, good_bank], settings, target_pool_size=10)
    by_t = {r.ticker: r for r in rows}
    assert by_t["BADBANK"].disqualified is True
    assert "RISING_GNPA_NNPA_TREND" in by_t["BADBANK"].disqualify_reason
    assert "PCR_BELOW_PEER_FLOOR" in by_t["BADBANK"].disqualify_reason
    assert "CREDIT_COST_SPIKE" in by_t["BADBANK"].disqualify_reason
    assert by_t["GOODBANK"].disqualified is False


def test_tapetide_phase2_parsers_and_stub_behavior(tmp_path: Path) -> None:
    stub = StubTapetideClient(fixture_dir=tmp_path)
    with pytest.raises(TapetideSubscriptionRequiredError):
        stub.get_financials("TCS")

    fin_payload = {
        "data": [
            {
                "section": "profit_loss",
                "data": {
                    "Sales": {"Mar 2023": 1000, "Mar 2024": 1250, "TTM": 1300},
                    "Operating Profit": {"Mar 2023": 200, "Mar 2024": 260},
                    "Net Profit": {"Mar 2023": 120, "Mar 2024": 160},
                    "EPS in Rs": {"Mar 2023": 12.0, "Mar 2024": 16.0},
                },
            },
            {
                "section": "cash_flow",
                "data": {"Cash from Operating Activity": {"Mar 2023": 150, "Mar 2024": 210}},
            },
            {
                "section": "balance_sheet",
                "data": {
                    "Borrowings": {"Mar 2023": 50, "Mar 2024": 40},
                    "Equity Capital": {"Mar 2023": 10, "Mar 2024": 10},
                    "Reserves": {"Mar 2023": 490, "Mar 2024": 620},
                },
            },
            {
                "section": "ratios",
                "data": {"ROCE %": {"Mar 2023": 24, "Mar 2024": 27}},
            },
        ]
    }
    periods = parse_tapetide_financials(fin_payload)
    assert [p.period_label for p in periods] == ["Mar 2023", "Mar 2024"]
    assert periods[-1].revenue == 1250.0
    assert periods[-1].cfo == 210.0
    assert periods[-1].equity == 630.0
    assert periods[-1].roce_pct == 27.0

    lm_payload = {
        "data": [
            {"period_end": "2024-03-31", "metric": "gross_npa_pct", "value": 1.8},
            {"period_end": "2024-03-31", "metric": "net_npa_pct", "value": 0.5},
            {"period_end": "2024-03-31", "metric": "credit_cost", "value": 0.55},
        ]
    }
    lmetrics = parse_tapetide_lender_metrics(lm_payload)
    assert len(lmetrics) == 1
    assert lmetrics[0].gnpa_pct == 1.8
    assert lmetrics[0].credit_cost_pct == 0.55

    shp_info = parse_tapetide_shareholding_and_pledge(
        {
            "data": [{"data": {"Promoters": {"Jun 2026": "54.2", "Sep 2026": "54.5"}}}],
            "promoter_pledge": {"pct_of_promoter_holding": "1.2", "as_of_date": "2026-12-04"},
        },
        {"data": {"latest_pledged_pct_of_promoter_holding": "1.5"}},
        "RATEGAIN",
    )
    assert shp_info.promoter_holding_pct == pytest.approx(54.5)
    assert shp_info.promoter_pledge_pct == pytest.approx(1.5)


def test_financial_xbrl_xml_parser() -> None:
    xml_text = """<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
        <in-bse-fin:PeriodEndDate>2026-03-31</in-bse-fin:PeriodEndDate>
        <in-bse-fin:RevenueFromOperations>2500</in-bse-fin:RevenueFromOperations>
        <in-bse-fin:ProfitLossForPeriod>320</in-bse-fin:ProfitLossForPeriod>
        <in-bse-fin:CashFlowsFromUsedInOperatingActivities>410</in-bse-fin:CashFlowsFromUsedInOperatingActivities>
        <in-bse-fin:Borrowings>150</in-bse-fin:Borrowings>
        <in-bse-fin:DilutedEarningsPerShare>28.4</in-bse-fin:DilutedEarningsPerShare>
    </xbrli:xbrl>
    """
    annual, _, _, _ = parse_financial_xbrl_periods(xml_text, ticker="XBRLCO")
    assert len(annual) == 1
    period = annual[-1]
    assert period.period_end == date(2026, 3, 31)
    assert period.revenue == 2500.0
    assert period.pat == 320.0
    assert period.cfo == 410.0
    assert period.debt == 150.0
    assert period.diluted_eps == 28.4


def test_quant_pipeline_duckdb_persistence_and_cli_local(tmp_path: Path) -> None:
    db_path = tmp_path / "test.duckdb"
    local_dir = tmp_path / "local"
    local_dir.mkdir(parents=True)

    settings = PipelineSettings(tapetide=TapetideConfig(mode="stub", fixture_dir=str(tmp_path)))
    conn = get_connection(db_path)
    try:
        save_universe_result(
            conn,
            UniverseBuildResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 21),
                source="local",
                mcap_basis="LOCAL_UNIVERSE_CSV",
                total_candidates_in_band=2,
                survivors=[
                    UniverseSnapshotRow(
                        quarter_id="FY27_Q3",
                        ticker="ALPHA",
                        isin="INE000000001",
                        mcap_rank=200,
                        sector="Capital Goods",
                        value_chain_theme="POWER_T_AND_D",
                        is_bfsi=False,
                    ),
                    UniverseSnapshotRow(
                        quarter_id="FY27_Q3",
                        ticker="BADCO",
                        isin="INE000000002",
                        mcap_rank=250,
                        sector="Capital Goods",
                        value_chain_theme="POWER_T_AND_D",
                        is_bfsi=False,
                    ),
                ],
                exclusions=[],
            ),
        )
    finally:
        conn.close()

    bad = _make_clean_non_bfsi("BADCO", "Capital Goods", promoter_pledge_pct=45.0)
    alpha = _make_clean_non_bfsi("ALPHA", "Capital Goods", roce=28.0)
    (local_dir / "fundamentals.json").write_text(
        json.dumps([alpha.model_dump(mode="json"), bad.model_dump(mode="json")]),
        encoding="utf-8",
    )

    result = run_quant_screen(
        quarter_id="FY27_Q3",
        settings=settings,
        source="local",
        as_of_date=date(2026, 12, 21),
        local_dir=local_dir,
        db_path=db_path,
        target_pool_size=10,
    )
    summary = result.summary_dict()
    assert summary["evaluated_count"] == 2
    assert summary["survivors_count"] == 1
    assert summary["disqualified_count"] == 1
    assert summary["shortlist_count"] == 1

    conn = get_connection(db_path)
    try:
        rows = load_quant_metrics(conn, "FY27_Q3")
        selected = load_quant_metrics(conn, "FY27_Q3", only_selected=True)
    finally:
        conn.close()
    assert len(rows) == 2
    assert [r["ticker"] for r in selected] == ["ALPHA"]

    proc = subprocess.run(
        [
            sys.executable,
            "run_quarterly.py",
            "--stage",
            "quant",
            "--quarter",
            "FY27_Q3",
            "--source",
            "local",
            "--local-dir",
            str(local_dir),
            "--db",
            str(db_path),
            "--export-dir",
            str(tmp_path / "exports"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Stage 2 Quant Summary" in proc.stdout
    assert (tmp_path / "exports" / "quant_shortlist.csv").exists()
    assert (tmp_path / "exports" / "quant_demerger_queue.csv").exists()


def test_financial_xbrl_periods_scaling_contexts_and_auditor_flags() -> None:
    from src.ingestion.fundamentals import parse_financial_xbrl_periods

    xml_text = """<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
        <xbrli:context id="FY24D">
            <xbrli:entity>
                <xbrli:identifier scheme="http://www.bseindia.com">SCALECO</xbrli:identifier>
                <xbrli:segment>
                    <xbrldi:explicitMember dimension="BasisAxis">
                        ConsolidatedMember
                    </xbrldi:explicitMember>
                </xbrli:segment>
            </xbrli:entity>
            <xbrli:period>
                <xbrli:startDate>2023-04-01</xbrli:startDate>
                <xbrli:endDate>2024-03-31</xbrli:endDate>
            </xbrli:period>
        </xbrli:context>
        <xbrli:context id="Q4D">
            <xbrli:period>
                <xbrli:startDate>2024-01-01</xbrli:startDate>
                <xbrli:endDate>2024-03-31</xbrli:endDate>
            </xbrli:period>
        </xbrli:context>
        <xbrli:context id="FY24I">
            <xbrli:period><xbrli:instant>2024-03-31</xbrli:instant></xbrli:period>
        </xbrli:context>
        <in-bse-fin:LevelOfRoundingUsedInFinancialStatements>
            Lakhs
        </in-bse-fin:LevelOfRoundingUsedInFinancialStatements>
        <in-bse-fin:NatureOfAuditReport>Qualified Opinion</in-bse-fin:NatureOfAuditReport>
        <in-bse-fin:RevenueFromOperations contextRef="FY24D">
            120000
        </in-bse-fin:RevenueFromOperations>
        <in-bse-fin:RevenueFromOperations contextRef="Q4D">
            32000
        </in-bse-fin:RevenueFromOperations>
        <in-bse-fin:DilutedEarningsPerShare contextRef="FY24D">
            14.5
        </in-bse-fin:DilutedEarningsPerShare>
        <in-bse-fin:Borrowings contextRef="FY24I">25000</in-bse-fin:Borrowings>
    </xbrli:xbrl>
    """
    annual, quarterly, basis, flags = parse_financial_xbrl_periods(xml_text, ticker="SCALECO")
    assert basis == "CONSOLIDATED"
    assert flags.qualified_opinion is True
    assert len(annual) == 1
    assert annual[0].revenue == pytest.approx(1200.0)
    assert annual[0].debt == pytest.approx(250.0)
    assert annual[0].diluted_eps == pytest.approx(14.5)
    assert len(quarterly) == 1
    assert quarterly[0].revenue == pytest.approx(320.0)


def test_tapetide_enrichment_and_ttm_quarters(tmp_path: Path) -> None:
    from src.ingestion.fundamentals import (
        load_fundamentals_for_universe,
        parse_tapetide_ttm_and_quarters,
    )

    fin_payload = {
        "meta": {"cmp": 500.0, "total_shares": 20_000_000},
        "data": [
            {
                "section": "profit_loss",
                "data": {
                    "Sales": {"Mar 2023": 1000, "Mar 2024": 1200, "TTM": 1350},
                    "Operating Profit": {"Mar 2023": 200, "Mar 2024": 250, "TTM": 290},
                    "Net Profit": {"Mar 2023": 120, "Mar 2024": 150, "TTM": 180},
                    "Basic EPS": {"Mar 2023": 6.0, "Mar 2024": 7.5},
                    "Diluted EPS": {"Mar 2023": 5.8, "Mar 2024": 7.2},
                },
            },
            {
                "section": "quarters",
                "data": {
                    "Sales": {
                        "Jun 2023": 300,
                        "Sep 2023": 320,
                        "Dec 2023": 340,
                        "Mar 2024": 390,
                    }
                },
            },
        ],
    }
    ttm, quarters = parse_tapetide_ttm_and_quarters(fin_payload)
    assert ttm is not None
    assert ttm.revenue == pytest.approx(1350.0)
    assert len(quarters) == 4
    annual = parse_tapetide_financials(fin_payload)
    assert annual[-1].diluted_eps == pytest.approx(7.2)
    assert annual[-1].basic_eps == pytest.approx(7.5)

    for folder in ("financials", "shareholding", "pledge", "corp_actions", "prices"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "financials" / "ENRCO_consolidated.json").write_text(
        json.dumps(fin_payload), encoding="utf-8"
    )
    (tmp_path / "financials" / "ENRCO_standalone.json").write_text(
        json.dumps(fin_payload), encoding="utf-8"
    )
    (tmp_path / "shareholding" / "ENRCO.json").write_text(
        json.dumps(
            {
                "data": [
                    {
                        "total_shares": 20_000_000,
                        "warrants_shares": 1_000_000,
                        "data": {"Promoters": {"Mar 2024": "55.0"}},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "pledge" / "ENRCO.json").write_text(
        json.dumps({"data": {"latest_pledged_pct_of_promoter_holding": "0.0"}}),
        encoding="utf-8",
    )
    (tmp_path / "corp_actions" / "ENRCO.json").write_text(
        json.dumps({"data": []}), encoding="utf-8"
    )
    (tmp_path / "prices" / "ENRCO.json").write_text(
        json.dumps(
            {
                "data": [
                    {"date": "2024-03-27", "close": 480.0, "volume": 10000},
                    {"date": "2024-03-28", "close": 500.0, "volume": 12000},
                ]
            }
        ),
        encoding="utf-8",
    )
    settings = load_settings("config/settings.yaml")
    companies, _ = load_fundamentals_for_universe(
        [{"ticker": "ENRCO", "sector": "Capital Goods", "is_bfsi": False}],
        source="tapetide",
        as_of_date=date(2024, 4, 1),
        settings=settings,
        tapetide_client=StubTapetideClient(fixture_dir=tmp_path),
    )
    comp = companies[0]
    assert comp.cmp == pytest.approx(500.0)
    assert comp.basic_shares == pytest.approx(20_000_000.0)
    assert comp.pending_convertible_shares == pytest.approx(1_000_000.0)
    assert comp.basic_mcap_cr == pytest.approx(1000.0)
    assert comp.ttm_period is not None
    assert len(comp.quarterly_periods) == 4


def test_demerger_side_queue_and_subsector_pcr_and_coverage_flags() -> None:
    settings = load_settings("config/settings.yaml")
    main_co = _make_clean_non_bfsi("MAIN1", "Capital Goods", roce=24.0)
    demerger_co = _make_clean_non_bfsi("DEM1", "Chemicals", is_demerger=True)
    demerger_bfsi = CompanyFundamentals(
        ticker="DEMBANK",
        sector="Financial Services",
        value_chain_theme="LENDING_BANKS",
        is_bfsi=True,
        is_demerger_queue=True,
        cmp=500.0,
        basic_shares=10_000_000.0,
        promoter_holding_pct=40.0,
        promoter_pledge_pct=0.0,
        lender_periods=[
            LenderPeriodMetrics(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                gnpa_pct=1.8,
                nnpa_pct=0.5,
                pcr_pct=72.0,
                credit_cost_pct=0.6,
                roe_pct=16.0,
                roa_pct=1.7,
                nim_pct=4.0,
                tier1_pct=15.0,
                net_worth=400.0,
                pat=60.0,
            )
        ],
    )
    bank_a = CompanyFundamentals(
        ticker="BANKA",
        sector="Financial Services",
        value_chain_theme="LENDING_BANKS",
        is_bfsi=True,
        promoter_holding_pct=30.0,
        promoter_pledge_pct=0.0,
        lender_periods=[
            LenderPeriodMetrics(period_label="FY24", period_end=date(2024, 3, 31), pcr_pct=80.0)
        ],
    )
    nbfc_a = CompanyFundamentals(
        ticker="NBFCA",
        sector="Financial Services",
        value_chain_theme="LENDING_NBFC_HFC",
        is_bfsi=True,
        promoter_holding_pct=50.0,
        promoter_pledge_pct=0.0,
        lender_periods=[
            LenderPeriodMetrics(period_label="FY24", period_end=date(2024, 3, 31), pcr_pct=60.0)
        ],
    )
    insurer = CompanyFundamentals(
        ticker="INS1",
        sector="Financial Services",
        value_chain_theme="INSURANCE",
        is_bfsi=True,
        promoter_holding_pct=55.0,
        promoter_pledge_pct=0.0,
        standalone_periods=[
            AnnualFinancialPeriod(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                revenue=5000.0,
                pat=400.0,
                equity=3000.0,
            )
        ],
    )
    sparse_co = CompanyFundamentals(ticker="SPARSE", sector="Capital Goods", is_bfsi=False)

    rows = score_fundamentals(
        "FY27_Q3",
        [main_co, demerger_co, demerger_bfsi, bank_a, nbfc_a, insurer, sparse_co],
        settings,
        target_pool_size=10,
    )
    by_t = {r.ticker: r for r in rows}
    assert by_t["DEM1"].quant_rank is None
    assert by_t["DEM1"].side_queue_rank is not None
    assert by_t["DEM1"].selection_reason == "DEMERGER_SIDE_QUEUE"
    assert by_t["DEMBANK"].quant_rank is None
    assert by_t["DEMBANK"].side_queue_rank is not None
    assert by_t["NBFCA"].disqualified is False
    assert by_t["INS1"].disqualified is False
    assert "MISSING_FINANCIAL_PERIODS" in by_t["SPARSE"].data_coverage_flags
    assert by_t["SPARSE"].blended_rank_score is not None
    assert by_t["MAIN1"].blended_rank_score is not None
    assert by_t["SPARSE"].blended_rank_score < by_t["MAIN1"].blended_rank_score


def test_granular_bfsi_sector_feeder_caps() -> None:
    cfg = load_settings("config/settings.yaml").quant.model_copy(update={"sector_feeder_cap": 1})
    rows = [
        QuantMetricRow(
            quarter_id="FY27_Q3",
            ticker="BANK1",
            is_bfsi=True,
            is_demerger_queue=False,
            in_portfolio=False,
            sector="Financial Services",
            value_chain_theme="LENDING_BANKS",
            basis="STANDALONE",
            quant_rank=1,
            blended_rank_score=95.0,
        ),
        QuantMetricRow(
            quarter_id="FY27_Q3",
            ticker="NBFC1",
            is_bfsi=True,
            is_demerger_queue=False,
            in_portfolio=False,
            sector="Financial Services",
            value_chain_theme="LENDING_NBFC_HFC",
            basis="STANDALONE",
            quant_rank=2,
            blended_rank_score=90.0,
        ),
        QuantMetricRow(
            quarter_id="FY27_Q3",
            ticker="BANK2",
            is_bfsi=True,
            is_demerger_queue=False,
            in_portfolio=False,
            sector="Financial Services",
            value_chain_theme="LENDING_BANKS",
            basis="STANDALONE",
            quant_rank=3,
            blended_rank_score=85.0,
        ),
    ]
    capped = apply_sector_caps(rows, cfg, target_pool_size=10)
    by_t = {r.ticker: r for r in capped}
    assert by_t["BANK1"].selected_for_shortlist is True
    assert by_t["NBFC1"].selected_for_shortlist is True
    assert by_t["BANK2"].selected_for_shortlist is False
    assert by_t["BANK2"].selection_reason == "SECTOR_CAP_EXCEEDED"


def test_quant_config_freeze_check() -> None:
    from src.config import compare_quarter_ids, compute_quant_config_hash
    from src.quant.pipeline import check_quant_freeze

    settings = load_settings("config/settings.yaml")
    h1 = compute_quant_config_hash(settings.quant)
    changed = settings.quant.model_copy(update={"sector_feeder_cap": 9})
    h2 = compute_quant_config_hash(changed)
    assert h1 != h2
    assert compare_quarter_ids("FY27_Q3", "FY28_Q2") == -1
    assert compare_quarter_ids("FY28_Q3", "FY28_Q2") == 1
    prev = {"config_hash": h1, "frozen_until_quarter": "FY28_Q2"}
    assert check_quant_freeze(prev, "FY27_Q3", h1) == []
    warnings = check_quant_freeze(prev, "FY27_Q4", h2)
    assert len(warnings) == 1
    assert "QUANT_FREEZE_VIOLATION" in warnings[0]
    assert check_quant_freeze(prev, "FY28_Q3", h2) == []


def test_op_margin_impacts_non_bfsi_quality_score() -> None:
    settings = load_settings("config/settings.yaml")
    high_margin = _make_clean_non_bfsi("HIGHM", "Capital Goods", roce=20.0)
    low_margin = _make_clean_non_bfsi("LOWM", "Capital Goods", roce=20.0)
    high_margin = high_margin.model_copy(
        update={
            "standalone_periods": [
                p.model_copy(update={"ebitda": p.revenue * 0.35 if p.revenue else None})
                for p in high_margin.standalone_periods
            ]
        }
    )
    low_margin = low_margin.model_copy(
        update={
            "standalone_periods": [
                p.model_copy(update={"ebitda": p.revenue * 0.12 if p.revenue else None})
                for p in low_margin.standalone_periods
            ]
        }
    )
    rows = score_fundamentals("FY27_Q3", [high_margin, low_margin], settings, target_pool_size=10)
    by_t = {r.ticker: r for r in rows}
    assert by_t["HIGHM"].quality_score is not None
    assert by_t["LOWM"].quality_score is not None
    assert by_t["HIGHM"].quality_score > by_t["LOWM"].quality_score


def test_350_stock_dry_run_scale_and_caps() -> None:
    settings = load_settings("config/settings.yaml")
    sectors = [
        "Capital Goods",
        "Healthcare",
        "Information Technology",
        "Chemicals",
        "Auto Components",
        "Consumer Durables",
        "Power",
        "Textiles",
        "Materials",
        "Metals & Mining",
        "Services",
        "Telecommunication",
    ]
    companies: list[CompanyFundamentals] = []
    for idx in range(350):
        sector = sectors[idx % len(sectors)]
        if idx % 10 == 0:
            companies.append(_make_clean_non_bfsi(f"BAD_{idx}", sector, promoter_pledge_pct=35.0))
        elif idx % 35 == 0:
            companies.append(_make_clean_non_bfsi(f"DEM_{idx}", sector, is_demerger=True))
        elif idx % 7 == 0:
            theme = "LENDING_BANKS" if idx % 14 == 0 else "LENDING_NBFC_HFC"
            companies.append(
                CompanyFundamentals(
                    ticker=f"FIN_{idx}",
                    sector="Financial Services",
                    value_chain_theme=theme,
                    is_bfsi=True,
                    cmp=500.0 + idx,
                    basic_shares=20_000_000.0,
                    promoter_holding_pct=45.0,
                    promoter_pledge_pct=0.0,
                    lender_periods=[
                        LenderPeriodMetrics(
                            period_label="FY23",
                            period_end=date(2023, 3, 31),
                            gnpa_pct=2.2,
                            nnpa_pct=0.7,
                            pcr_pct=68.0,
                            credit_cost_pct=0.7,
                            roa_pct=2.0,
                            roe_pct=15.0 + (idx % 6),
                            nim_pct=4.5,
                            tier1_pct=15.5,
                            advances=10000.0,
                            net_worth=2000.0,
                            pat=300.0,
                        ),
                        LenderPeriodMetrics(
                            period_label="FY24",
                            period_end=date(2024, 3, 31),
                            gnpa_pct=2.0,
                            nnpa_pct=0.6,
                            pcr_pct=70.0,
                            credit_cost_pct=0.65,
                            roa_pct=2.1,
                            roe_pct=16.0 + (idx % 6),
                            nim_pct=4.7,
                            tier1_pct=16.0,
                            advances=12200.0,
                            net_worth=2400.0,
                            pat=380.0,
                        ),
                    ],
                )
            )
        else:
            companies.append(
                _make_clean_non_bfsi(
                    f"CO_{idx}",
                    sector,
                    roce=14.0 + (idx % 20),
                    rev_growth=1.08 + (idx % 12) * 0.02,
                    cmp=400.0 + (idx % 15) * 80.0,
                )
            )

    rows = score_fundamentals("FY27_Q3", companies, settings)
    selected = [r for r in rows if r.selected_for_shortlist]
    assert (
        settings.quant.shortlist_target_min <= len(selected) <= settings.quant.shortlist_target_max
    )
    from collections import Counter

    bucket_counts = Counter(
        f"{r.sector}::{r.value_chain_theme}" if r.sector == "Financial Services" else r.sector
        for r in selected
    )
    assert all(count <= settings.quant.sector_feeder_cap for count in bucket_counts.values())
    assert all(not r.is_demerger_queue for r in selected)
    assert any(r.selection_reason == "DEMERGER_SIDE_QUEUE" for r in rows)


def test_bfsi_subsector_relative_ranking_and_nse_source_exchange_loading(tmp_path: Path) -> None:
    from src.ingestion.fundamentals import load_fundamentals_for_universe

    settings = load_settings("config/settings.yaml")
    banks = [
        CompanyFundamentals(
            ticker=f"BNK{i}",
            sector="Financial Services",
            value_chain_theme="LENDING_BANKS",
            is_bfsi=True,
            cmp=500.0,
            basic_shares=10_000_000.0,
            promoter_holding_pct=40.0,
            promoter_pledge_pct=0.0,
            lender_periods=[
                LenderPeriodMetrics(
                    period_label="FY24",
                    period_end=date(2024, 3, 31),
                    gnpa_pct=1.8,
                    nnpa_pct=0.5,
                    pcr_pct=75.0,
                    credit_cost_pct=0.5,
                    roe_pct=10.0 + i * 2.0,
                    roa_pct=1.0 + i * 0.2,
                    nim_pct=3.5 + i * 0.2,
                    tier1_pct=14.0 + i,
                    net_worth=1000.0,
                    pat=120.0 + i * 10.0,
                )
            ],
        )
        for i in range(3)
    ]
    nbfcs = [
        CompanyFundamentals(
            ticker=f"NBFC{i}",
            sector="Financial Services",
            value_chain_theme="LENDING_NBFC_HFC",
            is_bfsi=True,
            cmp=500.0,
            basic_shares=10_000_000.0,
            promoter_holding_pct=45.0,
            promoter_pledge_pct=0.0,
            lender_periods=[
                LenderPeriodMetrics(
                    period_label="FY24",
                    period_end=date(2024, 3, 31),
                    gnpa_pct=2.2,
                    nnpa_pct=0.9,
                    pcr_pct=65.0,
                    credit_cost_pct=0.8,
                    roe_pct=22.0 + i * 2.0,
                    roa_pct=3.0 + i * 0.2,
                    nim_pct=7.0 + i * 0.2,
                    tier1_pct=18.0 + i,
                    net_worth=1000.0,
                    pat=220.0 + i * 10.0,
                )
            ],
        )
        for i in range(3)
    ]
    rows = score_fundamentals("FY27_Q3", banks + nbfcs, settings, target_pool_size=10)
    by_t = {r.ticker: r for r in rows}
    assert by_t["BNK2"].sector_percentile is not None
    assert by_t["BNK2"].universe_percentile is not None
    assert by_t["BNK2"].sector_percentile > by_t["BNK2"].universe_percentile
    assert by_t["NBFC0"].sector_percentile is not None
    assert by_t["NBFC0"].universe_percentile is not None
    assert by_t["NBFC0"].sector_percentile < by_t["NBFC0"].universe_percentile

    consol_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
      <xbrli:context id="FY24D">
        <xbrli:period>
          <xbrli:startDate>2023-04-01</xbrli:startDate>
          <xbrli:endDate>2024-03-31</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:context id="FY24I">
        <xbrli:period><xbrli:instant>2024-03-31</xbrli:instant></xbrli:period>
      </xbrli:context>
      <in-bse-fin:NatureOfReportStandaloneConsolidated>
        Consolidated
      </in-bse-fin:NatureOfReportStandaloneConsolidated>
      <in-bse-fin:RevenueFromOperations contextRef="FY24D">1500</in-bse-fin:RevenueFromOperations>
      <in-bse-fin:OperatingProfit contextRef="FY24D">300</in-bse-fin:OperatingProfit>
      <in-bse-fin:ProfitLossForPeriod contextRef="FY24D">180</in-bse-fin:ProfitLossForPeriod>
      <in-bse-fin:CashFlowsFromUsedInOperatingActivities contextRef="FY24D">
        220
      </in-bse-fin:CashFlowsFromUsedInOperatingActivities>
      <in-bse-fin:Borrowings contextRef="FY24I">500</in-bse-fin:Borrowings>
      <in-bse-fin:CashAndCashEquivalents contextRef="FY24I">200</in-bse-fin:CashAndCashEquivalents>
      <in-bse-fin:TotalShareholdersEquity contextRef="FY24I">
        900
      </in-bse-fin:TotalShareholdersEquity>
    </xbrli:xbrl>
    """
    stand_xml = (
        consol_xml.replace("Consolidated", "Standalone")
        .replace(">1500<", ">1000<")
        .replace(">500<", ">200<")
        .replace(">200<", ">80<")
    )

    class FakeExchangeClient:
        def fetch_corporate_actions(
            self,
            ticker: str,
            from_date: date,
            to_date: date,
            cache_dir: Path,
            *,
            force_refresh: bool = False,
        ) -> list[dict[str, str]]:
            return []

        def fetch_announcements(
            self,
            ticker: str,
            from_date: date,
            to_date: date,
            cache_dir: Path,
            *,
            force_refresh: bool = False,
        ) -> list[dict[str, str]]:
            return [
                {
                    "an_dt": "2024-03-01",
                    "desc": "Disclosure of non-disposal undertaking (NDU) on promoter shares",
                }
            ]

        def fetch_shareholding_xbrl(
            self,
            ticker: str,
            cache_dir: Path,
            *,
            force_refresh: bool = False,
        ) -> str | None:
            return None

        def fetch_financial_xbrl_files(
            self,
            ticker: str,
            cache_dir: Path,
            *,
            consolidated: bool = True,
            max_filings: int = 4,
            force_refresh: bool = False,
        ) -> list[str]:
            return [consol_xml if consolidated else stand_xml]

    from typing import cast

    from src.ingestion.exchange_filings import ExchangeFilingsClient

    companies, _notes = load_fundamentals_for_universe(
        [{"ticker": "NSECO", "sector": "Capital Goods", "is_bfsi": False}],
        source="nse",
        as_of_date=date(2024, 6, 1),
        settings=settings,
        exchange_client=cast(ExchangeFilingsClient, FakeExchangeClient()),
        cache_dir=tmp_path,
    )
    scored = score_fundamentals("FY27_Q3", companies, settings, target_pool_size=10)
    assert len(scored) == 1
    assert scored[0].basis == "CONSOLIDATED"
    assert scored[0].subsidiary_divergence_flag is True
    assert scored[0].ndu_encumbrance_flag is True
