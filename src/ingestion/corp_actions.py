from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.ingestion.tapetide_client import (
    TapetideClient,
    TapetideSubscriptionRequiredError,
)

_DEMERGER_KEYWORDS = (
    "demerger",
    "de-merger",
    "scheme of arrangement",
    "amalgamation",
    "spin-off",
    "spin off",
    "spinoff",
    "merger",
    "restructuring",
    "composite scheme",
)

_EQUITY_RAISE_KEYWORDS = (
    "qip",
    "qualified institutional placement",
    "preferential",
    "warrant",
    "warrants",
    "rights issue",
    "ccd",
    "ocd",
    "fccb",
    "compulsorily convertible",
    "optionally convertible",
    "fpo",
    "follow-on",
)


class CorporateActionEvent(BaseModel):
    ticker: str
    ex_date: date | None = None
    purpose: str = ""
    category: str = "OTHER"


class ShareholdingDilutionInfo(BaseModel):
    ticker: str
    quarter_end: date | None = None
    basic_shares: float = 0.0
    pending_dilution_shares: float = 0.0
    promoter_holding_pct: float | None = None
    promoter_pledged_shares: float = 0.0
    promoter_pledge_pct: float | None = None
    is_zero_promoter: bool = False


class CorporateActionsSummary(BaseModel):
    ticker: str
    has_recent_demerger: bool = False
    demerger_events: list[CorporateActionEvent] = Field(default_factory=list)
    equity_raises_3y: int = 0
    equity_raise_events: list[CorporateActionEvent] = Field(default_factory=list)
    shareholding: ShareholdingDilutionInfo | None = None


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _parse_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("%", "").replace("₹", "")
    if not text or text in {"-", "--", "NA", "N/A", "null", "None"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text in {"-", "NA", "N/A", "null", "None"}:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt).date()
        except ValueError:
            continue
    return None


def classify_corporate_action(purpose: str) -> str:
    lower = (purpose or "").strip().lower()
    if not lower:
        return "OTHER"
    for kw in _DEMERGER_KEYWORDS:
        if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", lower):
            return "DEMERGER"
    for kw in _EQUITY_RAISE_KEYWORDS:
        if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", lower):
            return "EQUITY_RAISE"
    return "OTHER"


def parse_corporate_actions_events(
    raw_events: list[dict[str, Any]],
    ticker: str,
    as_of_date: date,
    lookback_months: int = 36,
) -> CorporateActionsSummary:
    symbol = ticker.strip().upper()
    cutoff = as_of_date - timedelta(days=int(round(lookback_months * 30.4375)))
    demerger_events: list[CorporateActionEvent] = []
    equity_raise_events: list[CorporateActionEvent] = []

    for item in raw_events:
        if not isinstance(item, dict):
            continue
        purpose = str(
            item.get("purpose")
            or item.get("subject")
            or item.get("title")
            or item.get("description")
            or item.get("event")
            or ""
        ).strip()
        ex_date = _parse_date(
            item.get("ex_date") or item.get("date") or item.get("record_date")
        )
        if ex_date is not None and (ex_date < cutoff or ex_date > as_of_date):
            continue
        category = str(item.get("category") or "").strip().upper()
        if category not in {"DEMERGER", "EQUITY_RAISE"}:
            category = classify_corporate_action(purpose)
        ev = CorporateActionEvent(
            ticker=symbol,
            ex_date=ex_date,
            purpose=purpose,
            category=category,
        )
        if category == "DEMERGER":
            demerger_events.append(ev)
        elif category == "EQUITY_RAISE":
            equity_raise_events.append(ev)

    return CorporateActionsSummary(
        ticker=symbol,
        has_recent_demerger=bool(demerger_events),
        demerger_events=demerger_events,
        equity_raises_3y=len(equity_raise_events),
        equity_raise_events=equity_raise_events,
    )


def parse_shareholding_xbrl_xml(xml_text: str, ticker: str = "") -> ShareholdingDilutionInfo:
    root = ET.fromstring(xml_text)
    symbol = ticker.strip().upper()
    quarter_end: date | None = None

    basic_shares_candidates: list[float] = []
    warrant_shares = 0.0
    convertible_shares = 0.0
    esop_shares = 0.0
    explicit_pending = 0.0
    promoter_holding_pct: float | None = None
    promoter_shares = 0.0
    promoter_pledged_shares = 0.0
    promoter_pledge_pct: float | None = None

    _BASIC_TAGS = {
        "numberofequityshares",
        "numberoffullypaidupequityshares",
        "numberofsharesheldindematerializedform",
        "totalnumberofshares",
        "totalshares",
        "basicshares",
        "numberofequitysharesunderlying",
    }
    _WARRANT_TAGS = {
        "numberofsharesunderlyingoutstandingwarrants",
        "sharesunderlyingwarrants",
        "outstandingwarrants",
        "warrantsshares",
        "numberofwarrants",
    }
    _CONV_TAGS = {
        "numberofsharesunderlyingoutstandingconvertiblesecurities",
        "numberofsharesunderlyingoutstandingconvertiblesecuritiesincludingwarrants",
        "sharesunderlyingconvertiblesecurities",
        "convertiblesecuritiesshares",
        "ccdshares",
        "ocdshares",
    }
    _ESOP_TAGS = {
        "numberofsharesunderlyingesops",
        "esopshares",
    }
    _PROMOTER_PCT_TAGS = {
        "shareholdingasapercentageoftotalnumberofsharesofpromoterandpromotergroup",
        "promoterandpromotergroupshareholdingpercentage",
        "promoterholdingpct",
        "promoterpercentage",
    }
    _PROMOTER_SHARES_TAGS = {
        "numberofsharesheldbypromoterandpromotergroup",
        "promoterandpromotergroupshares",
        "promotershares",
    }
    _PLEDGED_SHARES_TAGS = {
        "numberofsharespledgedorotherwiseencumbered",
        "numberofsharespledgedorotherwiseencumberedbypromoter",
        "promoterpledgedshares",
        "pledgedshares",
    }
    _PLEDGE_PCT_TAGS = {
        "percentageofsharespledgedorotherwiseencumberedasapercentageofpromoterholding",
        "asapercentageoftotalsharesheldbypromoter",
        "promoterpledgepct",
        "pledgepct",
    }

    for elem in root.iter():
        tag = _strip_ns(elem.tag).lower()
        text = (elem.text or "").strip()
        if not text:
            continue
        if tag in {"symbol", "nsesymbol", "scripsymbol"} and not symbol:
            symbol = text.upper()
            continue
        if (
            tag in {"dateofreport", "periodenddate", "quarterend", "enddate"}
            and quarter_end is None
        ):
            quarter_end = _parse_date(text)
            continue

        val = _parse_float(text)
        if val is None:
            continue

        ctx = (elem.attrib.get("contextRef") or "").lower()
        is_promoter_ctx = ("promoter" in ctx) and ("nonpromoter" not in ctx)
        is_total_ctx = not ctx or "total" in ctx or "shareholdingpattern" in ctx

        if tag in _WARRANT_TAGS and (is_total_ctx or "total" not in ctx):
            warrant_shares = max(warrant_shares, val)
        elif tag in _CONV_TAGS and (is_total_ctx or "total" not in ctx):
            if "includingwarrants" in tag:
                explicit_pending = max(explicit_pending, val)
            else:
                convertible_shares = max(convertible_shares, val)
        elif tag in _ESOP_TAGS:
            esop_shares = max(esop_shares, val)
        elif tag in _BASIC_TAGS and "promoter" not in tag and "public" not in tag:
            if is_total_ctx or not basic_shares_candidates:
                if "numberofequitysharesunderlying" != tag:
                    basic_shares_candidates.append(val)
        elif tag in _PROMOTER_PCT_TAGS:
            promoter_holding_pct = val
        elif tag in _PROMOTER_SHARES_TAGS:
            promoter_shares = max(promoter_shares, val)
        elif tag in _PLEDGED_SHARES_TAGS:
            if is_promoter_ctx or "promoter" in tag or not ctx:
                promoter_pledged_shares = max(promoter_pledged_shares, val)
        elif tag in _PLEDGE_PCT_TAGS:
            promoter_pledge_pct = val

    basic_shares = max(basic_shares_candidates) if basic_shares_candidates else 0.0
    if explicit_pending > 0:
        pending_dilution_shares = (
            max(explicit_pending, warrant_shares + convertible_shares) + esop_shares
        )
    else:
        pending_dilution_shares = warrant_shares + convertible_shares + esop_shares

    if promoter_pledge_pct is None and promoter_shares > 0 and promoter_pledged_shares > 0:
        promoter_pledge_pct = (promoter_pledged_shares / promoter_shares) * 100.0

    is_zero_promoter = promoter_holding_pct is not None and promoter_holding_pct <= 0.01

    return ShareholdingDilutionInfo(
        ticker=symbol,
        quarter_end=quarter_end,
        basic_shares=basic_shares,
        pending_dilution_shares=pending_dilution_shares,
        promoter_holding_pct=promoter_holding_pct,
        promoter_pledged_shares=promoter_pledged_shares,
        promoter_pledge_pct=0.0 if is_zero_promoter else promoter_pledge_pct,
        is_zero_promoter=is_zero_promoter,
    )


def parse_tapetide_shareholding_and_pledge(
    shp_payload: dict[str, Any] | None,
    pledge_payload: dict[str, Any] | None,
    ticker: str,
) -> ShareholdingDilutionInfo:
    symbol = ticker.strip().upper()
    promoter_holding_pct: float | None = None
    promoter_pledge_pct: float | None = None
    quarter_end: date | None = None

    if isinstance(shp_payload, dict):
        pp = shp_payload.get("promoter_pledge")
        if isinstance(pp, dict):
            val = _parse_float(pp.get("pct_of_promoter_holding"))
            if val is not None:
                promoter_pledge_pct = val
            if quarter_end is None:
                quarter_end = _parse_date(pp.get("as_of_date"))

        data_list = shp_payload.get("data")
        if isinstance(data_list, list) and data_list:
            entry = data_list[0] if isinstance(data_list[0], dict) else {}
            table = entry.get("data") if isinstance(entry.get("data"), dict) else entry
            if isinstance(table, dict):
                prom_row = None
                for key, row in table.items():
                    if "promoter" in str(key).lower() and isinstance(row, dict):
                        prom_row = row
                        break
                if prom_row:
                    # Pick latest non-null value
                    items = list(prom_row.items())
                    for period_label, raw_val in reversed(items):
                        parsed = _parse_float(raw_val)
                        if parsed is not None:
                            promoter_holding_pct = parsed
                            if quarter_end is None:
                                quarter_end = _parse_date(period_label)
                            break

    if isinstance(pledge_payload, dict):
        pdata = pledge_payload.get("data")
        if isinstance(pdata, dict):
            val = _parse_float(pdata.get("latest_pledged_pct_of_promoter_holding"))
            if val is not None:
                promoter_pledge_pct = val

    is_zero_promoter = promoter_holding_pct is not None and promoter_holding_pct <= 0.01
    if is_zero_promoter:
        promoter_pledge_pct = 0.0

    return ShareholdingDilutionInfo(
        ticker=symbol,
        quarter_end=quarter_end,
        promoter_holding_pct=promoter_holding_pct,
        promoter_pledge_pct=promoter_pledge_pct,
        is_zero_promoter=is_zero_promoter,
    )


def _extract_event_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("data", "events", "results", "corporate_actions"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def load_corp_actions_for_universe(
    tickers: list[str],
    *,
    source: str,
    as_of_date: date,
    lookback_months: int = 36,
    tapetide_client: TapetideClient | None = None,
    local_dir: Path | None = None,
) -> tuple[dict[str, CorporateActionsSummary], list[str]]:
    summaries: dict[str, CorporateActionsSummary] = {}
    notes: list[str] = []
    tapetide_unavailable = False

    for raw_ticker in tickers:
        ticker = raw_ticker.strip().upper()
        events: list[dict[str, Any]] = []
        shp_info: ShareholdingDilutionInfo | None = None

        if (
            source in {"tapetide", "hybrid"}
            and tapetide_client is not None
            and not tapetide_unavailable
        ):
            try:
                ca_payload = tapetide_client.get_corporate_actions(ticker)
                events = _extract_event_list(ca_payload)
                shp_payload = None
                pledge_payload = None
                try:
                    shp_payload = tapetide_client.get_shareholding(ticker)
                except TapetideSubscriptionRequiredError:
                    raise
                except Exception as exc:
                    notes.append(f"SHAREHOLDING_MISS:{ticker}:{exc}")
                try:
                    pledge_payload = tapetide_client.get_promoter_pledge(ticker)
                except TapetideSubscriptionRequiredError:
                    raise
                except Exception as exc:
                    notes.append(f"PLEDGE_MISS:{ticker}:{exc}")
                if shp_payload is not None or pledge_payload is not None:
                    shp_info = parse_tapetide_shareholding_and_pledge(
                        shp_payload, pledge_payload, ticker
                    )
            except TapetideSubscriptionRequiredError as exc:
                if source == "tapetide":
                    raise
                tapetide_unavailable = True
                notes.append(f"CORP_ACTIONS_TAPETIDE_STUB_FALLBACK: {exc}")
            except Exception as exc:
                notes.append(f"CORP_ACTIONS_MISS:{ticker}:{exc}")

        if local_dir is not None:
            ca_file = local_dir / "corp_actions" / f"{ticker}.json"
            if not events and ca_file.exists():
                payload = json.loads(ca_file.read_text(encoding="utf-8"))
                events = _extract_event_list(payload)
            xbrl_file = local_dir / "shareholding_xbrl" / f"{ticker}.xml"
            if xbrl_file.exists():
                xml_info = parse_shareholding_xbrl_xml(
                    xbrl_file.read_text(encoding="utf-8"), ticker=ticker
                )
                if shp_info is None:
                    shp_info = xml_info
                else:
                    shp_info = shp_info.model_copy(
                        update={
                            "basic_shares": xml_info.basic_shares or shp_info.basic_shares,
                            "pending_dilution_shares": (
                                xml_info.pending_dilution_shares or shp_info.pending_dilution_shares
                            ),
                            "promoter_pledged_shares": (
                                xml_info.promoter_pledged_shares or shp_info.promoter_pledged_shares
                            ),
                        }
                    )

        summary = parse_corporate_actions_events(
            events, ticker, as_of_date=as_of_date, lookback_months=lookback_months
        )
        if shp_info is not None:
            summary = summary.model_copy(update={"shareholding": shp_info})
        summaries[ticker] = summary

    return summaries, notes
