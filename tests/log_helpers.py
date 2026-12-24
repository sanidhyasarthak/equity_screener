from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("tests")


def check(label: str, actual: Any, expected: Any) -> None:
    status = "OK  " if actual == expected else "FAIL"
    log.info("  [%s] %-55s -> %r (expected %r)", status, label, actual, expected)
    assert actual == expected, f"{label}: got {actual!r}, expected {expected!r}"


def log_table(title: str, rows: list[dict[str, Any]], columns: list[str]) -> None:
    log.info("  %s (%d rows)", title, len(rows))
    log.info("    %s", " | ".join(f"{c:<14}" for c in columns))
    for row in rows:
        log.info("    %s", " | ".join(f"{str(row.get(c, '')):<14}" for c in columns))


def log_gate_result(survivors: list[Any], exclusions: list[Any], in_band: int) -> None:
    log.info("  candidates in rank band: %d", in_band)
    for s in survivors:
        log.info(
            "  KEEP     %-12s rank=%-4d bfsi=%-5s portfolio=%-5s theme=%s",
            s.ticker,
            s.mcap_rank,
            s.is_bfsi,
            s.in_portfolio,
            s.value_chain_theme,
        )
    for e in exclusions:
        watchlist = " (-> IPO watchlist)" if e.routed_to_ipo_watchlist else ""
        log.info(
            "  EXCLUDE  %-12s rank=%-4d reasons=%s%s",
            e.ticker,
            e.mcap_rank,
            ",".join(e.exclusion_reasons),
            watchlist,
        )
