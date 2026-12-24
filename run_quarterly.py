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
    load_universe_snapshot,
)
from src.ingestion.universe_builder import (
    UniverseBuildResult,
    build_universe,
    export_universe_csvs,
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


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="NSE Mid/Smallcap Equity Screener — Phase 1 Universe Builder"
    )
    parser.add_argument(
        "--stage",
        choices=["universe"],
        default="universe",
        help="Pipeline stage to execute (Stage 1: universe).",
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
        help="Data source for Stage 1 universe build (default: hybrid).",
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

    if args.stage == "universe":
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


if __name__ == "__main__":
    main()
