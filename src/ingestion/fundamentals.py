from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.config import PipelineSettings
from src.ingestion.corp_actions import load_corp_actions_for_universe
from src.ingestion.tapetide_client import (
    TapetideClient,
    TapetideSubscriptionRequiredError,
)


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


class AuditorFlags(BaseModel):
    qualified_opinion: bool = False
    auditor_resigned: bool = False
    going_concern_doubt: bool = False
    notes: str = ""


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
    auditor_flags: AuditorFlags = Field(default_factory=AuditorFlags)
    consolidated_periods: list[AnnualFinancialPeriod] = Field(default_factory=list)
    standalone_periods: list[AnnualFinancialPeriod] = Field(default_factory=list)
    lender_periods: list[LenderPeriodMetrics] = Field(default_factory=list)


_MONTH_LABEL_RE = re.compile(r"^([A-Za-z]{3,9})\s+(\d{4})$")


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("₹", "").replace("%", "")
    if not text or text in {"-", "--", "NA", "N/A", "null", "None"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_period_end(label: str) -> date | None:
    text = (label or "").strip()
    if not text or text.upper() == "TTM":
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt).date()
        except ValueError:
            continue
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


def _match_field(line_name: str, mapping: list[tuple[tuple[str, ...], str]]) -> str | None:
    lower = line_name.strip().lower()
    for patterns, field_name in mapping:
        if any(p == lower or p in lower for p in patterns):
            return field_name
    return None


_SECTION_LINE_MAPPINGS: dict[str, list[tuple[tuple[str, ...], str]]] = {
    "profit_loss": [
        (("sales", "revenue from operations", "revenue"), "revenue"),
        (("operating profit", "ebitda"), "ebitda"),
        (("net profit", "profit after tax", "pat"), "pat"),
        (("diluted eps", "eps in rs", "eps"), "diluted_eps"),
    ],
    "balance_sheet": [
        (("borrowings", "total debt", "debt"), "debt"),
        (("cash & bank", "cash and cash equivalents", "cash equivalents", "cash"), "cash"),
        (("equity capital",), "_equity_capital"),
        (("reserves",), "_reserves"),
        (("total equity", "net worth", "shareholders equity"), "equity"),
        (("gross block", "fixed assets"), "gross_block"),
        (("cwip", "capital work in progress"), "cwip"),
        (("trade receivables", "receivables", "debtors"), "receivables"),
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
        mapping = _SECTION_LINE_MAPPINGS.get(sec_name)
        if not mapping:
            continue
        table = sec_entry.get("data")
        if not isinstance(table, dict):
            continue
        for line_name, values in table.items():
            if not isinstance(values, dict):
                continue
            target_field = _match_field(str(line_name), mapping)
            if target_field is None:
                continue
            for period_label, raw_val in values.items():
                label = str(period_label).strip()
                if not label or label.upper() == "TTM":
                    continue
                val = _to_float(raw_val)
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
        field_map = {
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
        metric_name = str(item.get("metric") or "").strip().lower()
        if metric_name and "value" in item:
            target = field_map.get(metric_name)
            val = _to_float(item.get("value"))
            if target and val is not None:
                bucket[target] = val
        else:
            for src_key, target in field_map.items():
                if src_key in item and bucket.get(target) is None:
                    val = _to_float(item.get(src_key))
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
    "profitaftertax": "pat",
    "netprofit": "pat",
    "cashflowsfromusedinoperatingactivities": "cfo",
    "netcashfromoperatingactivities": "cfo",
    "purchaseofpropertyplantandequipment": "capex",
    "capitalexpenditure": "capex",
    "borrowings": "debt",
    "totaldebt": "debt",
    "cashandcashequivalents": "cash",
    "equity": "equity",
    "totalshareholdersequity": "equity",
    "networth": "equity",
    "grossblock": "gross_block",
    "propertyplantandequipment": "gross_block",
    "capitalworkinprogress": "cwip",
    "tradereceivables": "receivables",
    "dilutedearningspershare": "diluted_eps",
    "dilutedeps": "diluted_eps",
    "numberofequityshares": "basic_shares",
    "weightedaveragedilutedshares": "diluted_shares",
    "dilutedshares": "diluted_shares",
}


def parse_financial_xbrl_xml(xml_text: str, ticker: str = "") -> AnnualFinancialPeriod:
    root = ET.fromstring(xml_text)
    period_label = ""
    period_end: date | None = None
    values: dict[str, float] = {}

    for elem in root.iter():
        tag = _strip_ns(elem.tag).lower()
        text = (elem.text or "").strip()
        if not text:
            continue
        if tag in {"periodenddate", "dateofendofreportingperiod", "enddate"} and period_end is None:
            period_end = _parse_period_end(text)
            if not period_label:
                period_label = text
            continue
        target = _XBRL_TAG_MAP.get(tag)
        if target is None:
            continue
        val = _to_float(text)
        if val is None:
            continue
        if target == "capex":
            val = abs(val)
        values[target] = val

    if not period_label:
        period_label = period_end.isoformat() if period_end else (ticker or "UNKNOWN")

    return AnnualFinancialPeriod(
        period_label=period_label,
        period_end=period_end,
        **values,
    )


def load_fundamentals_from_local(local_dir: Path) -> dict[str, CompanyFundamentals]:
    out: dict[str, CompanyFundamentals] = {}

    unified = local_dir / "fundamentals.json"
    if unified.exists():
        raw = json.loads(unified.read_text(encoding="utf-8"))
        items = raw.values() if isinstance(raw, dict) else raw
        if isinstance(raw, dict) and all(isinstance(v, dict) for v in raw.values()):
            for key, item in raw.items():
                payload = dict(item)
                payload.setdefault("ticker", key)
                comp = CompanyFundamentals.model_validate(payload)
                out[comp.ticker.upper()] = comp
        elif isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    comp = CompanyFundamentals.model_validate(item)
                    out[comp.ticker.upper()] = comp

    fund_dir = local_dir / "fundamentals"
    if fund_dir.is_dir():
        for path in sorted(fund_dir.glob("*.json")):
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("ticker", path.stem.upper())
                comp = CompanyFundamentals.model_validate(raw)
                out[comp.ticker.upper()] = comp

    xbrl_dir = local_dir / "xbrl"
    if xbrl_dir.is_dir():
        for path in sorted(xbrl_dir.glob("*.xml")):
            stem = path.stem.upper()
            ticker = stem.split("_")[0]
            period = parse_financial_xbrl_xml(path.read_text(encoding="utf-8"), ticker=ticker)
            if ticker in out:
                existing = out[ticker]
                if "STANDALONE" in stem:
                    updated = list(existing.standalone_periods) + [period]
                    out[ticker] = existing.model_copy(update={"standalone_periods": updated})
                else:
                    updated = list(existing.consolidated_periods) + [period]
                    out[ticker] = existing.model_copy(
                        update={"consolidated_periods": updated, "has_subsidiaries": True}
                    )
            else:
                if "STANDALONE" in stem:
                    out[ticker] = CompanyFundamentals(ticker=ticker, standalone_periods=[period])
                else:
                    out[ticker] = CompanyFundamentals(
                        ticker=ticker,
                        has_subsidiaries=True,
                        consolidated_periods=[period],
                    )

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
    return company.model_copy(update=updates) if updates else company


def load_fundamentals_for_universe(
    universe_rows: list[dict[str, Any]],
    *,
    source: str,
    as_of_date: date,
    settings: PipelineSettings,
    tapetide_client: TapetideClient | None = None,
    local_dir: Path | None = None,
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
        local_dir=local_dir,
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
                consol_payload = tapetide_client.get_financials(
                    ticker, basis="consolidated", periods=10, as_of=as_of_date
                )
                consol_periods = parse_tapetide_financials(consol_payload)
                standalone_periods: list[AnnualFinancialPeriod] = []
                try:
                    stand_payload = tapetide_client.get_financials(
                        ticker, basis="standalone", periods=10, as_of=as_of_date
                    )
                    standalone_periods = parse_tapetide_financials(stand_payload)
                except TapetideSubscriptionRequiredError:
                    raise
                except Exception as exc:
                    notes.append(f"STANDALONE_MISS:{ticker}:{exc}")

                lender_periods: list[LenderPeriodMetrics] = []
                if row.get("is_bfsi"):
                    try:
                        lm_payload = tapetide_client.get_lender_metrics(
                            ticker, as_of=as_of_date
                        )
                        lender_periods = parse_tapetide_lender_metrics(lm_payload)
                    except TapetideSubscriptionRequiredError:
                        raise
                    except Exception as exc:
                        notes.append(f"LENDER_METRICS_MISS:{ticker}:{exc}")

                comp = CompanyFundamentals(
                    ticker=ticker,
                    sector=str(row.get("sector") or "UNKNOWN"),
                    value_chain_theme=str(row.get("value_chain_theme") or "UNCLASSIFIED"),
                    is_bfsi=bool(row.get("is_bfsi", False)),
                    is_demerger_queue=bool(row.get("is_demerger_queue", False)),
                    in_portfolio=bool(row.get("in_portfolio", False)),
                    has_subsidiaries=bool(consol_periods),
                    consolidated_periods=consol_periods,
                    standalone_periods=standalone_periods,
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

        if comp is None:
            notes.append(f"MISSING_FUNDAMENTALS:{ticker}")
            continue

        comp = _merge_corp_actions_into_company(comp, ca_map.get(ticker))
        companies.append(comp)

    return companies, notes
