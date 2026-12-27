from __future__ import annotations

from pydantic import BaseModel, Field

from src.config import QuantConfig
from src.ingestion.fundamentals import AnnualFinancialPeriod, CompanyFundamentals


class AccountingGuardResult(BaseModel):
    ticker: str
    basis: str
    selected_periods: list[AnnualFinancialPeriod] = Field(default_factory=list)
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
    cwip_to_gross_block: float | None = None
    cwip_roce_exempt: bool = False
    is_demerger_queue: bool = False
    flags: list[str] = Field(default_factory=list)


def _sort_periods(periods: list[AnnualFinancialPeriod]) -> list[AnnualFinancialPeriod]:
    def _key(p: AnnualFinancialPeriod) -> tuple[int, str, str]:
        if p.period_end is not None:
            return (0, p.period_end.isoformat(), p.period_label)
        return (1, p.period_label, p.period_label)

    return sorted(periods, key=_key)


def _compute_divergence_pct(consol_val: float | None, standalone_val: float | None) -> float | None:
    if consol_val is None or standalone_val is None:
        return None
    denom = max(abs(consol_val), abs(standalone_val))
    if denom <= 0.0:
        return 0.0
    return (abs(consol_val - standalone_val) / denom) * 100.0


def evaluate_accounting_guards(
    company: CompanyFundamentals,
    cfg: QuantConfig,
) -> AccountingGuardResult:
    consol_sorted = _sort_periods(company.consolidated_periods)
    stand_sorted = _sort_periods(company.standalone_periods)

    latest_consol = consol_sorted[-1] if consol_sorted else None
    latest_stand = stand_sorted[-1] if stand_sorted else None

    use_consol = (
        (company.has_subsidiaries or bool(consol_sorted))
        and latest_consol is not None
        and latest_consol.revenue is not None
        and latest_consol.revenue > 0.0
    )
    if use_consol:
        basis = "CONSOLIDATED"
        selected_periods = consol_sorted
    elif stand_sorted:
        basis = "STANDALONE"
        selected_periods = stand_sorted
    else:
        basis = "CONSOLIDATED" if consol_sorted else "STANDALONE"
        selected_periods = consol_sorted

    flags: list[str] = []

    debt_div: float | None = None
    cash_div: float | None = None
    sub_div_flag = False
    if latest_consol is not None and latest_stand is not None:
        debt_div = _compute_divergence_pct(latest_consol.debt, latest_stand.debt)
        cash_div = _compute_divergence_pct(latest_consol.cash, latest_stand.cash)
        threshold = cfg.subsidiary_divergence_threshold_pct
        if (debt_div is not None and debt_div > threshold) or (
            cash_div is not None and cash_div > threshold
        ):
            sub_div_flag = True
            flags.append("SUBSIDIARY_DIVERGENCE")

    latest_sel = selected_periods[-1] if selected_periods else None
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

    fully_diluted_mcap: float | None = None
    if fully_diluted_shares is not None and company.cmp is not None and company.cmp > 0.0:
        fully_diluted_mcap = (fully_diluted_shares * company.cmp) / 1e7
    elif company.basic_mcap_cr is not None and company.basic_mcap_cr > 0.0:
        fully_diluted_mcap = company.basic_mcap_cr * (1.0 + pending_dilution_pct / 100.0)

    gov_dilution_flag = (
        pending_dilution_pct >= cfg.pending_dilution_flag_pct
        or company.equity_raises_3y >= cfg.equity_raises_3y_flag_count
    )
    if gov_dilution_flag:
        flags.append("GOVERNANCE_DILUTION_CHECK")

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
        cwip_to_gross_block=cwip_to_gb,
        cwip_roce_exempt=cwip_exempt,
        is_demerger_queue=company.is_demerger_queue,
        flags=flags,
    )
