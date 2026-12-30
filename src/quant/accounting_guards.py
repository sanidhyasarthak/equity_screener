from __future__ import annotations

from itertools import pairwise

from pydantic import BaseModel, Field

from src.config import QuantConfig
from src.ingestion.fundamentals import (
    AnnualFinancialPeriod,
    CompanyFundamentals,
    synthesize_ttm_period,
)
from src.utils import sort_periods


class AccountingGuardResult(BaseModel):
    ticker: str
    basis: str
    selected_periods: list[AnnualFinancialPeriod] = Field(default_factory=list)
    ttm_period: AnnualFinancialPeriod | None = None
    debt_divergence_pct: float | None = None
    cash_divergence_pct: float | None = None
    subsidiary_divergence_flag: bool = False
    basic_shares: float | None = None
    pending_convertible_shares: float = 0.0
    fully_diluted_shares: float | None = None
    pending_dilution_pct: float = 0.0
    fully_diluted_mcap: float | None = None
    equity_raises_3y: int = 0
    governance_dilution_flag: bool = False
    ndu_encumbrance_flag: bool = False
    cwip_to_gross_block: float | None = None
    cwip_roce_exempt: bool = False
    is_demerger_queue: bool = False
    flags: list[str] = Field(default_factory=list)


def _compute_divergence_pct(consol_val: float | None, standalone_val: float | None) -> float | None:
    if consol_val is None or standalone_val is None:
        return None
    denom = max(abs(consol_val), abs(standalone_val))
    if denom <= 0.0:
        return 0.0
    return (abs(consol_val - standalone_val) / denom) * 100.0


def _period_match_key(p: AnnualFinancialPeriod) -> tuple[int, str]:
    if p.period_end is not None:
        return (0, p.period_end.isoformat())
    return (1, p.period_label.strip().upper())


def _find_latest_aligned_pair(
    consol_sorted: list[AnnualFinancialPeriod],
    stand_sorted: list[AnnualFinancialPeriod],
) -> tuple[AnnualFinancialPeriod, AnnualFinancialPeriod] | None:
    stand_by_key = {_period_match_key(p): p for p in stand_sorted}
    for c_period in reversed(consol_sorted):
        key = _period_match_key(c_period)
        if key in stand_by_key:
            return (c_period, stand_by_key[key])
    return None


def _normalize_diluted_eps(
    period: AnnualFinancialPeriod,
    fully_diluted_shares: float | None,
    pending_dilution_pct: float,
) -> AnnualFinancialPeriod:
    if period.diluted_eps is not None:
        return period
    shares_denom = (
        period.diluted_shares
        if period.diluted_shares is not None and period.diluted_shares > 0.0
        else fully_diluted_shares
    )
    if period.pat is not None and shares_denom is not None and shares_denom > 0.0:
        return period.model_copy(update={"diluted_eps": (period.pat * 1e7) / shares_denom})
    if period.basic_eps is not None:
        adj = 1.0 + max(0.0, pending_dilution_pct) / 100.0
        return period.model_copy(update={"diluted_eps": period.basic_eps / adj})
    return period


def evaluate_accounting_guards(
    company: CompanyFundamentals,
    cfg: QuantConfig,
) -> AccountingGuardResult:
    consol_sorted = sort_periods(company.consolidated_periods)
    stand_sorted = sort_periods(company.standalone_periods)

    latest_consol = consol_sorted[-1] if consol_sorted else None

    use_consol = (
        (company.has_subsidiaries or bool(consol_sorted))
        and latest_consol is not None
        and latest_consol.revenue is not None
        and latest_consol.revenue > 0.0
    )
    if use_consol:
        basis = "CONSOLIDATED"
        selected_raw = consol_sorted
    elif stand_sorted:
        basis = "STANDALONE"
        selected_raw = stand_sorted
    else:
        basis = "CONSOLIDATED" if consol_sorted else "STANDALONE"
        selected_raw = consol_sorted

    flags: list[str] = []

    debt_div: float | None = None
    cash_div: float | None = None
    sub_div_flag = False
    if consol_sorted and stand_sorted:
        aligned = _find_latest_aligned_pair(consol_sorted, stand_sorted)
        if aligned is None:
            flags.append("PERIOD_MISMATCH_SUBSIDIARY_CHECK")
        else:
            c_pair, s_pair = aligned
            debt_div = _compute_divergence_pct(c_pair.debt, s_pair.debt)
            cash_div = _compute_divergence_pct(c_pair.cash, s_pair.cash)
            threshold = cfg.subsidiary_divergence_threshold_pct
            if (debt_div is not None and debt_div >= threshold) or (
                cash_div is not None and cash_div >= threshold
            ):
                sub_div_flag = True
                flags.append("SUBSIDIARY_DIVERGENCE")

    latest_sel = selected_raw[-1] if selected_raw else None
    basic_shares = company.basic_shares
    if basic_shares is None and latest_sel is not None:
        basic_shares = latest_sel.basic_shares

    pending_shares = max(0.0, float(company.pending_convertible_shares or 0.0))
    if (
        pending_shares == 0.0
        and latest_sel is not None
        and basic_shares is not None
        and latest_sel.diluted_shares is not None
        and latest_sel.diluted_shares > basic_shares
    ):
        pending_shares = latest_sel.diluted_shares - basic_shares

    pending_dilution_pct = 0.0
    if basic_shares is not None and basic_shares > 0.0:
        pending_dilution_pct = (pending_shares / basic_shares) * 100.0

    fully_diluted_shares: float | None = None
    if basic_shares is not None and basic_shares > 0.0:
        fully_diluted_shares = basic_shares + pending_shares

    selected_periods = [
        _normalize_diluted_eps(p, fully_diluted_shares, pending_dilution_pct) for p in selected_raw
    ]
    ttm_raw = company.ttm_period or synthesize_ttm_period(
        company.quarterly_periods, selected_periods
    )
    ttm_period = (
        _normalize_diluted_eps(ttm_raw, fully_diluted_shares, pending_dilution_pct)
        if ttm_raw is not None
        else None
    )

    fully_diluted_mcap: float | None = None
    if fully_diluted_shares is not None and company.cmp is not None and company.cmp > 0.0:
        fully_diluted_mcap = (fully_diluted_shares * company.cmp) / 1e7
    elif company.basic_mcap_cr is not None and company.basic_mcap_cr > 0.0:
        fully_diluted_mcap = company.basic_mcap_cr * (1.0 + pending_dilution_pct / 100.0)

    share_jump_flag = False
    for prev_p, curr_p in pairwise(selected_periods):
        if prev_p.basic_shares and curr_p.basic_shares and prev_p.basic_shares > 0.0:
            jump_pct = ((curr_p.basic_shares - prev_p.basic_shares) / prev_p.basic_shares) * 100.0
            if jump_pct > cfg.share_count_jump_flag_pct:
                share_jump_flag = True
                flags.append("SHARE_COUNT_JUMP_ANOMALY")
                break

    if (
        company.max_abs_daily_return_pct is not None
        and company.max_abs_daily_return_pct > cfg.price_jump_anomaly_pct
    ):
        flags.append("PRICE_JUMP_ANOMALY")

    gov_dilution_flag = (
        pending_dilution_pct >= cfg.pending_dilution_flag_pct
        or company.equity_raises_3y >= cfg.equity_raises_3y_flag_count
        or share_jump_flag
    )
    if gov_dilution_flag:
        flags.append("GOVERNANCE_DILUTION_CHECK")

    ndu_flag = bool(company.has_ndu_encumbrance)
    if ndu_flag:
        flags.append("NDU_ENCUMBRANCE_CHECK")

    cwip_to_gb: float | None = None
    cwip_exempt = False
    if (
        latest_sel is not None
        and latest_sel.gross_block is not None
        and latest_sel.gross_block > 0.0
        and latest_sel.cwip is not None
    ):
        cwip_to_gb = max(0.0, latest_sel.cwip) / latest_sel.gross_block
        if cwip_to_gb >= cfg.cwip_to_gross_block_exemption:
            cwip_exempt = True
            flags.append("CWIP_INFLECTION_EXEMPT")

    if company.is_demerger_queue:
        flags.append("DEMERGER_QUEUE")

    return AccountingGuardResult(
        ticker=company.ticker.strip().upper(),
        basis=basis,
        selected_periods=selected_periods,
        ttm_period=ttm_period,
        debt_divergence_pct=debt_div,
        cash_divergence_pct=cash_div,
        subsidiary_divergence_flag=sub_div_flag,
        basic_shares=basic_shares,
        pending_convertible_shares=pending_shares,
        fully_diluted_shares=fully_diluted_shares,
        pending_dilution_pct=pending_dilution_pct,
        fully_diluted_mcap=fully_diluted_mcap,
        equity_raises_3y=company.equity_raises_3y,
        governance_dilution_flag=gov_dilution_flag,
        ndu_encumbrance_flag=ndu_flag,
        cwip_to_gross_block=cwip_to_gb,
        cwip_roce_exempt=cwip_exempt,
        is_demerger_queue=company.is_demerger_queue,
        flags=flags,
    )
