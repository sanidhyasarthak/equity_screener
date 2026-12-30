from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

from src.ingestion.fundamentals import (
    _SECTION_LINE_MAPPINGS,
    AnnualFinancialPeriod,
    CompanyFundamentals,
    _match_field,
    _merge_period_lists,
    _parse_period_end,
    _period_sort_key,
    synthesize_ttm_period,
)
from src.utils import parse_float

_SECTION_HEADERS: dict[str, str] = {
    "meta": "meta",
    "summary": "meta",
    "profit & loss": "profit_loss",
    "profit and loss": "profit_loss",
    "profit_loss": "profit_loss",
    "quarters": "quarters",
    "quarterly results": "quarters",
    "balance sheet": "balance_sheet",
    "balance_sheet": "balance_sheet",
    "cash flow": "cash_flow",
    "cash flows": "cash_flow",
    "cash_flow": "cash_flow",
    "ratios": "ratios",
    "shareholding": "shareholding",
    "shareholding pattern": "shareholding",
}


def _period_key(p: AnnualFinancialPeriod) -> tuple[int, str, str]:
    return _period_sort_key(p.period_label, p.period_end)


def _rows_to_company(
    rows: list[list[Any]],
    ticker: str,
    *,
    basis_hint: str | None = None,
) -> CompanyFundamentals:
    symbol = ticker.strip().upper()
    section = "meta"
    annual_headers: list[str] = []
    quarter_headers: list[str] = []
    annual_data: dict[str, dict[str, Any]] = {}
    annual_equity_parts: dict[str, list[float]] = {}
    quarter_data: dict[str, dict[str, Any]] = {}
    ttm_data: dict[str, Any] = {"period_label": "TTM", "period_end": None}
    meta: dict[str, Any] = {}
    promoter_holding_pct: float | None = None
    promoter_pledge_pct: float | None = None

    for raw_row in rows:
        cells = [str(c).strip() if c is not None else "" for c in raw_row]
        while cells and not cells[-1]:
            cells.pop()
        if not cells:
            continue
        first = cells[0]
        first_lower = first.lower()

        if len(cells) == 1 or all(not c for c in cells[1:]):
            mapped = _SECTION_HEADERS.get(first_lower)
            if mapped is not None:
                section = mapped
                if mapped == "quarters":
                    quarter_headers = []
                elif mapped in {"profit_loss", "balance_sheet", "cash_flow", "ratios"}:
                    annual_headers = []
                continue

        if section == "meta":
            if len(cells) >= 2:
                val = parse_float(cells[1], strip_percent=True)
                if first_lower in {"symbol", "ticker", "nse symbol"}:
                    symbol = cells[1].upper() or symbol
                elif first_lower in {"sector"}:
                    meta["sector"] = cells[1]
                elif first_lower in {"current price", "cmp", "price"} and val is not None:
                    meta["cmp"] = val
                elif (
                    first_lower in {"market cap", "market capitalization", "basic_mcap_cr"}
                    and val is not None
                ):
                    meta["basic_mcap_cr"] = val
                elif (
                    first_lower
                    in {"no. of equity shares", "basic shares", "shares", "equity shares"}
                    and val is not None
                ):
                    meta["basic_shares"] = val
                elif first_lower in {"pending convertible shares", "warrants"} and val is not None:
                    meta["pending_convertible_shares"] = val
                elif (
                    first_lower in {"promoter holding", "promoter holding %", "promoters"}
                    and val is not None
                ):
                    promoter_holding_pct = val
                elif (
                    first_lower in {"pledged percentage", "promoter pledge", "pledge %"}
                    and val is not None
                ):
                    promoter_pledge_pct = val
                elif first_lower in {"basis"}:
                    meta["has_subsidiaries"] = "consol" in cells[1].lower()
            continue

        if first_lower in {"report date", "narration", "period", "metric", "particulars", ""}:
            if section == "quarters":
                quarter_headers = cells[1:]
            else:
                annual_headers = cells[1:]
            continue

        if section == "shareholding":
            vals = [parse_float(c, strip_percent=True) for c in cells[1:]]
            non_null = [v for v in vals if v is not None]
            if non_null:
                if "pledge" in first_lower:
                    promoter_pledge_pct = non_null[-1]
                elif "promoter" in first_lower:
                    promoter_holding_pct = non_null[-1]
            continue

        mapping = _SECTION_LINE_MAPPINGS.get(section)
        target_field = _match_field(first, mapping, section=section) if mapping else None
        if target_field is None:
            continue

        headers = quarter_headers if section == "quarters" else annual_headers
        for idx, raw_val in enumerate(cells[1:]):
            if idx >= len(headers):
                break
            label = headers[idx].strip()
            if not label:
                continue
            val = parse_float(raw_val, strip_percent=True)
            if val is None:
                continue
            if section == "quarters":
                bucket = quarter_data.setdefault(
                    label, {"period_label": label, "period_end": _parse_period_end(label)}
                )
                if target_field == "capex":
                    bucket.setdefault(target_field, abs(val))
                elif target_field not in {"_equity_capital", "_reserves"}:
                    bucket.setdefault(target_field, val)
            elif label.upper() == "TTM":
                if target_field == "capex":
                    ttm_data.setdefault(target_field, abs(val))
                elif target_field not in {"_equity_capital", "_reserves"}:
                    ttm_data.setdefault(target_field, val)
            else:
                bucket = annual_data.setdefault(
                    label, {"period_label": label, "period_end": _parse_period_end(label)}
                )
                if target_field in {"_equity_capital", "_reserves"}:
                    annual_equity_parts.setdefault(label, []).append(val)
                elif target_field == "capex":
                    bucket.setdefault(target_field, abs(val))
                else:
                    bucket.setdefault(target_field, val)

    for label, parts in annual_equity_parts.items():
        if label in annual_data and annual_data[label].get("equity") is None:
            annual_data[label]["equity"] = sum(parts)

    annual_periods = sorted(
        (AnnualFinancialPeriod.model_validate(d) for d in annual_data.values()),
        key=_period_key,
    )
    quarterly_periods = sorted(
        (AnnualFinancialPeriod.model_validate(d) for d in quarter_data.values()),
        key=_period_key,
    )
    ttm_period = (
        AnnualFinancialPeriod.model_validate(ttm_data)
        if len(ttm_data) > 2
        else synthesize_ttm_period(quarterly_periods, annual_periods)
    )

    if "has_subsidiaries" in meta:
        has_subs = bool(meta["has_subsidiaries"])
    elif basis_hint == "STANDALONE":
        has_subs = False
    elif basis_hint == "CONSOLIDATED":
        has_subs = True
    else:
        has_subs = True
    return CompanyFundamentals(
        ticker=symbol,
        sector=str(meta.get("sector") or "UNKNOWN"),
        has_subsidiaries=has_subs,
        cmp=meta.get("cmp"),
        basic_mcap_cr=meta.get("basic_mcap_cr"),
        basic_shares=meta.get("basic_shares"),
        pending_convertible_shares=float(meta.get("pending_convertible_shares") or 0.0),
        promoter_holding_pct=promoter_holding_pct,
        promoter_pledge_pct=promoter_pledge_pct,
        consolidated_periods=annual_periods if has_subs else [],
        standalone_periods=[] if has_subs else annual_periods,
        quarterly_periods=quarterly_periods,
        ttm_period=ttm_period,
    )


def parse_screener_csv(
    text: str,
    ticker: str,
    *,
    basis_hint: str | None = None,
) -> CompanyFundamentals:
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    return _rows_to_company(list(reader), ticker, basis_hint=basis_hint)


def parse_screener_xlsx(
    path: Path,
    ticker: str,
    *,
    basis_hint: str | None = None,
) -> CompanyFundamentals:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        rows: list[list[Any]] = []
        if "Data Sheet" in wb.sheetnames:
            ws = wb["Data Sheet"]
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
        else:
            for name in wb.sheetnames:
                lower = name.strip().lower()
                if lower in _SECTION_HEADERS:
                    rows.append([name])
                    ws = wb[name]
                    rows.extend(list(r) for r in ws.iter_rows(values_only=True))
                elif lower in {"meta", "summary"}:
                    ws = wb[name]
                    rows.extend(list(r) for r in ws.iter_rows(values_only=True))
        return _rows_to_company(rows, ticker, basis_hint=basis_hint)
    finally:
        wb.close()


def _merge_screener_companies(
    existing: CompanyFundamentals,
    incoming: CompanyFundamentals,
) -> CompanyFundamentals:
    consol = _merge_period_lists(existing.consolidated_periods, incoming.consolidated_periods)
    stand = _merge_period_lists(existing.standalone_periods, incoming.standalone_periods)
    existing_has_consol = bool(existing.consolidated_periods)
    incoming_has_consol = bool(incoming.consolidated_periods)
    if existing_has_consol and not incoming_has_consol:
        quarters = existing.quarterly_periods
        ttm = existing.ttm_period or synthesize_ttm_period(quarters, consol)
    elif incoming_has_consol and not existing_has_consol:
        quarters = incoming.quarterly_periods
        ttm = incoming.ttm_period or synthesize_ttm_period(quarters, consol)
    else:
        quarters = _merge_period_lists(existing.quarterly_periods, incoming.quarterly_periods)
        ttm = (
            existing.ttm_period
            or incoming.ttm_period
            or synthesize_ttm_period(quarters, consol or stand)
        )
    return existing.model_copy(
        update={
            "sector": existing.sector if existing.sector != "UNKNOWN" else incoming.sector,
            "has_subsidiaries": existing.has_subsidiaries
            or incoming.has_subsidiaries
            or bool(consol),
            "cmp": existing.cmp if existing.cmp is not None else incoming.cmp,
            "basic_mcap_cr": (
                existing.basic_mcap_cr
                if existing.basic_mcap_cr is not None
                else incoming.basic_mcap_cr
            ),
            "basic_shares": (
                existing.basic_shares
                if existing.basic_shares is not None
                else incoming.basic_shares
            ),
            "pending_convertible_shares": max(
                existing.pending_convertible_shares, incoming.pending_convertible_shares
            ),
            "promoter_holding_pct": (
                existing.promoter_holding_pct
                if existing.promoter_holding_pct is not None
                else incoming.promoter_holding_pct
            ),
            "promoter_pledge_pct": (
                existing.promoter_pledge_pct
                if existing.promoter_pledge_pct is not None
                else incoming.promoter_pledge_pct
            ),
            "consolidated_periods": consol,
            "standalone_periods": stand,
            "quarterly_periods": quarters,
            "ttm_period": ttm,
        }
    )


def _basis_hint_from_stem(stem: str) -> str | None:
    upper = stem.upper()
    if "STANDALONE" in upper:
        return "STANDALONE"
    if "CONSOL" in upper:
        return "CONSOLIDATED"
    return None


def load_screener_dir(screener_dir: Path) -> dict[str, CompanyFundamentals]:
    out: dict[str, CompanyFundamentals] = {}
    if not screener_dir.is_dir():
        return out
    for path in sorted(screener_dir.iterdir()):
        if not path.is_file():
            continue
        suffix = path.suffix.lower()
        ticker = path.stem.upper().split("_")[0]
        basis_hint = _basis_hint_from_stem(path.stem)
        if suffix == ".csv":
            comp = parse_screener_csv(
                path.read_text(encoding="utf-8-sig"),
                ticker,
                basis_hint=basis_hint,
            )
        elif suffix in {".xlsx", ".xlsm"}:
            comp = parse_screener_xlsx(path, ticker, basis_hint=basis_hint)
        else:
            continue
        key = comp.ticker.upper()
        out[key] = _merge_screener_companies(out[key], comp) if key in out else comp
    return out
