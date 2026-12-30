from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any

from pydantic import BaseModel

from src.config import QuantConfig
from src.ingestion.fundamentals import (
    AnnualFinancialPeriod,
    CompanyFundamentals,
)
from src.quant.accounting_guards import AccountingGuardResult
from src.quant.disqualifiers import DisqualifierResult, classify_bfsi_subsector
from src.utils import sort_periods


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
    ndu_encumbrance_flag: bool = False
    subsidiary_divergence_flag: bool = False
    debt_divergence_pct: float | None = None
    cash_divergence_pct: float | None = None
    cwip_to_gross_block: float | None = None
    cwip_roce_exempt: bool = False
    disqualified: bool = False
    disqualify_reason: str = ""
    data_coverage_flags: str = ""
    quality_score: float | None = None
    growth_score: float | None = None
    valuation_score: float | None = None
    reinvestment_score: float | None = None
    universe_percentile: float | None = None
    sector_percentile: float | None = None
    blended_rank_score: float | None = None
    quant_rank: int | None = None
    side_queue_rank: int | None = None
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
    if len(periods) >= 2:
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
    lperiods = sort_periods(company.lender_periods)
    latest_l = lperiods[-1] if lperiods else None
    periods = guard.selected_periods
    fin_latest = periods[-1] if periods else None
    mcap = guard.fully_diluted_mcap
    subsector = classify_bfsi_subsector(company)

    roe = (
        latest_l.roe_pct
        if latest_l and latest_l.roe_pct is not None
        else (_compute_roe(fin_latest) if fin_latest else None)
    )
    roa = latest_l.roa_pct if latest_l else None
    nim = latest_l.nim_pct if latest_l else None
    tier1 = latest_l.tier1_pct if latest_l else None

    adv_growth: float | None = None
    pat_growth: float | None = None
    if subsector == "INSURANCE" and len(periods) >= 2:
        years = min(3, len(periods) - 1)
        start_p = periods[-(years + 1)]
        adv_growth = _safe_cagr_pct(
            start_p.revenue, fin_latest.revenue if fin_latest else None, years
        )
        pat_growth = _safe_cagr_pct(
            start_p.diluted_eps, fin_latest.diluted_eps if fin_latest else None, years
        )
        if pat_growth is None:
            pat_growth = _safe_cagr_pct(start_p.pat, fin_latest.pat if fin_latest else None, years)
    elif len(lperiods) >= 2:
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


def _extract_demerger_raw_pillars(
    company: CompanyFundamentals,
    guard: AccountingGuardResult,
) -> dict[str, float | None]:
    mcap = guard.fully_diluted_mcap
    if company.is_bfsi:
        lperiods = sort_periods(company.lender_periods)
        latest_l = lperiods[-1] if lperiods else None
        fin_latest = guard.ttm_period or (
            guard.selected_periods[-1] if guard.selected_periods else None
        )
        roe = (
            latest_l.roe_pct
            if latest_l and latest_l.roe_pct is not None
            else (_compute_roe(fin_latest) if fin_latest else None)
        )
        roa = latest_l.roa_pct if latest_l else None
        nim = latest_l.nim_pct if latest_l else None
        tier1 = latest_l.tier1_pct if latest_l else None
        pcr = latest_l.pcr_pct if latest_l else None
        nnpa_inv = (
            (1.0 / (1.0 + max(0.0, latest_l.nnpa_pct)))
            if latest_l and latest_l.nnpa_pct is not None
            else None
        )
        net_worth = (
            latest_l.net_worth
            if latest_l and latest_l.net_worth is not None
            else (fin_latest.equity if fin_latest else None)
        )
        pat_val = (
            latest_l.pat
            if latest_l and latest_l.pat is not None
            else (fin_latest.pat if fin_latest else None)
        )
        pb = mcap / net_worth if mcap and net_worth and net_worth > 0.0 else None
        pe = mcap / pat_val if mcap and pat_val and pat_val > 0.0 else None
        return {
            "m1": roe,
            "m2": roa,
            "m3": nim,
            "m4": tier1,
            "m5": pcr,
            "m6": (1.0 / pb) if pb is not None and pb > 0.0 else None,
            "m7": (1.0 / pe) if pe is not None and pe > 0.0 else None,
            "m8": nnpa_inv if nnpa_inv is not None else tier1,
        }

    ref = guard.ttm_period or (guard.selected_periods[-1] if guard.selected_periods else None)
    if ref is None:
        return dict.fromkeys(("m1", "m2", "m3", "m4", "m5", "m6", "m7", "m8"), None)

    op_margin = (
        (ref.ebitda / ref.revenue) * 100.0
        if ref.ebitda is not None and ref.revenue and ref.revenue > 0.0
        else None
    )
    pat_margin = (
        (ref.pat / ref.revenue) * 100.0
        if ref.pat is not None and ref.revenue and ref.revenue > 0.0
        else None
    )
    cfo_conv = (
        (ref.cfo / ref.ebitda)
        if ref.cfo is not None and ref.ebitda is not None and ref.ebitda > 0.0
        else None
    )
    roe = _compute_roe(ref)
    pe = mcap / ref.pat if mcap and ref.pat and ref.pat > 0.0 else None
    ev_ebitda: float | None = None
    if mcap and ref.ebitda and ref.ebitda > 0.0:
        ev = mcap + (ref.debt or 0.0) - (ref.cash or 0.0)
        if ev > 0.0:
            ev_ebitda = ev / ref.ebitda
    net_debt = (ref.debt or 0.0) - (ref.cash or 0.0)
    nd_to_eq_inv = (
        (1.0 / (1.0 + max(0.0, net_debt / ref.equity)))
        if ref.equity is not None and ref.equity > 0.0
        else None
    )
    nd_to_ebitda_inv = (
        (1.0 / (1.0 + max(0.0, net_debt / ref.ebitda)))
        if ref.ebitda is not None and ref.ebitda > 0.0
        else None
    )
    return {
        "m1": op_margin,
        "m2": pat_margin,
        "m3": None,
        "m4": cfo_conv,
        "m5": roe,
        "m6": (1.0 / pe) if pe is not None and pe > 0.0 else None,
        "m7": (1.0 / ev_ebitda) if ev_ebitda is not None and ev_ebitda > 0.0 else None,
        "m8": (
            (nd_to_eq_inv + nd_to_ebitda_inv) / 2.0
            if nd_to_eq_inv is not None and nd_to_ebitda_inv is not None
            else (nd_to_eq_inv if nd_to_eq_inv is not None else nd_to_ebitda_inv)
        ),
    }


def _percentile_ranks(values: dict[str, float | None]) -> dict[str, float | None]:
    valid = [(k, v) for k, v in values.items() if v is not None]
    if not valid:
        return dict.fromkeys(values, None)

    sorted_vals = sorted(v for _, v in valid)
    n = len(sorted_vals)
    result: dict[str, float | None] = {}
    for k, v in values.items():
        if v is None:
            result[k] = None
            continue
        less = sum(1 for x in sorted_vals if x < v)
        equal = sum(1 for x in sorted_vals if x == v)
        avg_rank = less + (equal - 1) / 2.0
        result[k] = ((avg_rank + 0.5) / n) * 100.0
    return result


def _mean_available(scores: list[float | None], fallback: float) -> float:
    valid = [s for s in scores if s is not None]
    if not valid:
        return fallback
    return float(statistics.mean(valid))


def _base_row_kwargs(
    quarter_id: str,
    comp: CompanyFundamentals,
    guard: AccountingGuardResult,
    disq: DisqualifierResult,
) -> dict[str, Any]:
    return {
        "quarter_id": quarter_id,
        "ticker": comp.ticker.upper(),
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
        "ndu_encumbrance_flag": guard.ndu_encumbrance_flag,
        "subsidiary_divergence_flag": guard.subsidiary_divergence_flag,
        "debt_divergence_pct": guard.debt_divergence_pct,
        "cash_divergence_pct": guard.cash_divergence_pct,
        "cwip_to_gross_block": guard.cwip_to_gross_block,
        "cwip_roce_exempt": guard.cwip_roce_exempt,
        "disqualified": disq.disqualified,
        "disqualify_reason": disq.primary_reason,
        "data_coverage_flags": disq.coverage_summary,
    }


def _score_track(
    quarter_id: str,
    entries: list[tuple[CompanyFundamentals, AccountingGuardResult, DisqualifierResult]],
    cfg: QuantConfig,
    *,
    is_bfsi: bool,
) -> list[QuantMetricRow]:
    cw = cfg.composite_weights
    fallback = cfg.missing_pillar_penalty_score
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
        if is_bfsi and comp.sector.strip().lower() == "financial services":
            sector_by_ticker[t] = f"{comp.sector}::{classify_bfsi_subsector(comp)}"
        else:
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

    univ_pcts: dict[str, dict[str, float | None]] = {
        mk: _percentile_ranks({t: raw_by_ticker[t].get(mk) for t in raw_by_ticker})
        for mk in metric_keys
    }

    by_sector: dict[str, list[str]] = defaultdict(list)
    for t, sec in sector_by_ticker.items():
        by_sector[sec].append(t)

    sect_pcts: dict[str, dict[str, float | None]] = {mk: {} for mk in metric_keys}
    for tickers in by_sector.values():
        if len(tickers) < 3:
            for mk in metric_keys:
                for t in tickers:
                    sect_pcts[mk][t] = univ_pcts[mk][t]
        else:
            for mk in metric_keys:
                sub = _percentile_ranks({t: raw_by_ticker[t].get(mk) for t in tickers})
                sect_pcts[mk].update(sub)

    def _pillar_scores(
        t: str, pct_map: dict[str, dict[str, float | None]]
    ) -> tuple[float, float, float, float]:
        if is_bfsi:
            q = _mean_available([pct_map["roe"][t], pct_map["roa"][t], pct_map["nim"][t]], fallback)
            g = _mean_available([pct_map["adv_growth"][t], pct_map["pat_growth"][t]], fallback)
            v = _mean_available([pct_map["pb_inv"][t], pct_map["pe_inv"][t]], fallback)
            r = _mean_available([pct_map["reinvest"][t]], fallback)
        else:
            roce_pct = pct_map["roce"][t]
            if cwip_exempt_by_ticker.get(t, False):
                roce_pct = max(roce_pct, 50.0) if roce_pct is not None else 50.0
            q = _mean_available([roce_pct, pct_map["roe"][t], pct_map["op_margin"][t]], fallback)
            g = _mean_available([pct_map["rev_cagr"][t], pct_map["eps_cagr"][t]], fallback)
            v = _mean_available([pct_map["pe_inv"][t], pct_map["ev_ebitda_inv"][t]], fallback)
            r = _mean_available([pct_map["reinvest"][t]], fallback)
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
        base_kwargs = _base_row_kwargs(quarter_id, comp, guard, disq)
        if disq.disqualified:
            scored_rows.append(QuantMetricRow(**base_kwargs))
            continue

        uq, ug, uv, ur = _pillar_scores(t, univ_pcts)
        sq, sg, sv, sr = _pillar_scores(t, sect_pcts)
        univ_total = _weighted_total(uq, ug, uv, ur)
        sect_total = _weighted_total(sq, sg, sv, sr)
        blended = (
            cw.universe_percentile_weight * univ_total + cw.sector_percentile_weight * sect_total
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


def _score_demerger_side_queue(
    quarter_id: str,
    entries: list[tuple[CompanyFundamentals, AccountingGuardResult, DisqualifierResult]],
    cfg: QuantConfig,
) -> list[QuantMetricRow]:
    if not entries:
        return []
    cw = cfg.composite_weights
    fallback = cfg.missing_pillar_penalty_score
    survivors = [(c, g, d) for c, g, d in entries if not d.disqualified]
    raw_by_ticker = {
        comp.ticker.upper(): _extract_demerger_raw_pillars(comp, guard)
        for comp, guard, _ in survivors
    }
    metric_keys = ("m1", "m2", "m3", "m4", "m5", "m6", "m7", "m8")
    pcts: dict[str, dict[str, float | None]] = {
        mk: _percentile_ranks({t: raw_by_ticker[t].get(mk) for t in raw_by_ticker})
        for mk in metric_keys
    }

    rows: list[QuantMetricRow] = []
    for comp, guard, disq in entries:
        t = comp.ticker.upper()
        base_kwargs = _base_row_kwargs(quarter_id, comp, guard, disq)
        if disq.disqualified:
            rows.append(QuantMetricRow(**base_kwargs))
            continue
        q = _mean_available([pcts["m1"][t], pcts["m2"][t], pcts["m3"][t]], fallback)
        g = _mean_available([pcts["m4"][t], pcts["m5"][t]], fallback)
        v = _mean_available([pcts["m6"][t], pcts["m7"][t]], fallback)
        r = _mean_available([pcts["m8"][t]], fallback)
        total = (
            cw.quality_weight * q
            + cw.growth_weight * g
            + cw.valuation_weight * v
            + cw.reinvestment_weight * r
        )
        rows.append(
            QuantMetricRow(
                **base_kwargs,
                quality_score=round(q, 4),
                growth_score=round(g, 4),
                valuation_score=round(v, 4),
                reinvestment_score=round(r, 4),
                universe_percentile=round(total, 4),
                sector_percentile=round(total, 4),
                blended_rank_score=round(total, 4),
            )
        )

    surviving_rows = sorted(
        (r for r in rows if not r.disqualified),
        key=lambda r: (
            -(r.blended_rank_score if r.blended_rank_score is not None else -1.0),
            r.ticker,
        ),
    )
    sq_rank_map = {r.ticker: idx for idx, r in enumerate(surviving_rows, start=1)}
    return [row.model_copy(update={"side_queue_rank": sq_rank_map.get(row.ticker)}) for row in rows]


def rank_companies(
    quarter_id: str,
    entries: list[tuple[CompanyFundamentals, AccountingGuardResult, DisqualifierResult]],
    cfg: QuantConfig,
) -> list[QuantMetricRow]:
    demerger_entries = [e for e in entries if e[1].is_demerger_queue]
    non_bfsi_entries = [e for e in entries if not e[0].is_bfsi and not e[1].is_demerger_queue]
    bfsi_entries = [e for e in entries if e[0].is_bfsi and not e[1].is_demerger_queue]

    main_rows = _score_track(quarter_id, non_bfsi_entries, cfg, is_bfsi=False) + _score_track(
        quarter_id, bfsi_entries, cfg, is_bfsi=True
    )
    side_rows = _score_demerger_side_queue(quarter_id, demerger_entries, cfg)

    non_disq = sorted(
        (r for r in main_rows if not r.disqualified),
        key=lambda r: (
            -(r.blended_rank_score if r.blended_rank_score is not None else -1.0),
            r.ticker,
        ),
    )
    rank_map = {r.ticker: idx for idx, r in enumerate(non_disq, start=1)}

    ranked = [
        row.model_copy(update={"quant_rank": rank_map.get(row.ticker)}) for row in main_rows
    ] + side_rows

    ranked.sort(
        key=lambda r: (
            0 if r.quant_rank is not None else (1 if r.side_queue_rank is not None else 2),
            r.quant_rank
            if r.quant_rank is not None
            else (r.side_queue_rank if r.side_queue_rank is not None else 10**9),
            r.ticker,
        )
    )
    return ranked
