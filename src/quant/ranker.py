from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any

from pydantic import BaseModel

from src.config import QuantConfig
from src.ingestion.fundamentals import (
    AnnualFinancialPeriod,
    CompanyFundamentals,
    LenderPeriodMetrics,
)
from src.quant.accounting_guards import AccountingGuardResult
from src.quant.disqualifiers import DisqualifierResult


class QuantMetricRow(BaseModel):
    quarter_id: str
    ticker: str
    is_bfsi: bool
    is_demerger_queue: bool
    in_portfolio: bool
    sector: str
    value_chain_theme: str
    basis: str
    fully_diluted_mcap: float | None = None
    pending_dilution_pct: float = 0.0
    equity_raises_3y: int = 0
    governance_dilution_flag: bool = False
    subsidiary_divergence_flag: bool = False
    debt_divergence_pct: float | None = None
    cash_divergence_pct: float | None = None
    cwip_to_gross_block: float | None = None
    cwip_roce_exempt: bool = False
    disqualified: bool = False
    disqualify_reason: str = ""
    quality_score: float | None = None
    growth_score: float | None = None
    valuation_score: float | None = None
    reinvestment_score: float | None = None
    universe_percentile: float | None = None
    sector_percentile: float | None = None
    blended_rank_score: float | None = None
    quant_rank: int | None = None
    selected_for_shortlist: bool = False
    selection_reason: str = ""


def _safe_cagr_pct(start: float | None, end: float | None, years: int) -> float | None:
    if start is None or end is None or years <= 0 or start <= 0.0 or end <= 0.0:
        return None
    return ((end / start) ** (1.0 / years) - 1.0) * 100.0


def _compute_roce(period: AnnualFinancialPeriod) -> float | None:
    if period.roce_pct is not None:
        return period.roce_pct
    cap_emp = (period.equity or 0.0) + (period.debt or 0.0)
    if cap_emp <= 0.0 or period.ebitda is None:
        return None
    ebit_proxy = period.ebitda * 0.80
    return (ebit_proxy / cap_emp) * 100.0


def _compute_roe(period: AnnualFinancialPeriod) -> float | None:
    if period.roe_pct is not None:
        return period.roe_pct
    if period.equity is None or period.equity <= 0.0 or period.pat is None:
        return None
    return (period.pat / period.equity) * 100.0


def _sort_lender(periods: list[LenderPeriodMetrics]) -> list[LenderPeriodMetrics]:
    def _key(p: LenderPeriodMetrics) -> tuple[int, str, str]:
        if p.period_end is not None:
            return (0, p.period_end.isoformat(), p.period_label)
        return (1, p.period_label, p.period_label)

    return sorted(periods, key=_key)


def _extract_non_bfsi_raw_pillars(
    company: CompanyFundamentals,
    guard: AccountingGuardResult,
) -> dict[str, float | None]:
    periods = guard.selected_periods
    latest = periods[-1] if periods else None
    mcap = guard.fully_diluted_mcap

    roce = _compute_roce(latest) if latest else None
    roe = _compute_roe(latest) if latest else None
    op_margin = (
        (latest.ebitda / latest.revenue) * 100.0
        if latest and latest.ebitda is not None and latest.revenue and latest.revenue > 0.0
        else None
    )

    rev_cagr: float | None = None
    eps_cagr: float | None = None
    if guard.is_demerger_queue:
        # Bypass multi-year CAGR for demerger/restructuring side-queue
        rev_cagr = op_margin
        eps_cagr = roe
    elif len(periods) >= 2:
        years = min(3, len(periods) - 1)
        start_p = periods[-(years + 1)]
        rev_cagr = _safe_cagr_pct(start_p.revenue, latest.revenue if latest else None, years)
        eps_cagr = _safe_cagr_pct(
            start_p.diluted_eps, latest.diluted_eps if latest else None, years
        )
        if eps_cagr is None:
            eps_cagr = _safe_cagr_pct(start_p.pat, latest.pat if latest else None, years)

    pe: float | None = None
    if mcap is not None and latest and latest.pat is not None and latest.pat > 0.0:
        pe = mcap / latest.pat
    elif company.cmp and latest and latest.diluted_eps and latest.diluted_eps > 0.0:
        pe = company.cmp / latest.diluted_eps

    ev_ebitda: float | None = None
    if mcap is not None and latest and latest.ebitda is not None and latest.ebitda > 0.0:
        ev = mcap + (latest.debt or 0.0) - (latest.cash or 0.0)
        if ev > 0.0:
            ev_ebitda = ev / latest.ebitda

    reinvest_rate: float | None = None
    if latest:
        if latest.gross_block and latest.gross_block > 0.0 and latest.capex is not None:
            reinvest_rate = (latest.capex / latest.gross_block) * 100.0
        elif latest.cfo and latest.cfo > 0.0 and latest.capex is not None:
            reinvest_rate = (latest.capex / latest.cfo) * 100.0
    if guard.cwip_to_gross_block is not None:
        cwip_pct = guard.cwip_to_gross_block * 100.0
        reinvest_rate = (reinvest_rate + cwip_pct) / 2.0 if reinvest_rate is not None else cwip_pct

    return {
        "roce": roce,
        "roe": roe,
        "op_margin": op_margin,
        "rev_cagr": rev_cagr,
        "eps_cagr": eps_cagr,
        "pe_inv": (1.0 / pe) if pe is not None and pe > 0.0 else None,
        "ev_ebitda_inv": (1.0 / ev_ebitda) if ev_ebitda is not None and ev_ebitda > 0.0 else None,
        "reinvest": reinvest_rate,
    }


def _extract_bfsi_raw_pillars(
    company: CompanyFundamentals,
    guard: AccountingGuardResult,
) -> dict[str, float | None]:
    lperiods = _sort_lender(company.lender_periods)
    latest_l = lperiods[-1] if lperiods else None
    fin_latest = guard.selected_periods[-1] if guard.selected_periods else None
    mcap = guard.fully_diluted_mcap

    roe = latest_l.roe_pct if latest_l and latest_l.roe_pct is not None else (
        _compute_roe(fin_latest) if fin_latest else None
    )
    roa = latest_l.roa_pct if latest_l else None
    nim = latest_l.nim_pct if latest_l else None
    tier1 = latest_l.tier1_pct if latest_l else None

    adv_growth: float | None = None
    pat_growth: float | None = None
    if not guard.is_demerger_queue and len(lperiods) >= 2:
        start_l = lperiods[max(0, len(lperiods) - 4)]
        span = max(1, len(lperiods) - 1 - lperiods.index(start_l))
        adv_growth = _safe_cagr_pct(start_l.advances, latest_l.advances if latest_l else None, span)
        pat_growth = _safe_cagr_pct(
            start_l.diluted_eps, latest_l.diluted_eps if latest_l else None, span
        )
        if pat_growth is None:
            pat_growth = _safe_cagr_pct(start_l.pat, latest_l.pat if latest_l else None, span)

    net_worth = (
        latest_l.net_worth
        if latest_l and latest_l.net_worth is not None
        else (fin_latest.equity if fin_latest else None)
    )
    pb = mcap / net_worth if mcap and net_worth and net_worth > 0.0 else None

    pat_val = (
        latest_l.pat
        if latest_l and latest_l.pat is not None
        else (fin_latest.pat if fin_latest else None)
    )
    pe = mcap / pat_val if mcap and pat_val and pat_val > 0.0 else None

    internal_gen = roe
    if tier1 is not None:
        internal_gen = (roe + tier1) / 2.0 if roe is not None else tier1

    return {
        "roe": roe,
        "roa": roa,
        "nim": nim,
        "adv_growth": adv_growth,
        "pat_growth": pat_growth,
        "pb_inv": (1.0 / pb) if pb is not None and pb > 0.0 else None,
        "pe_inv": (1.0 / pe) if pe is not None and pe > 0.0 else None,
        "reinvest": internal_gen,
    }


def _percentile_ranks(values: dict[str, float | None]) -> dict[str, float]:
    valid = [(k, v) for k, v in values.items() if v is not None]
    if not valid:
        return {k: 50.0 for k in values}
    if len(valid) == 1:
        return {k: 50.0 for k in values}

    sorted_vals = sorted(v for _, v in valid)
    n = len(sorted_vals)
    result: dict[str, float] = {}
    for k, v in values.items():
        if v is None:
            result[k] = 50.0
            continue
        less = sum(1 for x in sorted_vals if x < v)
        equal = sum(1 for x in sorted_vals if x == v)
        avg_rank = less + (equal - 1) / 2.0
        result[k] = (avg_rank / (n - 1)) * 100.0
    return result


def _mean_available(scores: list[float | None]) -> float:
    valid = [s for s in scores if s is not None]
    if not valid:
        return 50.0
    return float(statistics.mean(valid))


def _score_track(
    quarter_id: str,
    entries: list[tuple[CompanyFundamentals, AccountingGuardResult, DisqualifierResult]],
    cfg: QuantConfig,
    *,
    is_bfsi: bool,
) -> list[QuantMetricRow]:
    cw = cfg.composite_weights
    survivors = [(c, g, d) for c, g, d in entries if not d.disqualified]

    raw_by_ticker: dict[str, dict[str, float | None]] = {}
    sector_by_ticker: dict[str, str] = {}
    cwip_exempt_by_ticker: dict[str, bool] = {}

    for comp, guard, _ in survivors:
        t = comp.ticker.upper()
        raw_by_ticker[t] = (
            _extract_bfsi_raw_pillars(comp, guard)
            if is_bfsi
            else _extract_non_bfsi_raw_pillars(comp, guard)
        )
        sector_by_ticker[t] = comp.sector
        cwip_exempt_by_ticker[t] = guard.cwip_roce_exempt

    if is_bfsi:
        metric_keys = (
            "roe",
            "roa",
            "nim",
            "adv_growth",
            "pat_growth",
            "pb_inv",
            "pe_inv",
            "reinvest",
        )
    else:
        metric_keys = (
            "roce",
            "roe",
            "op_margin",
            "rev_cagr",
            "eps_cagr",
            "pe_inv",
            "ev_ebitda_inv",
            "reinvest",
        )

    univ_pcts: dict[str, dict[str, float]] = {
        mk: _percentile_ranks({t: raw_by_ticker[t].get(mk) for t in raw_by_ticker})
        for mk in metric_keys
    }

    by_sector: dict[str, list[str]] = defaultdict(list)
    for t, sec in sector_by_ticker.items():
        by_sector[sec].append(t)

    sect_pcts: dict[str, dict[str, float]] = {mk: {} for mk in metric_keys}
    for _sec, tickers in by_sector.items():
        if len(tickers) < 3:
            for mk in metric_keys:
                for t in tickers:
                    sect_pcts[mk][t] = univ_pcts[mk][t]
        else:
            for mk in metric_keys:
                sub = _percentile_ranks({t: raw_by_ticker[t].get(mk) for t in tickers})
                sect_pcts[mk].update(sub)

    def _pillar_scores(
        t: str, pct_map: dict[str, dict[str, float]]
    ) -> tuple[float, float, float, float]:
        if is_bfsi:
            q = _mean_available([pct_map["roe"][t], pct_map["roa"][t], pct_map["nim"][t]])
            g = _mean_available([pct_map["adv_growth"][t], pct_map["pat_growth"][t]])
            v = _mean_available([pct_map["pb_inv"][t], pct_map["pe_inv"][t]])
            r = pct_map["reinvest"][t]
        else:
            roce_pct = pct_map["roce"][t]
            if cwip_exempt_by_ticker.get(t, False):
                roce_pct = max(roce_pct, 50.0)
            q = _mean_available([roce_pct, pct_map["roe"][t]])
            g = _mean_available([pct_map["rev_cagr"][t], pct_map["eps_cagr"][t]])
            v = _mean_available([pct_map["pe_inv"][t], pct_map["ev_ebitda_inv"][t]])
            r = pct_map["reinvest"][t]
        return q, g, v, r

    def _weighted_total(q: float, g: float, v: float, r: float) -> float:
        return (
            cw.quality_weight * q
            + cw.growth_weight * g
            + cw.valuation_weight * v
            + cw.reinvestment_weight * r
        )

    scored_rows: list[QuantMetricRow] = []
    for comp, guard, disq in entries:
        t = comp.ticker.upper()
        base_kwargs: dict[str, Any] = {
            "quarter_id": quarter_id,
            "ticker": t,
            "is_bfsi": comp.is_bfsi,
            "is_demerger_queue": guard.is_demerger_queue,
            "in_portfolio": comp.in_portfolio,
            "sector": comp.sector,
            "value_chain_theme": comp.value_chain_theme,
            "basis": guard.basis,
            "fully_diluted_mcap": guard.fully_diluted_mcap,
            "pending_dilution_pct": guard.pending_dilution_pct,
            "equity_raises_3y": guard.equity_raises_3y,
            "governance_dilution_flag": guard.governance_dilution_flag,
            "subsidiary_divergence_flag": guard.subsidiary_divergence_flag,
            "debt_divergence_pct": guard.debt_divergence_pct,
            "cash_divergence_pct": guard.cash_divergence_pct,
            "cwip_to_gross_block": guard.cwip_to_gross_block,
            "cwip_roce_exempt": guard.cwip_roce_exempt,
            "disqualified": disq.disqualified,
            "disqualify_reason": disq.primary_reason,
        }
        if disq.disqualified:
            scored_rows.append(QuantMetricRow(**base_kwargs))
            continue

        uq, ug, uv, ur = _pillar_scores(t, univ_pcts)
        sq, sg, sv, sr = _pillar_scores(t, sect_pcts)
        univ_total = _weighted_total(uq, ug, uv, ur)
        sect_total = _weighted_total(sq, sg, sv, sr)
        blended = (
            cw.universe_percentile_weight * univ_total
            + cw.sector_percentile_weight * sect_total
        )
        scored_rows.append(
            QuantMetricRow(
                **base_kwargs,
                quality_score=round(
                    cw.universe_percentile_weight * uq + cw.sector_percentile_weight * sq, 4
                ),
                growth_score=round(
                    cw.universe_percentile_weight * ug + cw.sector_percentile_weight * sg, 4
                ),
                valuation_score=round(
                    cw.universe_percentile_weight * uv + cw.sector_percentile_weight * sv, 4
                ),
                reinvestment_score=round(
                    cw.universe_percentile_weight * ur + cw.sector_percentile_weight * sr, 4
                ),
                universe_percentile=round(univ_total, 4),
                sector_percentile=round(sect_total, 4),
                blended_rank_score=round(blended, 4),
            )
        )

    return scored_rows


def rank_companies(
    quarter_id: str,
    entries: list[tuple[CompanyFundamentals, AccountingGuardResult, DisqualifierResult]],
    cfg: QuantConfig,
) -> list[QuantMetricRow]:
    non_bfsi_entries = [e for e in entries if not e[0].is_bfsi]
    bfsi_entries = [e for e in entries if e[0].is_bfsi]

    all_rows = _score_track(quarter_id, non_bfsi_entries, cfg, is_bfsi=False) + _score_track(
        quarter_id, bfsi_entries, cfg, is_bfsi=True
    )

    non_disq = sorted(
        (r for r in all_rows if not r.disqualified),
        key=lambda r: (
            -(r.blended_rank_score if r.blended_rank_score is not None else -1.0),
            r.ticker,
        ),
    )
    rank_map = {r.ticker: idx for idx, r in enumerate(non_disq, start=1)}

    ranked: list[QuantMetricRow] = []
    for row in all_rows:
        ranked.append(row.model_copy(update={"quant_rank": rank_map.get(row.ticker)}))

    ranked.sort(
        key=lambda r: (
            0 if r.quant_rank is not None else 1,
            r.quant_rank if r.quant_rank is not None else 10**9,
            r.ticker,
        )
    )
    return ranked
