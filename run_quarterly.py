from __future__ import annotations

import argparse
import csv
import json
from datetime import date
from pathlib import Path

from rich.console import Console
from rich.table import Table

from src.config import load_settings
from src.db import (
    diff_universe_snapshots,
    get_connection,
    load_ipo_watchlist,
    load_llm_evaluations,
    load_qualitative_dossiers,
    load_quant_metrics,
    load_universe_snapshot,
)
from src.ingestion.universe_builder import (
    UniverseBuildResult,
    build_universe,
    export_universe_csvs,
)
from src.portfolio.alerts import (
    AlertScanResult,
    export_portfolio_alerts,
    monitor_portfolio_alerts,
)
from src.portfolio.hysteresis import (
    PortfolioReviewResult,
    run_portfolio_hysteresis_review,
)
from src.qualitative.eval_pipeline import (
    QualitativeEvalResult,
    export_llm_evaluations,
    run_qualitative_evaluation,
)
from src.qualitative.llm_runner import (
    MLXBenchmarkResult,
    benchmark_mlx_kv_cache,
    create_llm_backend,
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
from src.reporting.tearsheet_gen import (
    Stage4PackageResult,
    generate_stage4_package,
)

console = Console()


def _load_portfolio_file(path: Path) -> set[str]:
    tickers: set[str] = set()
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                norm = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}
                ticker = norm.get("ticker") or norm.get("symbol") or ""
                if ticker:
                    tickers.add(ticker.upper())
    elif suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        items = payload if isinstance(payload, list) else payload.get("positions", [])
        if isinstance(items, list):
            for item in items:
                if isinstance(item, str) and item.strip():
                    tickers.add(item.strip().upper())
                elif isinstance(item, dict):
                    ticker = str(item.get("ticker") or item.get("symbol") or "").strip()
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
        f"{summary['min_tokens']} / {summary['avg_tokens']} / {summary['max_tokens']}",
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


def _render_llm_summary(result: QualitativeEvalResult, db_path: Path) -> None:
    summary = result.summary_dict()
    stats = Table(title=f"Stage 3 Local LLM & Tournament Summary — {result.quarter_id}")
    stats.add_column("Metric", style="bold")
    stats.add_column("Value", justify="right")
    stats.add_row("Backend / Model", f"{summary['backend_name']} ({summary['model_id']})")
    stats.add_row("Evaluated Dossiers", str(summary["evaluated_count"]))
    stats.add_row("Skipped (QUANT_ONLY_WATCH)", str(summary["skipped_quant_only_watch"]))
    stats.add_row("Pass 1 Rubric Survivors", str(summary["pass1_survivors_count"]))
    stats.add_row("Finalists", str(summary["finalists_count"]))
    stats.add_row("Avg Verified Quotes %", f"{summary['avg_verified_quotes_pct']:.1f}%")
    stats.add_row(
        "Tournament Rounds / Matches",
        f"{summary['tournament_rounds']} / {summary['tournament_matches']}",
    )
    stats.add_row(
        "Position-Bias Splits",
        f"{summary['position_bias_splits']} ({summary['position_bias_rate']:.1f}%)",
    )
    console.print(stats)

    conn = get_connection(db_path)
    try:
        rows = load_llm_evaluations(conn, result.quarter_id)
    finally:
        conn.close()

    board = Table(title=f"Finalist Leaderboard ({len(rows)} rows persisted in {db_path})")
    board.add_column("Rank", justify="right")
    board.add_column("Ticker", style="cyan")
    board.add_column("Anon ID")
    board.add_column("Pass 1", justify="right")
    board.add_column("Elo", justify="right")
    board.add_column("W-L-T", justify="center")
    board.add_column("Quotes %", justify="right")
    board.add_column("Status")
    for row in rows[:20]:
        wlt = (
            f"{row['tournament_wins']:.0f}-{row['tournament_losses']:.0f}-"
            f"{row['tournament_ties']:.0f}"
            if row["tournament_elo"] is not None
            else "-"
        )
        status = "FINALIST" if row["is_finalist"] else (row["rejection_reason"] or "ELIMINATED")
        board.add_row(
            str(row["final_rank"]) if row["final_rank"] is not None else "-",
            row["ticker"],
            row["anon_id"],
            f"{row['pass1_score']:.1f}" if row["pass1_score"] is not None else "-",
            f"{row['tournament_elo']:.1f}" if row["tournament_elo"] is not None else "-",
            wlt,
            f"{row['verified_quotes_pct']:.0f}%",
            status[:54],
        )
    console.print(board)


def _render_stage4_summary(
    package: Stage4PackageResult,
    review: PortfolioReviewResult | None,
) -> None:
    stats = Table(title=f"Stage 4 Manual 10-Year Review Package — {package.quarter_id}")
    stats.add_column("Artifact", style="bold")
    stats.add_column("Value")
    stats.add_row("Output Directory", str(package.output_dir))
    stats.add_row("Kill-Switch Tear-Sheets", str(package.finalist_count))
    stats.add_row("Near-Misses (#13-#20)", str(package.near_miss_count))
    stats.add_row("Top Quant Rejects Audited", str(package.top_quant_rejects_count))
    if package.index_html_path:
        stats.add_row("Master Index (HTML)", str(package.index_html_path))
    if package.near_miss_html_path:
        stats.add_row("Near-Miss Audit (HTML)", str(package.near_miss_html_path))
    console.print(stats)

    if review is not None and review.decisions:
        h_table = Table(title=f"Portfolio Hysteresis & Tax-Gate Decisions — {review.quarter_id}")
        h_table.add_column("Ticker", style="cyan")
        h_table.add_column("Held", justify="center")
        h_table.add_column("Q-Rank", justify="right")
        h_table.add_column("F-Rank", justify="right")
        h_table.add_column("Action", style="bold")
        h_table.add_column("Tax")
        h_table.add_column("Reason")
        for d in review.decisions[:25]:
            tax_txt = (
                f"{d.tax_assessment.tax_regime} ({d.tax_assessment.months_held:.1f}m)"
                if d.tax_assessment
                else "-"
            )
            h_table.add_row(
                d.ticker,
                "Y" if d.in_portfolio else "N",
                str(d.quant_rank) if d.quant_rank is not None else "-",
                str(d.final_rank) if d.final_rank is not None else "-",
                d.action,
                tax_txt,
                d.reason[:64],
            )
        console.print(h_table)


def _render_alerts_summary(result: AlertScanResult) -> None:
    summary = result.summary_dict()
    stats = Table(title="Inter-Quarter Alert Monitor")
    stats.add_column("Metric", style="bold")
    stats.add_column("Value", justify="right")
    stats.add_row("As-Of Date", summary["as_of_date"])
    stats.add_row("Lookback Days", str(summary["lookback_days"]))
    stats.add_row("Monitored Holdings", str(summary["monitored_count"]))
    stats.add_row("Total Alerts", str(summary["alerts_total"]))
    stats.add_row("  CRITICAL", str(summary["critical_count"]))
    stats.add_row("  HIGH", str(summary["high_count"]))
    stats.add_row("  MEDIUM", str(summary["medium_count"]))
    console.print(stats)

    if result.alerts:
        a_table = Table(title="Detected Corporate Alerts")
        a_table.add_column("Severity", style="red")
        a_table.add_column("Ticker", style="cyan")
        a_table.add_column("Date")
        a_table.add_column("Type")
        a_table.add_column("Headline")
        for alert in result.alerts[:25]:
            a_table.add_row(
                alert.severity,
                alert.ticker,
                alert.event_date.isoformat() if alert.event_date else "-",
                alert.alert_type,
                alert.headline[:72],
            )
        console.print(a_table)


def _render_benchmark_summary(bench: MLXBenchmarkResult) -> None:
    table = Table(title=f"Apple Silicon MLX KV-Cache Benchmark — {bench.model_id}")
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Dossier Prompt Tokens", f"{bench.dossier_tokens:,}")
    table.add_row("Prefix Prefill Time (s)", f"{bench.prefill_seconds:.3f}")
    table.add_row("Prefill Throughput (tok/s)", f"{bench.prefill_tokens_per_sec:,.1f}")
    table.add_row("Avg Pass Latency (s)", f"{bench.avg_pass_seconds:.3f}")
    table.add_row(
        "KV-Cache Reused Passes", f"{bench.cache_reused_passes} / {len(bench.pass_timings)}"
    )
    if bench.peak_memory_gb is not None:
        table.add_row("Peak Unified Memory (GB)", f"{bench.peak_memory_gb:.2f}")
    console.print(table)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "NSE Mid/Smallcap Quant + Local LLM Screening Pipeline — "
            "Stages 1 to 4, Portfolio Hysteresis & Inter-Quarter Alerts"
        )
    )
    parser.add_argument(
        "--stage",
        choices=["universe", "quant", "dossiers", "llm", "report", "alerts", "benchmark", "all"],
        default="universe",
        help="Pipeline stage to execute.",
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
        help="Effective date (YYYY-MM-DD) for lookbacks, IPO age, and tax-gate calculations.",
    )
    parser.add_argument(
        "--local-dir",
        dest="local_dir",
        default=None,
        help="Directory containing local universe/quant/docs/announcement fixtures.",
    )
    parser.add_argument(
        "--portfolio-file",
        dest="portfolio_file",
        default=None,
        help="Optional CSV or newline-separated ticker file of existing holdings.",
    )
    parser.add_argument(
        "--positions-file",
        dest="positions_file",
        default=None,
        help="Optional CSV/JSON file of portfolio positions for hysteresis and tax-gate.",
    )
    parser.add_argument(
        "--export-dir",
        dest="export_dir",
        default=None,
        help="Optional directory to write CSV/JSON exports.",
    )
    parser.add_argument(
        "--report-dir",
        dest="report_dir",
        default=None,
        help="Optional directory for Stage 4 Kill-Switch Tear-Sheets and Near-Miss Audit.",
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
        help="Optional comma-separated ticker filter for dossiers/llm/alerts stages.",
    )
    parser.add_argument(
        "--no-anonymize",
        dest="no_anonymize",
        action="store_true",
        help="Disable entity anonymization when building Stage 3 qualitative dossiers.",
    )
    parser.add_argument(
        "--llm-backend",
        dest="llm_backend",
        choices=["mlx", "heuristic"],
        default=None,
        help="Override local LLM backend (mlx for Apple Silicon, heuristic for offline dry runs).",
    )
    parser.add_argument(
        "--mlx-model",
        dest="mlx_model",
        default=None,
        help="Override MLX model identifier from settings.yaml.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume Stage 3 LLM evaluation from persisted DuckDB rows for the quarter.",
    )
    parser.add_argument(
        "--alert-days",
        dest="alert_days",
        type=int,
        default=None,
        help="Lookback window in days for inter-quarter corporate alerts.",
    )
    parser.add_argument(
        "--benchmark-tokens",
        dest="benchmark_tokens",
        type=int,
        default=30000,
        help="Synthetic dossier token count for --stage benchmark.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    settings = load_settings(args.config)
    as_of = date.fromisoformat(args.as_of) if args.as_of else None
    local_dir = Path(args.local_dir) if args.local_dir else None
    db_path = Path(args.db) if args.db else Path(settings.project.db_path)
    positions_file = Path(args.positions_file) if args.positions_file else None
    ticker_filter = (
        [t.strip().upper() for t in args.tickers.split(",") if t.strip()] if args.tickers else None
    )

    portfolio_tickers = {
        t.strip().upper() for t in settings.universe.portfolio_holdings if t.strip()
    }
    if args.portfolio_file:
        portfolio_tickers |= _load_portfolio_file(Path(args.portfolio_file))
    if positions_file and positions_file.exists():
        portfolio_tickers |= _load_portfolio_file(positions_file)

    if args.stage == "benchmark":
        q_cfg = settings.qualitative
        if args.mlx_model:
            q_cfg = q_cfg.model_copy(update={"mlx_model": args.mlx_model})
        backend = create_llm_backend(q_cfg, backend_override=args.llm_backend)
        bench = benchmark_mlx_kv_cache(
            q_cfg,
            target_tokens=args.benchmark_tokens,
            backend=backend,
        )
        _render_benchmark_summary(bench)
        return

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

    if args.stage in {"llm", "all"}:
        llm_res = run_qualitative_evaluation(
            quarter_id=args.quarter,
            settings=settings,
            as_of_date=as_of,
            db_path=db_path,
            backend_override=args.llm_backend,
            model_override=args.mlx_model,
            tickers=ticker_filter,
            resume=args.resume,
        )
        if args.export_dir:
            l_exported = export_llm_evaluations(llm_res, Path(args.export_dir))
            for label, path in l_exported.items():
                console.print(f"Exported {label}: {path}")
        _render_llm_summary(llm_res, db_path)

    if args.stage in {"alerts", "all"}:
        alert_tickers = sorted(ticker_filter or portfolio_tickers)
        if alert_tickers or args.stage == "alerts":
            alert_res = monitor_portfolio_alerts(
                alert_tickers,
                settings=settings,
                source=args.source,
                as_of_date=as_of,
                lookback_days=args.alert_days,
                local_dir=local_dir,
                db_path=db_path,
                force_refresh=args.refresh,
            )
            if args.export_dir:
                a_exported = export_portfolio_alerts(alert_res, Path(args.export_dir))
                for label, path in a_exported.items():
                    console.print(f"Exported {label}: {path}")
            _render_alerts_summary(alert_res)

    if args.stage in {"report", "all"}:
        report_out = (
            Path(args.report_dir)
            if args.report_dir
            else (
                Path(args.export_dir) / "stage4_reports"
                if args.export_dir
                else Path(settings.project.processed_dir) / args.quarter / "stage4_reports"
            )
        )
        pkg = generate_stage4_package(
            quarter_id=args.quarter,
            settings=settings,
            as_of_date=as_of,
            db_path=db_path,
            output_dir=report_out,
        )
        review = run_portfolio_hysteresis_review(
            quarter_id=args.quarter,
            settings=settings,
            as_of_date=as_of,
            db_path=db_path,
            positions_file=positions_file,
        )
        _render_stage4_summary(pkg, review)


if __name__ == "__main__":
    main()
