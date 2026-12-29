from __future__ import annotations

import statistics
from collections import defaultdict

from pydantic import BaseModel, Field

from src.config import BfsiDisqualifierConfig, NonBfsiDisqualifierConfig, QuantConfig
from src.ingestion.fundamentals import (
    AnnualFinancialPeriod,
    CompanyFundamentals,
)
from src.quant.accounting_guards import AccountingGuardResult
from src.utils import sort_periods


class DisqualifierResult(BaseModel):
    ticker: str
    disqualified: bool = False
    reasons: list[str] = Field(default_factory=list)
    data_coverage_flags: list[str] = Field(default_factory=list)

    @property
    def primary_reason(self) -> str:
        return ",".join(self.reasons)

    @property
    def coverage_summary(self) -> str:
        return ",".join(self.data_coverage_flags)


def _compute_receivable_days(period: AnnualFinancialPeriod) -> float | None:
    if period.receivable_days is not None:
        return period.receivable_days
    if period.receivables is not None and period.revenue is not None and period.revenue > 0.0:
        return (period.receivables / period.revenue) * 365.0
    return None


def _is_zero_promoter(company: CompanyFundamentals) -> bool:
    return company.promoter_holding_pct is None or company.promoter_holding_pct <= 0.01


def _has_auditor_red_flag(company: CompanyFundamentals) -> bool:
    af = company.auditor_flags
    return bool(af.qualified_opinion or af.auditor_resigned or af.going_concern_doubt)


def classify_bfsi_subsector(company: CompanyFundamentals) -> str:
    theme = company.value_chain_theme.strip().upper()
    sector = company.sector.strip().lower()
    if theme == "INSURANCE" or "insurance" in sector or "insurer" in sector:
        return "INSURANCE"
    if theme == "LENDING_BANKS" or "bank" in sector:
        return "BANK"
    return "NBFC_HFC"


def compute_bfsi_peer_median_pcr(companies: list[CompanyFundamentals]) -> float | None:
    pcrs: list[float] = []
    for comp in companies:
        if not comp.is_bfsi or not comp.lender_periods:
            continue
        if classify_bfsi_subsector(comp) == "INSURANCE":
            continue
        latest = sort_periods(comp.lender_periods)[-1]
        if latest.pcr_pct is not None:
            pcrs.append(latest.pcr_pct)
    if not pcrs:
        return None
    return float(statistics.median(pcrs))


def compute_bfsi_peer_median_pcr_by_subsector(
    companies: list[CompanyFundamentals],
) -> dict[str, float]:
    by_sub: dict[str, list[float]] = defaultdict(list)
    for comp in companies:
        if not comp.is_bfsi or not comp.lender_periods:
            continue
        sub = classify_bfsi_subsector(comp)
        if sub == "INSURANCE":
            continue
        latest = sort_periods(comp.lender_periods)[-1]
        if latest.pcr_pct is not None:
            by_sub[sub].append(latest.pcr_pct)
    return {sub: float(statistics.median(vals)) for sub, vals in by_sub.items() if vals}


def evaluate_non_bfsi_disqualifiers(
    company: CompanyFundamentals,
    guard: AccountingGuardResult,
    cfg: NonBfsiDisqualifierConfig,
) -> DisqualifierResult:
    reasons: list[str] = []
    coverage_flags: list[str] = []

    if company.promoter_holding_pct is None:
        coverage_flags.append("MISSING_PROMOTER_HOLDING_DATA")
    elif company.promoter_holding_pct > 0.01 and company.promoter_pledge_pct is None:
        coverage_flags.append("MISSING_PROMOTER_PLEDGE_DATA")

    if (
        not _is_zero_promoter(company)
        and company.promoter_pledge_pct is not None
        and company.promoter_pledge_pct > cfg.max_promoter_pledge_pct
    ):
        reasons.append("PROMOTER_PLEDGE_EXCEEDED")

    if cfg.disqualify_on_auditor_qualification_or_resignation and _has_auditor_red_flag(company):
        reasons.append("AUDITOR_QUALIFICATION_OR_RESIGNATION")

    periods = guard.selected_periods
    if not periods:
        coverage_flags.append("MISSING_FINANCIAL_PERIODS")
    else:
        latest = periods[-1]
        if latest.equity is None:
            coverage_flags.append("MISSING_EQUITY_DATA")
        elif latest.equity <= 0.0:
            reasons.append("NEGATIVE_NET_WORTH")

    cfo_periods = [p for p in periods if p.cfo is not None]
    if periods and not cfo_periods:
        coverage_flags.append("MISSING_CFO_DATA")
    n_consec = cfg.max_consecutive_negative_cfo_years
    if len(cfo_periods) >= n_consec and all((p.cfo or 0.0) < 0.0 for p in cfo_periods[-n_consec:]):
        reasons.append("CONSECUTIVE_NEGATIVE_CFO")

    if cfg.require_positive_3y_cfo_to_ebitda:
        paired = [p for p in periods if p.cfo is not None and p.ebitda is not None]
        if periods and not paired:
            coverage_flags.append("MISSING_EBITDA_OR_CFO_PAIR_DATA")
        if not (guard.is_demerger_queue and len(paired) < 3) and len(paired) >= 1:
            window = paired[-3:]
            sum_cfo = sum(p.cfo or 0.0 for p in window)
            sum_ebitda = sum(p.ebitda or 0.0 for p in window)
            if (
                sum_ebitda <= 0.0
                or sum_cfo <= 0.0
                or (sum_cfo / sum_ebitda) <= cfg.min_3y_cfo_to_ebitda
            ):
                reasons.append("NEGATIVE_3Y_CFO_TO_EBITDA")

    if len(periods) >= 2:
        prev_days = _compute_receivable_days(periods[-2])
        curr_days = _compute_receivable_days(periods[-1])
        if prev_days is None or curr_days is None:
            coverage_flags.append("MISSING_RECEIVABLES_DATA")
        elif prev_days > 0.0 and curr_days >= cfg.min_receivable_days_for_drift_check:
            drift_pct = ((curr_days - prev_days) / prev_days) * 100.0
            if drift_pct > cfg.max_receivable_days_drift_vs_rev_pct:
                reasons.append("RECEIVABLE_DAYS_EXPANSION")

    return DisqualifierResult(
        ticker=company.ticker.strip().upper(),
        disqualified=bool(reasons),
        reasons=reasons,
        data_coverage_flags=coverage_flags,
    )


def evaluate_bfsi_disqualifiers(
    company: CompanyFundamentals,
    cfg: BfsiDisqualifierConfig,
    *,
    peer_median_pcr: float | None = None,
    peer_median_pcr_by_subsector: dict[str, float] | None = None,
    guard: AccountingGuardResult | None = None,
) -> DisqualifierResult:
    reasons: list[str] = []
    coverage_flags: list[str] = []

    if company.promoter_holding_pct is None:
        coverage_flags.append("MISSING_PROMOTER_HOLDING_DATA")
    elif company.promoter_holding_pct > 0.01 and company.promoter_pledge_pct is None:
        coverage_flags.append("MISSING_PROMOTER_PLEDGE_DATA")

    if cfg.disqualify_on_auditor_qualification_or_resignation and _has_auditor_red_flag(company):
        reasons.append("AUDITOR_QUALIFICATION_OR_RESIGNATION")

    if (
        not _is_zero_promoter(company)
        and company.promoter_pledge_pct is not None
        and company.promoter_pledge_pct > cfg.max_promoter_pledge_pct
    ):
        reasons.append("PROMOTER_PLEDGE_EXCEEDED")

    subsector = classify_bfsi_subsector(company)
    if subsector == "INSURANCE":
        periods = (
            guard.selected_periods
            if guard is not None
            else company.consolidated_periods or company.standalone_periods
        )
        if periods:
            latest_fin = sort_periods(periods)[-1]
            if latest_fin.equity is None:
                coverage_flags.append("MISSING_EQUITY_DATA")
            elif latest_fin.equity <= 0.0:
                reasons.append("NEGATIVE_NET_WORTH")
        else:
            coverage_flags.append("MISSING_FINANCIAL_PERIODS")
        return DisqualifierResult(
            ticker=company.ticker.strip().upper(),
            disqualified=bool(reasons),
            reasons=reasons,
            data_coverage_flags=coverage_flags,
        )

    lender_periods = sort_periods(company.lender_periods)
    if not lender_periods:
        coverage_flags.append("MISSING_LENDER_METRICS_DATA")
    else:
        latest = lender_periods[-1]
        if latest.gnpa_pct is None or latest.nnpa_pct is None:
            coverage_flags.append("MISSING_NPA_DATA")
        if latest.pcr_pct is None:
            coverage_flags.append("MISSING_PCR_DATA")
        if latest.credit_cost_pct is None:
            coverage_flags.append("MISSING_CREDIT_COST_DATA")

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

        sub_median = (peer_median_pcr_by_subsector or {}).get(subsector)
        ref_median = sub_median if sub_median is not None else peer_median_pcr
        pcr_floor = (
            max(cfg.min_pcr_absolute_floor_pct, ref_median - cfg.min_pcr_vs_peer_floor_pct)
            if ref_median is not None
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
        data_coverage_flags=coverage_flags,
    )


def evaluate_disqualifiers(
    company: CompanyFundamentals,
    guard: AccountingGuardResult,
    cfg: QuantConfig,
    *,
    bfsi_peer_median_pcr: float | None = None,
    bfsi_peer_median_pcr_by_subsector: dict[str, float] | None = None,
) -> DisqualifierResult:
    if company.is_bfsi:
        return evaluate_bfsi_disqualifiers(
            company,
            cfg.bfsi_disqualifiers,
            peer_median_pcr=bfsi_peer_median_pcr,
            peer_median_pcr_by_subsector=bfsi_peer_median_pcr_by_subsector,
            guard=guard,
        )
    return evaluate_non_bfsi_disqualifiers(company, guard, cfg.non_bfsi_disqualifiers)
