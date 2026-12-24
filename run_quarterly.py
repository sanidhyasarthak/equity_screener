"""CLI runner for the NSE Mid/Smallcap Equity Screener (Phase 1 Universe Builder)."""

from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

from rich.console import Console
from rich.table import Table

from src.config import load_settings
from src.db import get_connection, load_universe_snapshot
from src.ingestion.universe_builder import UniverseBuildResult, build_universe

console = Console()


def _render_universe_summary(result: UniverseBuildResult, db_path: Path) -> None:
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
        choices=["nse", "local"],
        default="nse",
        help="Data source for Stage 1 universe build.",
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

    if args.stage == "universe":
        result = build_universe(
            quarter_id=args.quarter,
            settings=settings,
            source=args.source,
            as_of_date=as_of,
            local_dir=local_dir,
            db_path=db_path,
            force_refresh=args.refresh,
        )
        _render_universe_summary(result, db_path)


if __name__ == "__main__":
    main()
