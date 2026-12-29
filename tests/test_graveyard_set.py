from __future__ import annotations

import json
from datetime import date
from pathlib import Path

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
    assert by_comp["ASTRAL"].consolidated_periods[-1].revenue == 5640.0
    assert by_comp["DIVISLAB"].ttm_period is not None
    assert by_comp["DIVISLAB"].ttm_period.revenue == 8420.0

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
    assert by_t["SINTEX"].disqualified is True
    assert by_t["SINTEX"].is_demerger_queue is True
    assert by_t["SINTEX"].governance_dilution_flag is True
    assert by_t["VAKRANGEE"].disqualified is True
    assert "AUDITOR_QUALIFICATION_OR_RESIGNATION" in by_t["VAKRANGEE"].disqualify_reason
