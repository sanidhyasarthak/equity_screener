from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.ingestion.exchange_filings import ExchangeFilingsClient
from src.ingestion.tapetide_client import (
    TapetideClient,
    TapetideSubscriptionRequiredError,
)
from src.utils import parse_date, parse_float, strip_xml_ns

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

_BASIC_TAGS = frozenset(
    {
        "numberofequityshares",
        "numberoffullypaidupequityshares",
        "numberofsharesheldindematerializedform",
        "totalnumberofshares",
        "totalshares",
        "basicshares",
    }
)
_WARRANT_TAGS = frozenset(
    {
        "numberofsharesunderlyingoutstandingwarrants",
        "sharesunderlyingwarrants",
        "outstandingwarrants",
        "warrantsshares",
        "numberofwarrants",
    }
)
_CONV_TAGS = frozenset(
    {
        "numberofsharesunderlyingoutstandingconvertiblesecurities",
        "numberofsharesunderlyingoutstandingconvertiblesecuritiesincludingwarrants",
        "sharesunderlyingconvertiblesecurities",
        "convertiblesecuritiesshares",
        "ccdshares",
        "ocdshares",
    }
)
_ESOP_TAGS = frozenset(
    {
        "numberofsharesunderlyingesops",
        "esopshares",
    }
)
_PROMOTER_PCT_TAGS = frozenset(
    {
        "shareholdingasapercentageoftotalnumberofsharesofpromoterandpromotergroup",
        "promoterandpromotergroupshareholdingpercentage",
        "promoterholdingpct",
        "promoterpercentage",
    }
)
_PROMOTER_SHARES_TAGS = frozenset(
    {
        "numberofsharesheldbypromoterandpromotergroup",
        "promoterandpromotergroupshares",
        "promotershares",
    }
)
_PLEDGED_SHARES_TAGS = frozenset(
    {
        "numberofsharespledgedorotherwiseencumbered",
        "numberofsharespledgedorotherwiseencumberedbypromoter",
        "promoterpledgedshares",
        "pledgedshares",
    }
)
_PLEDGE_PCT_TAGS = frozenset(
    {
        "percentageofsharespledgedorotherwiseencumberedasapercentageofpromoterholding",
        "asapercentageoftotalsharesheldbypromoter",
        "promoterpledgepct",
        "pledgepct",
    }
)

_RESIGNATION_RE = re.compile(
    r"(resign\w*\s+of\s+(?:statutory\s+)?auditor|auditor\w*\s+resign\w*|section\s+143\s*\(\s*12\s*\))",
    re.IGNORECASE,
)
_QUALIFIED_RE = re.compile(
    r"(qualified\s+opinion|adverse\s+opinion|disclaimer\s+of\s+opinion|"
    r"modified\s+opinion|audit\s+qualification|qualification\s+in\s+audit)",
    re.IGNORECASE,
)
_QUALIFIED_NEGATION_RE = re.compile(
    r"(unmodified\s+opinion|unqualified\s+opinion|without\s+qualification|"
    r"no\s+qualification|no\s+audit\s+qualification)",
    re.IGNORECASE,
)
_GOING_CONCERN_RE = re.compile(r"going\s+concern", re.IGNORECASE)
_GOING_CONCERN_NEGATION_RE = re.compile(r"no\s+material\s+uncertainty", re.IGNORECASE)
_NDU_RE = re.compile(r"(non[-\s]?disposal\s+undertaking|\bndu\b)", re.IGNORECASE)
_NDU_RELEASE_RE = re.compile(
    r"(release\s+of|revocation\s+of|termination\s+of|withdrawal\s+of|"
    r"released|revoked|terminated|no\s+ndu|no\s+non[-\s]?disposal)",
    re.IGNORECASE,
)
_PROMOTER_SUBCATEGORY_TOKENS = (
    "indian",
    "foreign",
    "individual",
    "huf",
    "bodycorporate",
    "bodiescorporate",
    "government",
    "financialinstitution",
    "trust",
    "nri",
    "fii",
    "overseas",
    "personactinginconcert",
)


class AuditorFlags(BaseModel):
    qualified_opinion: bool = False
    auditor_resigned: bool = False
    going_concern_doubt: bool = False
    notes: str = ""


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
    auditor_flags: AuditorFlags = Field(default_factory=AuditorFlags)
    has_ndu_encumbrance: bool = False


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


def parse_auditor_flags_from_announcements(
    events: list[dict[str, Any]],
    as_of_date: date,
    lookback_months: int = 36,
) -> tuple[AuditorFlags, bool]:
    cutoff = as_of_date - timedelta(days=round(lookback_months * 30.4375))
    qualified = False
    resigned = False
    going_concern = False
    has_ndu = False
    matched_notes: list[str] = []

    for item in events:
        if not isinstance(item, dict):
            continue
        ev_date = parse_date(
            item.get("ex_date")
            or item.get("date")
            or item.get("an_dt")
            or item.get("sort_date")
            or item.get("broadcast_date")
            or item.get("record_date")
        )
        if ev_date is not None and (ev_date < cutoff or ev_date > as_of_date):
            continue
        parts = [
            str(item.get(k) or "").strip()
            for k in (
                "purpose",
                "subject",
                "desc",
                "attchmntText",
                "headline",
                "title",
                "description",
            )
        ]
        text = " ".join(p for p in parts if p)
        if not text:
            continue
        if _RESIGNATION_RE.search(text):
            resigned = True
            matched_notes.append(text[:120])
        if _QUALIFIED_RE.search(text) and not _QUALIFIED_NEGATION_RE.search(text):
            qualified = True
            matched_notes.append(text[:120])
        if _GOING_CONCERN_RE.search(text) and not _GOING_CONCERN_NEGATION_RE.search(text):
            going_concern = True
            matched_notes.append(text[:120])
        if _NDU_RE.search(text) and not _NDU_RELEASE_RE.search(text):
            has_ndu = True

    deduped_notes = "; ".join(dict.fromkeys(matched_notes))
    return (
        AuditorFlags(
            qualified_opinion=qualified,
            auditor_resigned=resigned,
            going_concern_doubt=going_concern,
            notes=deduped_notes[:400],
        ),
        has_ndu,
    )


def parse_corporate_actions_events(
    raw_events: list[dict[str, Any]],
    ticker: str,
    as_of_date: date,
    lookback_months: int = 36,
) -> CorporateActionsSummary:
    symbol = ticker.strip().upper()
    cutoff = as_of_date - timedelta(days=round(lookback_months * 30.4375))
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
        ex_date = parse_date(item.get("ex_date") or item.get("date") or item.get("record_date"))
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


def _classify_shp_contexts(root: ET.Element) -> dict[str, str]:
    roles: dict[str, str] = {}
    for elem in root.iter():
        if strip_xml_ns(elem.tag).lower() != "context":
            continue
        ctx_id = (elem.attrib.get("id") or "").strip()
        if not ctx_id:
            continue
        members: list[str] = []
        for sub in elem.iter():
            if strip_xml_ns(sub.tag).lower() in {"explicitmember", "typedmember"}:
                member_text = (sub.text or "").strip().lower()
                if member_text:
                    members.append(member_text)
        joined = " ".join(members)
        if not members:
            roles[ctx_id.lower()] = "total"
        elif "nonpromoter" in joined or "public" in joined:
            roles[ctx_id.lower()] = "public"
        elif "promoter" in joined:
            if any(tok in joined for tok in _PROMOTER_SUBCATEGORY_TOKENS):
                roles[ctx_id.lower()] = "promoter_sub"
            else:
                roles[ctx_id.lower()] = "promoter"
        elif "shareholdingpattern" in joined or "total" in joined:
            roles[ctx_id.lower()] = "total"
        else:
            roles[ctx_id.lower()] = "detail"
    return roles


def _context_role(ctx_ref: str, ctx_roles: dict[str, str]) -> str:
    low = ctx_ref.strip().lower()
    if not low:
        return "total"
    if low in ctx_roles:
        return ctx_roles[low]
    if "nonpromoter" in low or "public" in low:
        return "public"
    if "promoter" in low:
        if any(tok in low for tok in _PROMOTER_SUBCATEGORY_TOKENS):
            return "promoter_sub"
        return "promoter"
    if any(token in low for token in ("total", "shareholdingpattern", "onei", "maini")):
        return "total"
    return "detail"


def parse_shareholding_xbrl_xml(xml_text: str, ticker: str = "") -> ShareholdingDilutionInfo:
    root = ET.fromstring(xml_text.lstrip("\ufeff \t\r\n"))
    symbol = ticker.strip().upper()
    quarter_end: date | None = None
    ctx_roles = _classify_shp_contexts(root)

    basic_shares_candidates: list[float] = []
    total_warrant_shares = 0.0
    fallback_warrant_shares = 0.0
    has_total_warrants = False
    total_convertible_shares = 0.0
    fallback_convertible_shares = 0.0
    has_total_convertibles = False
    total_explicit_pending = 0.0
    fallback_explicit_pending = 0.0
    has_total_explicit_pending = False
    esop_shares = 0.0
    promoter_holding_pct_total: float | None = None
    promoter_holding_pct_fallback: float | None = None
    promoter_shares = 0.0
    promoter_pledged_shares = 0.0
    saw_pledged_shares_tag = False
    promoter_pledge_pct_total: float | None = None
    promoter_pledge_pct_fallback: float | None = None

    for elem in root.iter():
        tag = strip_xml_ns(elem.tag).lower()
        if tag in {"context", "unit", "schemaref", "explicitmember", "typedmember"}:
            continue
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
            quarter_end = parse_date(text)
            continue

        val = parse_float(text, strip_percent=True)
        if val is None:
            continue

        ctx = elem.attrib.get("contextRef") or ""
        role = _context_role(ctx, ctx_roles)
        is_promoter_ctx = role == "promoter"
        is_total_ctx = role == "total"

        if tag in _WARRANT_TAGS:
            if is_total_ctx:
                has_total_warrants = True
                total_warrant_shares = max(total_warrant_shares, val)
            elif not is_promoter_ctx:
                fallback_warrant_shares = max(fallback_warrant_shares, val)
        elif tag in _CONV_TAGS:
            if "includingwarrants" in tag:
                if is_total_ctx:
                    has_total_explicit_pending = True
                    total_explicit_pending = max(total_explicit_pending, val)
                elif not is_promoter_ctx:
                    fallback_explicit_pending = max(fallback_explicit_pending, val)
            elif is_total_ctx:
                has_total_convertibles = True
                total_convertible_shares = max(total_convertible_shares, val)
            elif not is_promoter_ctx:
                fallback_convertible_shares = max(fallback_convertible_shares, val)
        elif tag in _ESOP_TAGS:
            esop_shares = max(esop_shares, val)
        elif tag in _BASIC_TAGS and (is_total_ctx or not basic_shares_candidates):
            basic_shares_candidates.append(val)
        elif tag in _PROMOTER_PCT_TAGS:
            if is_promoter_ctx or is_total_ctx:
                promoter_holding_pct_total = (
                    val
                    if promoter_holding_pct_total is None
                    else max(promoter_holding_pct_total, val)
                )
            elif role == "promoter_sub":
                promoter_holding_pct_fallback = (
                    val
                    if promoter_holding_pct_fallback is None
                    else max(promoter_holding_pct_fallback, val)
                )
        elif tag in _PROMOTER_SHARES_TAGS and (
            is_promoter_ctx or is_total_ctx or promoter_shares == 0.0
        ):
            promoter_shares = max(promoter_shares, val)
        elif tag in _PLEDGED_SHARES_TAGS and (is_promoter_ctx or "promoter" in tag or not ctx):
            saw_pledged_shares_tag = True
            promoter_pledged_shares = max(promoter_pledged_shares, val)
        elif tag in _PLEDGE_PCT_TAGS:
            if is_promoter_ctx or is_total_ctx:
                promoter_pledge_pct_total = (
                    val
                    if promoter_pledge_pct_total is None
                    else max(promoter_pledge_pct_total, val)
                )
            elif role == "promoter_sub":
                promoter_pledge_pct_fallback = (
                    val
                    if promoter_pledge_pct_fallback is None
                    else max(promoter_pledge_pct_fallback, val)
                )

    promoter_holding_pct = (
        promoter_holding_pct_total
        if promoter_holding_pct_total is not None
        else promoter_holding_pct_fallback
    )
    promoter_pledge_pct = (
        promoter_pledge_pct_total
        if promoter_pledge_pct_total is not None
        else promoter_pledge_pct_fallback
    )

    warrant_shares = total_warrant_shares if has_total_warrants else fallback_warrant_shares
    convertible_shares = (
        total_convertible_shares if has_total_convertibles else fallback_convertible_shares
    )
    explicit_pending = (
        total_explicit_pending if has_total_explicit_pending else fallback_explicit_pending
    )

    basic_shares = max(basic_shares_candidates) if basic_shares_candidates else 0.0
    if explicit_pending > 0:
        pending_dilution_shares = (
            max(explicit_pending, warrant_shares + convertible_shares) + esop_shares
        )
    else:
        pending_dilution_shares = warrant_shares + convertible_shares + esop_shares

    if (
        promoter_holding_pct is not None
        and 0.0 < promoter_holding_pct <= 1.0
        and basic_shares > 0.0
        and promoter_shares > 0.0
    ):
        implied_pct = (promoter_shares / basic_shares) * 100.0
        if abs((promoter_holding_pct * 100.0) - implied_pct) < abs(
            promoter_holding_pct - implied_pct
        ):
            promoter_holding_pct = promoter_holding_pct * 100.0

    if (
        promoter_pledge_pct is not None
        and 0.0 < promoter_pledge_pct <= 1.0
        and promoter_shares > 0.0
        and promoter_pledged_shares > 0.0
    ):
        implied_pledge = (promoter_pledged_shares / promoter_shares) * 100.0
        if abs((promoter_pledge_pct * 100.0) - implied_pledge) < abs(
            promoter_pledge_pct - implied_pledge
        ):
            promoter_pledge_pct = promoter_pledge_pct * 100.0

    if promoter_pledge_pct is None and promoter_shares > 0:
        if promoter_pledged_shares > 0:
            promoter_pledge_pct = (promoter_pledged_shares / promoter_shares) * 100.0
        elif saw_pledged_shares_tag:
            promoter_pledge_pct = 0.0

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


def _extract_numeric_by_keys(source: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    lower_map = {str(k).strip().lower(): v for k, v in source.items()}
    for key in keys:
        if key in lower_map:
            val = parse_float(lower_map[key], strip_percent=True)
            if val is not None:
                return val
    return None


def parse_tapetide_shareholding_and_pledge(
    shp_payload: dict[str, Any] | None,
    pledge_payload: dict[str, Any] | None,
    ticker: str,
) -> ShareholdingDilutionInfo:
    symbol = ticker.strip().upper()
    promoter_holding_pct: float | None = None
    promoter_pledge_pct: float | None = None
    promoter_pledged_shares = 0.0
    basic_shares = 0.0
    pending_dilution_shares = 0.0
    quarter_end: date | None = None

    if isinstance(shp_payload, dict):
        meta_sources: list[dict[str, Any]] = [shp_payload]
        if isinstance(shp_payload.get("meta"), dict):
            meta_sources.append(shp_payload["meta"])
        pp = shp_payload.get("promoter_pledge")
        if isinstance(pp, dict):
            meta_sources.append(pp)
            val = parse_float(pp.get("pct_of_promoter_holding"), strip_percent=True)
            if val is not None:
                promoter_pledge_pct = val
            pledged_val = _extract_numeric_by_keys(
                pp, ("pledged_shares", "promoter_pledged_shares")
            )
            if pledged_val is not None:
                promoter_pledged_shares = max(promoter_pledged_shares, pledged_val)
            if quarter_end is None:
                quarter_end = parse_date(pp.get("as_of_date"))

        data_list = shp_payload.get("data")
        if isinstance(data_list, list) and data_list:
            entry = data_list[0] if isinstance(data_list[0], dict) else {}
            meta_sources.append(entry)
            table = entry.get("data") if isinstance(entry.get("data"), dict) else entry
            if isinstance(table, dict):
                meta_sources.append(table)
                prom_row = None
                for key, row in table.items():
                    if "promoter" in str(key).lower() and isinstance(row, dict):
                        prom_row = row
                        break
                if prom_row:
                    for period_label, raw_val in reversed(prom_row.items()):
                        parsed = parse_float(raw_val, strip_percent=True)
                        if parsed is not None:
                            promoter_holding_pct = parsed
                            if quarter_end is None:
                                quarter_end = parse_date(period_label)
                            break

        for src in meta_sources:
            if basic_shares == 0.0:
                bs = _extract_numeric_by_keys(
                    src, ("total_shares", "basic_shares", "equity_shares", "shares_outstanding")
                )
                if bs is not None and bs > 0.0:
                    basic_shares = bs
            if pending_dilution_shares == 0.0:
                direct = _extract_numeric_by_keys(
                    src,
                    ("pending_dilution_shares", "pending_convertible_shares", "dilutive_shares"),
                )
                if direct is not None and direct > 0.0:
                    pending_dilution_shares = direct
                else:
                    w = _extract_numeric_by_keys(src, ("warrants_shares", "warrant_shares")) or 0.0
                    c = (
                        _extract_numeric_by_keys(
                            src, ("convertible_shares", "ccd_shares", "ocd_shares")
                        )
                        or 0.0
                    )
                    e = _extract_numeric_by_keys(src, ("esop_shares",)) or 0.0
                    if w + c + e > 0.0:
                        pending_dilution_shares = w + c + e
            if promoter_pledged_shares == 0.0:
                ps = _extract_numeric_by_keys(src, ("promoter_pledged_shares", "pledged_shares"))
                if ps is not None and ps > 0.0:
                    promoter_pledged_shares = ps

    if isinstance(pledge_payload, dict):
        pdata = pledge_payload.get("data")
        if isinstance(pdata, dict):
            val = parse_float(
                pdata.get("latest_pledged_pct_of_promoter_holding"), strip_percent=True
            )
            if val is not None:
                promoter_pledge_pct = val
            ps = _extract_numeric_by_keys(pdata, ("promoter_pledged_shares", "pledged_shares"))
            if ps is not None and ps > 0.0:
                promoter_pledged_shares = max(promoter_pledged_shares, ps)

    is_zero_promoter = promoter_holding_pct is not None and promoter_holding_pct <= 0.01
    if is_zero_promoter:
        promoter_pledge_pct = 0.0

    return ShareholdingDilutionInfo(
        ticker=symbol,
        quarter_end=quarter_end,
        basic_shares=basic_shares,
        pending_dilution_shares=pending_dilution_shares,
        promoter_holding_pct=promoter_holding_pct,
        promoter_pledged_shares=promoter_pledged_shares,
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
    exchange_client: ExchangeFilingsClient | None = None,
    local_dir: Path | None = None,
    cache_dir: Path | None = None,
    force_refresh: bool = False,
) -> tuple[dict[str, CorporateActionsSummary], list[str]]:
    summaries: dict[str, CorporateActionsSummary] = {}
    notes: list[str] = []
    tapetide_unavailable = False
    from_date = as_of_date - timedelta(days=round(lookback_months * 30.4375))

    for raw_ticker in tickers:
        ticker = raw_ticker.strip().upper()
        events: list[dict[str, Any]] = []
        announcements: list[dict[str, Any]] = []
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
                try:
                    payload = json.loads(ca_file.read_text(encoding="utf-8"))
                    events = _extract_event_list(payload)
                except (OSError, ValueError) as exc:
                    notes.append(f"LOCAL_CORP_ACTIONS_CORRUPT:{ticker}:{exc}")
            ann_file = local_dir / "announcements" / f"{ticker}.json"
            if ann_file.exists():
                try:
                    ann_payload = json.loads(ann_file.read_text(encoding="utf-8"))
                    announcements = _extract_event_list(ann_payload)
                except (OSError, ValueError) as exc:
                    notes.append(f"LOCAL_ANNOUNCEMENTS_CORRUPT:{ticker}:{exc}")
            xbrl_file = local_dir / "shareholding_xbrl" / f"{ticker}.xml"
            if xbrl_file.exists():
                try:
                    xml_info = parse_shareholding_xbrl_xml(
                        xbrl_file.read_text(encoding="utf-8", errors="replace"), ticker=ticker
                    )
                    if shp_info is None:
                        shp_info = xml_info
                    else:
                        shp_info = shp_info.model_copy(
                            update={
                                "basic_shares": xml_info.basic_shares or shp_info.basic_shares,
                                "pending_dilution_shares": (
                                    xml_info.pending_dilution_shares
                                    or shp_info.pending_dilution_shares
                                ),
                                "promoter_pledged_shares": (
                                    xml_info.promoter_pledged_shares
                                    or shp_info.promoter_pledged_shares
                                ),
                                "promoter_holding_pct": (
                                    shp_info.promoter_holding_pct
                                    if shp_info.promoter_holding_pct is not None
                                    else xml_info.promoter_holding_pct
                                ),
                                "promoter_pledge_pct": (
                                    shp_info.promoter_pledge_pct
                                    if shp_info.promoter_pledge_pct is not None
                                    else xml_info.promoter_pledge_pct
                                ),
                            }
                        )
                except (OSError, ET.ParseError) as exc:
                    notes.append(f"LOCAL_SHP_XBRL_CORRUPT:{ticker}:{exc}")

        if exchange_client is not None and cache_dir is not None:
            if not events:
                try:
                    events = exchange_client.fetch_corporate_actions(
                        ticker,
                        from_date,
                        as_of_date,
                        cache_dir,
                        force_refresh=force_refresh,
                    )
                except Exception as exc:
                    notes.append(f"EXCHANGE_CORP_ACTIONS_MISS:{ticker}:{exc}")
            if not announcements:
                try:
                    announcements = exchange_client.fetch_announcements(
                        ticker,
                        from_date,
                        as_of_date,
                        cache_dir,
                        force_refresh=force_refresh,
                    )
                except Exception as exc:
                    notes.append(f"EXCHANGE_ANNOUNCEMENTS_MISS:{ticker}:{exc}")
            if shp_info is None or shp_info.basic_shares <= 0.0:
                try:
                    xml_text = exchange_client.fetch_shareholding_xbrl(
                        ticker,
                        cache_dir,
                        force_refresh=force_refresh,
                    )
                    if xml_text:
                        xml_info = parse_shareholding_xbrl_xml(xml_text, ticker=ticker)
                        if shp_info is None:
                            shp_info = xml_info
                        else:
                            shp_info = shp_info.model_copy(
                                update={
                                    "basic_shares": xml_info.basic_shares or shp_info.basic_shares,
                                    "pending_dilution_shares": (
                                        xml_info.pending_dilution_shares
                                        or shp_info.pending_dilution_shares
                                    ),
                                    "promoter_pledged_shares": (
                                        xml_info.promoter_pledged_shares
                                        or shp_info.promoter_pledged_shares
                                    ),
                                    "promoter_holding_pct": (
                                        shp_info.promoter_holding_pct
                                        if shp_info.promoter_holding_pct is not None
                                        else xml_info.promoter_holding_pct
                                    ),
                                    "promoter_pledge_pct": (
                                        shp_info.promoter_pledge_pct
                                        if shp_info.promoter_pledge_pct is not None
                                        else xml_info.promoter_pledge_pct
                                    ),
                                }
                            )
                except Exception as exc:
                    notes.append(f"EXCHANGE_SHP_XBRL_MISS:{ticker}:{exc}")

        auditor_flags, has_ndu = parse_auditor_flags_from_announcements(
            events + announcements,
            as_of_date=as_of_date,
            lookback_months=lookback_months,
        )
        summary = parse_corporate_actions_events(
            events, ticker, as_of_date=as_of_date, lookback_months=lookback_months
        )
        summary = summary.model_copy(
            update={
                "shareholding": shp_info,
                "auditor_flags": auditor_flags,
                "has_ndu_encumbrance": has_ndu,
            }
        )
        summaries[ticker] = summary

    return summaries, notes
