from __future__ import annotations

import argparse
import csv
from datetime import date
from pathlib import Path

from rich.console import Console
from rich.table import Table

from src.config import load_settings
from src.db import (
    diff_universe_snapshots,
    get_connection,
    load_ipo_watchlist,
    load_qualitative_dossiers,
    load_quant_metrics,
    load_universe_snapshot,
)
from src.ingestion.universe_builder import (
    UniverseBuildResult,
    build_universe,
    export_universe_csvs,
)
from src.qualitative.pipeline import (
    QualitativePrepResult,
    build_qualitative_dossiers,
    export_qualitative_dossiers,
)
from src.quant.pipeline import (
    QuantBuildResult,
    export_quant_csvs,
    run_quant_screen,
)

console = Console()


def _load_portfolio_file(path: Path) -> set[str]:
    tickers: set[str] = set()
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                norm = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}
                ticker = norm.get("ticker") or norm.get("symbol") or ""
                if ticker:
                    tickers.add(ticker.upper())
    else:
        for line in path.read_text(encoding="utf-8").splitlines():
            cleaned = line.strip().upper()
            if cleaned:
                tickers.add(cleaned)
    return tickers


def _render_universe_summary(
    result: UniverseBuildResult,
    db_path: Path,
    *,
    show_ipo_watchlist: bool = False,
    diff_from: str | None = None,
) -> None:
    summary = result.summary_dict()

    stats = Table(title=f"Stage 1 Universe Summary — {result.quarter_id}")
    stats.add_column("Metric", style="bold")
    stats.add_column("Value", justify="right")

    stats.add_row("As-Of Date", summary["as_of_date"])
    stats.add_row("Source", summary["source"])
    stats.add_row("Market-Cap Basis", summary["mcap_basis"])
    stats.add_row("Candidates in Rank Band", str(summary["candidates_in_band"]))
    stats.add_row("Survivors Total", str(summary["survivors_total"]))
    stats.add_row("  Non-BFSI", str(summary["non_bfsi_count"]))
    stats.add_row("  BFSI", str(summary["bfsi_count"]))
    stats.add_row("  Portfolio Carryover", str(summary["portfolio_carryover_count"]))
    stats.add_row("Exclusions Total", str(summary["exclusions_total"]))
    stats.add_row("  Routed to IPO Watchlist", str(summary["ipo_watchlist_count"]))
    console.print(stats)

    if summary["provider_notes"]:
        notes_table = Table(title="Provider Notes")
        notes_table.add_column("Note", style="cyan")
        for note in summary["provider_notes"]:
            notes_table.add_row(note)
        console.print(notes_table)

    if summary["validation_warnings"]:
        warn_table = Table(title="Validation Warnings")
        warn_table.add_column("Warning", style="yellow")
        for warning in summary["validation_warnings"]:
            warn_table.add_row(warning)
        console.print(warn_table)

    reason_counts = summary["exclusion_reason_counts"]
    if reason_counts:
        exc_table = Table(title="Exclusion Breakdown")
        exc_table.add_column("Reason", style="yellow")
        exc_table.add_column("Count", justify="right")
        for reason, count in sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            exc_table.add_row(reason, str(count))
        console.print(exc_table)

    conn = get_connection(db_path)
    try:
        persisted = load_universe_snapshot(conn, result.quarter_id)
        ipo_rows = load_ipo_watchlist(conn, result.quarter_id) if show_ipo_watchlist else []
        diff_data = (
            diff_universe_snapshots(conn, diff_from, result.quarter_id) if diff_from else None
        )
    finally:
        conn.close()

    sample = Table(title=f"Sample Survivors (top 10 of {len(persisted)} persisted in {db_path})")
    sample.add_column("Rank", justify="right")
    sample.add_column("Ticker", style="cyan")
    sample.add_column("ISIN")
    sample.add_column("Sector")
    sample.add_column("Theme")
    sample.add_column("BFSI", justify="center")
    sample.add_column("Portfolio", justify="center")
    for row in persisted[:10]:
        sample.add_row(
            str(row["mcap_rank"]),
            row["ticker"],
            row["isin"],
            row["sector"],
            row["value_chain_theme"],
            "Y" if row["is_bfsi"] else "N",
            "Y" if row["in_portfolio"] else "N",
        )
    console.print(sample)

    if show_ipo_watchlist:
        ipo_table = Table(title=f"IPO Watchlist (top 20 of {len(ipo_rows)} recent listings)")
        ipo_table.add_column("Rank", justify="right")
        ipo_table.add_column("Ticker", style="magenta")
        ipo_table.add_column("Listing Date")
        ipo_table.add_column("Sector")
        ipo_table.add_column("60d Med Val (Cr)", justify="right")
        for row in ipo_rows[:20]:
            liq = row["median_60d_traded_val_cr"]
            ipo_table.add_row(
                str(row["mcap_rank"]),
                row["ticker"],
                str(row["listing_date"] or ""),
                row["sector"],
                f"{liq:.2f}" if liq is not None else "-",
            )
        console.print(ipo_table)

    if diff_data is not None:
        prev_q = diff_data["prev_quarter_id"]
        curr_q = diff_data["curr_quarter_id"]
        diff_table = Table(title=f"Snapshot Diff ({prev_q} -> {curr_q})")
        diff_table.add_column("Metric", style="bold")
        diff_table.add_column("Value", justify="right")
        diff_table.add_row("Previous Total", str(diff_data["prev_total"]))
        diff_table.add_row("Current Total", str(diff_data["curr_total"]))
        diff_table.add_row("Retained", str(diff_data["retained_count"]))
        diff_table.add_row("Added", str(len(diff_data["added"])))
        diff_table.add_row("Removed", str(len(diff_data["removed"])))
        console.print(diff_table)

        if diff_data["added"]:
            console.print(
                f"Added ({len(diff_data['added'])}): "
                + ", ".join(r["ticker"] for r in diff_data["added"][:20])
            )
        if diff_data["removed"]:
            console.print(
                f"Removed ({len(diff_data['removed'])}): "
                + ", ".join(r["ticker"] for r in diff_data["removed"][:20])
            )


def _render_quant_summary(
    result: QuantBuildResult,
    db_path: Path,
) -> None:
    summary = result.summary_dict()

    stats = Table(title=f"Stage 2 Quant Summary — {result.quarter_id}")
    stats.add_column("Metric", style="bold")
    stats.add_column("Value", justify="right")

    stats.add_row("As-Of Date", summary["as_of_date"])
    stats.add_row("Source", summary["source"])
    stats.add_row("Evaluated", str(summary["evaluated_count"]))
    stats.add_row("Survivors (Passed Forensic)", str(summary["survivors_count"]))
    stats.add_row("Disqualified", str(summary["disqualified_count"]))
    stats.add_row("Shortlisted", str(summary["shortlist_count"]))
    stats.add_row("  Non-BFSI", str(summary["shortlist_non_bfsi"]))
    stats.add_row("  BFSI", str(summary["shortlist_bfsi"]))
    stats.add_row("  Portfolio Carryover", str(summary["portfolio_carryover_count"]))
    stats.add_row("Demerger Queue", str(summary["demerger_queue_count"]))
    stats.add_row("Subsidiary Divergence Flags", str(summary["subsidiary_divergence_count"]))
    stats.add_row("Governance Dilution Flags", str(summary["governance_dilution_count"]))
    stats.add_row("NDU Encumbrance Flags", str(summary["ndu_encumbrance_count"]))
    stats.add_row("CWIP ROCE Exempt", str(summary["cwip_roce_exempt_count"]))
    stats.add_row("Missing Forensic Coverage", str(summary["missing_forensic_coverage_count"]))
    console.print(stats)

    if summary["freeze_warnings"]:
        fw_table = Table(title="Freeze Warnings")
        fw_table.add_column("Warning", style="yellow")
        for warning in summary["freeze_warnings"]:
            fw_table.add_row(warning)
        console.print(fw_table)

    if summary["provider_notes"]:
        notes_table = Table(title="Quant Provider Notes")
        notes_table.add_column("Note", style="cyan")
        for note in summary["provider_notes"][:20]:
            notes_table.add_row(note)
        console.print(notes_table)

    disq_counts = summary["disqualify_reason_counts"]
    if disq_counts:
        d_table = Table(title="Disqualifier Breakdown")
        d_table.add_column("Reason", style="red")
        d_table.add_column("Count", justify="right")
        for reason, count in sorted(disq_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            d_table.add_row(reason, str(count))
        console.print(d_table)

    sector_counts = summary["shortlist_sector_counts"]
    if sector_counts:
        s_table = Table(title="Shortlist Sector Distribution")
        s_table.add_column("Sector", style="green")
        s_table.add_column("Count", justify="right")
        for sector, count in sorted(sector_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            s_table.add_row(sector, str(count))
        console.print(s_table)

    conn = get_connection(db_path)
    try:
        shortlisted = load_quant_metrics(conn, result.quarter_id, only_selected=True)
        all_rows = load_quant_metrics(conn, result.quarter_id)
    finally:
        conn.close()

    top = Table(title=f"Shortlisted Candidates (top 15 of {len(shortlisted)} in {db_path})")
    top.add_column("Rank", justify="right")
    top.add_column("Ticker", style="cyan")
    top.add_column("Sector")
    top.add_column("Basis")
    top.add_column("Dil MCap (Cr)", justify="right")
    top.add_column("Blended Score", justify="right")
    top.add_column("BFSI", justify="center")
    top.add_column("Selection")
    for row in shortlisted[:15]:
        mcap = row["fully_diluted_mcap"]
        score = row["blended_rank_score"]
        top.add_row(
            str(row["quant_rank"]) if row["quant_rank"] is not None else "-",
            row["ticker"],
            row["sector"],
            row["basis"],
            f"{mcap:,.0f}" if mcap is not None else "-",
            f"{score:.2f}" if score is not None else "-",
            "Y" if row["is_bfsi"] else "N",
            row["selection_reason"],
        )
    console.print(top)

    demerger_rows = [r for r in all_rows if r["is_demerger_queue"]]
    if demerger_rows:
        dq_table = Table(title=f"Demerger Side-Queue ({len(demerger_rows)} tickers)")
        dq_table.add_column("SQ Rank", justify="right")
        dq_table.add_column("Ticker", style="magenta")
        dq_table.add_column("Sector")
        dq_table.add_column("Disq", justify="center")
        dq_table.add_column("Score", justify="right")
        for row in demerger_rows[:15]:
            score = row["blended_rank_score"]
            dq_table.add_row(
                str(row["side_queue_rank"]) if row["side_queue_rank"] is not None else "-",
                row["ticker"],
                row["sector"],
                "Y" if row["disqualified"] else "N",
                f"{score:.2f}" if score is not None else "-",
            )
        console.print(dq_table)


def _render_dossiers_summary(
    result: QualitativePrepResult,
    db_path: Path,
) -> None:
    summary = result.summary_dict()

    stats = Table(title=f"Stage 3 Dossier Summary — {result.quarter_id}")
    stats.add_column("Metric", style="bold")
    stats.add_column("Value", justify="right")

    stats.add_row("As-Of Date", summary["as_of_date"])
    stats.add_row("Source", summary["source"])
    stats.add_row("Evaluated", str(summary["evaluated_count"]))
    stats.add_row("  FULL Disclosure", str(summary["full_disclosure_count"]))
    stats.add_row("  PARTIAL Disclosure", str(summary["partial_disclosure_count"]))
    stats.add_row("  QUANT_ONLY_WATCH", str(summary["quant_only_watch_count"]))
    stats.add_row("Within Token Budget", str(summary["within_budget_count"]))
    stats.add_row("Below Min Budget", str(summary["below_min_budget_count"]))
    stats.add_row("Truncated to Max", str(summary["truncated_count"]))
    stats.add_row("Anonymization Leaks", str(summary["total_leaks"]))
    stats.add_row(
        "Min / Avg / Max Tokens",
        (f"{summary['min_tokens']} / {summary['avg_tokens']} / {summary['max_tokens']}"),
    )
    console.print(stats)

    if summary["provider_notes"]:
        notes_table = Table(title="Dossier Provider Notes")
        notes_table.add_column("Note", style="cyan")
        for note in summary["provider_notes"][:20]:
            notes_table.add_row(note)
        console.print(notes_table)

    conn = get_connection(db_path)
    try:
        rows = load_qualitative_dossiers(conn, result.quarter_id)
    finally:
        conn.close()

    detail = Table(title=f"Prepared Dossiers ({len(rows)} persisted in {db_path})")
    detail.add_column("Anon ID", style="cyan")
    detail.add_column("Ticker")
    detail.add_column("Tier")
    detail.add_column("AR", justify="center")
    detail.add_column("Calls", justify="right")
    detail.add_column("PPT", justify="center")
    detail.add_column("Tokens", justify="right")
    detail.add_column("Budget")
    detail.add_column("Leaks", justify="right")
    for row in rows[:20]:
        detail.add_row(
            row["anon_id"],
            row["ticker"],
            row["disclosure_tier"],
            "Y" if row["has_annual_report"] else "N",
            str(row["concall_count"]),
            "Y" if row["has_investor_ppt"] else "N",
            f"{row['total_tokens']:,}",
            row["budget_status"],
            str(row["leak_count"]),
        )
    console.print(detail)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "NSE Mid/Smallcap Equity Screener — "
            "Phase 1 Universe Builder, Phase 2 Quant Engine & Phase 3 Document Extraction"
        )
    )
    parser.add_argument(
        "--stage",
        choices=["universe", "quant", "dossiers", "all"],
        default="universe",
        help="Pipeline stage to execute (universe, quant, dossiers, or all).",
    )
    parser.add_argument(
        "--quarter",
        required=True,
        help="Quarter identifier, e.g. FY27_Q3.",
    )
    parser.add_argument(
        "--source",
        choices=["hybrid", "nse", "tapetide", "local"],
        default="hybrid",
        help="Data source for pipeline execution (default: hybrid).",
    )
    parser.add_argument(
        "--as-of",
        dest="as_of",
        default=None,
        help="Effective date (YYYY-MM-DD) for liquidity lookback and IPO age.",
    )
    parser.add_argument(
        "--local-dir",
        dest="local_dir",
        default=None,
        help="Directory containing local CSV/XLSX universe files (or local asm.csv/gsm.csv).",
    )
    parser.add_argument(
        "--portfolio-file",
        dest="portfolio_file",
        default=None,
        help="Optional CSV or newline-separated ticker file of existing holdings.",
    )
    parser.add_argument(
        "--export-dir",
        dest="export_dir",
        default=None,
        help="Optional directory to write CSV exports (survivors, splits, exclusions, IPOs).",
    )
    parser.add_argument(
        "--show-ipo-watchlist",
        action="store_true",
        help="Display top 20 recent-IPO watchlist entries.",
    )
    parser.add_argument(
        "--diff-from",
        dest="diff_from",
        default=None,
        help="Compare persisted snapshot against a prior quarter_id.",
    )
    parser.add_argument(
        "--config",
        default="config/settings.yaml",
        help="Path to settings YAML file.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Override DuckDB path from settings.yaml.",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass cached API/CSV files and re-fetch from NSE.",
    )
    parser.add_argument(
        "--target-pool",
        dest="target_pool",
        type=int,
        default=None,
        help="Optional target shortlist pool size for Stage 2 quant screening.",
    )
    parser.add_argument(
        "--tickers",
        dest="tickers",
        default=None,
        help="Optional comma-separated ticker filter for Stage 3 dossier preparation.",
    )
    parser.add_argument(
        "--no-anonymize",
        dest="no_anonymize",
        action="store_true",
        help="Disable entity anonymization when building Stage 3 qualitative dossiers.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    settings = load_settings(args.config)
    as_of = date.fromisoformat(args.as_of) if args.as_of else None
    local_dir = Path(args.local_dir) if args.local_dir else None
    db_path = Path(args.db) if args.db else Path(settings.project.db_path)

    portfolio_tickers = {
        t.strip().upper() for t in settings.universe.portfolio_holdings if t.strip()
    }
    if args.portfolio_file:
        portfolio_tickers |= _load_portfolio_file(Path(args.portfolio_file))

    if args.stage in {"universe", "all"}:
        result = build_universe(
            quarter_id=args.quarter,
            settings=settings,
            source=args.source,
            as_of_date=as_of,
            local_dir=local_dir,
            db_path=db_path,
            portfolio_tickers=portfolio_tickers,
            force_refresh=args.refresh,
        )
        if args.export_dir:
            exported = export_universe_csvs(result, Path(args.export_dir))
            for label, path in exported.items():
                console.print(f"Exported {label}: {path}")
        _render_universe_summary(
            result,
            db_path,
            show_ipo_watchlist=args.show_ipo_watchlist,
            diff_from=args.diff_from,
        )

    if args.stage in {"quant", "all"}:
        q_result = run_quant_screen(
            quarter_id=args.quarter,
            settings=settings,
            source=args.source,
            as_of_date=as_of,
            local_dir=local_dir,
            db_path=db_path,
            target_pool_size=args.target_pool,
            force_refresh=args.refresh,
        )
        if args.export_dir:
            q_exported = export_quant_csvs(q_result, Path(args.export_dir))
            for label, path in q_exported.items():
                console.print(f"Exported {label}: {path}")
        _render_quant_summary(q_result, db_path)

    if args.stage in {"dossiers", "all"}:
        ticker_filter = (
            [t.strip().upper() for t in args.tickers.split(",") if t.strip()]
            if args.tickers
            else None
        )
        d_result = build_qualitative_dossiers(
            quarter_id=args.quarter,
            settings=settings,
            source=args.source,
            as_of_date=as_of,
            local_dir=local_dir,
            db_path=db_path,
            tickers=ticker_filter,
            anonymize=False if args.no_anonymize else None,
            force_refresh=args.refresh,
        )
        if args.export_dir:
            d_exported = export_qualitative_dossiers(d_result, Path(args.export_dir))
            for label, path in d_exported.items():
                console.print(f"Exported {label}: {path}")
        _render_dossiers_summary(d_result, db_path)


if __name__ == "__main__":
    main()
