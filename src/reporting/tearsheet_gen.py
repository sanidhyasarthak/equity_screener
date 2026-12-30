from __future__ import annotations

import html
import json
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.config import PipelineSettings
from src.db import (
    get_connection,
    load_anonymization_maps,
    load_company_fundamentals,
    load_llm_evaluations,
    load_qualitative_dossiers,
    load_quant_metrics,
)
from src.ingestion.fundamentals import AnnualFinancialPeriod, CompanyFundamentals
from src.utils import sort_periods

_STRESS_FY_LABELS = frozenset({"FY18", "FY19", "FY20", "FY21"})
_STRESS_YEARS = frozenset({2018, 2019, 2020, 2021})

_HTML_STYLE = """
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
       line-height: 1.55; color: #1a202c; max-width: 1080px; margin: 2rem auto;
       padding: 0 1.25rem; }
h1, h2, h3 { color: #0f172a; }
.kill-box { background: #fef2f2; border-left: 5px solid #dc2626; padding: 1rem 1.25rem;
            border-radius: 6px; margin: 1.25rem 0; }
.bull-box { background: #f0fdf4; border-left: 5px solid #16a34a; padding: 1rem 1.25rem;
            border-radius: 6px; margin: 1.25rem 0; }
.flag-pill { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 0.85rem;
             margin-right: 6px; background: #fef3c7; color: #92400e; font-weight: 600; }
.flag-crit { background: #fee2e2; color: #991b1b; }
blockquote { border-left: 3px solid #94a3b8; margin: 0.4rem 0 0.8rem 0; padding: 0.25rem 0.75rem;
             color: #334155; background: #f8fafc; font-style: italic; }
table { border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: 0.9rem; }
th, td { border: 1px solid #cbd5e1; padding: 6px 8px; text-align: right; }
th:first-child, td:first-child, th.left, td.left { text-align: left; }
th { background: #f1f5f9; font-weight: 600; }
tr.stress { background: #fff7ed; font-weight: 600; }
.meta-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
             gap: 0.75rem; margin: 1rem 0; }
.meta-card { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 0.65rem; }
.meta-label { font-size: 0.75rem; color: #64748b; text-transform: uppercase; }
.meta-value { font-size: 1.05rem; font-weight: 700; color: #0f172a; }
"""


class Stage4PackageResult(BaseModel):
    quarter_id: str
    as_of_date: date
    output_dir: Path
    finalist_count: int
    near_miss_count: int
    top_quant_rejects_count: int
    tearsheet_markdown_paths: list[Path] = Field(default_factory=list)
    tearsheet_html_paths: list[Path] = Field(default_factory=list)
    near_miss_markdown_path: Path | None = None
    near_miss_html_path: Path | None = None
    index_markdown_path: Path | None = None
    index_html_path: Path | None = None


def _parse_json_field(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default
    return raw


def _fmt_num(val: float | None, digits: int = 1, suffix: str = "") -> str:
    if val is None:
        return "-"
    return f"{val:,.{digits}f}{suffix}"


def _is_stress_period(label: str, period_end: date | None) -> bool:
    clean = label.strip().upper()
    if clean in _STRESS_FY_LABELS:
        return True
    if period_end is not None and period_end.year in _STRESS_YEARS:
        return True
    return any(tok in clean for tok in ("2018", "2019", "2020", "2021"))


def _compute_stress_summary(periods: list[AnnualFinancialPeriod]) -> dict[str, Any]:
    stress = [p for p in periods if _is_stress_period(p.period_label, p.period_end)]
    if not stress:
        return {"has_stress_data": False}
    margins = [
        (p.ebitda / p.revenue) * 100.0
        for p in stress
        if p.ebitda is not None and p.revenue is not None and p.revenue > 0.0
    ]
    cfos = [p.cfo for p in stress if p.cfo is not None]
    ebitdas = [p.ebitda for p in stress if p.cfo is not None and p.ebitda is not None]
    d_to_e = [
        (p.debt / p.equity)
        for p in stress
        if p.debt is not None and p.equity is not None and p.equity > 0.0
    ]
    rec_days = [p.receivable_days for p in stress if p.receivable_days is not None]
    return {
        "has_stress_data": True,
        "periods_covered": [p.period_label for p in stress],
        "min_ebitda_margin_pct": round(min(margins), 2) if margins else None,
        "max_ebitda_margin_pct": round(max(margins), 2) if margins else None,
        "min_cfo_cr": round(min(cfos), 1) if cfos else None,
        "stress_cfo_to_ebitda": (
            round(sum(cfos) / sum(ebitdas), 2) if cfos and ebitdas and sum(ebitdas) > 0.0 else None
        ),
        "peak_debt_to_equity": round(max(d_to_e), 2) if d_to_e else None,
        "peak_receivable_days": round(max(rec_days), 1) if rec_days else None,
    }


def _collect_forensic_flags(
    quant_row: dict[str, Any],
    fact_sheet: dict[str, Any],
) -> list[str]:
    flags: list[str] = []
    if quant_row.get("subsidiary_divergence_flag"):
        flags.append(
            f"SUBSIDIARY_DIVERGENCE(debt={_fmt_num(quant_row.get('debt_divergence_pct'), 1, '%')},"
            f"cash={_fmt_num(quant_row.get('cash_divergence_pct'), 1, '%')})"
        )
    if quant_row.get("governance_dilution_flag"):
        pending_txt = _fmt_num(quant_row.get("pending_dilution_pct"), 1, "%")
        flags.append(
            f"GOVERNANCE_DILUTION(pending={pending_txt},"
            f"raises_3y={quant_row.get('equity_raises_3y') or 0})"
        )
    if quant_row.get("ndu_encumbrance_flag"):
        flags.append("NDU_ENCUMBRANCE_CHECK")
    if quant_row.get("cwip_roce_exempt"):
        flags.append(
            f"CWIP_INFLECTION_EXEMPT(cwip/gb={_fmt_num(quant_row.get('cwip_to_gross_block'), 2)})"
        )
    if quant_row.get("is_demerger_queue"):
        flags.append("DEMERGER_SIDE_QUEUE")
    cycle = fact_sheet.get("cycle_and_cashflow_checks") or {}
    if cycle.get("margin_cycle_crowding_flag"):
        bps_txt = _fmt_num(cycle.get("margin_vs_7y_avg_bps"), 0, " bps")
        flags.append(f"MARGIN_CYCLE_CROWDING(+{bps_txt} vs 7Y)")
    return flags


def render_kill_switch_tearsheet(
    *,
    quarter_id: str,
    as_of_date: date,
    eval_row: dict[str, Any],
    quant_row: dict[str, Any],
    company_name: str,
    fact_sheet: dict[str, Any],
    fundamentals: CompanyFundamentals | None,
) -> tuple[str, str]:
    ticker = str(eval_row["ticker"]).upper()
    display_name = f"{company_name} ({ticker})" if company_name else ticker
    final_rank = eval_row.get("final_rank")
    quant_rank = quant_row.get("quant_rank")
    sector = str(quant_row.get("sector") or "UNKNOWN")
    theme = str(quant_row.get("value_chain_theme") or "UNCLASSIFIED")
    basis = str(quant_row.get("basis") or "UNKNOWN")
    mcap = quant_row.get("fully_diluted_mcap")
    elo = eval_row.get("tournament_elo")
    wins = eval_row.get("tournament_wins") or 0.0
    losses = eval_row.get("tournament_losses") or 0.0
    ties = eval_row.get("tournament_ties") or 0.0
    vq_pct = eval_row.get("verified_quotes_pct") or 0.0

    p1 = _parse_json_field(eval_row.get("pass1_rubric_json"), {})
    p2 = _parse_json_field(eval_row.get("pass2_governance_json"), {})
    p3 = _parse_json_field(eval_row.get("pass3_guidance_json"), {})
    bear_risks: list[dict[str, Any]] = _parse_json_field(eval_row.get("top_3_bear_risks"), [])
    bull_summary = str(eval_row.get("bull_summary") or "")
    forensic_flags = _collect_forensic_flags(quant_row, fact_sheet)

    periods: list[AnnualFinancialPeriod] = []
    if fundamentals is not None:
        raw_p = (
            fundamentals.consolidated_periods
            if basis == "CONSOLIDATED" and fundamentals.consolidated_periods
            else (fundamentals.standalone_periods or fundamentals.consolidated_periods)
        )
        periods = sort_periods(raw_p)[-10:]

    stress_summary = _compute_stress_summary(periods)
    is_bfsi = bool(quant_row.get("is_bfsi", False))
    lender_periods = (
        sort_periods(fundamentals.lender_periods)[-10:]
        if fundamentals is not None and is_bfsi and fundamentals.lender_periods
        else []
    )
    prom_hold = fundamentals.promoter_holding_pct if fundamentals else None
    prom_pledge = fundamentals.promoter_pledge_pct if fundamentals else None

    md_lines: list[str] = [
        f"# Kill-Switch Tear-Sheet — #{final_rank} {display_name}",
        "",
        (
            f"**Quarter:** {quarter_id} | **As-Of:** {as_of_date.isoformat()} | "
            f"**Sector:** {sector} | **Value Chain:** {theme} | **Basis:** {basis}"
        ),
        (
            f"**Fully Diluted MCap:** Rs {_fmt_num(mcap, 0)} Cr | "
            f"**Quant Rank:** #{quant_rank or '-'} | "
            f"**Tournament Elo:** {_fmt_num(elo, 1)} ({wins:.0f}W-{losses:.0f}L-{ties:.0f}T) | "
            f"**Verified Quotes:** {vq_pct:.1f}%"
        ),
        "",
        "---",
        "",
        "## 1. KILL-SWITCH: TOP 3 BEAR-CASE / FORENSIC RISKS (READ FIRST)",
        "",
        (
            "**Active Forensic / Accounting Flags:** " + ", ".join(forensic_flags)
            if forensic_flags
            else "**Active Forensic / Accounting Flags:** None triggered"
        ),
        "",
    ]

    if bear_risks:
        for idx, risk in enumerate(bear_risks[:3], start=1):
            md_lines.extend(
                [
                    f"### Risk {idx}: {risk.get('title', 'Risk')} "
                    f"[{risk.get('severity', 'HIGH')} | {risk.get('risk_category', 'GOVERNANCE')}]",
                    "",
                    str(risk.get("explanation") or ""),
                    "",
                    f'> "{risk.get("verbatim_quote", "")}" — `{risk.get("doc_ref", "DOSSIER")}`',
                    "",
                ]
            )
    else:
        md_lines.append("_No verified bear-case quotes survived programmatic verification._\n")

    md_lines.extend(
        [
            "---",
            "",
            "## 2. 10-YEAR STRESS VIEW (2018-2020 BEAR MARKET & FY21 SHOCK)",
            "",
            (
                f"**Promoter Holding:** {_fmt_num(prom_hold, 1, '%')} | "
                f"**Promoter Pledge:** {_fmt_num(prom_pledge, 1, '%')}"
            ),
            "",
        ]
    )

    if stress_summary.get("has_stress_data"):
        cov = ", ".join(stress_summary["periods_covered"])
        min_m = _fmt_num(stress_summary["min_ebitda_margin_pct"], 1, "%")
        max_m = _fmt_num(stress_summary["max_ebitda_margin_pct"], 1, "%")
        md_lines.extend(
            [
                (
                    f"**FY18-FY21 Stress Summary ({cov}):** "
                    f"EBITDA Margin Range `{min_m}`-`{max_m}` | "
                    f"Min CFO `Rs {_fmt_num(stress_summary['min_cfo_cr'], 1)} Cr` | "
                    f"Stress CFO/EBITDA `{_fmt_num(stress_summary['stress_cfo_to_ebitda'], 2)}` | "
                    f"Peak Debt/Equity `{_fmt_num(stress_summary['peak_debt_to_equity'], 2)}x` | "
                    f"Peak Receivable Days `{_fmt_num(stress_summary['peak_receivable_days'], 0)}`"
                ),
                "",
            ]
        )
    else:
        md_lines.append(
            "_Note: Historical FY18-FY21 annual periods were not in persisted fundamentals; "
            "verify 2018-2021 annual reports manually during 10-year review._\n"
        )

    if periods:
        md_lines.extend(
            [
                "| Period | Rev (Cr) | EBITDA % | PAT (Cr) | CFO (Cr) "
                "| Debt (Cr) | Cash (Cr) | Rec Days | ROCE % | ROE % |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for p in periods:
            stress_tag = " [STRESS]" if _is_stress_period(p.period_label, p.period_end) else ""
            margin = (
                (p.ebitda / p.revenue) * 100.0
                if p.ebitda is not None and p.revenue and p.revenue > 0.0
                else None
            )
            md_lines.append(
                f"| {p.period_label}{stress_tag} | {_fmt_num(p.revenue, 0)} | "
                f"{_fmt_num(margin, 1, '%')} | {_fmt_num(p.pat, 0)} | {_fmt_num(p.cfo, 0)} | "
                f"{_fmt_num(p.debt, 0)} | {_fmt_num(p.cash, 0)} | "
                f"{_fmt_num(p.receivable_days, 0)} | {_fmt_num(p.roce_pct, 1, '%')} | "
                f"{_fmt_num(p.roe_pct, 1, '%')} |"
            )
        md_lines.append("")

    if lender_periods:
        md_lines.extend(
            [
                "### BFSI 10-Year Asset Quality & Capital Stress Table",
                "",
                "| Period | GNPA % | NNPA % | PCR % | Credit Cost % "
                "| ROA % | ROE % | NIM % | Tier-1 % |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for lp in lender_periods:
            stress_tag = " [STRESS]" if _is_stress_period(lp.period_label, lp.period_end) else ""
            md_lines.append(
                f"| {lp.period_label}{stress_tag} | {_fmt_num(lp.gnpa_pct, 2, '%')} | "
                f"{_fmt_num(lp.nnpa_pct, 2, '%')} | {_fmt_num(lp.pcr_pct, 1, '%')} | "
                f"{_fmt_num(lp.credit_cost_pct, 2, '%')} | {_fmt_num(lp.roa_pct, 2, '%')} | "
                f"{_fmt_num(lp.roe_pct, 1, '%')} | {_fmt_num(lp.nim_pct, 2, '%')} | "
                f"{_fmt_num(lp.tier1_pct, 1, '%')} |"
            )
        md_lines.append("")

    md_lines.extend(
        [
            "---",
            "",
            "## 3. QUALITATIVE AUDIT RUBRIC (PASSES 1-3)",
            "",
            f"- **Pass 1 Business Moat (Score {eval_row.get('pass1_score') or 0:.1f}):** "
            f"Pricing Power `{p1.get('pricing_power_score', '-')}/5`, "
            f"Moat Durability `{p1.get('moat_durability_score', '-')}/5`, "
            f"Customer Concentration `{p1.get('customer_concentration_risk', '-')}`, "
            f"Margin-Cycle Crowding `{p1.get('margin_cycle_crowding_flag', False)}`. "
            f"{p1.get('summary', '')}",
            f"- **Pass 2 Governance & RPTs:** "
            f"RPT Cleanliness `{p2.get('rpt_cleanliness_score', '-')}/5`, "
            f"Auditor/CARO Clean `{p2.get('auditor_caro_clean', '-')}`, "
            f"Subsidiary Risk `{p2.get('subsidiary_leakage_risk', '-')}`, "
            f"Dilution Risk `{p2.get('dilution_governance_risk', '-')}`. "
            f"{p2.get('summary', '')}",
            f"- **Pass 3 Guidance vs. Delivery:** "
            f"Hit-Rate `{p3.get('guidance_hit_rate_score', '-')}/5`, "
            f"Narrative Drift `{p3.get('narrative_drift_detected', '-')}`, "
            f"Capex Credibility `{p3.get('capex_execution_credibility', '-')}/5`, "
            f"WC Candor `{p3.get('working_capital_candor', '-')}/5`. "
            f"{p3.get('summary', '')}",
            "",
            "---",
            "",
            "## 4. BULL THESIS SUMMARY & QUANT PILLARS (READ AFTER BEAR CASE)",
            "",
            bull_summary or "_No bull summary recorded._",
            "",
            (
                f"**Quant Scores:** Quality `{_fmt_num(quant_row.get('quality_score'), 1)}` | "
                f"Growth `{_fmt_num(quant_row.get('growth_score'), 1)}` | "
                f"Valuation `{_fmt_num(quant_row.get('valuation_score'), 1)}` | "
                f"Reinvestment `{_fmt_num(quant_row.get('reinvestment_score'), 1)}` | "
                f"Blended `{_fmt_num(quant_row.get('blended_rank_score'), 1)}`"
            ),
            "",
        ]
    )
    markdown = "\n".join(md_lines)

    flag_spans: list[str] = []
    for f in forensic_flags:
        crit_cls = "flag-crit" if ("DIVERGENCE" in f or "NDU" in f or "CROWDING" in f) else ""
        flag_spans.append(f'<span class="flag-pill {crit_cls}">{html.escape(f)}</span>')
    flags_html = (
        "".join(flag_spans)
        if flag_spans
        else '<span class="flag-pill">No Accounting/Forensic Flags</span>'
    )

    risks_html_parts: list[str] = []
    for idx, risk in enumerate(bear_risks[:3], start=1):
        ref_esc = html.escape(str(risk.get("doc_ref") or "DOSSIER"))
        risks_html_parts.append(
            f"<h3>Risk {idx}: {html.escape(str(risk.get('title', 'Risk')))} "
            f"({html.escape(str(risk.get('severity', 'HIGH')))} / "
            f"{html.escape(str(risk.get('risk_category', 'GOVERNANCE')))})</h3>"
            f"<p>{html.escape(str(risk.get('explanation') or ''))}</p>"
            f"<blockquote>&ldquo;{html.escape(str(risk.get('verbatim_quote') or ''))}&rdquo; "
            f"&mdash; <code>{ref_esc}</code></blockquote>"
        )
    if not risks_html_parts:
        risks_html_parts.append(
            "<p><em>No verified bear-case quotes survived verification.</em></p>"
        )

    table_rows_html: list[str] = []
    for p in periods:
        is_st = _is_stress_period(p.period_label, p.period_end)
        cls = ' class="stress"' if is_st else ""
        tag = " [STRESS]" if is_st else ""
        margin = (
            (p.ebitda / p.revenue) * 100.0
            if p.ebitda is not None and p.revenue and p.revenue > 0.0
            else None
        )
        table_rows_html.append(
            f"<tr{cls}><td>{html.escape(p.period_label + tag)}</td>"
            f"<td>{html.escape(_fmt_num(p.revenue, 0))}</td>"
            f"<td>{html.escape(_fmt_num(margin, 1, '%'))}</td>"
            f"<td>{html.escape(_fmt_num(p.pat, 0))}</td>"
            f"<td>{html.escape(_fmt_num(p.cfo, 0))}</td>"
            f"<td>{html.escape(_fmt_num(p.debt, 0))}</td>"
            f"<td>{html.escape(_fmt_num(p.cash, 0))}</td>"
            f"<td>{html.escape(_fmt_num(p.receivable_days, 0))}</td>"
            f"<td>{html.escape(_fmt_num(p.roce_pct, 1, '%'))}</td>"
            f"<td>{html.escape(_fmt_num(p.roe_pct, 1, '%'))}</td></tr>"
        )

    fin_table_html = (
        "<table><thead><tr><th>Period</th><th>Rev (Cr)</th><th>EBITDA %</th>"
        "<th>PAT</th><th>CFO</th><th>Debt</th><th>Cash</th><th>Rec Days</th>"
        "<th>ROCE %</th><th>ROE %</th></tr></thead><tbody>"
        + "".join(table_rows_html)
        + "</tbody></table>"
        if table_rows_html
        else "<p><em>No multi-year annual table persisted; inspect 10Y filings manually.</em></p>"
    )

    rank_esc = html.escape(str(final_rank or "-"))
    qrank_esc = html.escape(str(quant_rank or "-"))
    disp_esc = html.escape(display_name)
    qtr_basis = f"{html.escape(quarter_id)} &middot; {html.escape(basis)}"
    sec_theme = f"{html.escape(sector)} &middot; {html.escape(theme)}"
    mcap_esc = html.escape(_fmt_num(mcap, 0))
    elo_esc = f"{html.escape(_fmt_num(elo, 1))} ({wins:.0f}W-{losses:.0f}L-{ties:.0f}T)"
    p1_score = eval_row.get("pass1_score") or 0
    p1_sum = html.escape(str(p1.get("summary") or ""))

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Kill-Switch Tear-Sheet — #{rank_esc} {html.escape(ticker)}</title>
<style>{_HTML_STYLE}</style>
</head>
<body>
<h1>Kill-Switch Tear-Sheet &mdash; #{rank_esc} {disp_esc}</h1>
<div class="meta-grid">
  <div class="meta-card">
    <div class="meta-label">Quarter / Basis</div>
    <div class="meta-value">{qtr_basis}</div>
  </div>
  <div class="meta-card">
    <div class="meta-label">Sector / Theme</div>
    <div class="meta-value">{sec_theme}</div>
  </div>
  <div class="meta-card">
    <div class="meta-label">Diluted MCap (Cr)</div>
    <div class="meta-value">Rs {mcap_esc}</div>
  </div>
  <div class="meta-card">
    <div class="meta-label">Quant / Final Rank</div>
    <div class="meta-value">#{qrank_esc} / #{rank_esc}</div>
  </div>
  <div class="meta-card">
    <div class="meta-label">Tournament Elo</div>
    <div class="meta-value">{elo_esc}</div>
  </div>
  <div class="meta-card">
    <div class="meta-label">Verified Quotes</div>
    <div class="meta-value">{vq_pct:.1f}%</div>
  </div>
</div>

<div class="kill-box">
  <h2>1. KILL-SWITCH: TOP 3 BEAR-CASE / FORENSIC RISKS (READ FIRST)</h2>
  <div>{flags_html}</div>
  {"".join(risks_html_parts)}
</div>

<h2>2. 10-Year Stress View (2018&ndash;2020 Bear Market &amp; FY21 Shock)</h2>
<p><strong>Promoter Holding:</strong> {html.escape(_fmt_num(prom_hold, 1, "%"))} &nbsp;|&nbsp;
   <strong>Promoter Pledge:</strong> {html.escape(_fmt_num(prom_pledge, 1, "%"))}</p>
{fin_table_html}

<h2>3. Qualitative Audit Rubric (Passes 1&ndash;3)</h2>
<ul>
  <li><strong>Pass 1 Moat (Score {p1_score:.1f}):</strong> {p1_sum}</li>
  <li><strong>Pass 2 Governance:</strong> {html.escape(str(p2.get("summary") or ""))}</li>
  <li><strong>Pass 3 Guidance:</strong> {html.escape(str(p3.get("summary") or ""))}</li>
</ul>

<div class="bull-box">
  <h2>4. Bull Thesis Summary (Read After Bear Case)</h2>
  <p>{html.escape(bull_summary or "No bull summary recorded.")}</p>
</div>
</body>
</html>
"""
    return markdown, html_doc


def render_near_miss_audit(
    *,
    quarter_id: str,
    as_of_date: date,
    near_misses: list[dict[str, Any]],
    top_quant_rejects: list[dict[str, Any]],
    quant_only_watch: list[dict[str, Any]],
    demerger_queue: list[dict[str, Any]],
    quant_by_ticker: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    md: list[str] = [
        f"# 10-Minute Near-Miss Audit — {quarter_id}",
        "",
        f"**As-Of Date:** {as_of_date.isoformat()}",
        "",
        "## 1. Tournament Near-Misses (Ranks #13-#20)",
        "",
    ]
    if near_misses:
        md.extend(
            [
                "| Final Rank | Ticker | Sector | Theme | Quant Rank "
                "| Pass 1 Score | Elo | W-L-T | Verified % | Note |",
                "| ---: | --- | --- | --- | ---: | ---: | ---: | --- | ---: | --- |",
            ]
        )
        for row in near_misses:
            t = str(row["ticker"]).upper()
            q = quant_by_ticker.get(t, {})
            wlt = (
                f"{row.get('tournament_wins') or 0:.0f}-"
                f"{row.get('tournament_losses') or 0:.0f}-"
                f"{row.get('tournament_ties') or 0:.0f}"
            )
            p1_txt = _fmt_num(row.get("pass1_score"), 1)
            elo_txt = _fmt_num(row.get("tournament_elo"), 1)
            md.append(
                f"| #{row.get('final_rank')} | {t} | {q.get('sector', '-')} | "
                f"{q.get('value_chain_theme', '-')} | #{q.get('quant_rank') or '-'} | "
                f"{p1_txt} | {elo_txt} | "
                f"{wlt} | {_fmt_num(row.get('verified_quotes_pct'), 0, '%')} | "
                f"{row.get('rejection_reason') or 'Missed finalist cut'} |"
            )
    else:
        md.append("_No tournament near-misses in this run._")

    md.extend(["", "## 2. Top 5 Quant Scorers Rejected by Local LLM", ""])
    if top_quant_rejects:
        md.extend(
            [
                "| Quant Rank | Ticker | Sector | Blended Score "
                "| Pass 1 Score | One-Line Rejection Reason |",
                "| ---: | --- | --- | ---: | ---: | --- |",
            ]
        )
        for row in top_quant_rejects:
            t = str(row["ticker"]).upper()
            q = quant_by_ticker.get(t, {})
            md.append(
                f"| #{q.get('quant_rank') or '-'} | {t} | {q.get('sector', '-')} | "
                f"{_fmt_num(q.get('blended_rank_score'), 1)} | "
                f"{_fmt_num(row.get('pass1_score'), 1)} | "
                f"{row.get('rejection_reason') or 'Eliminated in Pass 1 rubric'} |"
            )
    else:
        md.append("_No quant top scorers were rejected by the LLM in this run._")

    md.extend(["", "## 3. Quant-Only Watch (Thin Disclosure — No LLM Penalty)", ""])
    if quant_only_watch:
        md.extend(
            [
                "| Quant Rank | Ticker | Sector | Blended Score | Coverage Flags |",
                "| ---: | --- | --- | ---: | --- |",
            ]
        )
        for row in quant_only_watch:
            t = str(row["ticker"]).upper()
            q = quant_by_ticker.get(t, {})
            md.append(
                f"| #{q.get('quant_rank') or '-'} | {t} | {q.get('sector', '-')} | "
                f"{_fmt_num(q.get('blended_rank_score'), 1)} | {row.get('coverage_flags') or '-'} |"
            )
    else:
        md.append("_None._")

    md.extend(["", "## 4. Demerger Side-Queue Survivors (Post-Restatement TTM Screen)", ""])
    if demerger_queue:
        md.extend(
            [
                "| Side-Queue Rank | Ticker | Sector | TTM Score |",
                "| ---: | --- | --- | ---: |",
            ]
        )
        md.extend(
            f"| #{q.get('side_queue_rank') or '-'} | {q.get('ticker')} | "
            f"{q.get('sector', '-')} | {_fmt_num(q.get('blended_rank_score'), 1)} |"
            for q in demerger_queue
        )
    else:
        md.append("_None._")

    markdown = "\n".join(md) + "\n"

    nm_html_items: list[str] = []
    for r in near_misses:
        t = str(r["ticker"]).upper()
        q = quant_by_ticker.get(t, {})
        sec_esc = html.escape(str(q.get("sector", "-")))
        qr_esc = html.escape(str(q.get("quant_rank") or "-"))
        nm_html_items.append(
            f"<tr><td>#{html.escape(str(r.get('final_rank')))}</td>"
            f'<td class="left"><strong>{html.escape(t)}</strong></td>'
            f'<td class="left">{sec_esc}</td>'
            f"<td>#{qr_esc}</td>"
            f"<td>{html.escape(_fmt_num(r.get('pass1_score'), 1))}</td>"
            f"<td>{html.escape(_fmt_num(r.get('tournament_elo'), 1))}</td>"
            f'<td class="left">{html.escape(str(r.get("rejection_reason") or ""))}</td></tr>'
        )
    nm_rows_html = "".join(nm_html_items)

    rej_html_items: list[str] = []
    for r in top_quant_rejects:
        t = str(r["ticker"]).upper()
        q = quant_by_ticker.get(t, {})
        sec_esc = html.escape(str(q.get("sector", "-")))
        qr_esc = html.escape(str(q.get("quant_rank") or "-"))
        bs_esc = html.escape(_fmt_num(q.get("blended_rank_score"), 1))
        rej_html_items.append(
            f"<tr><td>#{qr_esc}</td>"
            f'<td class="left"><strong>{html.escape(t)}</strong></td>'
            f'<td class="left">{sec_esc}</td>'
            f"<td>{bs_esc}</td>"
            f"<td>{html.escape(_fmt_num(r.get('pass1_score'), 1))}</td>"
            f'<td class="left">{html.escape(str(r.get("rejection_reason") or ""))}</td></tr>'
        )
    rej_rows_html = "".join(rej_html_items)

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>10-Minute Near-Miss Audit &mdash; {html.escape(quarter_id)}</title>
<style>{_HTML_STYLE}</style>
</head>
<body>
<h1>10-Minute Near-Miss Audit &mdash; {html.escape(quarter_id)}</h1>
<p><strong>As-Of Date:</strong> {html.escape(as_of_date.isoformat())}</p>
<h2>1. Tournament Near-Misses (Ranks #13&ndash;#20)</h2>
<table>
<thead><tr>
  <th>Rank</th><th class="left">Ticker</th><th class="left">Sector</th>
  <th>Quant Rank</th><th>Pass 1</th><th>Elo</th><th class="left">Note</th>
</tr></thead>
<tbody>{nm_rows_html or '<tr><td colspan="7" class="left">None</td></tr>'}</tbody>
</table>
<h2>2. Top 5 Quant Scorers Rejected by Local LLM</h2>
<table>
<thead><tr>
  <th>Quant Rank</th><th class="left">Ticker</th><th class="left">Sector</th>
  <th>Blended Score</th><th>Pass 1</th><th class="left">One-Line Rejection Reason</th>
</tr></thead>
<tbody>{rej_rows_html or '<tr><td colspan="6" class="left">None</td></tr>'}</tbody>
</table>
</body>
</html>
"""
    return markdown, html_doc


def generate_stage4_package(
    *,
    quarter_id: str,
    settings: PipelineSettings,
    as_of_date: date | None = None,
    db_path: Path | str | None = None,
    output_dir: Path | str | None = None,
) -> Stage4PackageResult:
    effective_date = as_of_date or date.today()
    resolved_db = Path(db_path) if db_path is not None else Path(settings.project.db_path)
    target_dir = (
        Path(output_dir)
        if output_dir is not None
        else Path(settings.project.processed_dir) / quarter_id / "stage4_reports"
    )
    tearsheets_dir = target_dir / "tearsheets"
    tearsheets_dir.mkdir(parents=True, exist_ok=True)

    conn = get_connection(resolved_db)
    try:
        eval_rows = load_llm_evaluations(conn, quarter_id)
        quant_rows = load_quant_metrics(conn, quarter_id)
        dossier_rows = load_qualitative_dossiers(conn, quarter_id)
        amap_rows = load_anonymization_maps(conn, quarter_id)
        raw_funds = load_company_fundamentals(conn, quarter_id)
    finally:
        conn.close()

    if not eval_rows:
        raise ValueError(
            f"No LLM evaluations found in {resolved_db} for quarter_id={quarter_id!r}. "
            "Run --stage llm first."
        )

    quant_by_ticker = {str(r["ticker"]).upper(): r for r in quant_rows}
    dossier_by_ticker = {str(r["ticker"]).upper(): r for r in dossier_rows}
    name_by_ticker = {str(r["ticker"]).upper(): str(r.get("company_name") or "") for r in amap_rows}
    funds_by_ticker = {
        t: CompanyFundamentals.model_validate(payload) for t, payload in raw_funds.items()
    }

    finalists = sorted(
        (r for r in eval_rows if r.get("is_finalist")),
        key=lambda r: (
            int(r["final_rank"]) if r.get("final_rank") is not None else 10**9,
            r["ticker"],
        ),
    )
    near_misses = sorted(
        (r for r in eval_rows if not r.get("is_finalist") and r.get("final_rank") is not None),
        key=lambda r: (int(r["final_rank"]), r["ticker"]),
    )[:8]

    llm_rejected = [
        r
        for r in eval_rows
        if not r.get("passed_pass1") and str(r.get("disclosure_tier") or "") != "QUANT_ONLY_WATCH"
    ]
    llm_rejected.sort(
        key=lambda r: (
            int(quant_by_ticker.get(str(r["ticker"]).upper(), {}).get("quant_rank") or 10**9),
            str(r["ticker"]).upper(),
        )
    )
    top_quant_rejects = llm_rejected[:5]

    quant_only_watch = [
        r for r in dossier_rows if str(r.get("disclosure_tier") or "") == "QUANT_ONLY_WATCH"
    ]
    demerger_queue = [
        q for q in quant_rows if q.get("is_demerger_queue") and not q.get("disqualified")
    ]

    md_paths: list[Path] = []
    html_paths: list[Path] = []
    index_entries: list[tuple[int, str, str, str]] = []

    for row in finalists:
        ticker = str(row["ticker"]).upper()
        rank = int(row.get("final_rank") or 0)
        q_row = quant_by_ticker.get(ticker, {})
        d_row = dossier_by_ticker.get(ticker, {})
        fs = _parse_json_field(d_row.get("fact_sheet_json"), {})
        md_text, html_text = render_kill_switch_tearsheet(
            quarter_id=quarter_id,
            as_of_date=effective_date,
            eval_row=row,
            quant_row=q_row,
            company_name=name_by_ticker.get(ticker, ""),
            fact_sheet=fs,
            fundamentals=funds_by_ticker.get(ticker),
        )
        stem = f"{rank:02d}_{ticker}"
        md_path = tearsheets_dir / f"{stem}.md"
        html_path = tearsheets_dir / f"{stem}.html"
        md_path.write_text(md_text, encoding="utf-8")
        html_path.write_text(html_text, encoding="utf-8")
        md_paths.append(md_path)
        html_paths.append(html_path)
        index_entries.append((rank, ticker, f"tearsheets/{stem}.md", f"tearsheets/{stem}.html"))

    nm_md, nm_html = render_near_miss_audit(
        quarter_id=quarter_id,
        as_of_date=effective_date,
        near_misses=near_misses,
        top_quant_rejects=top_quant_rejects,
        quant_only_watch=quant_only_watch,
        demerger_queue=demerger_queue,
        quant_by_ticker=quant_by_ticker,
    )
    nm_md_path = target_dir / "near_miss_audit.md"
    nm_html_path = target_dir / "near_miss_audit.html"
    nm_md_path.write_text(nm_md, encoding="utf-8")
    nm_html_path.write_text(nm_html, encoding="utf-8")

    idx_md_lines = [
        f"# Stage 4 Manual 10-Year Review Package — {quarter_id}",
        "",
        f"**As-Of:** {effective_date.isoformat()} | **Finalists:** {len(finalists)} | "
        f"**Near-Misses:** {len(near_misses)} | **Top Quant Rejects:** {len(top_quant_rejects)}",
        "",
        "## Kill-Switch Tear-Sheets",
        "",
        *[
            f"- #{rank} **{ticker}**: [Markdown]({mref}) | [HTML]({href})"
            for rank, ticker, mref, href in index_entries
        ],
        "",
        "## 10-Minute Near-Miss Audit",
        "",
        "- [Near-Miss Audit (Markdown)](near_miss_audit.md) | "
        "[Near-Miss Audit (HTML)](near_miss_audit.html)",
        "",
    ]
    idx_md_path = target_dir / "stage4_index.md"
    idx_md_path.write_text("\n".join(idx_md_lines), encoding="utf-8")

    idx_html_items = "".join(
        f"<li>#{rank} <strong>{html.escape(ticker)}</strong> &mdash; "
        f'<a href="{html.escape(href)}">HTML Tear-Sheet</a> | '
        f'<a href="{html.escape(mref)}">Markdown</a></li>'
        for rank, ticker, mref, href in index_entries
    )
    idx_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Stage 4 Review Package &mdash; {html.escape(quarter_id)}</title>
<style>{_HTML_STYLE}</style>
</head>
<body>
<h1>Stage 4 Manual 10-Year Review Package &mdash; {html.escape(quarter_id)}</h1>
<p><strong>As-Of:</strong> {html.escape(effective_date.isoformat())} |
   <strong>Finalists:</strong> {len(finalists)} |
   <strong>Near-Misses:</strong> {len(near_misses)}</p>
<h2>Kill-Switch Tear-Sheets (Bear Case First)</h2>
<ul>{idx_html_items}</ul>
<h2>10-Minute Near-Miss Audit</h2>
<p><a href="near_miss_audit.html">Open Near-Miss Audit (HTML)</a> |
   <a href="near_miss_audit.md">Markdown</a></p>
</body>
</html>
"""
    idx_html_path = target_dir / "stage4_index.html"
    idx_html_path.write_text(idx_html, encoding="utf-8")

    return Stage4PackageResult(
        quarter_id=quarter_id,
        as_of_date=effective_date,
        output_dir=target_dir,
        finalist_count=len(finalists),
        near_miss_count=len(near_misses),
        top_quant_rejects_count=len(top_quant_rejects),
        tearsheet_markdown_paths=md_paths,
        tearsheet_html_paths=html_paths,
        near_miss_markdown_path=nm_md_path,
        near_miss_html_path=nm_html_path,
        index_markdown_path=idx_md_path,
        index_html_path=idx_html_path,
    )
