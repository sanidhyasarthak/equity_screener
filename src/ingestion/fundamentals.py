from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.config import PipelineSettings
from src.ingestion.corp_actions import AuditorFlags, load_corp_actions_for_universe
from src.ingestion.exchange_filings import ExchangeFilingsClient
from src.ingestion.tapetide_client import (
    TapetideClient,
    TapetideSubscriptionRequiredError,
)
from src.utils import parse_date, parse_float, strip_xml_ns


class AnnualFinancialPeriod(BaseModel):
    period_label: str
    period_end: date | None = None
    revenue: float | None = None
    ebitda: float | None = None
    pat: float | None = None
    cfo: float | None = None
    capex: float | None = None
    debt: float | None = None
    cash: float | None = None
    equity: float | None = None
    gross_block: float | None = None
    cwip: float | None = None
    receivables: float | None = None
    receivable_days: float | None = None
    roce_pct: float | None = None
    roe_pct: float | None = None
    basic_eps: float | None = None
    diluted_eps: float | None = None
    basic_shares: float | None = None
    diluted_shares: float | None = None


class LenderPeriodMetrics(BaseModel):
    period_label: str
    period_end: date | None = None
    gnpa_pct: float | None = None
    nnpa_pct: float | None = None
    pcr_pct: float | None = None
    credit_cost_pct: float | None = None
    roa_pct: float | None = None
    roe_pct: float | None = None
    nim_pct: float | None = None
    tier1_pct: float | None = None
    advances: float | None = None
    net_worth: float | None = None
    pat: float | None = None
    diluted_eps: float | None = None


class CompanyFundamentals(BaseModel):
    ticker: str
    sector: str = "UNKNOWN"
    value_chain_theme: str = "UNCLASSIFIED"
    is_bfsi: bool = False
    in_portfolio: bool = False
    has_subsidiaries: bool = False
    is_demerger_queue: bool = False
    cmp: float | None = None
    basic_mcap_cr: float | None = None
    basic_shares: float | None = None
    pending_convertible_shares: float = 0.0
    equity_raises_3y: int = 0
    promoter_holding_pct: float | None = None
    promoter_pledge_pct: float | None = None
    max_abs_daily_return_pct: float | None = None
    auditor_flags: AuditorFlags = Field(default_factory=AuditorFlags)
    has_ndu_encumbrance: bool = False
    consolidated_periods: list[AnnualFinancialPeriod] = Field(default_factory=list)
    standalone_periods: list[AnnualFinancialPeriod] = Field(default_factory=list)
    quarterly_periods: list[AnnualFinancialPeriod] = Field(default_factory=list)
    ttm_period: AnnualFinancialPeriod | None = None
    lender_periods: list[LenderPeriodMetrics] = Field(default_factory=list)


_MONTH_LABEL_RE = re.compile(r"^([A-Za-z]{3,9})\s+(\d{4})$")
_FLOW_FIELDS = ("revenue", "ebitda", "pat", "cfo", "capex", "diluted_eps", "basic_eps")
_STOCK_FIELDS = (
    "debt",
    "cash",
    "equity",
    "gross_block",
    "cwip",
    "receivables",
    "receivable_days",
    "basic_shares",
    "diluted_shares",
)
_MONETARY_XBRL_FIELDS = frozenset(
    {
        "revenue",
        "ebitda",
        "pat",
        "cfo",
        "capex",
        "debt",
        "cash",
        "equity",
        "gross_block",
        "cwip",
        "receivables",
        "_borrowings_noncurrent",
        "_borrowings_current",
        "_equity_share_capital",
        "_other_equity",
        "_pbt",
        "_finance_costs",
        "_depreciation",
        "_receivables_current",
        "_receivables_noncurrent",
        "_pat_continuing",
    }
)
_ROUNDING_SCALE_TO_CR: dict[str, float] = {
    "crore": 1.0,
    "crores": 1.0,
    "million": 0.1,
    "millions": 0.1,
    "lakh": 0.01,
    "lakhs": 0.01,
    "thousand": 0.0001,
    "thousands": 0.0001,
    "rupee": 1e-7,
    "rupees": 1e-7,
    "actual": 1e-7,
    "actuals": 1e-7,
}
_AUDITOR_OPINION_TAGS = frozenset(
    {
        "natureofauditreport",
        "typeofauditopinion",
        "opiniononfinancialstatements",
        "auditorsremarks",
        "materialuncertaintyrelatedtogoingconcern",
        "auditorsreportremarks",
    }
)
_XBRL_QUALIFIED_RE = re.compile(r"(qualified|adverse|disclaimer|modified)", re.IGNORECASE)
_XBRL_UNMODIFIED_RE = re.compile(
    r"(unmodified|unqualified|without\s+qualification|no\s+qualification)", re.IGNORECASE
)
_XBRL_GOING_CONCERN_RE = re.compile(r"going\s+concern", re.IGNORECASE)
_XBRL_GOING_CONCERN_NEG_RE = re.compile(r"no\s+material\s+uncertainty", re.IGNORECASE)


def _parse_period_end(label: str) -> date | None:
    text = (label or "").strip()
    if not text or text.upper() == "TTM":
        return None
    parsed = parse_date(text)
    if parsed is not None:
        return parsed
    match = _MONTH_LABEL_RE.match(text)
    if match:
        month_str, year_str = match.group(1)[:3], match.group(2)
        try:
            dt = datetime.strptime(f"{month_str} {year_str}", "%b %Y")
            return date(dt.year, dt.month, 28)
        except ValueError:
            return None
    if re.fullmatch(r"FY\d{2,4}", text.upper()):
        yr_part = text[2:]
        yr = int(yr_part) + (2000 if len(yr_part) == 2 else 0)
        return date(yr, 3, 31)
    return None


def _period_sort_key(label: str, period_end: date | None) -> tuple[int, str, str]:
    if label.strip().upper() == "TTM":
        return (2, "9999-12-31", label)
    if period_end is not None:
        return (0, period_end.isoformat(), label)
    return (1, label, label)


_REJECT_MONETARY_TOKENS: tuple[str, ...] = (
    "%",
    "margin",
    "growth",
    "ratio",
    "days",
    "turnover",
    "yield",
)
_ALLOWED_SUBSTRING_EXACT: frozenset[str] = frozenset(
    {
        "eps in rs",
        "cash from operating activity",
        "cash from operations",
        "revenue from operations",
        "profit after tax",
    }
)


def _match_field(
    line_name: str,
    mapping: list[tuple[tuple[str, ...], str]],
    *,
    section: str = "",
) -> str | None:
    cleaned = re.sub(r"\s*[+-]\s*$", "", line_name.strip().lower())
    lower = re.sub(r"\s+", " ", cleaned).strip()
    if not lower:
        return None
    if (
        section
        and section != "ratios"
        and (
            any(tok in lower for tok in _REJECT_MONETARY_TOKENS)
            or (" to " in lower and lower not in _ALLOWED_SUBSTRING_EXACT)
        )
    ):
        return None
    for patterns, field_name in mapping:
        if any(p == lower for p in patterns):
            return field_name
    for patterns, field_name in mapping:
        if any(re.search(rf"(?<![a-z0-9]){re.escape(p)}(?![a-z0-9])", lower) for p in patterns):
            return field_name
    return None


_SECTION_LINE_MAPPINGS: dict[str, list[tuple[tuple[str, ...], str]]] = {
    "profit_loss": [
        (("sales", "revenue from operations", "revenue"), "revenue"),
        (("operating profit", "ebitda"), "ebitda"),
        (("net profit", "profit after tax", "pat"), "pat"),
        (("diluted eps", "diluted earnings per share"), "diluted_eps"),
        (("basic eps", "eps in rs", "eps"), "basic_eps"),
        (("number of equity shares", "basic shares", "equity shares"), "basic_shares"),
        (("diluted shares", "weighted average diluted shares"), "diluted_shares"),
    ],
    "quarters": [
        (("sales", "revenue from operations", "revenue"), "revenue"),
        (("operating profit", "ebitda"), "ebitda"),
        (("net profit", "profit after tax", "pat"), "pat"),
        (("diluted eps", "diluted earnings per share"), "diluted_eps"),
        (("basic eps", "eps in rs", "eps"), "basic_eps"),
        (("number of equity shares", "basic shares", "equity shares"), "basic_shares"),
        (("diluted shares", "weighted average diluted shares"), "diluted_shares"),
    ],
    "quarterly_results": [
        (("sales", "revenue from operations", "revenue"), "revenue"),
        (("operating profit", "ebitda"), "ebitda"),
        (("net profit", "profit after tax", "pat"), "pat"),
        (("diluted eps", "diluted earnings per share"), "diluted_eps"),
        (("basic eps", "eps in rs", "eps"), "basic_eps"),
        (("number of equity shares", "basic shares", "equity shares"), "basic_shares"),
        (("diluted shares", "weighted average diluted shares"), "diluted_shares"),
    ],
    "balance_sheet": [
        (("borrowings", "total debt", "debt"), "debt"),
        (("cash & bank", "cash and cash equivalents", "cash equivalents", "cash"), "cash"),
        (("equity share capital", "equity capital"), "_equity_capital"),
        (("reserves",), "_reserves"),
        (("total equity", "net worth", "shareholders equity"), "equity"),
        (("gross block", "fixed assets"), "gross_block"),
        (("cwip", "capital work in progress"), "cwip"),
        (("trade receivables", "receivables", "debtors"), "receivables"),
        (("number of equity shares", "basic shares", "equity shares"), "basic_shares"),
        (("diluted shares", "weighted average diluted shares"), "diluted_shares"),
    ],
    "cash_flow": [
        (
            (
                "cash from operating activity",
                "cash from operations",
                "operating cash flow",
                "cfo",
            ),
            "cfo",
        ),
        (("fixed assets purchased", "capital expenditure", "capex"), "capex"),
    ],
    "ratios": [
        (("debtor days", "receivable days"), "receivable_days"),
        (("roce %", "roce"), "roce_pct"),
        (("roe %", "roe"), "roe_pct"),
    ],
}


def synthesize_ttm_period(
    quarterly_periods: list[AnnualFinancialPeriod],
    annual_periods: list[AnnualFinancialPeriod],
) -> AnnualFinancialPeriod | None:
    if len(quarterly_periods) < 4:
        return None
    q_sorted = sorted(
        quarterly_periods, key=lambda p: _period_sort_key(p.period_label, p.period_end)
    )
    window = q_sorted[-4:]
    latest_q = window[-1]
    a_sorted = sorted(annual_periods, key=lambda p: _period_sort_key(p.period_label, p.period_end))
    latest_a = a_sorted[-1] if a_sorted else None

    data: dict[str, Any] = {
        "period_label": "TTM",
        "period_end": latest_q.period_end or (latest_a.period_end if latest_a else None),
    }
    for field in _FLOW_FIELDS:
        vals = [getattr(p, field) for p in window]
        if all(v is not None for v in vals):
            data[field] = sum(float(v) for v in vals)
        elif (
            latest_a is not None
            and getattr(latest_a, field) is not None
            and field in {"cfo", "capex"}
        ):
            data[field] = getattr(latest_a, field)

    for field in _STOCK_FIELDS:
        val = getattr(latest_q, field)
        if val is None and latest_a is not None:
            val = getattr(latest_a, field)
        if val is not None:
            data[field] = val

    if len(data) <= 2:
        return None
    return AnnualFinancialPeriod.model_validate(data)


def parse_tapetide_financials(payload: dict[str, Any]) -> list[AnnualFinancialPeriod]:
    sections = payload.get("data")
    if not isinstance(sections, list):
        return []

    by_period: dict[str, dict[str, Any]] = {}
    equity_parts: dict[str, list[float]] = {}

    for sec_entry in sections:
        if not isinstance(sec_entry, dict):
            continue
        sec_name = str(sec_entry.get("section") or "").strip().lower()
        if sec_name in {"quarters", "quarterly_results"}:
            continue
        mapping = _SECTION_LINE_MAPPINGS.get(sec_name)
        if not mapping:
            continue
        table = sec_entry.get("data")
        if not isinstance(table, dict):
            continue
        for line_name, values in table.items():
            if not isinstance(values, dict):
                continue
            target_field = _match_field(str(line_name), mapping, section=sec_name)
            if target_field is None:
                continue
            for period_label, raw_val in values.items():
                label = str(period_label).strip()
                if not label or label.upper() == "TTM":
                    continue
                val = parse_float(raw_val, strip_percent=True)
                if val is None:
                    continue
                bucket = by_period.setdefault(
                    label,
                    {"period_label": label, "period_end": _parse_period_end(label)},
                )
                if target_field in {"_equity_capital", "_reserves"}:
                    equity_parts.setdefault(label, []).append(val)
                elif target_field == "capex":
                    bucket[target_field] = abs(val)
                elif target_field not in bucket:
                    bucket[target_field] = val

    for label, parts in equity_parts.items():
        bucket = by_period[label]
        if bucket.get("equity") is None:
            bucket["equity"] = sum(parts)

    periods = [AnnualFinancialPeriod.model_validate(data) for data in by_period.values()]
    periods.sort(key=lambda p: _period_sort_key(p.period_label, p.period_end))
    return periods


def parse_tapetide_ttm_and_quarters(
    payload: dict[str, Any],
) -> tuple[AnnualFinancialPeriod | None, list[AnnualFinancialPeriod]]:
    sections = payload.get("data")
    if not isinstance(sections, list):
        return None, []

    ttm_bucket: dict[str, Any] = {"period_label": "TTM", "period_end": None}
    q_by_period: dict[str, dict[str, Any]] = {}

    for sec_entry in sections:
        if not isinstance(sec_entry, dict):
            continue
        sec_name = str(sec_entry.get("section") or "").strip().lower()
        mapping = _SECTION_LINE_MAPPINGS.get(sec_name)
        if not mapping:
            continue
        table = sec_entry.get("data")
        if not isinstance(table, dict):
            continue
        is_quarter_section = sec_name in {"quarters", "quarterly_results"}
        for line_name, values in table.items():
            if not isinstance(values, dict):
                continue
            target_field = _match_field(str(line_name), mapping, section=sec_name)
            if target_field is None or target_field in {"_equity_capital", "_reserves"}:
                continue
            for period_label, raw_val in values.items():
                label = str(period_label).strip()
                if not label:
                    continue
                val = parse_float(raw_val, strip_percent=True)
                if val is None:
                    continue
                if label.upper() == "TTM":
                    ttm_bucket[target_field] = abs(val) if target_field == "capex" else val
                elif is_quarter_section:
                    q_bucket = q_by_period.setdefault(
                        label,
                        {"period_label": label, "period_end": _parse_period_end(label)},
                    )
                    q_bucket[target_field] = abs(val) if target_field == "capex" else val

    quarters = [AnnualFinancialPeriod.model_validate(d) for d in q_by_period.values()]
    quarters.sort(key=lambda p: _period_sort_key(p.period_label, p.period_end))

    if len(ttm_bucket) > 2:
        if ttm_bucket.get("period_end") is None and quarters:
            ttm_bucket["period_end"] = quarters[-1].period_end
        ttm_period: AnnualFinancialPeriod | None = AnnualFinancialPeriod.model_validate(ttm_bucket)
    else:
        annual_periods = parse_tapetide_financials(payload)
        ttm_period = synthesize_ttm_period(quarters, annual_periods)

    return ttm_period, quarters


_LENDER_FIELD_MAP: dict[str, str] = {
    "gross_npa_pct": "gnpa_pct",
    "gnpa_pct": "gnpa_pct",
    "net_npa_pct": "nnpa_pct",
    "nnpa_pct": "nnpa_pct",
    "pcr_pct": "pcr_pct",
    "credit_cost": "credit_cost_pct",
    "credit_cost_pct": "credit_cost_pct",
    "roa_pct": "roa_pct",
    "roe_pct": "roe_pct",
    "nim_pct": "nim_pct",
    "tier1_pct": "tier1_pct",
    "advances": "advances",
    "loans": "advances",
    "net_worth": "net_worth",
    "pat": "pat",
    "diluted_eps": "diluted_eps",
}


def parse_tapetide_lender_metrics(payload: dict[str, Any]) -> list[LenderPeriodMetrics]:
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []

    by_period: dict[str, dict[str, Any]] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        period_raw = str(
            item.get("period_end") or item.get("period") or item.get("date") or ""
        ).strip()
        if not period_raw:
            continue
        period_end = _parse_period_end(period_raw)
        bucket = by_period.setdefault(
            period_raw, {"period_label": period_raw, "period_end": period_end}
        )
        metric_name = str(item.get("metric") or "").strip().lower()
        if metric_name and "value" in item:
            target = _LENDER_FIELD_MAP.get(metric_name)
            val = parse_float(item.get("value"), strip_percent=True)
            if target and val is not None:
                bucket[target] = val
        else:
            for src_key, target in _LENDER_FIELD_MAP.items():
                if src_key in item and bucket.get(target) is None:
                    val = parse_float(item.get(src_key), strip_percent=True)
                    if val is not None:
                        bucket[target] = val

    out = [LenderPeriodMetrics.model_validate(data) for data in by_period.values()]
    out.sort(key=lambda p: _period_sort_key(p.period_label, p.period_end))
    return out


_XBRL_TAG_MAP: dict[str, str] = {
    "revenuefromoperations": "revenue",
    "totalsales": "revenue",
    "ebitda": "ebitda",
    "operatingprofit": "ebitda",
    "profitlossforperiod": "pat",
    "profitlossforperiodfromcontinuingoperations": "_pat_continuing",
    "profitaftertax": "pat",
    "netprofit": "pat",
    "profitbeforetax": "_pbt",
    "financecosts": "_finance_costs",
    "depreciationdepletionandamortisationexpense": "_depreciation",
    "cashflowsfromusedinoperatingactivities": "cfo",
    "netcashfromoperatingactivities": "cfo",
    "purchaseofpropertyplantandequipment": "capex",
    "capitalexpenditure": "capex",
    "borrowings": "debt",
    "totaldebt": "debt",
    "borrowingsnoncurrent": "_borrowings_noncurrent",
    "borrowingscurrent": "_borrowings_current",
    "cashandcashequivalents": "cash",
    "equity": "equity",
    "totalequity": "equity",
    "equityattributabletoownersofparent": "equity",
    "totalshareholdersequity": "equity",
    "networth": "equity",
    "equitysharecapital": "_equity_share_capital",
    "otherequity": "_other_equity",
    "grossblock": "gross_block",
    "propertyplantandequipment": "gross_block",
    "capitalworkinprogress": "cwip",
    "tradereceivables": "receivables",
    "tradereceivablescurrent": "_receivables_current",
    "tradereceivablesnoncurrent": "_receivables_noncurrent",
    "basicearningspershare": "basic_eps",
    "basicearningslosspersharefromcontinuinganddiscontinuedoperations": "basic_eps",
    "basicearningslosspersharefromcontinuingoperations": "basic_eps",
    "basiceps": "basic_eps",
    "dilutedearningspershare": "diluted_eps",
    "dilutedearningslosspersharefromcontinuinganddiscontinuedoperations": "diluted_eps",
    "dilutedearningslosspersharefromcontinuingoperations": "diluted_eps",
    "dilutedeps": "diluted_eps",
    "numberofequityshares": "basic_shares",
    "weightedaveragedilutedshares": "diluted_shares",
    "dilutedshares": "diluted_shares",
}


def _parse_xml_root(xml_text: str) -> ET.Element:
    cleaned = xml_text.lstrip("\ufeff \t\r\n")
    return ET.fromstring(cleaned)


def _parse_auditor_flags_from_root(root: ET.Element) -> AuditorFlags:
    qualified = False
    going_concern = False
    notes: list[str] = []

    for elem in root.iter():
        tag = strip_xml_ns(elem.tag).lower()
        if tag not in _AUDITOR_OPINION_TAGS:
            continue
        text = (elem.text or "").strip()
        if not text:
            continue
        if _XBRL_QUALIFIED_RE.search(text) and not _XBRL_UNMODIFIED_RE.search(text):
            qualified = True
            notes.append(text[:120])
        if _XBRL_GOING_CONCERN_RE.search(text) and not _XBRL_GOING_CONCERN_NEG_RE.search(text):
            going_concern = True
            notes.append(text[:120])

    return AuditorFlags(
        qualified_opinion=qualified,
        auditor_resigned=False,
        going_concern_doubt=going_concern,
        notes="; ".join(dict.fromkeys(notes))[:400],
    )


def parse_auditor_flags_from_xbrl(xml_text: str) -> AuditorFlags:
    return _parse_auditor_flags_from_root(_parse_xml_root(xml_text))


def _parse_xbrl_contexts(
    root: ET.Element,
) -> dict[str, dict[str, Any]]:
    contexts: dict[str, dict[str, Any]] = {}
    for elem in root.iter():
        if strip_xml_ns(elem.tag).lower() != "context":
            continue
        ctx_id = (elem.attrib.get("id") or "").strip()
        if not ctx_id:
            continue
        start_dt: date | None = None
        end_dt: date | None = None
        instant_dt: date | None = None
        basis_hint: str | None = None
        is_segmented = False
        for sub in elem.iter():
            stag = strip_xml_ns(sub.tag).lower()
            stext = (sub.text or "").strip()
            if not stext:
                continue
            if stag == "startdate":
                start_dt = _parse_period_end(stext)
            elif stag == "enddate":
                end_dt = _parse_period_end(stext)
            elif stag == "instant":
                instant_dt = _parse_period_end(stext)
            elif stag in {"explicitmember", "typedmember"}:
                low = stext.lower()
                if "consolidated" in low:
                    basis_hint = "CONSOLIDATED"
                elif "standalone" in low:
                    basis_hint = "STANDALONE"
                else:
                    is_segmented = True
        duration_days = (end_dt - start_dt).days if start_dt and end_dt else None
        contexts[ctx_id] = {
            "start_date": start_dt,
            "end_date": end_dt,
            "instant": instant_dt,
            "duration_days": duration_days,
            "basis": basis_hint,
            "is_segmented": is_segmented,
        }
    return contexts


def _parse_xbrl_units(root: ET.Element) -> dict[str, str]:
    units: dict[str, str] = {}
    for elem in root.iter():
        if strip_xml_ns(elem.tag).lower() != "unit":
            continue
        unit_id = (elem.attrib.get("id") or "").strip()
        if not unit_id:
            continue
        measure_text = ""
        for sub in elem.iter():
            if strip_xml_ns(sub.tag).lower() == "measure" and (sub.text or "").strip():
                measure_text = (sub.text or "").strip().lower()
                break
        units[unit_id] = measure_text
    return units


def _resolve_rounding_scale(root: ET.Element) -> float | None:
    for elem in root.iter():
        tag = strip_xml_ns(elem.tag).lower()
        if tag in {
            "levelofroundingusedinfinancialstatements",
            "levelofroundingusedinfinancialstatement",
            "roundingunit",
        }:
            text = (elem.text or "").strip().lower()
            for token, factor in _ROUNDING_SCALE_TO_CR.items():
                if token in text:
                    return factor
    return None


def _monetary_multiplier(
    unit_ref: str,
    units: dict[str, str],
    rounding_scale: float | None,
    decimals: str | None = None,
) -> float:
    measure = units.get(unit_ref, "")
    is_inr = "inr" in measure and "shares" not in measure
    if is_inr and decimals is not None and decimals.strip() != "":
        return 1e-7
    if rounding_scale is not None:
        return rounding_scale
    if is_inr:
        return 1e-7
    return 1.0


def _resolve_xbrl_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    resolved = dict(bucket)
    if resolved.get("pat") is None and resolved.get("_pat_continuing") is not None:
        resolved["pat"] = resolved["_pat_continuing"]
    if resolved.get("debt") is None and (
        resolved.get("_borrowings_noncurrent") is not None
        or resolved.get("_borrowings_current") is not None
    ):
        resolved["debt"] = (resolved.get("_borrowings_noncurrent") or 0.0) + (
            resolved.get("_borrowings_current") or 0.0
        )
    if resolved.get("equity") is None and (
        resolved.get("_equity_share_capital") is not None
        or resolved.get("_other_equity") is not None
    ):
        resolved["equity"] = (resolved.get("_equity_share_capital") or 0.0) + (
            resolved.get("_other_equity") or 0.0
        )
    if (
        resolved.get("ebitda") is None
        and resolved.get("_pbt") is not None
        and (
            resolved.get("_finance_costs") is not None or resolved.get("_depreciation") is not None
        )
    ):
        resolved["ebitda"] = (
            float(resolved["_pbt"])
            + (resolved.get("_finance_costs") or 0.0)
            + (resolved.get("_depreciation") or 0.0)
        )
    if resolved.get("receivables") is None and (
        resolved.get("_receivables_current") is not None
        or resolved.get("_receivables_noncurrent") is not None
    ):
        resolved["receivables"] = (resolved.get("_receivables_current") or 0.0) + (
            resolved.get("_receivables_noncurrent") or 0.0
        )
    return {k: v for k, v in resolved.items() if not k.startswith("_")}


def parse_financial_xbrl_periods(
    xml_text: str, ticker: str = ""
) -> tuple[list[AnnualFinancialPeriod], list[AnnualFinancialPeriod], str, AuditorFlags]:
    root = _parse_xml_root(xml_text)
    contexts = _parse_xbrl_contexts(root)
    units = _parse_xbrl_units(root)
    rounding_scale = _resolve_rounding_scale(root)
    auditor_flags = _parse_auditor_flags_from_root(root)

    explicit_basis = ""
    fallback_period_end: date | None = None
    fallback_label = ""
    duration_buckets: dict[tuple[date | str, bool], dict[str, Any]] = {}
    instant_buckets: dict[date, dict[str, Any]] = {}
    seen_basis_hints: set[str] = set()

    for elem in root.iter():
        tag = strip_xml_ns(elem.tag).lower()
        if tag in {"context", "unit", "schemaref", "period", "startdate", "enddate", "instant"}:
            continue
        text = (elem.text or "").strip()
        if not text:
            continue
        if tag == "natureofreportstandaloneconsolidated":
            low = text.lower()
            if "consol" in low:
                explicit_basis = "CONSOLIDATED"
            elif "stand" in low:
                explicit_basis = "STANDALONE"
            continue
        if (
            tag in {"periodenddate", "dateofendofreportingperiod", "enddate"}
            and fallback_period_end is None
        ):
            fallback_period_end = _parse_period_end(text)
            if not fallback_label:
                fallback_label = text
            continue

        target = _XBRL_TAG_MAP.get(tag)
        if target is None:
            continue
        ctx_ref = (elem.attrib.get("contextRef") or "").strip()
        ctx = contexts.get(ctx_ref)
        if ctx and ctx.get("is_segmented"):
            continue
        val = parse_float(text, strip_percent=True)
        if val is None:
            continue
        unit_ref = (elem.attrib.get("unitRef") or "").strip()
        if target in _MONETARY_XBRL_FIELDS:
            val *= _monetary_multiplier(
                unit_ref,
                units,
                rounding_scale,
                decimals=elem.attrib.get("decimals"),
            )
        if target == "capex":
            val = abs(val)

        if ctx and ctx.get("basis"):
            seen_basis_hints.add(str(ctx["basis"]))

        if ctx and ctx.get("instant") is not None and ctx.get("end_date") is None:
            inst: date = ctx["instant"]
            bucket = instant_buckets.setdefault(inst, {})
            bucket[target] = val
        elif ctx and ctx.get("end_date") is not None:
            end_dt: date = ctx["end_date"]
            dur = ctx.get("duration_days")
            is_q = dur is not None and 45 <= dur <= 135
            key: tuple[date | str, bool] = (end_dt, is_q)
            bucket = duration_buckets.setdefault(
                key, {"period_label": end_dt.isoformat(), "period_end": end_dt}
            )
            bucket[target] = val
        else:
            key = ("__fallback__", False)
            bucket = duration_buckets.setdefault(key, {})
            bucket[target] = val

    fallback_key: tuple[date | str, bool] = ("__fallback__", False)
    if fallback_key in duration_buckets:
        fb = duration_buckets.pop(fallback_key)
        label = fallback_label or (
            fallback_period_end.isoformat() if fallback_period_end else (ticker or "UNKNOWN")
        )
        fb.setdefault("period_label", label)
        fb.setdefault("period_end", fallback_period_end)
        fb_key: tuple[date | str, bool] = (
            fallback_period_end if fallback_period_end is not None else label,
            False,
        )
        existing = duration_buckets.setdefault(fb_key, {})
        for k, v in fb.items():
            existing.setdefault(k, v)

    annual_periods: list[AnnualFinancialPeriod] = []
    quarterly_periods: list[AnnualFinancialPeriod] = []
    for (_raw_key, is_q), bucket in duration_buckets.items():
        p_end = bucket.get("period_end")
        if isinstance(p_end, date) and p_end in instant_buckets:
            for field, val in instant_buckets[p_end].items():
                bucket.setdefault(field, val)
        if not bucket.get("period_label"):
            bucket["period_label"] = (
                p_end.isoformat() if isinstance(p_end, date) else (ticker or "UNKNOWN")
            )
        model = AnnualFinancialPeriod.model_validate(_resolve_xbrl_bucket(bucket))
        if is_q:
            quarterly_periods.append(model)
        else:
            annual_periods.append(model)

    if not annual_periods and not quarterly_periods and instant_buckets:
        for inst, vals in instant_buckets.items():
            annual_periods.append(
                AnnualFinancialPeriod.model_validate(
                    _resolve_xbrl_bucket(
                        {"period_label": inst.isoformat(), "period_end": inst, **vals}
                    )
                )
            )
    elif annual_periods or quarterly_periods:
        attached_dates = {
            p.period_end for p in (*annual_periods, *quarterly_periods) if p.period_end is not None
        }
        for inst, vals in instant_buckets.items():
            if inst not in attached_dates:
                annual_periods.append(
                    AnnualFinancialPeriod.model_validate(
                        _resolve_xbrl_bucket(
                            {"period_label": inst.isoformat(), "period_end": inst, **vals}
                        )
                    )
                )

    annual_periods.sort(key=lambda p: _period_sort_key(p.period_label, p.period_end))
    quarterly_periods.sort(key=lambda p: _period_sort_key(p.period_label, p.period_end))

    if explicit_basis:
        basis = explicit_basis
    elif "CONSOLIDATED" in seen_basis_hints:
        basis = "CONSOLIDATED"
    elif "STANDALONE" in seen_basis_hints:
        basis = "STANDALONE"
    else:
        basis = "CONSOLIDATED"

    return annual_periods, quarterly_periods, basis, auditor_flags


def parse_financial_xbrl_xml(xml_text: str, ticker: str = "") -> AnnualFinancialPeriod:
    annual, quarterly, _basis, _flags = parse_financial_xbrl_periods(xml_text, ticker=ticker)
    if annual:
        return annual[-1]
    if quarterly:
        return quarterly[-1]
    return AnnualFinancialPeriod(period_label=ticker or "UNKNOWN")


def _merge_auditor_flags(base: AuditorFlags, extra: AuditorFlags) -> AuditorFlags:
    notes = "; ".join(n for n in (base.notes.strip(), extra.notes.strip()) if n)
    return AuditorFlags(
        qualified_opinion=base.qualified_opinion or extra.qualified_opinion,
        auditor_resigned=base.auditor_resigned or extra.auditor_resigned,
        going_concern_doubt=base.going_concern_doubt or extra.going_concern_doubt,
        notes=notes[:400],
    )


def _merge_period_lists(
    existing: list[AnnualFinancialPeriod],
    incoming: list[AnnualFinancialPeriod],
) -> list[AnnualFinancialPeriod]:
    if not existing:
        return sorted(incoming, key=lambda p: _period_sort_key(p.period_label, p.period_end))
    if not incoming:
        return sorted(existing, key=lambda p: _period_sort_key(p.period_label, p.period_end))
    merged: dict[str, dict[str, Any]] = {}
    for period in (*existing, *incoming):
        key = (
            period.period_end.isoformat()
            if period.period_end is not None
            else period.period_label.strip().upper()
        )
        dump = period.model_dump()
        bucket = merged.setdefault(key, dump)
        for field, value in dump.items():
            if value is not None and bucket.get(field) is None:
                bucket[field] = value
    out = [AnnualFinancialPeriod.model_validate(d) for d in merged.values()]
    out.sort(key=lambda p: _period_sort_key(p.period_label, p.period_end))
    return out


def _merge_xbrl_into_map(
    out: dict[str, CompanyFundamentals],
    ticker: str,
    xml_text: str,
    *,
    filename_hint: str = "",
) -> None:
    annual, quarterly, detected_basis, xbrl_flags = parse_financial_xbrl_periods(
        xml_text, ticker=ticker
    )
    hint_upper = filename_hint.upper()
    is_standalone = "STANDALONE" in hint_upper or (
        "CONSOL" not in hint_upper and detected_basis == "STANDALONE"
    )
    if ticker in out:
        existing = out[ticker]
        merged_flags = _merge_auditor_flags(existing.auditor_flags, xbrl_flags)
        if is_standalone:
            updated_stand = _merge_period_lists(existing.standalone_periods, annual)
            if existing.consolidated_periods:
                merged_q = existing.quarterly_periods
                ttm = existing.ttm_period
            else:
                merged_q = _merge_period_lists(existing.quarterly_periods, quarterly)
                ttm = existing.ttm_period or synthesize_ttm_period(merged_q, updated_stand)
            out[ticker] = existing.model_copy(
                update={
                    "standalone_periods": updated_stand,
                    "quarterly_periods": merged_q,
                    "ttm_period": ttm,
                    "auditor_flags": merged_flags,
                }
            )
        else:
            had_consol = bool(existing.consolidated_periods)
            updated_consol = _merge_period_lists(existing.consolidated_periods, annual)
            if had_consol:
                merged_q = _merge_period_lists(existing.quarterly_periods, quarterly)
                ttm = existing.ttm_period or synthesize_ttm_period(merged_q, updated_consol)
            else:
                merged_q = list(quarterly)
                ttm = synthesize_ttm_period(merged_q, updated_consol)
            out[ticker] = existing.model_copy(
                update={
                    "consolidated_periods": updated_consol,
                    "quarterly_periods": merged_q,
                    "ttm_period": ttm,
                    "has_subsidiaries": True,
                    "auditor_flags": merged_flags,
                }
            )
    else:
        ttm = synthesize_ttm_period(quarterly, annual)
        if is_standalone:
            out[ticker] = CompanyFundamentals(
                ticker=ticker,
                standalone_periods=annual,
                quarterly_periods=quarterly,
                ttm_period=ttm,
                auditor_flags=xbrl_flags,
            )
        else:
            out[ticker] = CompanyFundamentals(
                ticker=ticker,
                has_subsidiaries=True,
                consolidated_periods=annual,
                quarterly_periods=quarterly,
                ttm_period=ttm,
                auditor_flags=xbrl_flags,
            )


def load_fundamentals_from_local(local_dir: Path) -> dict[str, CompanyFundamentals]:
    out: dict[str, CompanyFundamentals] = {}

    unified = local_dir / "fundamentals.json"
    if unified.exists():
        raw = json.loads(unified.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and all(isinstance(v, dict) for v in raw.values()):
            for key, item in raw.items():
                payload = dict(item)
                payload.setdefault("ticker", key)
                comp = CompanyFundamentals.model_validate(payload)
                out[comp.ticker.upper()] = comp
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    comp = CompanyFundamentals.model_validate(item)
                    out[comp.ticker.upper()] = comp

    fund_dir = local_dir / "fundamentals"
    if fund_dir.is_dir():
        for path in sorted(fund_dir.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    raw.setdefault("ticker", path.stem.upper())
                    comp = CompanyFundamentals.model_validate(raw)
                    out[comp.ticker.upper()] = comp
            except Exception:
                continue

    screener_dir = local_dir / "screener"
    if screener_dir.is_dir():
        from src.ingestion.screener_adapter import _merge_screener_companies, load_screener_dir

        for ticker, comp in load_screener_dir(screener_dir).items():
            key = ticker.upper()
            out[key] = _merge_screener_companies(out[key], comp) if key in out else comp

    xbrl_dir = local_dir / "xbrl"
    if xbrl_dir.is_dir():
        for path in sorted(xbrl_dir.glob("*.xml")):
            stem = path.stem.upper()
            ticker = stem.split("_")[0]
            try:
                _merge_xbrl_into_map(
                    out,
                    ticker,
                    path.read_text(encoding="utf-8", errors="replace"),
                    filename_hint=stem,
                )
            except ET.ParseError:
                continue

    return out


def _merge_corp_actions_into_company(
    company: CompanyFundamentals,
    ca_summary: Any,
) -> CompanyFundamentals:
    if ca_summary is None:
        return company
    updates: dict[str, Any] = {}
    if ca_summary.has_recent_demerger:
        updates["is_demerger_queue"] = True
    if ca_summary.equity_raises_3y > company.equity_raises_3y:
        updates["equity_raises_3y"] = ca_summary.equity_raises_3y
    if getattr(ca_summary, "has_ndu_encumbrance", False):
        updates["has_ndu_encumbrance"] = True
    shp = ca_summary.shareholding
    if shp is not None:
        if company.basic_shares is None and shp.basic_shares > 0:
            updates["basic_shares"] = shp.basic_shares
        if shp.pending_dilution_shares > company.pending_convertible_shares:
            updates["pending_convertible_shares"] = shp.pending_dilution_shares
        if company.promoter_holding_pct is None and shp.promoter_holding_pct is not None:
            updates["promoter_holding_pct"] = shp.promoter_holding_pct
        if company.promoter_pledge_pct is None and shp.promoter_pledge_pct is not None:
            updates["promoter_pledge_pct"] = shp.promoter_pledge_pct
    ca_flags = getattr(ca_summary, "auditor_flags", None)
    if isinstance(ca_flags, AuditorFlags):
        merged = _merge_auditor_flags(company.auditor_flags, ca_flags)
        if merged != company.auditor_flags:
            updates["auditor_flags"] = merged
    return company.model_copy(update=updates) if updates else company


def _extract_payload_meta_float(payload: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    sources: list[dict[str, Any]] = [payload]
    for container_key in ("meta", "profile", "summary"):
        sub = payload.get(container_key)
        if isinstance(sub, dict):
            sources.append(sub)
    for src in sources:
        lower = {str(k).strip().lower(): v for k, v in src.items()}
        for key in keys:
            if key in lower:
                val = parse_float(lower[key], strip_percent=True)
                if val is not None:
                    return val
    return None


def _compute_max_abs_daily_return_pct(bars: list[Any]) -> float | None:
    ordered = sorted(bars, key=lambda b: b.trade_date)
    max_move: float | None = None
    prev_close: float | None = None
    for bar in ordered:
        px = bar.raw_close if bar.raw_close is not None and bar.raw_close > 0 else bar.close
        if px is None or px <= 0:
            continue
        if prev_close is not None and prev_close > 0:
            move = abs((px - prev_close) / prev_close) * 100.0
            max_move = move if max_move is None else max(max_move, move)
        prev_close = px
    return max_move


def _fetch_basis_xbrl_files(
    exchange_client: ExchangeFilingsClient,
    ticker: str,
    cache_dir: Path,
    *,
    consolidated: bool,
    force_refresh: bool = False,
) -> list[str]:
    if hasattr(exchange_client, "fetch_financial_xbrl_files"):
        return exchange_client.fetch_financial_xbrl_files(
            ticker,
            cache_dir,
            consolidated=consolidated,
            force_refresh=force_refresh,
        )
    xml_text = exchange_client.fetch_financial_xbrl(
        ticker,
        cache_dir,
        consolidated=consolidated,
        force_refresh=force_refresh,
    )
    return [xml_text] if xml_text else []


def load_fundamentals_for_universe(
    universe_rows: list[dict[str, Any]],
    *,
    source: str,
    as_of_date: date,
    settings: PipelineSettings,
    tapetide_client: TapetideClient | None = None,
    exchange_client: ExchangeFilingsClient | None = None,
    local_dir: Path | None = None,
    cache_dir: Path | None = None,
    force_refresh: bool = False,
) -> tuple[list[CompanyFundamentals], list[str]]:
    notes: list[str] = []
    local_map: dict[str, CompanyFundamentals] = {}
    if local_dir is not None:
        local_map = load_fundamentals_from_local(local_dir)

    tickers = [str(r["ticker"]).strip().upper() for r in universe_rows]
    ca_map, ca_notes = load_corp_actions_for_universe(
        tickers,
        source=source,
        as_of_date=as_of_date,
        lookback_months=settings.quant.demerger_lookback_months,
        tapetide_client=tapetide_client,
        exchange_client=exchange_client,
        local_dir=local_dir,
        cache_dir=cache_dir,
        force_refresh=force_refresh,
    )
    notes.extend(ca_notes)

    companies: list[CompanyFundamentals] = []
    tapetide_stubbed = False

    for row in universe_rows:
        ticker = str(row["ticker"]).strip().upper()
        comp: CompanyFundamentals | None = None

        if (
            source in {"tapetide", "hybrid"}
            and tapetide_client is not None
            and not tapetide_stubbed
        ):
            try:
                consol_payload: dict[str, Any] = {}
                consol_periods: list[AnnualFinancialPeriod] = []
                ttm_period: AnnualFinancialPeriod | None = None
                quarterly_periods: list[AnnualFinancialPeriod] = []
                try:
                    consol_payload = tapetide_client.get_financials(
                        ticker, basis="consolidated", periods=10, as_of=as_of_date
                    )
                    consol_periods = parse_tapetide_financials(consol_payload)
                    ttm_period, quarterly_periods = parse_tapetide_ttm_and_quarters(consol_payload)
                except TapetideSubscriptionRequiredError:
                    raise
                except Exception as exc:
                    notes.append(f"CONSOLIDATED_MISS:{ticker}:{exc}")

                standalone_periods: list[AnnualFinancialPeriod] = []
                stand_payload: dict[str, Any] = {}
                try:
                    stand_payload = tapetide_client.get_financials(
                        ticker, basis="standalone", periods=10, as_of=as_of_date
                    )
                    standalone_periods = parse_tapetide_financials(stand_payload)
                    if ttm_period is None and not consol_periods:
                        ttm_period, quarterly_periods = parse_tapetide_ttm_and_quarters(
                            stand_payload
                        )
                except TapetideSubscriptionRequiredError:
                    raise
                except Exception as exc:
                    notes.append(f"STANDALONE_MISS:{ticker}:{exc}")

                lender_periods: list[LenderPeriodMetrics] = []
                if row.get("is_bfsi"):
                    try:
                        lm_payload = tapetide_client.get_lender_metrics(ticker, as_of=as_of_date)
                        lender_periods = parse_tapetide_lender_metrics(lm_payload)
                    except TapetideSubscriptionRequiredError:
                        raise
                    except Exception as exc:
                        notes.append(f"LENDER_METRICS_MISS:{ticker}:{exc}")

                if not consol_periods and not standalone_periods and not lender_periods:
                    raise ValueError("no financial or lender periods returned by Tapetide")

                cmp_val = _extract_payload_meta_float(
                    consol_payload, ("cmp", "current_price", "price")
                ) or _extract_payload_meta_float(stand_payload, ("cmp", "current_price", "price"))
                basic_mcap_cr = _extract_payload_meta_float(
                    consol_payload, ("basic_mcap_cr", "market_cap_cr", "market_cap")
                ) or _extract_payload_meta_float(
                    stand_payload, ("basic_mcap_cr", "market_cap_cr", "market_cap")
                )
                basic_shares = _extract_payload_meta_float(
                    consol_payload, ("basic_shares", "total_shares", "equity_shares")
                ) or _extract_payload_meta_float(
                    stand_payload, ("basic_shares", "total_shares", "equity_shares")
                )
                pending_conv = (
                    _extract_payload_meta_float(
                        consol_payload, ("pending_convertible_shares", "pending_dilution_shares")
                    )
                    or 0.0
                )
                max_daily_ret: float | None = None
                try:
                    bars = tapetide_client.get_price_history(ticker, days=60, interval="daily")
                    if bars:
                        latest_bar = max(bars, key=lambda b: b.trade_date)
                        bar_px = (
                            latest_bar.raw_close
                            if latest_bar.raw_close is not None and latest_bar.raw_close > 0
                            else latest_bar.close
                        )
                        if cmp_val is None and bar_px is not None and bar_px > 0:
                            cmp_val = bar_px
                        max_daily_ret = _compute_max_abs_daily_return_pct(bars)
                except TapetideSubscriptionRequiredError:
                    raise
                except Exception as exc:
                    notes.append(f"PRICE_HISTORY_MISS:{ticker}:{exc}")

                comp = CompanyFundamentals(
                    ticker=ticker,
                    sector=str(row.get("sector") or "UNKNOWN"),
                    value_chain_theme=str(row.get("value_chain_theme") or "UNCLASSIFIED"),
                    is_bfsi=bool(row.get("is_bfsi", False)),
                    is_demerger_queue=bool(row.get("is_demerger_queue", False)),
                    in_portfolio=bool(row.get("in_portfolio", False)),
                    has_subsidiaries=bool(consol_periods),
                    cmp=cmp_val,
                    basic_mcap_cr=basic_mcap_cr,
                    basic_shares=basic_shares,
                    pending_convertible_shares=pending_conv,
                    max_abs_daily_return_pct=max_daily_ret,
                    consolidated_periods=consol_periods,
                    standalone_periods=standalone_periods,
                    quarterly_periods=quarterly_periods,
                    ttm_period=ttm_period,
                    lender_periods=lender_periods,
                )
            except TapetideSubscriptionRequiredError as exc:
                if source == "tapetide":
                    raise
                tapetide_stubbed = True
                notes.append(f"FUNDAMENTALS_TAPETIDE_STUB_FALLBACK: {exc}")
            except Exception as exc:
                notes.append(f"FUNDAMENTALS_MISS:{ticker}:{exc}")

        if comp is None and ticker in local_map:
            base = local_map[ticker]
            comp = base.model_copy(
                update={
                    "sector": (
                        base.sector
                        if base.sector != "UNKNOWN"
                        else str(row.get("sector") or "UNKNOWN")
                    ),
                    "value_chain_theme": (
                        base.value_chain_theme
                        if base.value_chain_theme != "UNCLASSIFIED"
                        else str(row.get("value_chain_theme") or "UNCLASSIFIED")
                    ),
                    "is_bfsi": bool(row.get("is_bfsi", base.is_bfsi)),
                    "is_demerger_queue": bool(
                        row.get("is_demerger_queue", False) or base.is_demerger_queue
                    ),
                    "in_portfolio": bool(row.get("in_portfolio", False) or base.in_portfolio),
                }
            )

        if comp is None and exchange_client is not None and cache_dir is not None:
            temp_map: dict[str, CompanyFundamentals] = {}
            try:
                consol_xmls = _fetch_basis_xbrl_files(
                    exchange_client,
                    ticker,
                    cache_dir,
                    consolidated=True,
                    force_refresh=force_refresh,
                )
                for xml_text in consol_xmls:
                    _merge_xbrl_into_map(temp_map, ticker, xml_text, filename_hint="CONSOLIDATED")
            except Exception as exc:
                notes.append(f"EXCHANGE_FIN_XBRL_MISS:{ticker}:CONSOLIDATED:{exc}")
            try:
                stand_xmls = _fetch_basis_xbrl_files(
                    exchange_client,
                    ticker,
                    cache_dir,
                    consolidated=False,
                    force_refresh=force_refresh,
                )
                for xml_text in stand_xmls:
                    _merge_xbrl_into_map(temp_map, ticker, xml_text, filename_hint="STANDALONE")
            except Exception as exc:
                notes.append(f"EXCHANGE_FIN_XBRL_MISS:{ticker}:STANDALONE:{exc}")
            fetched = temp_map.get(ticker)
            if fetched is not None:
                comp = fetched.model_copy(
                    update={
                        "sector": str(row.get("sector") or "UNKNOWN"),
                        "value_chain_theme": str(row.get("value_chain_theme") or "UNCLASSIFIED"),
                        "is_bfsi": bool(row.get("is_bfsi", False)),
                        "is_demerger_queue": bool(row.get("is_demerger_queue", False)),
                        "in_portfolio": bool(row.get("in_portfolio", False)),
                    }
                )
        elif (
            comp is not None
            and source in {"nse", "hybrid"}
            and comp.consolidated_periods
            and not comp.standalone_periods
            and exchange_client is not None
            and cache_dir is not None
        ):
            try:
                stand_xmls = _fetch_basis_xbrl_files(
                    exchange_client,
                    ticker,
                    cache_dir,
                    consolidated=False,
                    force_refresh=force_refresh,
                )
                if stand_xmls:
                    temp_map = {ticker: comp}
                    for xml_text in stand_xmls:
                        _merge_xbrl_into_map(temp_map, ticker, xml_text, filename_hint="STANDALONE")
                    comp = temp_map[ticker]
            except Exception as exc:
                notes.append(f"EXCHANGE_FIN_XBRL_MISS:{ticker}:STANDALONE:{exc}")

        if comp is None:
            notes.append(f"MISSING_FUNDAMENTALS:{ticker}")
            continue

        comp = _merge_corp_actions_into_company(comp, ca_map.get(ticker))
        derived_updates: dict[str, Any] = {}
        if comp.basic_shares is None:
            latest_src = comp.consolidated_periods or comp.standalone_periods
            if latest_src and latest_src[-1].basic_shares and latest_src[-1].basic_shares > 0:
                derived_updates["basic_shares"] = latest_src[-1].basic_shares
        final_shares = derived_updates.get("basic_shares", comp.basic_shares)
        if (
            comp.basic_mcap_cr is None
            and final_shares
            and final_shares > 0
            and comp.cmp
            and comp.cmp > 0
        ):
            derived_updates["basic_mcap_cr"] = (final_shares * comp.cmp) / 1e7
        if derived_updates:
            comp = comp.model_copy(update=derived_updates)

        companies.append(comp)

    return companies, notes
