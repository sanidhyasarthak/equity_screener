from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

if TYPE_CHECKING:
    from src.ingestion.universe_builder import UniverseBuildResult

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
        summary_json JSON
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
                started_at, finished_at, status, summary_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            ],
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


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
    columns = [desc[0] for desc in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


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
    columns = [desc[0] for desc in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


def load_ipo_watchlist(
    conn: duckdb.DuckDBPyConnection, quarter_id: str
) -> list[dict[str, Any]]:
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
    columns = [desc[0] for desc in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]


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
