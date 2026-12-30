from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.ingestion.doc_fetcher import DisclosureCoverage
from src.ingestion.fundamentals import AnnualFinancialPeriod, CompanyFundamentals
from src.quant.accounting_guards import AccountingGuardResult
from src.quant.ranker import QuantMetricRow
from src.utils import sort_periods

_READ_ONLY_POLICY = (
    "READ_ONLY_VERIFIED_DATA: Do not recompute ratios or recall financial figures from memory. "
    "Use these numbers solely to audit management claims, disclosures, and guidance delivery."
)


class VerifiedPeriodSnapshot(BaseModel):
    period_label: str
    revenue_cr: float | None = None
    ebitda_cr: float | None = None
    ebitda_margin_pct: float | None = None
    pat_cr: float | None = None
    cfo_cr: float | None = None
    capex_cr: float | None = None
    debt_cr: float | None = None
    cash_cr: float | None = None
    equity_cr: float | None = None
    gross_block_cr: float | None = None
    cwip_cr: float | None = None
    receivable_days: float | None = None
    roce_pct: float | None = None
    roe_pct: float | None = None
    diluted_eps: float | None = None


class VerifiedLenderSnapshot(BaseModel):
    period_label: str
    gnpa_pct: float | None = None
    nnpa_pct: float | None = None
    pcr_pct: float | None = None
    credit_cost_pct: float | None = None
    roa_pct: float | None = None
    roe_pct: float | None = None
    nim_pct: float | None = None
    tier1_pct: float | None = None
    advances_cr: float | None = None
    net_worth_cr: float | None = None


class VerifiedFactSheet(BaseModel):
    policy: str = _READ_ONLY_POLICY
    entity_id: str
    quarter_id: str
    track: Literal["BFSI", "NON_BFSI"]
    sector: str
    value_chain_theme: str
    basis: str
    valuation_and_dilution: dict[str, Any] = Field(default_factory=dict)
    accounting_and_forensic_flags: dict[str, Any] = Field(default_factory=dict)
    cycle_and_cashflow_checks: dict[str, Any] = Field(default_factory=dict)
    quant_scores: dict[str, Any] = Field(default_factory=dict)
    disclosure_coverage: dict[str, Any] = Field(default_factory=dict)
    annual_periods: list[VerifiedPeriodSnapshot] = Field(default_factory=list)
    ttm_period: VerifiedPeriodSnapshot | None = None
    lender_periods: list[VerifiedLenderSnapshot] = Field(default_factory=list)


def _round_opt(val: float | None, digits: int = 2) -> float | None:
    return round(float(val), digits) if val is not None else None


def _to_period_snapshot(p: AnnualFinancialPeriod) -> VerifiedPeriodSnapshot:
    margin = (
        (p.ebitda / p.revenue) * 100.0
        if p.ebitda is not None and p.revenue is not None and p.revenue > 0.0
        else None
    )
    return VerifiedPeriodSnapshot(
        period_label=p.period_label,
        revenue_cr=_round_opt(p.revenue),
        ebitda_cr=_round_opt(p.ebitda),
        ebitda_margin_pct=_round_opt(margin),
        pat_cr=_round_opt(p.pat),
        cfo_cr=_round_opt(p.cfo),
        capex_cr=_round_opt(p.capex),
        debt_cr=_round_opt(p.debt),
        cash_cr=_round_opt(p.cash),
        equity_cr=_round_opt(p.equity),
        gross_block_cr=_round_opt(p.gross_block),
        cwip_cr=_round_opt(p.cwip),
        receivable_days=_round_opt(p.receivable_days, 1),
        roce_pct=_round_opt(p.roce_pct),
        roe_pct=_round_opt(p.roe_pct),
        diluted_eps=_round_opt(p.diluted_eps),
    )


def _split_flags(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    return []


def _compute_cycle_and_cashflow_checks(
    annual_periods: list[VerifiedPeriodSnapshot],
    *,
    crowding_bps_threshold: float = 300.0,
) -> dict[str, Any]:
    margins = [p.ebitda_margin_pct for p in annual_periods[-7:] if p.ebitda_margin_pct is not None]
    latest_margin = margins[-1] if margins else None
    avg_7y = (sum(margins) / len(margins)) if len(margins) >= 2 else None
    delta_bps = (
        round((latest_margin - avg_7y) * 100.0, 1)
        if latest_margin is not None and avg_7y is not None
        else None
    )
    crowding_flag = delta_bps is not None and delta_bps > crowding_bps_threshold

    cfo_pairs = [
        (p.cfo_cr, p.ebitda_cr)
        for p in annual_periods[-3:]
        if p.cfo_cr is not None and p.ebitda_cr is not None
    ]
    cfo_to_ebitda_3y: float | None = None
    if cfo_pairs:
        sum_ebitda = sum(eb for _, eb in cfo_pairs)
        if sum_ebitda > 0.0:
            cfo_to_ebitda_3y = round(sum(cfo for cfo, _ in cfo_pairs) / sum_ebitda, 3)

    rec_days = [p.receivable_days for p in annual_periods if p.receivable_days is not None]
    rec_yoy_delta = round(rec_days[-1] - rec_days[-2], 1) if len(rec_days) >= 2 else None

    return {
        "latest_ebitda_margin_pct": _round_opt(latest_margin),
        "ebitda_margin_7y_avg_pct": _round_opt(avg_7y),
        "margin_vs_7y_avg_bps": delta_bps,
        "margin_cycle_crowding_flag": crowding_flag,
        "cfo_to_ebitda_3y": cfo_to_ebitda_3y,
        "receivable_days_yoy_delta": rec_yoy_delta,
    }


def build_verified_fact_sheet(
    metric: QuantMetricRow | dict[str, Any],
    *,
    entity_id: str,
    coverage: DisclosureCoverage | None = None,
    fundamentals: CompanyFundamentals | None = None,
    guard: AccountingGuardResult | None = None,
    crowding_bps_threshold: float = 300.0,
) -> VerifiedFactSheet:
    row = metric.model_dump() if isinstance(metric, QuantMetricRow) else dict(metric)
    is_bfsi = bool(row.get("is_bfsi", False))
    track: Literal["BFSI", "NON_BFSI"] = "BFSI" if is_bfsi else "NON_BFSI"

    valuation_and_dilution: dict[str, Any] = {
        "fully_diluted_mcap_cr": _round_opt(row.get("fully_diluted_mcap")),
        "pending_dilution_pct": _round_opt(row.get("pending_dilution_pct")),
        "equity_raises_3y": int(row.get("equity_raises_3y") or 0),
    }
    if fundamentals is not None:
        valuation_and_dilution["promoter_holding_pct"] = _round_opt(
            fundamentals.promoter_holding_pct
        )
        valuation_and_dilution["promoter_pledge_pct"] = _round_opt(fundamentals.promoter_pledge_pct)

    auditor_info: dict[str, Any] = {}
    if fundamentals is not None:
        auditor_info = {
            "qualified_opinion": fundamentals.auditor_flags.qualified_opinion,
            "auditor_resigned": fundamentals.auditor_flags.auditor_resigned,
            "going_concern_doubt": fundamentals.auditor_flags.going_concern_doubt,
        }

    flags_block: dict[str, Any] = {
        "is_demerger_queue": bool(row.get("is_demerger_queue", False)),
        "in_portfolio": bool(row.get("in_portfolio", False)),
        "subsidiary_divergence_flag": bool(row.get("subsidiary_divergence_flag", False)),
        "debt_divergence_pct": _round_opt(row.get("debt_divergence_pct")),
        "cash_divergence_pct": _round_opt(row.get("cash_divergence_pct")),
        "governance_dilution_flag": bool(row.get("governance_dilution_flag", False)),
        "ndu_encumbrance_flag": bool(row.get("ndu_encumbrance_flag", False)),
        "cwip_to_gross_block": _round_opt(row.get("cwip_to_gross_block"), 3),
        "cwip_roce_exempt": bool(row.get("cwip_roce_exempt", False)),
        "data_coverage_flags": _split_flags(row.get("data_coverage_flags")),
        "guard_flags": list(guard.flags) if guard is not None else [],
        "auditor_flags": auditor_info,
    }

    quant_scores: dict[str, Any] = {
        "quality_score": _round_opt(row.get("quality_score")),
        "growth_score": _round_opt(row.get("growth_score")),
        "valuation_score": _round_opt(row.get("valuation_score")),
        "reinvestment_score": _round_opt(row.get("reinvestment_score")),
        "universe_percentile": _round_opt(row.get("universe_percentile")),
        "sector_percentile": _round_opt(row.get("sector_percentile")),
        "blended_rank_score": _round_opt(row.get("blended_rank_score")),
        "quant_rank": row.get("quant_rank"),
        "side_queue_rank": row.get("side_queue_rank"),
        "selection_reason": str(row.get("selection_reason") or ""),
    }

    coverage_block: dict[str, Any] = {}
    if coverage is not None:
        coverage_block = {
            "has_annual_report": coverage.has_annual_report,
            "concall_count": coverage.concall_count,
            "has_investor_ppt": coverage.has_investor_ppt,
            "has_credit_rating": coverage.has_credit_rating,
            "disclosure_tier": coverage.disclosure_tier,
            "coverage_flags": list(coverage.coverage_flags),
        }

    annual_periods: list[VerifiedPeriodSnapshot] = []
    ttm_snapshot: VerifiedPeriodSnapshot | None = None
    lender_periods: list[VerifiedLenderSnapshot] = []

    if guard is not None:
        annual_periods = [
            _to_period_snapshot(p) for p in sort_periods(guard.selected_periods)[-10:]
        ]
        if guard.ttm_period is not None:
            ttm_snapshot = _to_period_snapshot(guard.ttm_period)
    elif fundamentals is not None:
        raw_periods = fundamentals.consolidated_periods or fundamentals.standalone_periods
        annual_periods = [_to_period_snapshot(p) for p in sort_periods(raw_periods)[-10:]]
        if fundamentals.ttm_period is not None:
            ttm_snapshot = _to_period_snapshot(fundamentals.ttm_period)

    cycle_checks = _compute_cycle_and_cashflow_checks(
        annual_periods,
        crowding_bps_threshold=crowding_bps_threshold,
    )

    if fundamentals is not None and is_bfsi and fundamentals.lender_periods:
        lender_periods = [
            VerifiedLenderSnapshot(
                period_label=lp.period_label,
                gnpa_pct=_round_opt(lp.gnpa_pct),
                nnpa_pct=_round_opt(lp.nnpa_pct),
                pcr_pct=_round_opt(lp.pcr_pct),
                credit_cost_pct=_round_opt(lp.credit_cost_pct),
                roa_pct=_round_opt(lp.roa_pct),
                roe_pct=_round_opt(lp.roe_pct),
                nim_pct=_round_opt(lp.nim_pct),
                tier1_pct=_round_opt(lp.tier1_pct),
                advances_cr=_round_opt(lp.advances),
                net_worth_cr=_round_opt(lp.net_worth),
            )
            for lp in sort_periods(fundamentals.lender_periods)[-5:]
        ]

    return VerifiedFactSheet(
        entity_id=entity_id,
        quarter_id=str(row.get("quarter_id") or ""),
        track=track,
        sector=str(row.get("sector") or "UNKNOWN"),
        value_chain_theme=str(row.get("value_chain_theme") or "UNCLASSIFIED"),
        basis=str(guard.basis if guard is not None else (row.get("basis") or "UNKNOWN")),
        valuation_and_dilution=valuation_and_dilution,
        accounting_and_forensic_flags=flags_block,
        cycle_and_cashflow_checks=cycle_checks,
        quant_scores=quant_scores,
        disclosure_coverage=coverage_block,
        annual_periods=annual_periods,
        ttm_period=ttm_snapshot,
        lender_periods=lender_periods,
    )


def render_fact_sheet_block(fact_sheet: VerifiedFactSheet) -> str:
    payload = json.dumps(fact_sheet.model_dump(mode="json"), indent=2, sort_keys=False)
    return f"[DOC: VERIFIED_FACT_SHEET | READ_ONLY_JSON]\n```json\n{payload}\n```"
