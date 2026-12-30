from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

if TYPE_CHECKING:
    from src.ingestion.universe_builder import UniverseBuildResult
    from src.qualitative.pipeline import QualitativePrepResult
    from src.quant.pipeline import QuantBuildResult

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS universe_snapshots (
        quarter_id VARCHAR,
        ticker VARCHAR,
        isin VARCHAR,
        mcap_rank INTEGER,
        sector VARCHAR,
        value_chain_theme VARCHAR,
        is_bfsi BOOLEAN,
        is_demerger_queue BOOLEAN,
        in_portfolio BOOLEAN,
        PRIMARY KEY (quarter_id, ticker)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS universe_exclusions (
        quarter_id VARCHAR,
        ticker VARCHAR,
        isin VARCHAR,
        mcap_rank INTEGER,
        sector VARCHAR,
        series VARCHAR,
        listing_date DATE,
        median_60d_traded_val_cr DOUBLE,
        trading_days_observed INTEGER,
        asm_stage INTEGER,
        gsm_stage INTEGER,
        exclusion_reasons VARCHAR,
        routed_to_ipo_watchlist BOOLEAN,
        PRIMARY KEY (quarter_id, ticker)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pipeline_runs (
        run_id VARCHAR PRIMARY KEY,
        quarter_id VARCHAR,
        stage VARCHAR,
        as_of_date DATE,
        source VARCHAR,
        mcap_basis VARCHAR,
        started_at TIMESTAMP,
        finished_at TIMESTAMP,
        status VARCHAR,
        summary_json JSON,
        config_hash VARCHAR,
        frozen_until_quarter VARCHAR
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS quant_metrics (
        quarter_id VARCHAR,
        ticker VARCHAR,
        is_bfsi BOOLEAN,
        is_demerger_queue BOOLEAN,
        in_portfolio BOOLEAN,
        sector VARCHAR,
        value_chain_theme VARCHAR,
        basis VARCHAR,
        fully_diluted_mcap DOUBLE,
        pending_dilution_pct DOUBLE,
        equity_raises_3y INTEGER,
        governance_dilution_flag BOOLEAN,
        ndu_encumbrance_flag BOOLEAN,
        subsidiary_divergence_flag BOOLEAN,
        debt_divergence_pct DOUBLE,
        cash_divergence_pct DOUBLE,
        cwip_to_gross_block DOUBLE,
        cwip_roce_exempt BOOLEAN,
        disqualified BOOLEAN,
        disqualify_reason VARCHAR,
        data_coverage_flags VARCHAR,
        quality_score DOUBLE,
        growth_score DOUBLE,
        valuation_score DOUBLE,
        reinvestment_score DOUBLE,
        universe_percentile DOUBLE,
        sector_percentile DOUBLE,
        blended_rank_score DOUBLE,
        quant_rank INTEGER,
        side_queue_rank INTEGER,
        selected_for_shortlist BOOLEAN,
        selection_reason VARCHAR,
        PRIMARY KEY (quarter_id, ticker)
    )
    """,
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS config_hash VARCHAR",
    "ALTER TABLE pipeline_runs ADD COLUMN IF NOT EXISTS frozen_until_quarter VARCHAR",
    "ALTER TABLE quant_metrics ADD COLUMN IF NOT EXISTS data_coverage_flags VARCHAR",
    "ALTER TABLE quant_metrics ADD COLUMN IF NOT EXISTS side_queue_rank INTEGER",
    "ALTER TABLE quant_metrics ADD COLUMN IF NOT EXISTS ndu_encumbrance_flag BOOLEAN",
    """
    CREATE TABLE IF NOT EXISTS entity_anonymization_maps (
        quarter_id VARCHAR,
        ticker VARCHAR,
        anon_id VARCHAR,
        company_name VARCHAR,
        forward_map_json JSON,
        reverse_map_json JSON,
        PRIMARY KEY (quarter_id, ticker)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS qualitative_dossiers (
        quarter_id VARCHAR,
        ticker VARCHAR,
        anon_id VARCHAR,
        is_bfsi BOOLEAN,
        is_demerger_queue BOOLEAN,
        disclosure_tier VARCHAR,
        coverage_flags VARCHAR,
        has_annual_report BOOLEAN,
        concall_count INTEGER,
        has_investor_ppt BOOLEAN,
        has_credit_rating BOOLEAN,
        budget_status VARCHAR,
        fact_sheet_tokens INTEGER,
        dossier_tokens INTEGER,
        total_tokens INTEGER,
        was_truncated BOOLEAN,
        anonymized BOOLEAN,
        leak_count INTEGER,
        leaks VARCHAR,
        fact_sheet_json JSON,
        dossier_markdown VARCHAR,
        section_tokens_json JSON,
        warnings_json JSON,
        PRIMARY KEY (quarter_id, ticker)
    )
    """,
)


def get_connection(db_path: Path | str = "data/pipeline.duckdb") -> duckdb.DuckDBPyConnection:
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(path))


def init_schema(conn: duckdb.DuckDBPyConnection) -> None:
    for stmt in SCHEMA_STATEMENTS:
        conn.execute(stmt)


def save_universe_result(conn: duckdb.DuckDBPyConnection, result: UniverseBuildResult) -> None:
    init_schema(conn)
    quarter_id = result.quarter_id
    now = datetime.now(UTC).replace(tzinfo=None)
    run_id = f"{quarter_id}_universe_{now.strftime('%Y%m%dT%H%M%S%f')}"

    conn.begin()
    try:
        conn.execute("DELETE FROM universe_snapshots WHERE quarter_id = ?", [quarter_id])
        conn.execute("DELETE FROM universe_exclusions WHERE quarter_id = ?", [quarter_id])

        if result.survivors:
            conn.executemany(
                """
                INSERT INTO universe_snapshots (
                    quarter_id, ticker, isin, mcap_rank, sector,
                    value_chain_theme, is_bfsi, is_demerger_queue, in_portfolio
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r.quarter_id,
                        r.ticker,
                        r.isin,
                        r.mcap_rank,
                        r.sector,
                        r.value_chain_theme,
                        r.is_bfsi,
                        r.is_demerger_queue,
                        r.in_portfolio,
                    )
                    for r in result.survivors
                ],
            )

        if result.exclusions:
            conn.executemany(
                """
                INSERT INTO universe_exclusions (
                    quarter_id, ticker, isin, mcap_rank, sector, series,
                    listing_date, median_60d_traded_val_cr, trading_days_observed,
                    asm_stage, gsm_stage, exclusion_reasons, routed_to_ipo_watchlist
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        e.quarter_id,
                        e.ticker,
                        e.isin,
                        e.mcap_rank,
                        e.sector,
                        e.series,
                        e.listing_date,
                        e.median_60d_traded_val_cr,
                        e.trading_days_observed,
                        e.asm_stage,
                        e.gsm_stage,
                        ",".join(e.exclusion_reasons),
                        e.routed_to_ipo_watchlist,
                    )
                    for e in result.exclusions
                ],
            )

        conn.execute(
            """
            INSERT INTO pipeline_runs (
                run_id, quarter_id, stage, as_of_date, source, mcap_basis,
                started_at, finished_at, status, summary_json, config_hash, frozen_until_quarter
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                run_id,
                quarter_id,
                "universe",
                result.as_of_date,
                result.source,
                result.mcap_basis,
                now,
                now,
                "SUCCESS",
                json.dumps(result.summary_dict()),
                None,
                None,
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _fetch_dicts(cursor: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    columns = [desc[0] for desc in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def load_universe_snapshot(
    conn: duckdb.DuckDBPyConnection, quarter_id: str
) -> list[dict[str, Any]]:
    cursor = conn.execute(
        """
        SELECT quarter_id, ticker, isin, mcap_rank, sector,
               value_chain_theme, is_bfsi, is_demerger_queue, in_portfolio
        FROM universe_snapshots
        WHERE quarter_id = ?
        ORDER BY mcap_rank ASC, ticker ASC
        """,
        [quarter_id],
    )
    return _fetch_dicts(cursor)


def load_universe_exclusions(
    conn: duckdb.DuckDBPyConnection, quarter_id: str
) -> list[dict[str, Any]]:
    cursor = conn.execute(
        """
        SELECT quarter_id, ticker, isin, mcap_rank, sector, series,
               listing_date, median_60d_traded_val_cr, trading_days_observed,
               asm_stage, gsm_stage, exclusion_reasons, routed_to_ipo_watchlist
        FROM universe_exclusions
        WHERE quarter_id = ?
        ORDER BY mcap_rank ASC, ticker ASC
        """,
        [quarter_id],
    )
    return _fetch_dicts(cursor)


def load_ipo_watchlist(conn: duckdb.DuckDBPyConnection, quarter_id: str) -> list[dict[str, Any]]:
    cursor = conn.execute(
        """
        SELECT quarter_id, ticker, isin, mcap_rank, sector, series,
               listing_date, median_60d_traded_val_cr, trading_days_observed,
               asm_stage, gsm_stage, exclusion_reasons, routed_to_ipo_watchlist
        FROM universe_exclusions
        WHERE quarter_id = ? AND routed_to_ipo_watchlist = TRUE
        ORDER BY listing_date DESC NULLS LAST, mcap_rank ASC, ticker ASC
        """,
        [quarter_id],
    )
    return _fetch_dicts(cursor)


def diff_universe_snapshots(
    conn: duckdb.DuckDBPyConnection,
    prev_quarter_id: str,
    curr_quarter_id: str,
) -> dict[str, Any]:
    prev_rows = {r["ticker"]: r for r in load_universe_snapshot(conn, prev_quarter_id)}
    curr_rows = {r["ticker"]: r for r in load_universe_snapshot(conn, curr_quarter_id)}

    prev_tickers = set(prev_rows)
    curr_tickers = set(curr_rows)

    added = [curr_rows[t] for t in sorted(curr_tickers - prev_tickers)]
    removed = [prev_rows[t] for t in sorted(prev_tickers - curr_tickers)]
    retained = sorted(prev_tickers & curr_tickers)

    rank_movers = []
    for ticker in retained:
        old_rank = prev_rows[ticker]["mcap_rank"]
        new_rank = curr_rows[ticker]["mcap_rank"]
        delta = old_rank - new_rank
        if delta != 0:
            rank_movers.append(
                {
                    "ticker": ticker,
                    "prev_rank": old_rank,
                    "curr_rank": new_rank,
                    "rank_change": delta,
                }
            )
    rank_movers.sort(key=lambda item: (-abs(item["rank_change"]), item["ticker"]))

    return {
        "prev_quarter_id": prev_quarter_id,
        "curr_quarter_id": curr_quarter_id,
        "prev_total": len(prev_rows),
        "curr_total": len(curr_rows),
        "retained_count": len(retained),
        "added": added,
        "removed": removed,
        "rank_movers": rank_movers,
    }


def load_latest_quant_run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any] | None:
    init_schema(conn)
    cursor = conn.execute(
        """
        SELECT run_id, quarter_id, stage, as_of_date, source, mcap_basis,
               started_at, finished_at, status, summary_json, config_hash, frozen_until_quarter
        FROM pipeline_runs
        WHERE stage = 'quant' AND status = 'SUCCESS'
        ORDER BY finished_at DESC, run_id DESC
        LIMIT 1
        """
    )
    rows = _fetch_dicts(cursor)
    return rows[0] if rows else None


def save_quant_result(conn: duckdb.DuckDBPyConnection, result: QuantBuildResult) -> None:
    init_schema(conn)
    quarter_id = result.quarter_id
    now = datetime.now(UTC).replace(tzinfo=None)
    run_id = f"{quarter_id}_quant_{now.strftime('%Y%m%dT%H%M%S%f')}"

    conn.begin()
    try:
        conn.execute("DELETE FROM quant_metrics WHERE quarter_id = ?", [quarter_id])

        if result.metrics:
            conn.executemany(
                """
                INSERT INTO quant_metrics (
                    quarter_id, ticker, is_bfsi, is_demerger_queue, in_portfolio,
                    sector, value_chain_theme, basis, fully_diluted_mcap,
                    pending_dilution_pct, equity_raises_3y, governance_dilution_flag,
                    ndu_encumbrance_flag, subsidiary_divergence_flag, debt_divergence_pct,
                    cash_divergence_pct, cwip_to_gross_block, cwip_roce_exempt,
                    disqualified, disqualify_reason, data_coverage_flags, quality_score,
                    growth_score, valuation_score, reinvestment_score, universe_percentile,
                    sector_percentile, blended_rank_score, quant_rank, side_queue_rank,
                    selected_for_shortlist, selection_reason
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?
                )
                """,
                [
                    (
                        m.quarter_id,
                        m.ticker,
                        m.is_bfsi,
                        m.is_demerger_queue,
                        m.in_portfolio,
                        m.sector,
                        m.value_chain_theme,
                        m.basis,
                        m.fully_diluted_mcap,
                        m.pending_dilution_pct,
                        m.equity_raises_3y,
                        m.governance_dilution_flag,
                        m.ndu_encumbrance_flag,
                        m.subsidiary_divergence_flag,
                        m.debt_divergence_pct,
                        m.cash_divergence_pct,
                        m.cwip_to_gross_block,
                        m.cwip_roce_exempt,
                        m.disqualified,
                        m.disqualify_reason,
                        m.data_coverage_flags,
                        m.quality_score,
                        m.growth_score,
                        m.valuation_score,
                        m.reinvestment_score,
                        m.universe_percentile,
                        m.sector_percentile,
                        m.blended_rank_score,
                        m.quant_rank,
                        m.side_queue_rank,
                        m.selected_for_shortlist,
                        m.selection_reason,
                    )
                    for m in result.metrics
                ],
            )

            demerger_tickers = [m.ticker for m in result.metrics if m.is_demerger_queue]
            if demerger_tickers:
                conn.executemany(
                    """
                    UPDATE universe_snapshots
                    SET is_demerger_queue = TRUE
                    WHERE quarter_id = ? AND ticker = ?
                    """,
                    [(quarter_id, t) for t in demerger_tickers],
                )

        conn.execute(
            """
            INSERT INTO pipeline_runs (
                run_id, quarter_id, stage, as_of_date, source, mcap_basis,
                started_at, finished_at, status, summary_json, config_hash, frozen_until_quarter
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                run_id,
                quarter_id,
                "quant",
                result.as_of_date,
                result.source,
                "FULLY_DILUTED_MCAP",
                now,
                now,
                "SUCCESS",
                json.dumps(result.summary_dict()),
                result.quant_config_hash or None,
                result.frozen_until_quarter or None,
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def load_quant_metrics(
    conn: duckdb.DuckDBPyConnection,
    quarter_id: str,
    *,
    only_selected: bool = False,
) -> list[dict[str, Any]]:
    where_clause = "WHERE quarter_id = ?"
    params: list[Any] = [quarter_id]
    if only_selected:
        where_clause += " AND selected_for_shortlist = TRUE"

    cursor = conn.execute(
        f"""
        SELECT quarter_id, ticker, is_bfsi, is_demerger_queue, in_portfolio,
               sector, value_chain_theme, basis, fully_diluted_mcap,
               pending_dilution_pct, equity_raises_3y, governance_dilution_flag,
               ndu_encumbrance_flag, subsidiary_divergence_flag, debt_divergence_pct,
               cash_divergence_pct, cwip_to_gross_block, cwip_roce_exempt,
               disqualified, disqualify_reason, data_coverage_flags, quality_score,
               growth_score, valuation_score, reinvestment_score, universe_percentile,
               sector_percentile, blended_rank_score, quant_rank, side_queue_rank,
               selected_for_shortlist, selection_reason
        FROM quant_metrics
        {where_clause}
        ORDER BY quant_rank ASC NULLS LAST, side_queue_rank ASC NULLS LAST, ticker ASC
        """,
        params,
    )
    return _fetch_dicts(cursor)


def save_qualitative_result(
    conn: duckdb.DuckDBPyConnection,
    result: QualitativePrepResult,
) -> None:
    init_schema(conn)
    quarter_id = result.quarter_id
    now = datetime.now(UTC).replace(tzinfo=None)
    run_id = f"{quarter_id}_dossiers_{now.strftime('%Y%m%dT%H%M%S%f')}"

    conn.begin()
    try:
        conn.execute("DELETE FROM entity_anonymization_maps WHERE quarter_id = ?", [quarter_id])
        conn.execute("DELETE FROM qualitative_dossiers WHERE quarter_id = ?", [quarter_id])

        if result.anonymization_maps:
            conn.executemany(
                """
                INSERT INTO entity_anonymization_maps (
                    quarter_id, ticker, anon_id, company_name,
                    forward_map_json, reverse_map_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        amap.quarter_id,
                        amap.ticker,
                        amap.anon_id,
                        amap.company_name,
                        json.dumps(amap.forward_map),
                        json.dumps(amap.reverse_map),
                    )
                    for amap in result.anonymization_maps
                ],
            )

        if result.dossiers:
            conn.executemany(
                """
                INSERT INTO qualitative_dossiers (
                    quarter_id, ticker, anon_id, is_bfsi, is_demerger_queue,
                    disclosure_tier, coverage_flags, has_annual_report,
                    concall_count, has_investor_ppt, has_credit_rating,
                    budget_status, fact_sheet_tokens, dossier_tokens,
                    total_tokens, was_truncated, anonymized, leak_count,
                    leaks, fact_sheet_json, dossier_markdown,
                    section_tokens_json, warnings_json
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?
                )
                """,
                [
                    (
                        d.quarter_id,
                        d.ticker,
                        d.anon_id,
                        d.is_bfsi,
                        d.is_demerger_queue,
                        d.disclosure_tier,
                        d.coverage_flags,
                        d.has_annual_report,
                        d.concall_count,
                        d.has_investor_ppt,
                        d.has_credit_rating,
                        d.budget_status,
                        d.fact_sheet_tokens,
                        d.dossier_tokens,
                        d.total_tokens,
                        d.was_truncated,
                        d.anonymized,
                        d.leak_count,
                        d.leaks,
                        d.fact_sheet_json,
                        d.dossier_markdown,
                        json.dumps(d.section_tokens),
                        json.dumps(d.warnings),
                    )
                    for d in result.dossiers
                ],
            )

        conn.execute(
            """
            INSERT INTO pipeline_runs (
                run_id, quarter_id, stage, as_of_date, source, mcap_basis,
                started_at, finished_at, status, summary_json, config_hash, frozen_until_quarter
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                run_id,
                quarter_id,
                "dossiers",
                result.as_of_date,
                result.source,
                "QUALITATIVE_DOSSIERS",
                now,
                now,
                "SUCCESS",
                json.dumps(result.summary_dict()),
                None,
                None,
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def load_qualitative_dossiers(
    conn: duckdb.DuckDBPyConnection,
    quarter_id: str,
    *,
    disclosure_tier: str | None = None,
) -> list[dict[str, Any]]:
    init_schema(conn)
    where_clause = "WHERE quarter_id = ?"
    params: list[Any] = [quarter_id]
    if disclosure_tier is not None:
        where_clause += " AND disclosure_tier = ?"
        params.append(disclosure_tier)
    cursor = conn.execute(
        f"""
        SELECT quarter_id, ticker, anon_id, is_bfsi, is_demerger_queue,
               disclosure_tier, coverage_flags, has_annual_report,
               concall_count, has_investor_ppt, has_credit_rating,
               budget_status, fact_sheet_tokens, dossier_tokens,
               total_tokens, was_truncated, anonymized, leak_count,
               leaks, fact_sheet_json, dossier_markdown,
               section_tokens_json, warnings_json
        FROM qualitative_dossiers
        {where_clause}
        ORDER BY anon_id ASC, ticker ASC
        """,
        params,
    )
    return _fetch_dicts(cursor)


def load_anonymization_maps(
    conn: duckdb.DuckDBPyConnection,
    quarter_id: str,
) -> list[dict[str, Any]]:
    init_schema(conn)
    cursor = conn.execute(
        """
        SELECT quarter_id, ticker, anon_id, company_name,
               forward_map_json, reverse_map_json
        FROM entity_anonymization_maps
        WHERE quarter_id = ?
        ORDER BY anon_id ASC, ticker ASC
        """,
        [quarter_id],
    )
    return _fetch_dicts(cursor)
