from __future__ import annotations

from collections import Counter

from src.config import QuantConfig
from src.quant.ranker import QuantMetricRow


def _sector_cap_bucket(row: QuantMetricRow) -> str:
    theme = row.value_chain_theme.strip().upper()
    if row.sector.strip().lower() == "financial services" and theme not in {
        "",
        "UNCLASSIFIED",
        "FINANCIAL_SERVICES",
    }:
        return f"{row.sector}::{theme}"
    return row.sector


def apply_sector_caps(
    rows: list[QuantMetricRow],
    cfg: QuantConfig,
    *,
    target_pool_size: int | None = None,
) -> list[QuantMetricRow]:
    if target_pool_size is None:
        pool_target = min(cfg.shortlist_target_max, max(cfg.shortlist_target_min, 50))
    else:
        pool_target = target_pool_size

    sector_counts: Counter[str] = Counter()
    results: dict[str, QuantMetricRow] = {}
    selected_count = 0

    for row in rows:
        if row.in_portfolio:
            reason = (
                "PORTFOLIO_CARRYOVER_DISQUALIFIED_ALERT"
                if row.disqualified
                else "PORTFOLIO_CARRYOVER"
            )
            results[row.ticker] = row.model_copy(
                update={"selected_for_shortlist": True, "selection_reason": reason}
            )
            sector_counts[_sector_cap_bucket(row)] += 1
            selected_count += 1

    ordered = sorted(
        (r for r in rows if r.ticker not in results),
        key=lambda r: (
            0
            if (not r.disqualified and not r.is_demerger_queue and r.quant_rank is not None)
            else 1,
            r.quant_rank if r.quant_rank is not None else 10**9,
            r.side_queue_rank if r.side_queue_rank is not None else 10**9,
            r.ticker,
        ),
    )

    for row in ordered:
        if row.disqualified:
            results[row.ticker] = row.model_copy(
                update={"selected_for_shortlist": False, "selection_reason": "DISQUALIFIED"}
            )
            continue
        if row.is_demerger_queue:
            results[row.ticker] = row.model_copy(
                update={"selected_for_shortlist": False, "selection_reason": "DEMERGER_SIDE_QUEUE"}
            )
            continue
        if selected_count >= pool_target:
            results[row.ticker] = row.model_copy(
                update={"selected_for_shortlist": False, "selection_reason": "RANK_BELOW_CUTOFF"}
            )
            continue
        bucket = _sector_cap_bucket(row)
        if sector_counts[bucket] >= cfg.sector_feeder_cap:
            results[row.ticker] = row.model_copy(
                update={"selected_for_shortlist": False, "selection_reason": "SECTOR_CAP_EXCEEDED"}
            )
            continue
        results[row.ticker] = row.model_copy(
            update={"selected_for_shortlist": True, "selection_reason": "SELECTED"}
        )
        sector_counts[bucket] += 1
        selected_count += 1

    out = list(results.values())
    out.sort(
        key=lambda r: (
            0 if r.quant_rank is not None else (1 if r.side_queue_rank is not None else 2),
            r.quant_rank
            if r.quant_rank is not None
            else (r.side_queue_rank if r.side_queue_rank is not None else 10**9),
            r.ticker,
        )
    )
    return out
