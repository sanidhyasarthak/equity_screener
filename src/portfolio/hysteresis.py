from __future__ import annotations

import csv
import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.config import PipelineSettings, PortfolioConfig
from src.db import (
    get_connection,
    load_llm_evaluations,
    load_portfolio_alerts,
    load_portfolio_positions,
    load_quant_metrics,
    save_portfolio_positions,
)
from src.portfolio.alerts import CorporateAlert
from src.utils import parse_date, parse_float

TaxRegime = Literal["STCG", "LTCG", "NO_GAIN"]
HysteresisAction = Literal[
    "ENTER_PENDING_MANUAL_10Y_REVIEW",
    "ENTER_APPROVED",
    "HOLD",
    "HOLD_HYSTERESIS_WARNING_1Q",
    "HOLD_TAX_GATE",
    "EXIT_RANK_HYSTERESIS",
    "EXIT_HARD_THESIS_BREAK",
    "BLOCKED_SECTOR_CAP",
    "BLOCKED_VALUE_CHAIN_CAP",
]


class PortfolioPosition(BaseModel):
    ticker: str
    entry_date: date
    entry_price: float = 0.0
    shares: float = 0.0
    sector: str = "UNKNOWN"
    value_chain_theme: str = "UNCLASSIFIED"
    cost_basis_cr: float = 0.0
    current_value_cr: float = 0.0
    unrealized_gain_cr: float = 0.0
    consecutive_low_rank_quarters: int = 0
    status: Literal["ACTIVE", "EXITED"] = "ACTIVE"
    last_evaluated_quarter: str = ""


class TaxGateAssessment(BaseModel):
    days_held: int
    months_held: float
    tax_regime: TaxRegime
    unrealized_gain_cr: float
    estimated_tax_now_cr: float
    estimated_ltcg_tax_cr: float
    tax_savings_by_waiting_cr: float
    in_tax_gate_window: bool
    tax_gate_holds_position: bool


class HysteresisDecision(BaseModel):
    ticker: str
    sector: str
    value_chain_theme: str
    in_portfolio: bool
    quant_rank: int | None = None
    final_rank: int | None = None
    is_finalist: bool = False
    action: HysteresisAction
    consecutive_low_rank_quarters: int = 0
    hard_thesis_break: bool = False
    reason: str
    tax_assessment: TaxGateAssessment | None = None


class PortfolioReviewResult(BaseModel):
    quarter_id: str
    as_of_date: date
    decisions: list[HysteresisDecision] = Field(default_factory=list)
    updated_positions: list[PortfolioPosition] = Field(default_factory=list)
    sector_weights_pct: dict[str, float] = Field(default_factory=dict)
    value_chain_counts: dict[str, int] = Field(default_factory=dict)

    def summary_dict(self) -> dict[str, Any]:
        counts = Counter(d.action for d in self.decisions)
        return {
            "quarter_id": self.quarter_id,
            "as_of_date": self.as_of_date.isoformat(),
            "total_decisions": len(self.decisions),
            "action_counts": dict(counts),
            "active_holdings_count": sum(1 for p in self.updated_positions if p.status == "ACTIVE"),
            "sector_weights_pct": self.sector_weights_pct,
            "value_chain_counts": self.value_chain_counts,
        }


def assess_indian_tax_gate(
    position: PortfolioPosition,
    *,
    as_of_date: date,
    cfg: PortfolioConfig,
    hard_thesis_break: bool = False,
) -> TaxGateAssessment:
    days_held = max(0, (as_of_date - position.entry_date).days)
    months_held = round(days_held / 30.4375, 1)
    gain_cr = (
        position.unrealized_gain_cr
        if position.unrealized_gain_cr != 0.0
        else round(position.current_value_cr - position.cost_basis_cr, 6)
    )
    exemption_cr = cfg.ltcg_exemption_inr_lakh / 100.0

    if gain_cr <= 0.0:
        return TaxGateAssessment(
            days_held=days_held,
            months_held=months_held,
            tax_regime="NO_GAIN",
            unrealized_gain_cr=round(gain_cr, 6),
            estimated_tax_now_cr=0.0,
            estimated_ltcg_tax_cr=0.0,
            tax_savings_by_waiting_cr=0.0,
            in_tax_gate_window=False,
            tax_gate_holds_position=False,
        )

    ltcg_taxable = max(0.0, gain_cr - exemption_cr)
    ltcg_tax = ltcg_taxable * (cfg.ltcg_rate_pct / 100.0)

    if days_held <= cfg.ltcg_holding_days:
        stcg_tax = gain_cr * (cfg.stcg_rate_pct / 100.0)
        in_window = days_held >= cfg.tax_gate_hold_start_days
        savings = max(0.0, stcg_tax - ltcg_tax)
        return TaxGateAssessment(
            days_held=days_held,
            months_held=months_held,
            tax_regime="STCG",
            unrealized_gain_cr=round(gain_cr, 6),
            estimated_tax_now_cr=round(stcg_tax, 6),
            estimated_ltcg_tax_cr=round(ltcg_tax, 6),
            tax_savings_by_waiting_cr=round(savings, 6),
            in_tax_gate_window=in_window,
            tax_gate_holds_position=in_window and not hard_thesis_break,
        )

    return TaxGateAssessment(
        days_held=days_held,
        months_held=months_held,
        tax_regime="LTCG",
        unrealized_gain_cr=round(gain_cr, 6),
        estimated_tax_now_cr=round(ltcg_tax, 6),
        estimated_ltcg_tax_cr=round(ltcg_tax, 6),
        tax_savings_by_waiting_cr=0.0,
        in_tax_gate_window=False,
        tax_gate_holds_position=False,
    )


def load_positions_file(path: Path) -> list[PortfolioPosition]:
    if path.suffix.lower() == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        raw_items = payload if isinstance(payload, list) else payload.get("positions", [])
        return [PortfolioPosition.model_validate(item) for item in raw_items]

    positions: list[PortfolioPosition] = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            norm = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}
            ticker = (norm.get("ticker") or norm.get("symbol") or "").upper()
            if not ticker:
                continue
            entry_dt = parse_date(norm.get("entry_date")) or date.today()
            entry_price = parse_float(norm.get("entry_price")) or 0.0
            shares = parse_float(norm.get("shares")) or 0.0
            cost_cr = parse_float(norm.get("cost_basis_cr")) or ((entry_price * shares) / 1e7)
            curr_cr = parse_float(norm.get("current_value_cr")) or cost_cr
            gain_cr = parse_float(norm.get("unrealized_gain_cr"))
            if gain_cr is None:
                gain_cr = curr_cr - cost_cr
            low_q = int(parse_float(norm.get("consecutive_low_rank_quarters")) or 0)
            positions.append(
                PortfolioPosition(
                    ticker=ticker,
                    entry_date=entry_dt,
                    entry_price=entry_price,
                    shares=shares,
                    sector=norm.get("sector") or "UNKNOWN",
                    value_chain_theme=norm.get("value_chain_theme") or "UNCLASSIFIED",
                    cost_basis_cr=round(cost_cr, 6),
                    current_value_cr=round(curr_cr, 6),
                    unrealized_gain_cr=round(gain_cr, 6),
                    consecutive_low_rank_quarters=low_q,
                )
            )
    return positions


def _extract_kill_switch(llm_row: dict[str, Any] | None) -> tuple[bool, str]:
    if not llm_row:
        return False, ""
    raw_p4 = llm_row.get("pass4_bear_case_json")
    if isinstance(raw_p4, str) and raw_p4.strip():
        try:
            p4 = json.loads(raw_p4)
            return bool(p4.get("kill_switch_triggered", False)), str(
                p4.get("kill_switch_reason") or ""
            )
        except json.JSONDecodeError:
            pass
    elif isinstance(raw_p4, dict):
        return bool(raw_p4.get("kill_switch_triggered", False)), str(
            raw_p4.get("kill_switch_reason") or ""
        )
    rej = str(llm_row.get("rejection_reason") or "")
    if rej.startswith("KILL_SWITCH:"):
        return True, rej.split(":", 1)[1].strip()
    return False, ""


def evaluate_portfolio_hysteresis(
    *,
    quarter_id: str,
    as_of_date: date,
    positions: list[PortfolioPosition],
    quant_rows: list[dict[str, Any]],
    llm_rows: list[dict[str, Any]],
    alerts: list[CorporateAlert] | None = None,
    cfg: PortfolioConfig | None = None,
    manual_approved_tickers: set[str] | None = None,
    target_portfolio_slots: int = 12,
) -> PortfolioReviewResult:
    p_cfg = cfg or PortfolioConfig()
    approved = {t.strip().upper() for t in (manual_approved_tickers or set())}
    quant_by_ticker = {str(r["ticker"]).upper(): r for r in quant_rows}
    llm_by_ticker = {str(r["ticker"]).upper(): r for r in llm_rows}

    critical_alerts_by_ticker: dict[str, list[CorporateAlert]] = {}
    for alert in alerts or []:
        if alert.severity == "CRITICAL":
            critical_alerts_by_ticker.setdefault(alert.ticker.upper(), []).append(alert)

    decisions: list[HysteresisDecision] = []
    updated_positions: list[PortfolioPosition] = []
    retained_positions: list[PortfolioPosition] = []
    held_tickers: set[str] = set()

    for pos in positions:
        if pos.status != "ACTIVE":
            updated_positions.append(pos)
            continue
        symbol = pos.ticker.strip().upper()
        held_tickers.add(symbol)
        q_row = quant_by_ticker.get(symbol)
        l_row = llm_by_ticker.get(symbol)

        sector = (
            pos.sector if pos.sector != "UNKNOWN" else str((q_row or {}).get("sector") or "UNKNOWN")
        )
        theme = (
            pos.value_chain_theme
            if pos.value_chain_theme != "UNCLASSIFIED"
            else str((q_row or {}).get("value_chain_theme") or "UNCLASSIFIED")
        )
        q_rank = q_row.get("quant_rank") if q_row else None
        f_rank = l_row.get("final_rank") if l_row else None
        is_finalist = bool(l_row.get("is_finalist", False)) if l_row else False

        hard_reasons: list[str] = []
        if q_row and q_row.get("disqualified"):
            hard_reasons.append(f"QUANT_DISQUALIFIED({q_row.get('disqualify_reason') or ''})")
        kill_sw, kill_reason = _extract_kill_switch(l_row)
        if kill_sw:
            hard_reasons.append(f"LLM_KILL_SWITCH({kill_reason})")
        crit_alerts = critical_alerts_by_ticker.get(symbol, [])
        if crit_alerts:
            hard_reasons.append(
                "CRITICAL_ALERT(" + ",".join(a.alert_type for a in crit_alerts[:2]) + ")"
            )
        hard_break = bool(hard_reasons)

        tax_info = assess_indian_tax_gate(
            pos,
            as_of_date=as_of_date,
            cfg=p_cfg,
            hard_thesis_break=hard_break,
        )

        is_surviving_demerger = bool(
            q_row and q_row.get("is_demerger_queue") and not q_row.get("disqualified")
        )
        low_rank_now = (
            (not is_finalist)
            and (not is_surviving_demerger)
            and (q_rank is None or int(q_rank) > p_cfg.exit_rank_threshold)
        )
        same_quarter_rerun = (
            bool(pos.last_evaluated_quarter)
            and pos.last_evaluated_quarter.strip().upper() == quarter_id.strip().upper()
        )
        if not low_rank_now:
            new_streak = 0
        elif same_quarter_rerun:
            new_streak = max(1, pos.consecutive_low_rank_quarters)
        else:
            new_streak = pos.consecutive_low_rank_quarters + 1

        if hard_break:
            action: HysteresisAction = "EXIT_HARD_THESIS_BREAK"
            reason = "Hard forensic/thesis break overrides hysteresis & tax-gate: " + "; ".join(
                hard_reasons
            )
            new_pos = pos.model_copy(
                update={
                    "sector": sector,
                    "value_chain_theme": theme,
                    "consecutive_low_rank_quarters": new_streak,
                    "status": "EXITED",
                    "last_evaluated_quarter": quarter_id,
                }
            )
        elif new_streak >= p_cfg.exit_consecutive_quarters:
            if tax_info.tax_gate_holds_position:
                action = "HOLD_TAX_GATE"
                reason = (
                    f"Rank below #{p_cfg.exit_rank_threshold} for {new_streak} quarters, but "
                    f"profitable holding at {tax_info.months_held:.1f}m ({tax_info.days_held}d) "
                    f"held past {p_cfg.ltcg_holding_days}d LTCG gate "
                    f"(est tax saved Rs {tax_info.tax_savings_by_waiting_cr * 100:.2f}L)."
                )
                new_pos = pos.model_copy(
                    update={
                        "sector": sector,
                        "value_chain_theme": theme,
                        "consecutive_low_rank_quarters": new_streak,
                        "last_evaluated_quarter": quarter_id,
                    }
                )
                retained_positions.append(new_pos)
            else:
                action = "EXIT_RANK_HYSTERESIS"
                reason = (
                    f"Quant rank ({q_rank or 'unranked'}) below #{p_cfg.exit_rank_threshold} "
                    f"for {new_streak} consecutive quarters ({tax_info.tax_regime})."
                )
                new_pos = pos.model_copy(
                    update={
                        "sector": sector,
                        "value_chain_theme": theme,
                        "consecutive_low_rank_quarters": new_streak,
                        "status": "EXITED",
                        "last_evaluated_quarter": quarter_id,
                    }
                )
        elif new_streak == 1:
            action = "HOLD_HYSTERESIS_WARNING_1Q"
            reason = (
                f"First quarter below rank #{p_cfg.exit_rank_threshold} (rank={q_rank}); "
                f"retained under {p_cfg.exit_consecutive_quarters}Q asymmetric hysteresis band."
            )
            new_pos = pos.model_copy(
                update={
                    "sector": sector,
                    "value_chain_theme": theme,
                    "consecutive_low_rank_quarters": new_streak,
                    "last_evaluated_quarter": quarter_id,
                }
            )
            retained_positions.append(new_pos)
        else:
            action = "HOLD"
            reason = f"Retained within hysteresis band (quant_rank={q_rank}, final_rank={f_rank})."
            new_pos = pos.model_copy(
                update={
                    "sector": sector,
                    "value_chain_theme": theme,
                    "consecutive_low_rank_quarters": 0,
                    "last_evaluated_quarter": quarter_id,
                }
            )
            retained_positions.append(new_pos)

        updated_positions.append(new_pos)
        decisions.append(
            HysteresisDecision(
                ticker=symbol,
                sector=sector,
                value_chain_theme=theme,
                in_portfolio=True,
                quant_rank=int(q_rank) if q_rank is not None else None,
                final_rank=int(f_rank) if f_rank is not None else None,
                is_finalist=is_finalist,
                action=action,
                consecutive_low_rank_quarters=new_streak,
                hard_thesis_break=hard_break,
                reason=reason,
                tax_assessment=tax_info,
            )
        )

    sector_values: dict[str, float] = {}
    theme_counts: Counter[str] = Counter()
    total_active_val = sum(max(0.0, p.current_value_cr) for p in retained_positions)
    use_equal_slots = total_active_val <= 0.0
    slot_denom = max(target_portfolio_slots, len(retained_positions), 1)
    unit_weight_val = (
        (total_active_val / max(1, len(retained_positions))) if not use_equal_slots else 1.0
    )

    for pos in retained_positions:
        val = max(0.0, pos.current_value_cr) if not use_equal_slots else 1.0
        sector_values[pos.sector] = sector_values.get(pos.sector, 0.0) + val
        theme_counts[pos.value_chain_theme] += 1

    running_total_val = total_active_val if not use_equal_slots else float(slot_denom)

    finalist_candidates = sorted(
        (
            r
            for r in llm_rows
            if r.get("is_finalist") and str(r["ticker"]).upper() not in held_tickers
        ),
        key=lambda r: (
            int(r["final_rank"]) if r.get("final_rank") is not None else 10**9,
            str(r["ticker"]).upper(),
        ),
    )

    for row in finalist_candidates:
        symbol = str(row["ticker"]).upper()
        q_row = quant_by_ticker.get(symbol, {})
        sector = str(q_row.get("sector") or "UNKNOWN")
        theme = str(q_row.get("value_chain_theme") or "UNCLASSIFIED")
        q_rank = q_row.get("quant_rank")
        f_rank = row.get("final_rank")

        if theme != "UNCLASSIFIED" and theme_counts[theme] >= p_cfg.max_stocks_per_value_chain:
            decisions.append(
                HysteresisDecision(
                    ticker=symbol,
                    sector=sector,
                    value_chain_theme=theme,
                    in_portfolio=False,
                    quant_rank=int(q_rank) if q_rank is not None else None,
                    final_rank=int(f_rank) if f_rank is not None else None,
                    is_finalist=True,
                    action="BLOCKED_VALUE_CHAIN_CAP",
                    reason=(
                        f"Theme {theme} already at hard cap of "
                        f"{p_cfg.max_stocks_per_value_chain} stocks."
                    ),
                )
            )
            continue

        existing_sector_val = sector_values.get(sector, 0.0)
        prospective_denom = (
            max(running_total_val + unit_weight_val, unit_weight_val)
            if not use_equal_slots
            else float(slot_denom)
        )
        prospective_sector_pct = (
            (existing_sector_val + unit_weight_val) / prospective_denom
        ) * 100.0
        if (
            existing_sector_val > 0.0
            and prospective_sector_pct > p_cfg.max_sector_weight_pct + 1e-6
        ):
            decisions.append(
                HysteresisDecision(
                    ticker=symbol,
                    sector=sector,
                    value_chain_theme=theme,
                    in_portfolio=False,
                    quant_rank=int(q_rank) if q_rank is not None else None,
                    final_rank=int(f_rank) if f_rank is not None else None,
                    is_finalist=True,
                    action="BLOCKED_SECTOR_CAP",
                    reason=(
                        f"Adding {symbol} would push sector {sector} to "
                        f"{prospective_sector_pct:.1f}% > cap {p_cfg.max_sector_weight_pct:.1f}%."
                    ),
                )
            )
            continue

        entry_action: HysteresisAction = (
            "ENTER_APPROVED" if symbol in approved else "ENTER_PENDING_MANUAL_10Y_REVIEW"
        )
        entry_reason = (
            f"Finalist #{f_rank} cleared caps and manual 10-year review."
            if symbol in approved
            else (
                f"Finalist #{f_rank} cleared sector/theme caps; "
                "awaiting manual 10-year stress review."
            )
        )
        decisions.append(
            HysteresisDecision(
                ticker=symbol,
                sector=sector,
                value_chain_theme=theme,
                in_portfolio=False,
                quant_rank=int(q_rank) if q_rank is not None else None,
                final_rank=int(f_rank) if f_rank is not None else None,
                is_finalist=True,
                action=entry_action,
                reason=entry_reason,
            )
        )
        sector_values[sector] = sector_values.get(sector, 0.0) + unit_weight_val
        if not use_equal_slots:
            running_total_val += unit_weight_val
        if theme != "UNCLASSIFIED":
            theme_counts[theme] += 1

    final_denom = sum(sector_values.values())
    sector_weights = (
        {sec: round((val / final_denom) * 100.0, 2) for sec, val in sorted(sector_values.items())}
        if final_denom > 0.0
        else {}
    )

    return PortfolioReviewResult(
        quarter_id=quarter_id,
        as_of_date=as_of_date,
        decisions=decisions,
        updated_positions=updated_positions,
        sector_weights_pct=sector_weights,
        value_chain_counts=dict(sorted(theme_counts.items())),
    )


def run_portfolio_hysteresis_review(
    *,
    quarter_id: str,
    settings: PipelineSettings,
    as_of_date: date | None = None,
    db_path: Path | str | None = None,
    positions_file: Path | None = None,
    manual_approved_tickers: set[str] | None = None,
    persist: bool = True,
) -> PortfolioReviewResult:
    effective_date = as_of_date or date.today()
    resolved_db = Path(db_path) if db_path is not None else Path(settings.project.db_path)

    conn = get_connection(resolved_db)
    try:
        quant_rows = load_quant_metrics(conn, quarter_id)
        llm_rows = load_llm_evaluations(conn, quarter_id)
        db_pos_rows = load_portfolio_positions(conn)
        alert_rows = load_portfolio_alerts(conn)
    finally:
        conn.close()

    db_by_ticker = {str(r["ticker"]).upper(): r for r in db_pos_rows}
    if positions_file is not None and positions_file.exists():
        positions = load_positions_file(positions_file)
        explicit_streak_tickers: set[str] = set()
        explicit_quarter_tickers: set[str] = set()
        if positions_file.suffix.lower() == ".csv":
            with positions_file.open(encoding="utf-8-sig", newline="") as fh:
                header_row = next(csv.reader(fh), [])
            headers_lower = {c.strip().lower() for c in header_row}
            if "consecutive_low_rank_quarters" in headers_lower:
                explicit_streak_tickers = {p.ticker.upper() for p in positions}
            if "last_evaluated_quarter" in headers_lower:
                explicit_quarter_tickers = {p.ticker.upper() for p in positions}
        elif positions_file.suffix.lower() == ".json":
            raw_json = json.loads(positions_file.read_text(encoding="utf-8"))
            raw_items = raw_json if isinstance(raw_json, list) else raw_json.get("positions", [])
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("ticker") or item.get("symbol") or "").strip().upper()
                if not sym:
                    continue
                if "consecutive_low_rank_quarters" in item:
                    explicit_streak_tickers.add(sym)
                if "last_evaluated_quarter" in item:
                    explicit_quarter_tickers.add(sym)

        merged_positions: list[PortfolioPosition] = []
        for pos in positions:
            sym = pos.ticker.upper()
            db_row = db_by_ticker.get(sym)
            updates: dict[str, Any] = {}
            if db_row is not None:
                if sym not in explicit_streak_tickers:
                    updates["consecutive_low_rank_quarters"] = int(
                        db_row.get("consecutive_low_rank_quarters") or 0
                    )
                if sym not in explicit_quarter_tickers:
                    updates["last_evaluated_quarter"] = str(
                        db_row.get("last_evaluated_quarter") or ""
                    )
            merged_positions.append(pos.model_copy(update=updates) if updates else pos)
        positions = merged_positions
    else:
        positions = [
            PortfolioPosition(
                ticker=str(r["ticker"]).upper(),
                entry_date=parse_date(r.get("entry_date")) or effective_date,
                entry_price=float(r.get("entry_price") or 0.0),
                shares=float(r.get("shares") or 0.0),
                sector=str(r.get("sector") or "UNKNOWN"),
                value_chain_theme=str(r.get("value_chain_theme") or "UNCLASSIFIED"),
                cost_basis_cr=float(r.get("cost_basis_cr") or 0.0),
                current_value_cr=float(r.get("current_value_cr") or 0.0),
                unrealized_gain_cr=float(r.get("unrealized_gain_cr") or 0.0),
                consecutive_low_rank_quarters=int(r.get("consecutive_low_rank_quarters") or 0),
                status="EXITED"
                if str(r.get("status") or "ACTIVE").upper() == "EXITED"
                else "ACTIVE",
                last_evaluated_quarter=str(r.get("last_evaluated_quarter") or ""),
            )
            for r in db_pos_rows
        ]

    alert_cutoff = effective_date - timedelta(days=max(90, settings.portfolio.alert_lookback_days))
    alerts: list[CorporateAlert] = []
    for r in alert_rows:
        ev_dt = parse_date(r.get("event_date"))
        if ev_dt is not None and (ev_dt < alert_cutoff or ev_dt > effective_date):
            continue
        alerts.append(
            CorporateAlert(
                alert_id=str(r["alert_id"]),
                ticker=str(r["ticker"]).upper(),
                event_date=ev_dt,
                alert_type=r["alert_type"],
                severity=r["severity"],
                headline=str(r.get("headline") or ""),
                source_url=str(r.get("source_url") or ""),
            )
        )

    result = evaluate_portfolio_hysteresis(
        quarter_id=quarter_id,
        as_of_date=effective_date,
        positions=positions,
        quant_rows=quant_rows,
        llm_rows=llm_rows,
        alerts=alerts,
        cfg=settings.portfolio,
        manual_approved_tickers=manual_approved_tickers,
        target_portfolio_slots=settings.qualitative.finalist_count,
    )

    if persist and result.updated_positions:
        conn = get_connection(resolved_db)
        try:
            save_portfolio_positions(conn, result.updated_positions)
        finally:
            conn.close()

    return result
