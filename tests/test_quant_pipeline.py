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
    parse_financial_xbrl_xml,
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
    cfg = load_settings("config/settings.yaml").quant.model_copy(
        update={"sector_feeder_cap": 2}
    )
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
    # HOLD1 + CG1 already hit sector_feeder_cap=2 for Capital Goods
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
    period = parse_financial_xbrl_xml(xml_text, ticker="XBRLCO")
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
