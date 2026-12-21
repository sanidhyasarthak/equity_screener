"""Unit tests for Stage 1 DuckDB schema, NSE parsers, and universe gating.

Every test logs what it feeds in and what came back. To see those logs live:

    pytest -v --log-cli-level=INFO tests/test_universe_builder.py

Use --log-cli-level=DEBUG for full row-level detail. Without the flag the
tests run quietly as before, and logs are only shown for failing tests.
"""

from __future__ import annotations

import io
import logging
import zipfile
from datetime import date
from pathlib import Path

import openpyxl
import pytest

from src.config import load_settings
from src.db import (
    get_connection,
    init_schema,
    load_universe_exclusions,
    load_universe_snapshot,
    save_universe_result,
)
from src.ingestion.nse_client import (
    _extract_asm_map,
    parse_amfi_file,
    parse_bhavcopy_csv,
    parse_bhavcopy_zip,
    parse_equity_master_csv,
    parse_pr_mcap_zip,
)
from src.ingestion.universe_builder import (
    RawEquityRecord,
    UniverseBuildResult,
    apply_universe_gates,
    assign_value_chain_theme,
    classify_bfsi,
    load_raw_records_from_local,
    parse_nse_date,
    parse_surveillance_stage,
)

log = logging.getLogger("tests.universe_builder")


def _check(label: str, actual, expected) -> None:
    """Log one input -> actual vs expected line, then assert equality."""
    status = "OK  " if actual == expected else "FAIL"
    log.info("  [%s] %-55s -> %r (expected %r)", status, label, actual, expected)
    assert actual == expected, f"{label}: got {actual!r}, expected {expected!r}"


def _log_gate_result(survivors, exclusions, in_band) -> None:
    """Log the outcome of apply_universe_gates in a readable table."""
    log.info("  candidates in rank band: %d", in_band)
    for s in survivors:
        log.info(
            "  KEEP     %-12s rank=%-4d bfsi=%-5s portfolio=%-5s theme=%s",
            s.ticker, s.mcap_rank, s.is_bfsi, s.in_portfolio, s.value_chain_theme,
        )
    for e in exclusions:
        log.info(
            "  EXCLUDE  %-12s rank=%-4d reasons=%s%s",
            e.ticker, e.mcap_rank, ",".join(e.exclusion_reasons),
            " (-> IPO watchlist)" if e.routed_to_ipo_watchlist else "",
        )


@pytest.fixture()
def settings():
    s = load_settings("config/settings.yaml")
    u = s.universe
    log.debug(
        "settings loaded: rank %d-%d, min liquidity %.1f Cr over >=%d days, "
        "series=%s, ASM stage>=%d excluded, all GSM excluded=%s, min listing %.1f yrs",
        u.mcap_rank_min, u.mcap_rank_max, u.min_median_60d_traded_val_cr,
        u.min_trading_days_observed, u.required_series, u.exclude_asm_stage_min,
        u.exclude_all_gsm, u.min_listing_years,
    )
    return s


def _make_record(**overrides) -> RawEquityRecord:
    defaults = {
        "ticker": "TESTCO",
        "isin": "INE000A01010",
        "company_name": "Test Company Ltd",
        "series": "EQ",
        "sector": "Capital Goods",
        "industry": "Heavy Electrical Equipment",
        "mcap_rank": 250,
        "listing_date": date(2015, 5, 10),
        "median_60d_traded_val_cr": 25.0,
        "trading_days_observed": 60,
        "asm_stage": None,
        "gsm_stage": None,
    }
    defaults.update(overrides)
    rec = RawEquityRecord(**defaults)
    log.debug(
        "  input  %-12s rank=%s series=%s liq=%s Cr days=%s asm=%s gsm=%s listed=%s",
        rec.ticker, rec.mcap_rank, rec.series, rec.median_60d_traded_val_cr,
        rec.trading_days_observed, rec.asm_stage, rec.gsm_stage, rec.listing_date,
    )
    return rec


def test_parse_surveillance_stage_roman_and_digits() -> None:
    log.info("Parsing ASM/GSM stage strings (blank, Roman numerals, digits)")
    cases = [
        (None, None),
        ("", None),
        ("NA", None),
        ("Stage I", 1),
        ("LTASM Stage II", 2),
        ("ASM Stage III", 3),
        ("Stage IV", 4),
        ("GSM Stage 0", 0),
        ("2", 2),
        ("IV", 4),
        ("III", 3),
        ("LIV", 54),
        ("LVIII", 58),
        ("LXII", 62),
        ("XXXVI", 36),
    ]
    for raw, expected in cases:
        _check(f"parse_surveillance_stage({raw!r})", parse_surveillance_stage(raw), expected)


def test_parse_nse_date_formats() -> None:
    log.info("Parsing NSE date formats")
    cases = [
        ("15-NOV-2019", date(2019, 11, 15)),
        ("2024-03-01", date(2024, 3, 1)),
        ("05/12/2021", date(2021, 12, 5)),
        ("-", None),
    ]
    for raw, expected in cases:
        _check(f"parse_nse_date({raw!r})", parse_nse_date(raw), expected)


def test_rank_boundary_and_portfolio_carryover(settings) -> None:
    log.info("Rank band edges (149/150/500/501) and portfolio holding that fails every gate")
    records = [
        _make_record(ticker="LARGE149", mcap_rank=149),
        _make_record(ticker="MID150", mcap_rank=150),
        _make_record(ticker="SMALL500", mcap_rank=500),
        _make_record(ticker="MICRO501", mcap_rank=501),
        _make_record(
            ticker="HELD520",
            mcap_rank=520,
            median_60d_traded_val_cr=1.0,
            gsm_stage=1,
        ),
    ]
    survivors, exclusions, in_band = apply_universe_gates(
        records,
        settings.universe,
        quarter_id="FY27_Q3",
        as_of_date=date(2026, 12, 21),
        portfolio_tickers={"HELD520"},
    )
    _log_gate_result(survivors, exclusions, in_band)
    log.info("  (LARGE149 and MICRO501 are outside the band, so they are dropped silently)")

    _check("in-band count", in_band, 2)
    _check("survivors", [s.ticker for s in survivors], ["MID150", "SMALL500", "HELD520"])
    _check(
        "in_portfolio flags",
        {s.ticker: s.in_portfolio for s in survivors},
        {"MID150": False, "SMALL500": False, "HELD520": True},
    )
    _check("exclusions", exclusions, [])


def test_liquidity_series_surveillance_and_ipo_gates(settings) -> None:
    as_of = date(2026, 12, 21)
    log.info("Each gate on its own: liquidity, trading days, series, ASM, GSM, IPO age "
             "(as of %s)", as_of)
    records = [
        _make_record(ticker="PASS_LIQ", mcap_rank=200, median_60d_traded_val_cr=5.0),
        _make_record(ticker="FAIL_LIQ", mcap_rank=201, median_60d_traded_val_cr=4.99),
        _make_record(ticker="FAIL_DAYS", mcap_rank=202, trading_days_observed=39),
        _make_record(ticker="FAIL_SERIES", mcap_rank=203, series="BE"),
        _make_record(ticker="PASS_ASM1", mcap_rank=204, asm_stage=1),
        _make_record(ticker="FAIL_ASM2", mcap_rank=205, asm_stage=2),
        _make_record(ticker="FAIL_ASM4", mcap_rank=206, asm_stage=4),
        _make_record(ticker="FAIL_GSM0", mcap_rank=207, gsm_stage=0),
        _make_record(ticker="FAIL_GSM1", mcap_rank=208, gsm_stage=1),
        _make_record(ticker="FAIL_IPO", mcap_rank=209, listing_date=date(2024, 6, 1)),
        _make_record(ticker="PASS_IPO", mcap_rank=210, listing_date=date(2023, 12, 1)),
    ]

    survivors, exclusions, in_band = apply_universe_gates(
        records, settings.universe, quarter_id="FY27_Q3", as_of_date=as_of
    )
    _log_gate_result(survivors, exclusions, in_band)

    _check("in-band count", in_band, len(records))
    _check("survivors", [s.ticker for s in survivors], ["PASS_LIQ", "PASS_ASM1", "PASS_IPO"])

    exc_map = {e.ticker: e for e in exclusions}
    expected_reasons = {
        "FAIL_LIQ": "LIQUIDITY_BELOW_THRESHOLD",
        "FAIL_DAYS": "LIQUIDITY_BELOW_THRESHOLD",
        "FAIL_SERIES": "NON_EQ_SERIES",
        "FAIL_ASM2": "ASM_STAGE_II_PLUS",
        "FAIL_ASM4": "ASM_STAGE_II_PLUS",
        "FAIL_GSM0": "GSM_SURVEILLANCE",
        "FAIL_GSM1": "GSM_SURVEILLANCE",
        "FAIL_IPO": "RECENT_IPO_WATCHLIST",
    }
    for ticker, reason in expected_reasons.items():
        _check(f"{ticker} excluded for {reason}",
               reason in exc_map[ticker].exclusion_reasons, True)
    _check("FAIL_IPO routed to IPO watchlist", exc_map["FAIL_IPO"].routed_to_ipo_watchlist, True)


def test_bfsi_classification_and_value_chain_themes(settings) -> None:
    cfg = settings.universe
    log.info("BFSI tagging by industry text: lenders/insurers = BFSI, fee businesses = not")
    bfsi_cases = [
        ("Private Sector Bank", True),
        ("Housing Finance Company", True),
        ("Non Banking Financial Company (NBFC)", True),
        ("Life Insurance", True),
        ("Depositories, Clearing Houses", False),
        ("Stockbroking & Allied", False),
        ("Exchange and Data Platform", False),
        ("Asset Management Company", False),
        ("Ratings", False),
    ]
    for industry, expected in bfsi_cases:
        _check(f"classify_bfsi(Financial Services / {industry})",
               classify_bfsi("Financial Services", industry, "", cfg), expected)

    log.info("Value-chain theme assignment")
    theme_cases = [
        (("Capital Goods", "Heavy Electrical Equipment", ""), {}, "POWER_T_AND_D"),
        (("Healthcare", "Pharmaceuticals", ""), {}, "CDMO_API_PHARMA"),
        (("Financial Services", "Private Sector Bank", ""), {}, "LENDING_BANKS"),
        (("Capital Goods", "Capital Goods", ""), {"ticker": "MAZDOCK"}, "CAPITAL_GOODS"),
    ]
    for args, kwargs, expected in theme_cases:
        label = f"theme({args[0]} / {args[1]}{', ' + kwargs['ticker'] if kwargs else ''})"
        _check(label, assign_value_chain_theme(*args, cfg, **kwargs), expected)


def test_macro_financial_services_bfsi_split(settings) -> None:
    cfg = settings.universe
    log.info("Generic 'Financial Services' industry: lenders by name -> BFSI")
    for ticker, name in [
        ("INDUSINDBK", "IndusInd Bank Limited"),
        ("RECLTD", "REC Limited"),
        ("AUBANK", "AU Small Finance Bank Limited"),
        ("LICHSGFIN", "LIC Housing Finance Limited"),
    ]:
        _check(
            f"classify_bfsi({ticker})",
            classify_bfsi("Financial Services", "Financial Services", "", cfg, ticker=ticker,
                          company_name=name),
            True,
        )

    log.info("Excluded tickers -> not BFSI, theme CAPITAL_MARKETS")
    for ticker in [
        "CDSL",
        "CAMS",
        "KFINTECH",
        "CRISIL",
        "ANGELONE",
        "NAM-INDIA",
        "360ONE",
        "TATAINVEST",
        "POLICYBZR",
    ]:
        _check(
            f"classify_bfsi({ticker})",
            classify_bfsi("Financial Services", "Financial Services", "", cfg, ticker=ticker),
            False,
        )
        _check(
            f"theme({ticker})",
            assign_value_chain_theme(
                "Financial Services", "Financial Services", "", cfg, ticker=ticker
            ),
            "CAPITAL_MARKETS",
        )


def test_extract_asm_map_prefers_highest_numeric_stage() -> None:
    log.info("ASM payload with a stock in both long-term and short-term lists: keep highest")
    payload = {
        "longterm": {
            "data": [
                {"symbol": "ABC", "asmSurvIndicator": "Stage III"},
                {"symbol": "XYZ", "asmSurvIndicator": "Stage I"},
            ]
        },
        "shortterm": {
            "data": [
                {"symbol": "ABC", "asmSurvIndicator": "Stage IV"},
                {"symbol": "XYZ", "asmSurvIndicator": "Stage II"},
            ]
        },
    }
    asm = _extract_asm_map(payload)
    log.debug("  extracted ASM map: %s", asm)
    _check("ABC (III long-term, IV short-term)", asm["ABC"], "Stage IV")
    _check("XYZ (I long-term, II short-term)", asm["XYZ"], "Stage II")


def test_bhavcopy_udiff_and_legacy_parsing() -> None:
    log.info("Bhavcopy parsing: UDiFF CSV, same CSV zipped, legacy CSV (values in Rs -> Cr)")
    udiff_csv = (
        "TradDt,TckrSymb,SctySrs,TtlTrfVal\n"
        "2026-12-18,ALPHA,EQ,150000000\n"
        "2026-12-18,ALPHA,BE,999999999\n"
        "2026-12-18,BETA,EQ,40000000\n"
    )
    parsed = parse_bhavcopy_csv(udiff_csv, required_series="EQ")
    log.info("  UDiFF parsed (BE row ignored): %s", parsed)
    assert parsed == {"ALPHA": pytest.approx(15.0), "BETA": pytest.approx(4.0)}

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bhav.csv", udiff_csv)
    _check("zipped UDiFF matches CSV", parse_bhavcopy_zip(buf.getvalue()), parsed)

    legacy_csv = "SYMBOL,SERIES,TOTTRDVAL\nGAMMA,EQ,80000000\nGAMMA,BZ,50000000\n"
    legacy = parse_bhavcopy_csv(legacy_csv)
    log.info("  legacy parsed (BZ row ignored): %s", legacy)
    assert legacy == {"GAMMA": pytest.approx(8.0)}


def test_equity_master_and_amfi_xlsx_parsing(tmp_path: Path) -> None:
    log.info("Equity master CSV and AMFI Excel parsing")
    master_csv = (
        "SYMBOL,NAME OF COMPANY,SERIES,DATE OF LISTING,PAID UP VALUE,MARKET LOT,ISIN NUMBER\n"
        "MIDCO,Mid Co Limited,EQ,10-JAN-2018,10,1,INE111A01011\n"
    )
    master = parse_equity_master_csv(master_csv)
    log.debug("  equity master: %s", master)
    _check("MIDCO isin", master["MIDCO"]["isin"], "INE111A01011")
    _check("MIDCO series", master["MIDCO"]["series"], "EQ")

    xlsx_path = tmp_path / "amfi_mcap.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["AMFI Market Cap Report"])
    ws.append(["Sr. No.", "Company Name", "ISIN", "NSE Symbol", "Average Market Cap", "Category"])
    ws.append([155, "Mid Co Limited", "INE111A01011", "MIDCO", 35000.5, "Mid Cap"])
    wb.save(xlsx_path)
    log.debug("  wrote test AMFI workbook to %s", xlsx_path)

    rows = parse_amfi_file(xlsx_path)
    log.info("  AMFI rows parsed: %s", rows)
    _check("AMFI row count", len(rows), 1)
    _check("AMFI ticker", rows[0]["ticker"], "MIDCO")
    _check("AMFI rank", rows[0]["mcap_rank"], 155)
    assert rows[0]["mcap_cr"] == pytest.approx(35000.5)


def test_parse_pr_mcap_zip() -> None:
    log.info("NSE PR market-cap zip: keep Listed only, prefer EQ row, Rs -> Cr")
    mcap_csv = (
        "Trade Date,Symbol,Series,Security Name,Category,Last Trade Date,"
        "Face Value(Rs.),Issue Size,Close Price/Paid up value(Rs.),Market Cap(Rs.)\n"
        "18 DEC 2026,LISTEDCO,EQ,Listed Co,Listed,18 DEC 2026,10,1000,100,1000000000\n"
        "18 DEC 2026,PERMCO,EQ,Permitted Co,Permitted,18 DEC 2026,10,1000,100,2000000000\n"
        "18 DEC 2026,LISTEDCO,BE,Listed Co BE,Listed,18 DEC 2026,10,1000,100,900000000\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mcap18122026.csv", mcap_csv)
    rows = parse_pr_mcap_zip(buf.getvalue())
    log.info("  parsed rows (PERMCO dropped as 'Permitted'): %s", rows)
    _check("row count", len(rows), 1)
    _check("ticker", rows[0]["ticker"], "LISTEDCO")
    _check("series", rows[0]["series"], "EQ")
    assert rows[0]["mcap_cr"] == pytest.approx(100.0)


def test_duckdb_schema_and_idempotent_persistence(tmp_path: Path, settings) -> None:
    db_path = tmp_path / "test.duckdb"
    log.info("DuckDB schema + saving the same quarter twice (no duplicates) at %s", db_path)
    conn = get_connection(db_path)
    try:
        init_schema(conn)
        tables = {
            row[0]
            for row in conn.execute("SHOW TABLES").fetchall()
        }
        log.info("  tables created: %s", sorted(tables))
        _check(
            "required tables present",
            {
                "universe_snapshots",
                "quant_metrics",
                "llm_evaluations",
                "universe_exclusions",
                "pipeline_runs",
            }.issubset(tables),
            True,
        )

        snapshot_cols = [
            row[0] for row in conn.execute("DESCRIBE universe_snapshots").fetchall()
        ]
        _check(
            "universe_snapshots columns",
            snapshot_cols,
            [
                "quarter_id",
                "ticker",
                "isin",
                "mcap_rank",
                "sector",
                "value_chain_theme",
                "is_bfsi",
                "is_demerger_queue",
                "in_portfolio",
            ],
        )

        records = [
            _make_record(ticker="KEEP", mcap_rank=160),
            _make_record(ticker="DROP", mcap_rank=161, gsm_stage=2),
        ]
        survivors, exclusions, in_band = apply_universe_gates(
            records, settings.universe, "FY27_Q3", date(2026, 12, 21)
        )
        _log_gate_result(survivors, exclusions, in_band)
        result = UniverseBuildResult(
            quarter_id="FY27_Q3",
            as_of_date=date(2026, 12, 21),
            source="local",
            mcap_basis="LOCAL_UNIVERSE_CSV",
            total_candidates_in_band=in_band,
            survivors=survivors,
            exclusions=exclusions,
        )

        log.info("  saving FY27_Q3 twice")
        save_universe_result(conn, result)
        save_universe_result(conn, result)

        loaded = load_universe_snapshot(conn, "FY27_Q3")
        _check("snapshot rows after 2 saves", [r["ticker"] for r in loaded], ["KEEP"])
        exc_loaded = load_universe_exclusions(conn, "FY27_Q3")
        _check("exclusion rows after 2 saves", [r["ticker"] for r in exc_loaded], ["DROP"])
        runs = conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0]
        log.info("  pipeline_runs rows logged: %d", runs)
    finally:
        conn.close()


def test_load_local_universe_csv(tmp_path: Path, settings) -> None:
    log.info("Loading a local universe_input.csv")
    csv_path = tmp_path / "universe_input.csv"
    csv_path.write_text(
        "ticker,isin,series,sector,industry,mcap_rank,listing_date,"
        "median_60d_traded_val_cr,trading_days_observed,asm_stage,gsm_stage\n"
        "ALPHA,INE1,EQ,Capital Goods,Heavy Electrical,180,2016-01-01,12.5,60,,\n"
        "BETA,INE2,EQ,Financial Services,Housing Finance,181,2015-01-01,20.0,60,II,\n",
        encoding="utf-8",
    )
    records, basis = load_raw_records_from_local(tmp_path, settings.universe)
    for r in records:
        log.info("  loaded %-6s rank=%s asm=%s liq=%s Cr", r.ticker, r.mcap_rank,
                 r.asm_stage, r.median_60d_traded_val_cr)
    _check("mcap basis", basis, "LOCAL_UNIVERSE_CSV")
    _check("record count", len(records), 2)
    _check("BETA asm_stage ('II' -> 2)", records[1].asm_stage, 2)
