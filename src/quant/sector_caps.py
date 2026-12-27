from __future__ import annotations

from collections import Counter

from src.config import QuantConfig
from src.quant.ranker import QuantMetricRow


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

    # Step 1: Force-include existing portfolio holdings regardless of rank/disqualifier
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
            sector_counts[row.sector] += 1
            selected_count += 1

    # Step 2: Select non-disqualified candidates in quant_rank order respecting sector cap
    ordered = sorted(
        (r for r in rows if r.ticker not in results),
        key=lambda r: (
            0 if (not r.disqualified and r.quant_rank is not None) else 1,
            r.quant_rank if r.quant_rank is not None else 10**9,
            r.ticker,
        ),
    )

    for row in ordered:
        if row.disqualified:
            results[row.ticker] = row.model_copy(
                update={"selected_for_shortlist": False, "selection_reason": "DISQUALIFIED"}
            )
            continue
        if selected_count >= pool_target:
            results[row.ticker] = row.model_copy(
                update={"selected_for_shortlist": False, "selection_reason": "RANK_BELOW_CUTOFF"}
            )
            continue
        if sector_counts[row.sector] >= cfg.sector_feeder_cap:
            results[row.ticker] = row.model_copy(
                update={"selected_for_shortlist": False, "selection_reason": "SECTOR_CAP_EXCEEDED"}
            )
            continue
        results[row.ticker] = row.model_copy(
            update={"selected_for_shortlist": True, "selection_reason": "SELECTED"}
        )
        sector_counts[row.sector] += 1
        selected_count += 1

    out = list(results.values())
    out.sort(
        key=lambda r: (
            0 if r.quant_rank is not None else 1,
            r.quant_rank if r.quant_rank is not None else 10**9,
            r.ticker,
        )
    )
    return out
