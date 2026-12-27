from __future__ import annotations

import statistics

from pydantic import BaseModel, Field

from src.config import BfsiDisqualifierConfig, NonBfsiDisqualifierConfig, QuantConfig
from src.ingestion.fundamentals import (
    AnnualFinancialPeriod,
    CompanyFundamentals,
    LenderPeriodMetrics,
)
from src.quant.accounting_guards import AccountingGuardResult


class DisqualifierResult(BaseModel):
    ticker: str
    disqualified: bool = False
    reasons: list[str] = Field(default_factory=list)

    @property
    def primary_reason(self) -> str:
        return ",".join(self.reasons)


def _sort_lender_periods(periods: list[LenderPeriodMetrics]) -> list[LenderPeriodMetrics]:
    def _key(p: LenderPeriodMetrics) -> tuple[int, str, str]:
        if p.period_end is not None:
            return (0, p.period_end.isoformat(), p.period_label)
        return (1, p.period_label, p.period_label)

    return sorted(periods, key=_key)


def _compute_receivable_days(period: AnnualFinancialPeriod) -> float | None:
    if period.receivable_days is not None:
        return period.receivable_days
    if (
        period.receivables is not None
        and period.revenue is not None
        and period.revenue > 0.0
    ):
        return (period.receivables / period.revenue) * 365.0
    return None


def _is_zero_promoter(company: CompanyFundamentals) -> bool:
    return company.promoter_holding_pct is None or company.promoter_holding_pct <= 0.01


def _has_auditor_red_flag(company: CompanyFundamentals) -> bool:
    af = company.auditor_flags
    return bool(af.qualified_opinion or af.auditor_resigned or af.going_concern_doubt)


def compute_bfsi_peer_median_pcr(companies: list[CompanyFundamentals]) -> float | None:
    pcrs: list[float] = []
    for comp in companies:
        if not comp.is_bfsi or not comp.lender_periods:
            continue
        latest = _sort_lender_periods(comp.lender_periods)[-1]
        if latest.pcr_pct is not None:
            pcrs.append(latest.pcr_pct)
    if not pcrs:
        return None
    return float(statistics.median(pcrs))


def evaluate_non_bfsi_disqualifiers(
    company: CompanyFundamentals,
    guard: AccountingGuardResult,
    cfg: NonBfsiDisqualifierConfig,
) -> DisqualifierResult:
    reasons: list[str] = []

    if (
        not _is_zero_promoter(company)
        and company.promoter_pledge_pct is not None
        and company.promoter_pledge_pct > cfg.max_promoter_pledge_pct
    ):
        reasons.append("PROMOTER_PLEDGE_EXCEEDED")

    if cfg.disqualify_on_auditor_qualification_or_resignation and _has_auditor_red_flag(company):
        reasons.append("AUDITOR_QUALIFICATION_OR_RESIGNATION")

    periods = guard.selected_periods
    if periods:
        latest = periods[-1]
        if latest.equity is not None and latest.equity <= 0.0:
            reasons.append("NEGATIVE_NET_WORTH")

    cfo_periods = [p for p in periods if p.cfo is not None]
    n_consec = cfg.max_consecutive_negative_cfo_years
    if len(cfo_periods) >= n_consec:
        if all((p.cfo or 0.0) < 0.0 for p in cfo_periods[-n_consec:]):
            reasons.append("CONSECUTIVE_NEGATIVE_CFO")

    if cfg.require_positive_3y_cfo_to_ebitda:
        paired = [p for p in periods if p.cfo is not None and p.ebitda is not None]
        if not (guard.is_demerger_queue and len(paired) < 3) and len(paired) >= 1:
            window = paired[-3:]
            sum_cfo = sum(p.cfo or 0.0 for p in window)
            sum_ebitda = sum(p.ebitda or 0.0 for p in window)
            if sum_ebitda <= 0.0 or sum_cfo <= 0.0:
                reasons.append("NEGATIVE_3Y_CFO_TO_EBITDA")
            elif (sum_cfo / sum_ebitda) <= cfg.min_3y_cfo_to_ebitda:
                reasons.append("NEGATIVE_3Y_CFO_TO_EBITDA")

    if len(periods) >= 2:
        prev_days = _compute_receivable_days(periods[-2])
        curr_days = _compute_receivable_days(periods[-1])
        if (
            prev_days is not None
            and curr_days is not None
            and prev_days > 0.0
            and curr_days >= cfg.min_receivable_days_for_drift_check
        ):
            drift_pct = ((curr_days - prev_days) / prev_days) * 100.0
            if drift_pct > cfg.max_receivable_days_drift_vs_rev_pct:
                reasons.append("RECEIVABLE_DAYS_EXPANSION")

    return DisqualifierResult(
        ticker=company.ticker.strip().upper(),
        disqualified=bool(reasons),
        reasons=reasons,
    )


def evaluate_bfsi_disqualifiers(
    company: CompanyFundamentals,
    guard: AccountingGuardResult,
    cfg: BfsiDisqualifierConfig,
    *,
    peer_median_pcr: float | None = None,
) -> DisqualifierResult:
    reasons: list[str] = []

    if cfg.disqualify_on_auditor_qualification_or_resignation and _has_auditor_red_flag(company):
        reasons.append("AUDITOR_QUALIFICATION_OR_RESIGNATION")

    if (
        not _is_zero_promoter(company)
        and company.promoter_pledge_pct is not None
        and company.promoter_pledge_pct > cfg.max_promoter_pledge_pct
    ):
        reasons.append("PROMOTER_PLEDGE_EXCEEDED")

    lender_periods = _sort_lender_periods(company.lender_periods)
    if lender_periods:
        latest = lender_periods[-1]

        if cfg.disqualify_on_rising_gnpa_nnpa and len(lender_periods) >= 2:
            gnpas = [p.gnpa_pct for p in lender_periods if p.gnpa_pct is not None]
            nnpas = [p.nnpa_pct for p in lender_periods if p.nnpa_pct is not None]
            rising_gnpa_streak = len(gnpas) >= 3 and gnpas[-1] > gnpas[-2] > gnpas[-3]
            rising_nnpa_streak = len(nnpas) >= 3 and nnpas[-1] > nnpas[-2] > nnpas[-3]
            sharp_joint_jump = (
                len(gnpas) >= 2
                and len(nnpas) >= 2
                and (gnpas[-1] - gnpas[-2]) >= 0.50
                and (nnpas[-1] - nnpas[-2]) >= 0.25
            )
            if rising_gnpa_streak or rising_nnpa_streak or sharp_joint_jump:
                reasons.append("RISING_GNPA_NNPA_TREND")

        pcr_floor = (
            peer_median_pcr - cfg.min_pcr_vs_peer_floor_pct
            if peer_median_pcr is not None
            else cfg.min_pcr_absolute_floor_pct
        )
        if latest.pcr_pct is not None and latest.pcr_pct < pcr_floor:
            reasons.append("PCR_BELOW_PEER_FLOOR")

        credit_costs = [p.credit_cost_pct for p in lender_periods if p.credit_cost_pct is not None]
        if len(credit_costs) >= 2:
            latest_cc = credit_costs[-1]
            prior_ref = (
                float(statistics.median(credit_costs[:-1]))
                if len(credit_costs) >= 3
                else credit_costs[-2]
            )
            spike_bps = (latest_cc - prior_ref) * 100.0
            if spike_bps > cfg.max_credit_cost_spike_bps:
                reasons.append("CREDIT_COST_SPIKE")

    return DisqualifierResult(
        ticker=company.ticker.strip().upper(),
        disqualified=bool(reasons),
        reasons=reasons,
    )


def evaluate_disqualifiers(
    company: CompanyFundamentals,
    guard: AccountingGuardResult,
    cfg: QuantConfig,
    *,
    bfsi_peer_median_pcr: float | None = None,
) -> DisqualifierResult:
    if company.is_bfsi:
        return evaluate_bfsi_disqualifiers(
            company,
            guard,
            cfg.bfsi_disqualifiers,
            peer_median_pcr=bfsi_peer_median_pcr,
        )
    return evaluate_non_bfsi_disqualifiers(company, guard, cfg.non_bfsi_disqualifiers)
