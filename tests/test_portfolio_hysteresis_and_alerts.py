from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

from src.config import PipelineSettings, PortfolioConfig
from src.db import get_connection, load_portfolio_alerts, load_portfolio_positions
from src.portfolio.alerts import (
    classify_announcement_alerts,
    detect_pledge_delta_alerts,
    monitor_portfolio_alerts,
)
from src.portfolio.hysteresis import (
    PortfolioPosition,
    assess_indian_tax_gate,
    evaluate_portfolio_hysteresis,
    load_positions_file,
    run_portfolio_hysteresis_review,
)


def test_indian_tax_gate_stcg_months_9_to_12_and_ltcg_threshold() -> None:
    cfg = PortfolioConfig()
    pos = PortfolioPosition(
        ticker="ASTRAL",
        entry_date=date(2026, 2, 15),
        sector="Capital Goods",
        value_chain_theme="BUILDING_MATERIALS_REALTY",
        cost_basis_cr=1.0,
        current_value_cr=1.4,
        unrealized_gain_cr=0.4,
    )

    m10 = assess_indian_tax_gate(pos, as_of_date=date(2026, 12, 15), cfg=cfg)
    assert m10.tax_regime == "STCG"
    assert m10.in_tax_gate_window is True
    assert m10.tax_gate_holds_position is True
    assert m10.estimated_tax_now_cr > m10.estimated_ltcg_tax_cr
    assert m10.tax_savings_by_waiting_cr > 0.0

    m10_break = assess_indian_tax_gate(
        pos, as_of_date=date(2026, 12, 15), cfg=cfg, hard_thesis_break=True
    )
    assert m10_break.in_tax_gate_window is True
    assert m10_break.tax_gate_holds_position is False

    m13 = assess_indian_tax_gate(pos, as_of_date=date(2027, 3, 20), cfg=cfg)
    assert m13.tax_regime == "LTCG"
    assert m13.in_tax_gate_window is False
    assert m13.tax_gate_holds_position is False


def test_asymmetric_hysteresis_caps_and_hard_thesis_break_override() -> None:
    cfg = PortfolioConfig(
        max_sector_weight_pct=25.0,
        max_stocks_per_value_chain=2,
        exit_rank_threshold=45,
        exit_consecutive_quarters=2,
    )
    positions = [
        PortfolioPosition(
            ticker="HOLD_1Q_DIP",
            entry_date=date(2024, 1, 10),
            sector="Healthcare",
            value_chain_theme="CDMO_API_PHARMA",
            cost_basis_cr=1.0,
            current_value_cr=1.2,
            unrealized_gain_cr=0.2,
            consecutive_low_rank_quarters=0,
        ),
        PortfolioPosition(
            ticker="HOLD_TAX_GATE_CO",
            entry_date=date(2026, 2, 10),
            sector="Information Technology",
            value_chain_theme="IT_SERVICES",
            cost_basis_cr=1.0,
            current_value_cr=1.35,
            unrealized_gain_cr=0.35,
            consecutive_low_rank_quarters=1,
        ),
        PortfolioPosition(
            ticker="EXIT_2Q_LTCG",
            entry_date=date(2024, 6, 1),
            sector="Consumer Durables",
            value_chain_theme="CONSUMER_RETAIL",
            cost_basis_cr=1.0,
            current_value_cr=1.3,
            unrealized_gain_cr=0.3,
            consecutive_low_rank_quarters=1,
        ),
        PortfolioPosition(
            ticker="EXIT_HARD_BREAK",
            entry_date=date(2026, 2, 15),
            sector="Industrials",
            value_chain_theme="POWER_T_AND_D",
            cost_basis_cr=1.0,
            current_value_cr=1.5,
            unrealized_gain_cr=0.5,
            consecutive_low_rank_quarters=0,
        ),
        PortfolioPosition(
            ticker="THEME_HELD_1",
            entry_date=date(2024, 1, 1),
            sector="Capital Goods",
            value_chain_theme="POWER_T_AND_D",
            cost_basis_cr=1.0,
            current_value_cr=1.1,
            unrealized_gain_cr=0.1,
            consecutive_low_rank_quarters=0,
        ),
        PortfolioPosition(
            ticker="THEME_HELD_2",
            entry_date=date(2024, 1, 1),
            sector="Utilities",
            value_chain_theme="POWER_T_AND_D",
            cost_basis_cr=1.0,
            current_value_cr=1.1,
            unrealized_gain_cr=0.1,
            consecutive_low_rank_quarters=0,
        ),
    ]

    quant_rows = [
        {
            "ticker": "HOLD_1Q_DIP",
            "sector": "Healthcare",
            "value_chain_theme": "CDMO_API_PHARMA",
            "quant_rank": 60,
            "disqualified": False,
        },
        {
            "ticker": "HOLD_TAX_GATE_CO",
            "sector": "Information Technology",
            "value_chain_theme": "IT_SERVICES",
            "quant_rank": 58,
            "disqualified": False,
        },
        {
            "ticker": "EXIT_2Q_LTCG",
            "sector": "Consumer Durables",
            "value_chain_theme": "CONSUMER_RETAIL",
            "quant_rank": 65,
            "disqualified": False,
        },
        {
            "ticker": "EXIT_HARD_BREAK",
            "sector": "Industrials",
            "value_chain_theme": "POWER_T_AND_D",
            "quant_rank": 15,
            "disqualified": True,
            "disqualify_reason": "AUDITOR_QUALIFICATION_OR_RESIGNATION",
        },
        {
            "ticker": "THEME_HELD_1",
            "sector": "Capital Goods",
            "value_chain_theme": "POWER_T_AND_D",
            "quant_rank": 12,
            "disqualified": False,
        },
        {
            "ticker": "THEME_HELD_2",
            "sector": "Utilities",
            "value_chain_theme": "POWER_T_AND_D",
            "quant_rank": 14,
            "disqualified": False,
        },
        {
            "ticker": "NEW_THEME_BLOCKED",
            "sector": "Electricals",
            "value_chain_theme": "POWER_T_AND_D",
            "quant_rank": 3,
            "disqualified": False,
        },
        {
            "ticker": "NEW_CLEAN_ENTRY",
            "sector": "Chemicals",
            "value_chain_theme": "SPECIALTY_CHEMICALS",
            "quant_rank": 4,
            "disqualified": False,
        },
        {
            "ticker": "NEW_SECTOR_BLOCKED",
            "sector": "Healthcare",
            "value_chain_theme": "DIAGNOSTICS",
            "quant_rank": 5,
            "disqualified": False,
        },
    ]
    llm_rows = [
        {"ticker": "NEW_THEME_BLOCKED", "final_rank": 1, "is_finalist": True},
        {"ticker": "NEW_CLEAN_ENTRY", "final_rank": 2, "is_finalist": True},
        {"ticker": "NEW_SECTOR_BLOCKED", "final_rank": 3, "is_finalist": True},
    ]

    review = evaluate_portfolio_hysteresis(
        quarter_id="FY27_Q3",
        as_of_date=date(2026, 12, 30),
        positions=positions,
        quant_rows=quant_rows,
        llm_rows=llm_rows,
        cfg=cfg,
        manual_approved_tickers={"NEW_CLEAN_ENTRY"},
    )
    by_t = {d.ticker: d for d in review.decisions}

    assert by_t["HOLD_1Q_DIP"].action == "HOLD_HYSTERESIS_WARNING_1Q"
    assert by_t["HOLD_TAX_GATE_CO"].action == "HOLD_TAX_GATE"
    assert by_t["EXIT_2Q_LTCG"].action == "EXIT_RANK_HYSTERESIS"
    assert by_t["EXIT_HARD_BREAK"].action == "EXIT_HARD_THESIS_BREAK"
    assert by_t["NEW_THEME_BLOCKED"].action == "BLOCKED_VALUE_CHAIN_CAP"
    assert by_t["NEW_CLEAN_ENTRY"].action == "ENTER_APPROVED"
    assert by_t["NEW_SECTOR_BLOCKED"].action == "BLOCKED_SECTOR_CAP"


def test_inter_quarter_alert_monitor_detects_all_six_triggers_and_persists(tmp_path: Path) -> None:
    ann_dir = tmp_path / "announcements"
    ann_dir.mkdir(parents=True)
    events = [
        {"an_dt": "2026-12-20", "desc": "Resignation of statutory auditor citing Section 143(12)"},
        {"an_dt": "2026-12-21", "desc": "SEBI interim order restraining promoter entities"},
        {"an_dt": "2026-12-22", "desc": "Invocation of pledge on promoter equity shares"},
        {
            "an_dt": "2026-12-23",
            "desc": "Resignation of Chief Financial Officer (CFO) effective immediately",
        },
        {
            "an_dt": "2026-12-24",
            "desc": "Board approves Scheme of Arrangement for demerger of cables unit",
        },
        {
            "an_dt": "2026-12-25",
            "desc": "Preferential allotment of convertible warrants to non-promoters",
        },
        {
            "an_dt": "2026-12-26",
            "desc": "Statutory auditor issued unmodified opinion with no material uncertainty",
        },
        {"an_dt": "2026-12-27", "desc": "Release of pledge of promoter shares"},
    ]
    (ann_dir / "HOLDCO.json").write_text(json.dumps(events), encoding="utf-8")

    classified = classify_announcement_alerts(
        "HOLDCO",
        events,
        as_of_date=date(2026, 12, 30),
        lookback_days=30,
    )
    types = {a.alert_type for a in classified}
    assert types == {
        "AUDITOR_RESIGNATION",
        "SEBI_ORDER",
        "PLEDGE_SPIKE",
        "KMP_EXIT",
        "DEMERGER_RESTRUCTURING",
        "PREFERENTIAL_ALLOTMENT",
    }

    delta_alerts = detect_pledge_delta_alerts(
        {"HOLDCO": 4.0},
        {"HOLDCO": 16.5},
        as_of_date=date(2026, 12, 30),
        spike_threshold_pct=5.0,
    )
    assert len(delta_alerts) == 1
    assert delta_alerts[0].severity == "CRITICAL"

    db_path = tmp_path / "alerts.duckdb"
    settings = PipelineSettings()
    scan = monitor_portfolio_alerts(
        ["HOLDCO"],
        settings=settings,
        source="local",
        as_of_date=date(2026, 12, 30),
        local_dir=tmp_path,
        db_path=db_path,
        persist=True,
    )
    assert len(scan.alerts) == 6
    conn = get_connection(db_path)
    try:
        persisted = load_portfolio_alerts(conn, tickers=["HOLDCO"])
    finally:
        conn.close()
    assert len(persisted) == 6


def test_end_to_end_cli_dry_run_all_stages_and_benchmark(tmp_path: Path) -> None:
    local_dir = tmp_path / "dry_run_data"
    (local_dir / "docs").mkdir(parents=True)
    (local_dir / "announcements").mkdir(parents=True)

    universe_rows = [
        "ticker,isin,mcap_rank,sector,industry,series,listing_date,median_60d_traded_val_cr,trading_days_observed,asm_stage,gsm_stage"
    ]
    fund_items = []
    sectors = [
        ("Capital Goods", "POWER_T_AND_D"),
        ("Healthcare", "CDMO_API_PHARMA"),
        ("Chemicals", "SPECIALTY_CHEMICALS"),
        ("Information Technology", "IT_SERVICES"),
        ("Consumer Durables", "BUILDING_MATERIALS_REALTY"),
        ("Industrials", "EMS_ELECTRONICS"),
    ]
    for idx in range(1, 7):
        ticker = f"ALPHA{idx}"
        isin = f"INE{idx:03d}A0101{idx}"
        sec_name, theme_name = sectors[idx - 1]
        universe_rows.append(
            f"{ticker},{isin},{155 + idx * 5},{sec_name},{sec_name},EQ,2015-04-01,25.0,60,,"
        )
        fund_items.append(
            {
                "ticker": ticker,
                "sector": sec_name,
                "value_chain_theme": theme_name,
                "is_bfsi": False,
                "cmp": 500.0 + idx * 40.0,
                "basic_shares": 10000000.0,
                "promoter_holding_pct": 55.0,
                "promoter_pledge_pct": 0.0,
                "consolidated_periods": [
                    {
                        "period_label": "FY19",
                        "period_end": "2019-03-31",
                        "revenue": 700.0,
                        "ebitda": 130.0,
                        "pat": 80.0,
                        "cfo": 105.0,
                        "capex": 40.0,
                        "debt": 50.0,
                        "cash": 110.0,
                        "equity": 500.0,
                        "gross_block": 420.0,
                        "cwip": 20.0,
                        "receivable_days": 45.0,
                        "roce_pct": 21.0,
                        "roe_pct": 16.0,
                    },
                    {
                        "period_label": "FY24",
                        "period_end": "2024-03-31",
                        "revenue": 1100.0 + idx * 80.0,
                        "ebitda": 220.0 + idx * 20.0,
                        "pat": 140.0 + idx * 14.0,
                        "cfo": 185.0 + idx * 15.0,
                        "capex": 60.0,
                        "debt": 40.0,
                        "cash": 210.0,
                        "equity": 900.0,
                        "gross_block": 680.0,
                        "cwip": 45.0,
                        "receivable_days": 40.0,
                        "roce_pct": 24.0 + idx,
                        "roe_pct": 19.0 + idx,
                    },
                    {
                        "period_label": "FY25",
                        "period_end": "2025-03-31",
                        "revenue": 1300.0 + idx * 100.0,
                        "ebitda": 265.0 + idx * 25.0,
                        "pat": 175.0 + idx * 18.0,
                        "cfo": 225.0 + idx * 20.0,
                        "capex": 75.0,
                        "debt": 35.0,
                        "cash": 270.0,
                        "equity": 1080.0,
                        "gross_block": 750.0,
                        "cwip": 60.0,
                        "receivable_days": 38.0,
                        "roce_pct": 25.0 + idx,
                        "roe_pct": 20.0 + idx,
                    },
                ],
            }
        )
        tdir = local_dir / "docs" / ticker
        tdir.mkdir(parents=True)
        (tdir / "FY26_annual_report.md").write_text(
            "Management Discussion and Analysis\n"
            f"Alpha Corp {idx} delivered steady volume expansion and branded pricing power.\n\n"
            "Independent Auditor's Report\n"
            f"The auditor issued an unmodified opinion on Alpha Corp {idx} under CARO 2020.\n\n"
            "Related Party Transactions\n"
            "All transactions were strictly at arm's length with Audit Committee oversight.\n",
            encoding="utf-8",
        )
        (tdir / "Q2_FY27_concall.md").write_text(
            "Management Opening Remarks\nWelcome everyone.\n\n"
            "Moderator: We will now begin the question-and-answer session.\n"
            f"Management: Alpha Corp {idx} met guidance on schedule and maintained "
            "gross margins.\n",
            encoding="utf-8",
        )
        (tdir / "Q1_FY27_concall.md").write_text(
            "Moderator: We will now begin the question-and-answer session.\n"
            f"Management: Alpha Corp {idx} net debt declined and working capital improved.\n",
            encoding="utf-8",
        )
        (tdir / "manifest.json").write_text(
            json.dumps(
                {
                    "company_name": f"Alpha Corp {idx} Limited",
                    "isin": isin,
                    "documents": [
                        {
                            "doc_type": "annual_report",
                            "file": "FY26_annual_report.md",
                            "period_label": "FY26 AR",
                            "doc_date": "2026-06-30",
                        },
                        {
                            "doc_type": "concall",
                            "file": "Q2_FY27_concall.md",
                            "period_label": "Q2 FY27 Concall",
                            "doc_date": "2026-10-20",
                        },
                        {
                            "doc_type": "concall",
                            "file": "Q1_FY27_concall.md",
                            "period_label": "Q1 FY27 Concall",
                            "doc_date": "2026-07-20",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

    (local_dir / "universe_input.csv").write_text("\n".join(universe_rows), encoding="utf-8")
    (local_dir / "fundamentals.json").write_text(json.dumps(fund_items), encoding="utf-8")
    (local_dir / "announcements" / "ALPHA1.json").write_text(
        json.dumps(
            [{"an_dt": "2026-12-22", "desc": "Resignation of Chief Financial Officer (CFO)"}]
        ),
        encoding="utf-8",
    )

    positions_csv = tmp_path / "positions.csv"
    positions_csv.write_text(
        "ticker,entry_date,entry_price,shares,sector,value_chain_theme,cost_basis_cr,current_value_cr\n"
        "ALPHA1,2026-02-01,450,20000,Capital Goods,POWER_T_AND_D,0.9,1.15\n",
        encoding="utf-8",
    )
    loaded_pos = load_positions_file(positions_csv)
    assert len(loaded_pos) == 1

    db_path = tmp_path / "e2e.duckdb"
    export_dir = tmp_path / "exports"
    report_dir = tmp_path / "reports"

    proc = subprocess.run(
        [
            sys.executable,
            "run_quarterly.py",
            "--stage",
            "all",
            "--quarter",
            "FY27_Q3",
            "--source",
            "local",
            "--as-of",
            "2026-12-30",
            "--local-dir",
            str(local_dir),
            "--positions-file",
            str(positions_csv),
            "--db",
            str(db_path),
            "--export-dir",
            str(export_dir),
            "--report-dir",
            str(report_dir),
            "--llm-backend",
            "heuristic",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    flat_out = " ".join(proc.stdout.split())
    assert "Stage 1 Universe Summary" in flat_out
    assert "Stage 2 Quant Summary" in flat_out
    assert "Stage 3 Dossier Summary" in flat_out
    assert "Stage 3 Local LLM & Tournament Summary" in flat_out
    assert "Inter-Quarter Alert Monitor" in flat_out
    assert "Stage 4 Manual 10-Year Review Package" in flat_out
    assert "Portfolio Hysteresis & Tax-Gate Decisions" in flat_out
    assert (report_dir / "stage4_index.html").exists()
    assert (report_dir / "near_miss_audit.html").exists()
    assert len(list((report_dir / "tearsheets").glob("*.html"))) == 6
    assert (export_dir / "llm_evaluations.csv").exists()
    assert (export_dir / "portfolio_alerts.csv").exists()

    conn = get_connection(db_path)
    try:
        saved_pos = load_portfolio_positions(conn)
        saved_alerts = load_portfolio_alerts(conn)
    finally:
        conn.close()
    assert len(saved_pos) == 1
    assert len(saved_alerts) == 1
    assert saved_alerts[0]["alert_type"] == "KMP_EXIT"

    bench_proc = subprocess.run(
        [
            sys.executable,
            "run_quarterly.py",
            "--stage",
            "benchmark",
            "--quarter",
            "FY27_Q3",
            "--llm-backend",
            "heuristic",
            "--benchmark-tokens",
            "2000",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Apple Silicon MLX KV-Cache Benchmark" in bench_proc.stdout

    review_db = run_portfolio_hysteresis_review(
        quarter_id="FY27_Q3",
        settings=PipelineSettings(),
        as_of_date=date(2026, 12, 30),
        db_path=db_path,
        persist=False,
    )
    assert review_db.summary_dict()["total_decisions"] >= 1
