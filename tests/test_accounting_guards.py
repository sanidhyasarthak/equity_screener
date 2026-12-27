from __future__ import annotations

from datetime import date

import pytest

from src.config import QuantConfig
from src.ingestion.corp_actions import (
    classify_corporate_action,
    parse_corporate_actions_events,
    parse_shareholding_xbrl_xml,
)
from src.ingestion.fundamentals import AnnualFinancialPeriod, CompanyFundamentals
from src.quant.accounting_guards import evaluate_accounting_guards


def test_consolidated_preferred_over_standalone_and_never_mixed() -> None:
    cfg = QuantConfig()
    company = CompanyFundamentals(
        ticker="MIXTEST",
        has_subsidiaries=True,
        consolidated_periods=[
            AnnualFinancialPeriod(
                period_label="FY23",
                period_end=date(2023, 3, 31),
                revenue=1000.0,
                debt=200.0,
                cash=100.0,
            ),
            AnnualFinancialPeriod(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                revenue=1200.0,
                debt=210.0,
                cash=105.0,
            ),
        ],
        standalone_periods=[
            AnnualFinancialPeriod(
                period_label="FY22",
                period_end=date(2022, 3, 31),
                revenue=700.0,
                debt=200.0,
                cash=100.0,
            ),
            AnnualFinancialPeriod(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                revenue=900.0,
                debt=200.0,
                cash=100.0,
            ),
        ],
    )
    guard = evaluate_accounting_guards(company, cfg)
    assert guard.basis == "CONSOLIDATED"
    assert [p.period_label for p in guard.selected_periods] == ["FY23", "FY24"]
    assert guard.subsidiary_divergence_flag is False


def test_standalone_fallback_when_consol_revenue_missing_or_zero() -> None:
    cfg = QuantConfig()
    company = CompanyFundamentals(
        ticker="SOLOTEST",
        has_subsidiaries=True,
        consolidated_periods=[
            AnnualFinancialPeriod(
                period_label="FY24", period_end=date(2024, 3, 31), revenue=0.0
            )
        ],
        standalone_periods=[
            AnnualFinancialPeriod(
                period_label="FY24", period_end=date(2024, 3, 31), revenue=850.0, debt=50.0
            )
        ],
    )
    guard = evaluate_accounting_guards(company, cfg)
    assert guard.basis == "STANDALONE"
    assert len(guard.selected_periods) == 1
    assert guard.selected_periods[0].revenue == 850.0


def test_subsidiary_divergence_flag_debt_and_cash() -> None:
    cfg = QuantConfig(subsidiary_divergence_threshold_pct=15.0)
    company = CompanyFundamentals(
        ticker="DIVTEST",
        has_subsidiaries=True,
        consolidated_periods=[
            AnnualFinancialPeriod(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                revenue=2000.0,
                debt=500.0,
                cash=400.0,
            )
        ],
        standalone_periods=[
            AnnualFinancialPeriod(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                revenue=1500.0,
                debt=250.0,
                cash=100.0,
            )
        ],
    )
    guard = evaluate_accounting_guards(company, cfg)
    assert guard.subsidiary_divergence_flag is True
    assert "SUBSIDIARY_DIVERGENCE" in guard.flags
    assert guard.debt_divergence_pct == pytest.approx(50.0)
    assert guard.cash_divergence_pct == pytest.approx(75.0)


def test_diluted_mcap_and_governance_dilution_flag() -> None:
    cfg = QuantConfig(pending_dilution_flag_pct=5.0, equity_raises_3y_flag_count=2)
    company = CompanyFundamentals(
        ticker="DILUTE",
        cmp=500.0,
        basic_shares=10_000_000.0,
        pending_convertible_shares=800_000.0,
        equity_raises_3y=1,
        standalone_periods=[
            AnnualFinancialPeriod(
                period_label="FY24", period_end=date(2024, 3, 31), revenue=300.0
            )
        ],
    )
    guard = evaluate_accounting_guards(company, cfg)
    assert guard.pending_dilution_pct == pytest.approx(8.0)
    assert guard.fully_diluted_shares == pytest.approx(10_800_000.0)
    assert guard.fully_diluted_mcap == pytest.approx(540.0)
    assert guard.governance_dilution_flag is True
    assert "GOVERNANCE_DILUTION_CHECK" in guard.flags


def test_equity_raises_count_triggers_governance_dilution_flag() -> None:
    cfg = QuantConfig(pending_dilution_flag_pct=5.0, equity_raises_3y_flag_count=2)
    company = CompanyFundamentals(
        ticker="RAISER",
        cmp=100.0,
        basic_shares=10_000_000.0,
        pending_convertible_shares=100_000.0,
        equity_raises_3y=2,
        standalone_periods=[
            AnnualFinancialPeriod(
                period_label="FY24", period_end=date(2024, 3, 31), revenue=200.0
            )
        ],
    )
    guard = evaluate_accounting_guards(company, cfg)
    assert guard.pending_dilution_pct == pytest.approx(1.0)
    assert guard.governance_dilution_flag is True
    assert "GOVERNANCE_DILUTION_CHECK" in guard.flags


def test_cwip_to_gross_block_exemption() -> None:
    cfg = QuantConfig(cwip_to_gross_block_exemption=0.20)
    company = CompanyFundamentals(
        ticker="CAPEXCO",
        standalone_periods=[
            AnnualFinancialPeriod(
                period_label="FY24",
                period_end=date(2024, 3, 31),
                revenue=1000.0,
                gross_block=1000.0,
                cwip=250.0,
            )
        ],
    )
    guard = evaluate_accounting_guards(company, cfg)
    assert guard.cwip_to_gross_block == pytest.approx(0.25)
    assert guard.cwip_roce_exempt is True
    assert "CWIP_INFLECTION_EXEMPT" in guard.flags


def test_shareholding_xbrl_xml_parser_extracts_warrants_and_pledge() -> None:
    xml_doc = """<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:in-bse-shp="http://www.bseindia.com/xbrl/shp/2020-03-31/in-bse-shp">
        <in-bse-shp:Symbol contextRef="MainI">WARRTEST</in-bse-shp:Symbol>
        <in-bse-shp:DateOfReport contextRef="MainI">2026-09-30</in-bse-shp:DateOfReport>
        <in-bse-shp:NumberOfFullyPaidUpEquityShares contextRef="TotalI">
            10000000
        </in-bse-shp:NumberOfFullyPaidUpEquityShares>
        <in-bse-shp:NumberOfSharesUnderlyingOutstandingWarrants contextRef="TotalI">
            450000
        </in-bse-shp:NumberOfSharesUnderlyingOutstandingWarrants>
        <in-bse-shp:NumberOfSharesUnderlyingOutstandingConvertibleSecurities contextRef="TotalI">
            250000
        </in-bse-shp:NumberOfSharesUnderlyingOutstandingConvertibleSecurities>
        <in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfSharesOfPromoterAndPromoterGroup
            contextRef="PromoterI">
            52.5
        </in-bse-shp:ShareholdingAsAPercentageOfTotalNumberOfSharesOfPromoterAndPromoterGroup>
        <in-bse-shp:NumberOfSharesHeldByPromoterAndPromoterGroup contextRef="PromoterI">
            5250000
        </in-bse-shp:NumberOfSharesHeldByPromoterAndPromoterGroup>
        <in-bse-shp:NumberOfSharesPledgedOrOtherwiseEncumbered contextRef="PromoterI">
            525000
        </in-bse-shp:NumberOfSharesPledgedOrOtherwiseEncumbered>
    </xbrli:xbrl>
    """
    info = parse_shareholding_xbrl_xml(xml_doc)
    assert info.ticker == "WARRTEST"
    assert info.quarter_end == date(2026, 9, 30)
    assert info.basic_shares == pytest.approx(10_000_000.0)
    assert info.pending_dilution_shares == pytest.approx(700_000.0)
    assert info.promoter_holding_pct == pytest.approx(52.5)
    assert info.promoter_pledge_pct == pytest.approx(10.0)
    assert info.is_zero_promoter is False


def test_corporate_actions_demerger_and_equity_raise_detection() -> None:
    assert classify_corporate_action("Scheme of Arrangement / Demerger") == "DEMERGER"
    assert classify_corporate_action("Preferential Allotment of Warrants") == "EQUITY_RAISE"
    assert classify_corporate_action("Interim Dividend Rs. 5 per share") == "OTHER"

    summary = parse_corporate_actions_events(
        [
            {"ex_date": "2025-05-10", "purpose": "Demerger of Specialty Division"},
            {"ex_date": "2024-08-15", "purpose": "QIP Issue of Equity Shares"},
            {"ex_date": "2026-01-20", "purpose": "Rights Issue"},
            {"ex_date": "2021-01-01", "purpose": "Scheme of Arrangement (stale)"},
        ],
        ticker="RESTRUCT",
        as_of_date=date(2026, 12, 21),
        lookback_months=36,
    )
    assert summary.has_recent_demerger is True
    assert len(summary.demerger_events) == 1
    assert summary.equity_raises_3y == 2
