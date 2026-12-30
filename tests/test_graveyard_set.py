from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from src.config import load_settings
from src.ingestion.fundamentals import CompanyFundamentals, load_fundamentals_for_universe
from src.quant.pipeline import score_fundamentals

GRAVEYARD_PATH = Path("config/graveyard_tickers.json")
FIXTURES_PATH = Path("tests/fixtures/graveyard_financials.json")
RAW_FILINGS_DIR = Path("tests/fixtures/raw_filings")


def test_graveyard_forensic_filters() -> None:
    settings = load_settings("config/settings.yaml")
    manifest = json.loads(GRAVEYARD_PATH.read_text(encoding="utf-8"))
    fixture_data = json.loads(FIXTURES_PATH.read_text(encoding="utf-8"))

    graveyard_companies = [
        CompanyFundamentals.model_validate(item) for item in fixture_data["graveyard"]
    ]
    control_companies = [
        CompanyFundamentals.model_validate(item) for item in fixture_data["controls"]
    ]
    cyclical_traps = [
        CompanyFundamentals.model_validate(item) for item in fixture_data["cyclical_traps"]
    ]

    expected_tickers = {row["ticker"].upper() for row in manifest}
    fixture_tickers = {c.ticker.upper() for c in graveyard_companies}
    assert expected_tickers == fixture_tickers
    assert len(expected_tickers) == 18

    for ticker in ("DHFL", "BCG", "RELCAPITAL", "CGPOWER"):
        comp = next(c for c in graveyard_companies if c.ticker == ticker)
        assert comp.auditor_flags.qualified_opinion is False
        assert comp.auditor_flags.auditor_resigned is False
        assert comp.auditor_flags.going_concern_doubt is False

    all_rows = score_fundamentals(
        "GRAVEYARD_GATE",
        graveyard_companies + control_companies + cyclical_traps,
        settings,
        target_pool_size=20,
    )
    by_ticker = {r.ticker: r for r in all_rows}

    missed = [t for t in sorted(expected_tickers) if not by_ticker[t].disqualified]
    assert missed == [], f"Graveyard blowups slipped past forensic filters: {missed}"

    false_positives = [
        c.ticker for c in control_companies if by_ticker[c.ticker.upper()].disqualified
    ]
    assert false_positives == [], (
        f"Clean control compounders falsely disqualified: {false_positives}"
    )

    assert by_ticker["BCG"].subsidiary_divergence_flag is True
    assert by_ticker["VIDEOIND"].subsidiary_divergence_flag is True
    assert by_ticker["MCLEODRUSS"].subsidiary_divergence_flag is True
    assert by_ticker["SINTEX"].governance_dilution_flag is True
    assert by_ticker["GENSOL"].governance_dilution_flag is True
    assert by_ticker["SINTEX"].is_demerger_queue is True
    assert by_ticker["SINTEX"].selection_reason == "DISQUALIFIED"
    assert by_ticker["DIVISLAB"].cwip_roce_exempt is True
    assert by_ticker["SBILIFE"].disqualified is False
    assert by_ticker["PEAK_STEEL_TRAP"].disqualified is True
    assert by_ticker["PEAK_CHEM_TRAP"].disqualified is False
    assert by_ticker["ASTRAL"].quant_rank is not None
    assert by_ticker["COFORGE"].quant_rank is not None
    assert by_ticker["PEAK_CHEM_TRAP"].quant_rank is not None
    assert by_ticker["PEAK_CHEM_TRAP"].quant_rank > by_ticker["ASTRAL"].quant_rank
    assert by_ticker["PEAK_CHEM_TRAP"].quant_rank > by_ticker["COFORGE"].quant_rank


def test_graveyard_raw_filing_parser_gate() -> None:
    settings = load_settings("config/settings.yaml")
    universe_rows = [
        {
            "ticker": "ASTRAL",
            "sector": "Capital Goods",
            "value_chain_theme": "BUILDING_MATERIALS_REALTY",
            "is_bfsi": False,
        },
        {
            "ticker": "DIVISLAB",
            "sector": "Healthcare",
            "value_chain_theme": "CDMO_API_PHARMA",
            "is_bfsi": False,
        },
        {
            "ticker": "SINTEX",
            "sector": "Textiles",
            "value_chain_theme": "TEXTILES",
            "is_bfsi": False,
        },
        {
            "ticker": "VAKRANGEE",
            "sector": "Information Technology",
            "value_chain_theme": "IT_SERVICES",
            "is_bfsi": False,
        },
    ]
    raw_local_dir = RAW_FILINGS_DIR
    companies, _notes = load_fundamentals_for_universe(
        universe_rows,
        source="local",
        as_of_date=date(2018, 6, 1),
        settings=settings,
        local_dir=raw_local_dir,
    )
    by_comp = {c.ticker: c for c in companies}
    assert set(by_comp) == {"ASTRAL", "DIVISLAB"}
    astral_fy24 = by_comp["ASTRAL"].consolidated_periods[-1]
    assert astral_fy24.revenue == pytest.approx(5640.0)
    assert astral_fy24.cfo == pytest.approx(742.0)
    assert astral_fy24.capex == pytest.approx(385.0)
    assert astral_fy24.debt == pytest.approx(110.0)
    assert astral_fy24.cash == pytest.approx(610.0)
    divi_fy24 = by_comp["DIVISLAB"].consolidated_periods[-1]
    assert divi_fy24.cfo == pytest.approx(1590.0)
    assert divi_fy24.capex == pytest.approx(1040.0)
    assert divi_fy24.cash == pytest.approx(3980.0)
    assert divi_fy24.gross_block == pytest.approx(5320.0)
    assert divi_fy24.debt == pytest.approx(0.0)
    assert divi_fy24.receivable_days == pytest.approx(89.0)
    assert by_comp["DIVISLAB"].ttm_period is not None
    assert by_comp["DIVISLAB"].ttm_period.revenue == pytest.approx(8420.0)

    from src.ingestion.corp_actions import (
        load_corp_actions_for_universe,
        parse_shareholding_xbrl_xml,
    )
    from src.ingestion.fundamentals import CompanyFundamentals, _merge_corp_actions_into_company

    ca_map, _ = load_corp_actions_for_universe(
        ["SINTEX", "VAKRANGEE"],
        source="local",
        as_of_date=date(2018, 6, 1),
        lookback_months=36,
        local_dir=raw_local_dir,
    )
    sintex_shp = parse_shareholding_xbrl_xml(
        (raw_local_dir / "shareholding_xbrl" / "SINTEX.xml").read_text(encoding="utf-8")
    )
    assert sintex_shp.pending_dilution_shares == 65_000_000.0
    assert ca_map["SINTEX"].has_recent_demerger is True
    assert ca_map["SINTEX"].equity_raises_3y == 2
    assert ca_map["VAKRANGEE"].auditor_flags.auditor_resigned is True
    assert ca_map["VAKRANGEE"].auditor_flags.qualified_opinion is False
    assert ca_map["VAKRANGEE"].auditor_flags.going_concern_doubt is False

    sintex_comp = _merge_corp_actions_into_company(
        CompanyFundamentals(ticker="SINTEX", sector="Textiles"), ca_map["SINTEX"]
    )
    vakrangee_comp = _merge_corp_actions_into_company(
        CompanyFundamentals(ticker="VAKRANGEE", sector="Information Technology"),
        ca_map["VAKRANGEE"],
    )
    rows = score_fundamentals(
        "RAW_FILING_GATE",
        [by_comp["ASTRAL"], by_comp["DIVISLAB"], sintex_comp, vakrangee_comp],
        settings,
        target_pool_size=10,
    )
    by_t = {r.ticker: r for r in rows}
    assert by_t["ASTRAL"].disqualified is False
    assert by_t["DIVISLAB"].disqualified is False
    assert by_t["DIVISLAB"].cwip_roce_exempt is True
    assert by_t["DIVISLAB"].cwip_to_gross_block == pytest.approx(1180.0 / 5320.0)
    assert by_t["DIVISLAB"].data_coverage_flags == ""
    assert by_t["SINTEX"].disqualified is True
    assert by_t["SINTEX"].is_demerger_queue is True
    assert by_t["SINTEX"].governance_dilution_flag is True
    assert by_t["VAKRANGEE"].disqualified is True
    assert "AUDITOR_QUALIFICATION_OR_RESIGNATION" in by_t["VAKRANGEE"].disqualify_reason


def test_ind_as_xbrl_rollups_segment_filter_and_screener_dual_basis(tmp_path: Path) -> None:
    from src.ingestion.fundamentals import parse_financial_xbrl_periods

    indas_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl
        xmlns:xbrli="http://www.xbrl.org/2003/instance"
        xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
        xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
        xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
      <xbrli:context id="FY24D">
        <xbrli:entity>
          <xbrli:identifier scheme="http://www.bseindia.com">INDASCO</xbrli:identifier>
          <xbrli:segment>
            <xbrldi:explicitMember dimension="in-bse-fin:ConsolidatedOrStandaloneAxis">
              in-bse-fin:ConsolidatedMember
            </xbrldi:explicitMember>
          </xbrli:segment>
        </xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2023-04-01</xbrli:startDate>
          <xbrli:endDate>2024-03-31</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:context id="FY24SegD">
        <xbrli:entity>
          <xbrli:identifier scheme="http://www.bseindia.com">INDASCO</xbrli:identifier>
          <xbrli:segment>
            <xbrldi:explicitMember dimension="in-bse-fin:ConsolidatedOrStandaloneAxis">
              in-bse-fin:ConsolidatedMember
            </xbrldi:explicitMember>
            <xbrldi:explicitMember dimension="in-bse-fin:SegmentAxis">
              in-bse-fin:ExportsSegmentMember
            </xbrldi:explicitMember>
          </xbrli:segment>
        </xbrli:entity>
        <xbrli:period>
          <xbrli:startDate>2023-04-01</xbrli:startDate>
          <xbrli:endDate>2024-03-31</xbrli:endDate>
        </xbrli:period>
      </xbrli:context>
      <xbrli:context id="FY24I">
        <xbrli:period><xbrli:instant>2024-03-31</xbrli:instant></xbrli:period>
      </xbrli:context>
      <xbrli:unit id="INR"><xbrli:measure>iso4217:INR</xbrli:measure></xbrli:unit>
      <in-bse-fin:LevelOfRoundingUsedInFinancialStatements>
        Lakhs
      </in-bse-fin:LevelOfRoundingUsedInFinancialStatements>
      <in-bse-fin:RevenueFromOperations contextRef="FY24D" unitRef="INR" decimals="-5">
        15000000000
      </in-bse-fin:RevenueFromOperations>
      <in-bse-fin:RevenueFromOperations contextRef="FY24SegD" unitRef="INR" decimals="-5">
        2000000000
      </in-bse-fin:RevenueFromOperations>
      <in-bse-fin:ProfitBeforeTax contextRef="FY24D" unitRef="INR" decimals="-5">
        2000000000
      </in-bse-fin:ProfitBeforeTax>
      <in-bse-fin:FinanceCosts contextRef="FY24D" unitRef="INR" decimals="-5">
        300000000
      </in-bse-fin:FinanceCosts>
      <in-bse-fin:DepreciationDepletionAndAmortisationExpense
          contextRef="FY24D" unitRef="INR" decimals="-5">
        500000000
      </in-bse-fin:DepreciationDepletionAndAmortisationExpense>
      <in-bse-fin:BorrowingsNoncurrent contextRef="FY24I" unitRef="INR" decimals="-5">
        1200000000
      </in-bse-fin:BorrowingsNoncurrent>
      <in-bse-fin:BorrowingsCurrent contextRef="FY24I" unitRef="INR" decimals="-5">
        400000000
      </in-bse-fin:BorrowingsCurrent>
      <in-bse-fin:EquityShareCapital contextRef="FY24I" unitRef="INR" decimals="-5">
        500000000
      </in-bse-fin:EquityShareCapital>
      <in-bse-fin:OtherEquity contextRef="FY24I" unitRef="INR" decimals="-5">
        7500000000
      </in-bse-fin:OtherEquity>
    </xbrli:xbrl>
    """
    annual, _quarterly, basis, _flags = parse_financial_xbrl_periods(indas_xml, ticker="INDASCO")
    assert basis == "CONSOLIDATED"
    assert len(annual) == 1
    assert annual[0].revenue == pytest.approx(1500.0)
    assert annual[0].ebitda == pytest.approx(280.0)
    assert annual[0].debt == pytest.approx(160.0)
    assert annual[0].equity == pytest.approx(800.0)

    screener_dir = tmp_path / "screener"
    ann_dir = tmp_path / "announcements"
    screener_dir.mkdir(parents=True)
    ann_dir.mkdir(parents=True)

    (screener_dir / "MERGCO_CONSOLIDATED.csv").write_text(
        "\n".join(
            [
                "META",
                "Symbol,MERGCO",
                "Sector,Capital Goods",
                "Current Price,500",
                "No. of Equity Shares,10000000",
                "Promoter Holding,55.0",
                "Pledged Percentage,0.0",
                "",
                "PROFIT & LOSS",
                "Report Date,Mar 2023,Mar 2024",
                "Sales +,1000,1200",
                "Sales Growth %,12,20",
                "Operating Profit,200,240",
                "Operating Profit Margin,20,20",
                "Net Profit,120,150",
                "",
                "BALANCE SHEET",
                "Report Date,Mar 2023,Mar 2024",
                "Borrowings,400,500",
                "Cash & Bank,200,300",
                "Equity Share Capital,10,10",
                "Reserves,790,990",
                "Gross Block,800,900",
                "CWIP,50,60",
                "Debtors,140,160",
                "",
                "CASH FLOW",
                "Report Date,Mar 2023,Mar 2024",
                "Cash from Operating Activity,170,210",
                "Cash from Investing Activity,-90,-110",
                "Fixed Assets Purchased,80,100",
                "",
                "RATIOS",
                "Report Date,Mar 2023,Mar 2024",
                "Debtor Days,51,49",
                "ROCE %,22,24",
            ]
        ),
        encoding="utf-8",
    )
    (screener_dir / "MERGCO_STANDALONE.csv").write_text(
        "\n".join(
            [
                "META",
                "Symbol,MERGCO",
                "",
                "PROFIT & LOSS",
                "Report Date,Mar 2023,Mar 2024",
                "Sales,800,950",
                "Operating Profit,160,190",
                "Net Profit,100,120",
                "",
                "BALANCE SHEET",
                "Report Date,Mar 2023,Mar 2024",
                "Borrowings,200,200",
                "Cash & Bank,100,120",
                "Equity Share Capital,10,10",
                "Reserves,690,790",
                "Gross Block,600,650",
                "Debtors,110,120",
                "",
                "CASH FLOW",
                "Report Date,Mar 2023,Mar 2024",
                "Cash from Operating Activity,140,165",
                "Fixed Assets Purchased,50,60",
                "",
                "RATIOS",
                "Report Date,Mar 2023,Mar 2024",
                "Debtor Days,50,46",
            ]
        ),
        encoding="utf-8",
    )
    (ann_dir / "MERGCO.json").write_text(
        json.dumps(
            [
                {
                    "an_dt": "2024-02-10",
                    "desc": "Disclosure of non-disposal undertaking (NDU) on promoter shares",
                }
            ]
        ),
        encoding="utf-8",
    )

    settings = load_settings("config/settings.yaml")
    companies, _notes = load_fundamentals_for_universe(
        [{"ticker": "MERGCO", "sector": "Capital Goods", "is_bfsi": False}],
        source="local",
        as_of_date=date(2024, 6, 1),
        settings=settings,
        local_dir=tmp_path,
    )
    assert len(companies) == 1
    comp = companies[0]
    p24 = comp.consolidated_periods[-1]
    assert p24.revenue == pytest.approx(1200.0)
    assert p24.ebitda == pytest.approx(240.0)
    assert p24.debt == pytest.approx(500.0)
    assert p24.cash == pytest.approx(300.0)
    assert p24.gross_block == pytest.approx(900.0)
    assert p24.receivables == pytest.approx(160.0)
    assert p24.cfo == pytest.approx(210.0)
    assert p24.capex == pytest.approx(100.0)
    assert p24.receivable_days == pytest.approx(49.0)
    assert len(comp.standalone_periods) == 2

    rows = score_fundamentals("DUAL_BASIS_GATE", companies, settings, target_pool_size=10)
    assert len(rows) == 1
    row = rows[0]
    assert row.subsidiary_divergence_flag is True
    assert row.ndu_encumbrance_flag is True
    assert row.data_coverage_flags == ""
