from __future__ import annotations

import json
from pathlib import Path

from src.config import load_settings
from src.ingestion.fundamentals import CompanyFundamentals
from src.quant.pipeline import score_fundamentals

GRAVEYARD_PATH = Path("config/graveyard_tickers.json")
FIXTURES_PATH = Path("tests/fixtures/graveyard_financials.json")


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

    expected_tickers = {row["ticker"].upper() for row in manifest}
    fixture_tickers = {c.ticker.upper() for c in graveyard_companies}
    assert expected_tickers == fixture_tickers
    assert len(expected_tickers) == 18

    all_rows = score_fundamentals(
        "GRAVEYARD_GATE",
        graveyard_companies + control_companies,
        settings,
        target_pool_size=20,
    )
    by_ticker = {r.ticker: r for r in all_rows}

    missed = [
        t for t in sorted(expected_tickers) if not by_ticker[t].disqualified
    ]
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
    assert by_ticker["CTRL_PHARMA_CAPEX"].cwip_roce_exempt is True
