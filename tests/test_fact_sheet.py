from __future__ import annotations

import json
from datetime import date

from src.config import QuantConfig
from src.ingestion.corp_actions import AuditorFlags
from src.ingestion.doc_fetcher import DisclosureCoverage
from src.ingestion.fundamentals import (
    AnnualFinancialPeriod,
    CompanyFundamentals,
    LenderPeriodMetrics,
)
from src.qualitative.fact_sheet import build_verified_fact_sheet, render_fact_sheet_block
from src.quant.accounting_guards import evaluate_accounting_guards
from src.quant.ranker import QuantMetricRow


def test_non_bfsi_fact_sheet_blinds_ticker_and_includes_periods() -> None:
    comp = CompanyFundamentals(
        ticker="ASTRAL",
        sector="Building Materials",
        value_chain_theme="BUILDING_MATERIALS_REALTY",
        is_bfsi=False,
        cmp=1800.0,
        basic_shares=26.86e7,
        pending_convertible_shares=0.0,
        promoter_holding_pct=54.1,
        promoter_pledge_pct=0.0,
        auditor_flags=AuditorFlags(qualified_opinion=False),
        consolidated_periods=[
            AnnualFinancialPeriod(
                period_label="FY25",
                period_end=date(2025, 3, 31),
                revenue=5600.0,
                ebitda=950.0,
                pat=540.0,
                cfo=720.0,
                capex=310.0,
                debt=120.0,
                cash=520.0,
                equity=3100.0,
                gross_block=2200.0,
                cwip=500.0,
                receivable_days=28.0,
                roce_pct=23.5,
                roe_pct=17.4,
                diluted_eps=20.1,
            )
        ],
    )
    guard = evaluate_accounting_guards(comp, QuantConfig())
    metric = QuantMetricRow(
        quarter_id="FY27_Q3",
        ticker="ASTRAL",
        is_bfsi=False,
        is_demerger_queue=False,
        in_portfolio=False,
        sector="Building Materials",
        value_chain_theme="BUILDING_MATERIALS_REALTY",
        basis="CONSOLIDATED",
        fully_diluted_mcap=guard.fully_diluted_mcap,
        cwip_to_gross_block=guard.cwip_to_gross_block,
        cwip_roce_exempt=guard.cwip_roce_exempt,
        quality_score=84.2,
        blended_rank_score=79.5,
        quant_rank=4,
        selected_for_shortlist=True,
        selection_reason="TOP_RANK_WITHIN_CAP",
    )
    coverage = DisclosureCoverage(
        ticker="ASTRAL",
        has_annual_report=True,
        concall_count=4,
        has_investor_ppt=True,
        has_credit_rating=False,
        disclosure_tier="FULL",
        coverage_flags=[],
    )
    sheet = build_verified_fact_sheet(
        metric,
        entity_id="COMPANY_05",
        coverage=coverage,
        fundamentals=comp,
        guard=guard,
    )
    block = render_fact_sheet_block(sheet)

    assert sheet.track == "NON_BFSI"
    assert sheet.entity_id == "COMPANY_05"
    assert sheet.accounting_and_forensic_flags["cwip_roce_exempt"] is True
    assert len(sheet.annual_periods) == 1
    assert sheet.annual_periods[0].ebitda_margin_pct == 16.96
    assert "ASTRAL" not in block
    assert block.startswith("[DOC: VERIFIED_FACT_SHEET | READ_ONLY_JSON]")
    parsed = json.loads(block.split("```json\n", 1)[1].rsplit("\n```", 1)[0])
    assert parsed["entity_id"] == "COMPANY_05"
    assert "READ_ONLY_VERIFIED_DATA" in parsed["policy"]


def test_bfsi_fact_sheet_duckdb_row_only_and_lender_metrics() -> None:
    row = {
        "quarter_id": "FY27_Q3",
        "ticker": "AUBANK",
        "is_bfsi": True,
        "is_demerger_queue": False,
        "in_portfolio": True,
        "sector": "Financial Services",
        "value_chain_theme": "LENDING_BANKS",
        "basis": "STANDALONE",
        "fully_diluted_mcap": 45000.0,
        "ndu_encumbrance_flag": True,
        "data_coverage_flags": "MISSING_PCR",
        "blended_rank_score": 71.0,
        "quant_rank": 9,
        "selection_reason": "PORTFOLIO_CARRYOVER",
    }
    row_only = build_verified_fact_sheet(row, entity_id="COMPANY_02")
    assert row_only.track == "BFSI"
    assert row_only.annual_periods == []
    assert row_only.lender_periods == []
    assert row_only.accounting_and_forensic_flags["ndu_encumbrance_flag"] is True
    assert row_only.accounting_and_forensic_flags["data_coverage_flags"] == ["MISSING_PCR"]

    comp = CompanyFundamentals(
        ticker="AUBANK",
        sector="Financial Services",
        value_chain_theme="LENDING_BANKS",
        is_bfsi=True,
        lender_periods=[
            LenderPeriodMetrics(
                period_label="FY26",
                period_end=date(2026, 3, 31),
                gnpa_pct=1.7,
                nnpa_pct=0.6,
                pcr_pct=65.0,
                credit_cost_pct=0.8,
                roa_pct=1.6,
                roe_pct=15.4,
                nim_pct=5.7,
                tier1_pct=18.2,
                advances=89000.0,
                net_worth=14200.0,
            )
        ],
    )
    enriched = build_verified_fact_sheet(row, entity_id="COMPANY_02", fundamentals=comp)
    assert len(enriched.lender_periods) == 1
    assert enriched.lender_periods[0].gnpa_pct == 1.7
    assert "AUBANK" not in render_fact_sheet_block(enriched)
