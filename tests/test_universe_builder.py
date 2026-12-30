from __future__ import annotations

import io
import zipfile
from datetime import date
from pathlib import Path

import openpyxl
import pytest

from src.config import load_settings
from src.db import (
    diff_universe_snapshots,
    get_connection,
    init_schema,
    load_ipo_watchlist,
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
    export_universe_csvs,
    load_raw_records_from_local,
    parse_surveillance_stage,
    validate_universe_snapshot,
)
from src.utils import parse_date


@pytest.fixture()
def settings():
    return load_settings("config/settings.yaml")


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
    return RawEquityRecord(**defaults)


def test_parse_surveillance_stage_roman_and_digits() -> None:
    assert parse_surveillance_stage(None) is None
    assert parse_surveillance_stage("") is None
    assert parse_surveillance_stage("NA") is None
    assert parse_surveillance_stage("Stage I") == 1
    assert parse_surveillance_stage("LTASM Stage II") == 2
    assert parse_surveillance_stage("ASM Stage III") == 3
    assert parse_surveillance_stage("Stage IV") == 4
    assert parse_surveillance_stage("GSM Stage 0") == 0
    assert parse_surveillance_stage("2") == 2
    assert parse_surveillance_stage("IV") == 4
    assert parse_surveillance_stage("III") == 3
    assert parse_surveillance_stage("LIV") == 54
    assert parse_surveillance_stage("LVIII") == 58
    assert parse_surveillance_stage("LXII") == 62
    assert parse_surveillance_stage("XXXVI") == 36


def test_parse_nse_date_formats() -> None:
    assert parse_date("15-NOV-2019") == date(2019, 11, 15)
    assert parse_date("2024-03-01") == date(2024, 3, 1)
    assert parse_date("05/12/2021") == date(2021, 12, 5)
    assert parse_date("-") is None


def test_rank_boundary_and_portfolio_carryover(settings) -> None:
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
    assert in_band == 2
    assert [s.ticker for s in survivors] == ["MID150", "SMALL500", "HELD520"]
    assert {s.ticker: s.in_portfolio for s in survivors} == {
        "MID150": False,
        "SMALL500": False,
        "HELD520": True,
    }
    assert exclusions == []


def test_liquidity_series_surveillance_and_ipo_gates(settings) -> None:
    as_of = date(2026, 12, 21)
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
    assert in_band == len(records)
    assert [s.ticker for s in survivors] == ["PASS_LIQ", "PASS_ASM1", "PASS_IPO"]

    exc_map = {e.ticker: e for e in exclusions}
    assert "LIQUIDITY_BELOW_THRESHOLD" in exc_map["FAIL_LIQ"].exclusion_reasons
    assert "LIQUIDITY_BELOW_THRESHOLD" in exc_map["FAIL_DAYS"].exclusion_reasons
    assert "NON_EQ_SERIES" in exc_map["FAIL_SERIES"].exclusion_reasons
    assert "ASM_STAGE_II_PLUS" in exc_map["FAIL_ASM2"].exclusion_reasons
    assert "ASM_STAGE_II_PLUS" in exc_map["FAIL_ASM4"].exclusion_reasons
    assert "GSM_SURVEILLANCE" in exc_map["FAIL_GSM0"].exclusion_reasons
    assert "GSM_SURVEILLANCE" in exc_map["FAIL_GSM1"].exclusion_reasons
    assert "RECENT_IPO_WATCHLIST" in exc_map["FAIL_IPO"].exclusion_reasons
    assert exc_map["FAIL_IPO"].routed_to_ipo_watchlist is True


def test_bfsi_classification_and_value_chain_themes(settings) -> None:
    cfg = settings.universe
    assert classify_bfsi("Financial Services", "Private Sector Bank", "", cfg) is True
    assert classify_bfsi("Financial Services", "Housing Finance Company", "", cfg) is True
    assert (
        classify_bfsi("Financial Services", "Non Banking Financial Company (NBFC)", "", cfg) is True
    )
    assert classify_bfsi("Financial Services", "Life Insurance", "", cfg) is True

    assert classify_bfsi("Financial Services", "Depositories, Clearing Houses", "", cfg) is False
    assert classify_bfsi("Financial Services", "Stockbroking & Allied", "", cfg) is False
    assert classify_bfsi("Financial Services", "Exchange and Data Platform", "", cfg) is False
    assert classify_bfsi("Financial Services", "Asset Management Company", "", cfg) is False
    assert classify_bfsi("Financial Services", "Ratings", "", cfg) is False

    assert assign_value_chain_theme("Capital Goods", "Heavy Electrical Equipment", "", cfg) == (
        "POWER_T_AND_D"
    )
    assert assign_value_chain_theme("Healthcare", "Pharmaceuticals", "", cfg) == "CDMO_API_PHARMA"
    assert assign_value_chain_theme("Financial Services", "Private Sector Bank", "", cfg) == (
        "LENDING_BANKS"
    )
    assert (
        assign_value_chain_theme("Capital Goods", "Capital Goods", "", cfg, ticker="MAZDOCK")
        == "CAPITAL_GOODS"
    )


def test_macro_financial_services_bfsi_split(settings) -> None:
    cfg = settings.universe
    for ticker, name in [
        ("INDUSINDBK", "IndusInd Bank Limited"),
        ("RECLTD", "REC Limited"),
        ("AUBANK", "AU Small Finance Bank Limited"),
        ("LICHSGFIN", "LIC Housing Finance Limited"),
    ]:
        assert (
            classify_bfsi(
                "Financial Services",
                "Financial Services",
                "",
                cfg,
                ticker=ticker,
                company_name=name,
            )
            is True
        )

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
        assert (
            classify_bfsi("Financial Services", "Financial Services", "", cfg, ticker=ticker)
            is False
        )
        assert (
            assign_value_chain_theme(
                "Financial Services", "Financial Services", "", cfg, ticker=ticker
            )
            == "CAPITAL_MARKETS"
        )


def test_extract_asm_map_prefers_highest_numeric_stage() -> None:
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
    assert asm["ABC"] == "Stage IV"
    assert asm["XYZ"] == "Stage II"


def test_bhavcopy_udiff_and_legacy_parsing() -> None:
    udiff_csv = (
        "TradDt,TckrSymb,SctySrs,TtlTrfVal\n"
        "2026-12-18,ALPHA,EQ,150000000\n"
        "2026-12-18,ALPHA,BE,999999999\n"
        "2026-12-18,BETA,EQ,40000000\n"
    )
    parsed = parse_bhavcopy_csv(udiff_csv, required_series="EQ")
    assert parsed == {"ALPHA": pytest.approx(15.0), "BETA": pytest.approx(4.0)}

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bhav.csv", udiff_csv)
    assert parse_bhavcopy_zip(buf.getvalue()) == parsed

    legacy_csv = "SYMBOL,SERIES,TOTTRDVAL\nGAMMA,EQ,80000000\nGAMMA,BZ,50000000\n"
    assert parse_bhavcopy_csv(legacy_csv) == {"GAMMA": pytest.approx(8.0)}


def test_equity_master_and_amfi_xlsx_parsing(tmp_path: Path) -> None:
    master_csv = (
        "SYMBOL,NAME OF COMPANY,SERIES,DATE OF LISTING,PAID UP VALUE,MARKET LOT,ISIN NUMBER\n"
        "MIDCO,Mid Co Limited,EQ,10-JAN-2018,10,1,INE111A01011\n"
    )
    master = parse_equity_master_csv(master_csv)
    assert master["MIDCO"]["isin"] == "INE111A01011"
    assert master["MIDCO"]["series"] == "EQ"

    xlsx_path = tmp_path / "amfi_mcap.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["AMFI Market Cap Report"])
    ws.append(["Sr. No.", "Company Name", "ISIN", "NSE Symbol", "Average Market Cap", "Category"])
    ws.append([155, "Mid Co Limited", "INE111A01011", "MIDCO", 35000.5, "Mid Cap"])
    wb.save(xlsx_path)

    rows = parse_amfi_file(xlsx_path)
    assert len(rows) == 1
    assert rows[0]["ticker"] == "MIDCO"
    assert rows[0]["mcap_rank"] == 155
    assert rows[0]["mcap_cr"] == pytest.approx(35000.5)


def test_parse_pr_mcap_zip() -> None:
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
    assert len(rows) == 1
    assert rows[0]["ticker"] == "LISTEDCO"
    assert rows[0]["series"] == "EQ"
    assert rows[0]["mcap_cr"] == pytest.approx(100.0)


def test_duckdb_schema_and_idempotent_persistence(tmp_path: Path, settings) -> None:
    db_path = tmp_path / "test.duckdb"
    conn = get_connection(db_path)
    try:
        init_schema(conn)
        tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
        assert {
            "universe_snapshots",
            "universe_exclusions",
            "pipeline_runs",
            "quant_metrics",
            "entity_anonymization_maps",
            "qualitative_dossiers",
            "company_fundamentals",
            "llm_evaluations",
            "portfolio_positions",
            "portfolio_alerts",
        } == tables

        snapshot_cols = [row[0] for row in conn.execute("DESCRIBE universe_snapshots").fetchall()]
        assert snapshot_cols == [
            "quarter_id",
            "ticker",
            "isin",
            "company_name",
            "mcap_rank",
            "sector",
            "value_chain_theme",
            "is_bfsi",
            "is_demerger_queue",
            "in_portfolio",
        ]

        records = [
            _make_record(ticker="KEEP", mcap_rank=160),
            _make_record(ticker="DROP", mcap_rank=161, gsm_stage=2),
        ]
        survivors, exclusions, in_band = apply_universe_gates(
            records, settings.universe, "FY27_Q3", date(2026, 12, 21)
        )
        result = UniverseBuildResult(
            quarter_id="FY27_Q3",
            as_of_date=date(2026, 12, 21),
            source="local",
            mcap_basis="LOCAL_UNIVERSE_CSV",
            total_candidates_in_band=in_band,
            survivors=survivors,
            exclusions=exclusions,
        )

        save_universe_result(conn, result)
        save_universe_result(conn, result)

        loaded = load_universe_snapshot(conn, "FY27_Q3")
        assert [r["ticker"] for r in loaded] == ["KEEP"]
        exc_tickers = [
            row[0]
            for row in conn.execute(
                "SELECT ticker FROM universe_exclusions WHERE quarter_id = ?",
                ["FY27_Q3"],
            ).fetchall()
        ]
        assert exc_tickers == ["DROP"]
    finally:
        conn.close()


def test_load_local_universe_csv(tmp_path: Path, settings) -> None:
    csv_path = tmp_path / "universe_input.csv"
    csv_path.write_text(
        "ticker,isin,series,sector,industry,mcap_rank,listing_date,"
        "median_60d_traded_val_cr,trading_days_observed,asm_stage,gsm_stage\n"
        "ALPHA,INE1,EQ,Capital Goods,Heavy Electrical,180,2016-01-01,12.5,60,,\n"
        "BETA,INE2,EQ,Financial Services,Housing Finance,181,2015-01-01,20.0,60,II,\n",
        encoding="utf-8",
    )
    records, basis = load_raw_records_from_local(tmp_path, settings.universe)
    assert basis == "LOCAL_UNIVERSE_CSV"
    assert len(records) == 2
    assert records[1].asm_stage == 2


def test_validation_ipo_watchlist_diff_and_csv_export(tmp_path: Path, settings) -> None:
    db_path = tmp_path / "phase1.duckdb"
    as_of = date(2026, 12, 21)

    q1_records = [
        _make_record(ticker="KEEP", mcap_rank=160),
        _make_record(ticker="EXIT", mcap_rank=170),
        _make_record(ticker="NEWIPO", mcap_rank=180, listing_date=date(2025, 6, 1)),
    ]
    q1_surv, q1_exc, q1_band = apply_universe_gates(q1_records, settings.universe, "FY27_Q2", as_of)
    q1_res = UniverseBuildResult(
        quarter_id="FY27_Q2",
        as_of_date=as_of,
        source="local",
        mcap_basis="LOCAL_UNIVERSE_CSV",
        total_candidates_in_band=q1_band,
        survivors=q1_surv,
        exclusions=q1_exc,
    )

    q2_records = [
        _make_record(ticker="KEEP", mcap_rank=155),
        _make_record(
            ticker="ENTER",
            mcap_rank=165,
            sector="Financial Services",
            industry="Private Sector Bank",
        ),
        _make_record(ticker="NEWIPO", mcap_rank=180, listing_date=date(2025, 6, 1)),
    ]
    q2_surv, q2_exc, q2_band = apply_universe_gates(q2_records, settings.universe, "FY27_Q3", as_of)
    q2_res = UniverseBuildResult(
        quarter_id="FY27_Q3",
        as_of_date=as_of,
        source="local",
        mcap_basis="LOCAL_UNIVERSE_CSV",
        total_candidates_in_band=q2_band,
        survivors=q2_surv,
        exclusions=q2_exc,
    )
    assert validate_universe_snapshot(q2_res, settings.universe) == []

    bad_res = q2_res.model_copy(
        update={
            "survivors": [q2_surv[0], q2_surv[0]],
            "exclusions": q2_exc,
        }
    )
    bad_warnings = validate_universe_snapshot(bad_res, settings.universe)
    assert any("DUPLICATE_SURVIVORS" in w for w in bad_warnings)

    conn = get_connection(db_path)
    try:
        save_universe_result(conn, q1_res)
        save_universe_result(conn, q2_res)

        ipo_rows = load_ipo_watchlist(conn, "FY27_Q3")
        assert [r["ticker"] for r in ipo_rows] == ["NEWIPO"]

        diff = diff_universe_snapshots(conn, "FY27_Q2", "FY27_Q3")
        assert diff["retained_count"] == 1
        assert [r["ticker"] for r in diff["added"]] == ["ENTER"]
        assert [r["ticker"] for r in diff["removed"]] == ["EXIT"]
        assert diff["rank_movers"] == [
            {"ticker": "KEEP", "prev_rank": 160, "curr_rank": 155, "rank_change": 5}
        ]
    finally:
        conn.close()

    exports = export_universe_csvs(q2_res, tmp_path / "exports")
    assert set(exports) == {"survivors", "non_bfsi", "bfsi", "exclusions", "ipo_watchlist"}
    for path in exports.values():
        assert path.exists()
    assert "ENTER" in exports["bfsi"].read_text(encoding="utf-8")
    assert "KEEP" in exports["non_bfsi"].read_text(encoding="utf-8")
    assert "NEWIPO" in exports["ipo_watchlist"].read_text(encoding="utf-8")
