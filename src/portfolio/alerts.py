from __future__ import annotations

import csv
import hashlib
import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.config import PipelineSettings
from src.db import get_connection, load_portfolio_alerts, save_portfolio_alerts
from src.ingestion.exchange_filings import ExchangeFilingsClient, ExchangeFilingsError
from src.utils import parse_date

AlertType = Literal[
    "AUDITOR_RESIGNATION",
    "PLEDGE_SPIKE",
    "SEBI_ORDER",
    "KMP_EXIT",
    "DEMERGER_RESTRUCTURING",
    "PREFERENTIAL_ALLOTMENT",
]
AlertSeverity = Literal["CRITICAL", "HIGH", "MEDIUM"]

_AUDITOR_RE = re.compile(
    r"(resign\w*\s+of\s+(?:statutory\s+)?auditor|auditor\w*\s+resign\w*|"
    r"section\s+143\s*\(\s*12\s*\)|qualified\s+opinion|adverse\s+opinion|"
    r"disclaimer\s+of\s+opinion|going\s+concern)",
    re.IGNORECASE,
)
_AUDITOR_NEG_RE = re.compile(
    r"(unmodified\s+opinion|unqualified\s+opinion|without\s+qualification|"
    r"no\s+material\s+uncertainty)",
    re.IGNORECASE,
)
_PLEDGE_RE = re.compile(
    r"(pledge\s+of\s+shares|creation\s+of\s+pledge|invocation\s+of\s+pledge|"
    r"promoter\s+pledge|encumbrance\s+of\s+shares|non[-\s]?disposal\s+undertaking|\bndu\b)",
    re.IGNORECASE,
)
_PLEDGE_RELEASE_RE = re.compile(
    r"(release\s+of\s+pledge|revocation\s+of\s+pledge|pledge\s+released)",
    re.IGNORECASE,
)
_SEBI_RE = re.compile(
    r"(sebi\s+(?:interim\s+|final\s+|adjudication\s+|confirmatory\s+)?order|"
    r"show\s+cause\s+notice.*sebi|sebi.*show\s+cause\s+notice|"
    r"sebi\s+(?:penalty|enforcement|investigation|restraint|debar)|"
    r"forensic\s+audit\s+ordered\s+by\s+sebi)",
    re.IGNORECASE,
)
_KMP_EXIT_RE = re.compile(
    r"(resign\w*|cessation|stepped\s+down|stepping\s+down|exit\s+of).{0,60}"
    r"(chief\s+financial\s+officer|\bcfo\b|chief\s+executive\s+officer|\bceo\b|"
    r"managing\s+director|\bmd\b|company\s+secretary|key\s+managerial\s+personnel|\bkmp\b|"
    r"whole[-\s]?time\s+director|independent\s+director)|"
    r"(chief\s+financial\s+officer|\bcfo\b|chief\s+executive\s+officer|\bceo\b|"
    r"managing\s+director|company\s+secretary|key\s+managerial\s+personnel|\bkmp\b|"
    r"independent\s+director).{0,60}(resign\w*|cessation|stepped\s+down|stepping\s+down)",
    re.IGNORECASE,
)
_DEMERGER_RE = re.compile(
    r"\b(demerger|de[-\s]?merger|scheme\s+of\s+arrangement|amalgamation|"
    r"slump\s+sale|spin[-\s]?off|composite\s+scheme)\b",
    re.IGNORECASE,
)
_PREF_ALLOT_RE = re.compile(
    r"\b(preferential\s+(?:allotment|issue)|allotment\s+of\s+(?:convertible\s+)?warrants?|"
    r"issue\s+of\s+warrants?|qualified\s+institutional\s+placement|\bqip\b|"
    r"compulsorily\s+convertible\s+debentures?|\bccds?\b|\bocds?\b)\b",
    re.IGNORECASE,
)


class CorporateAlert(BaseModel):
    alert_id: str
    ticker: str
    event_date: date | None = None
    alert_type: AlertType
    severity: AlertSeverity
    headline: str
    source_url: str = ""


class AlertScanResult(BaseModel):
    as_of_date: date
    lookback_days: int
    monitored_tickers: list[str] = Field(default_factory=list)
    alerts: list[CorporateAlert] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def summary_dict(self) -> dict[str, Any]:
        by_type: dict[str, int] = {}
        by_sev: dict[str, int] = {}
        for alert in self.alerts:
            by_type[alert.alert_type] = by_type.get(alert.alert_type, 0) + 1
            by_sev[alert.severity] = by_sev.get(alert.severity, 0) + 1
        return {
            "as_of_date": self.as_of_date.isoformat(),
            "lookback_days": self.lookback_days,
            "monitored_count": len(self.monitored_tickers),
            "alerts_total": len(self.alerts),
            "critical_count": by_sev.get("CRITICAL", 0),
            "high_count": by_sev.get("HIGH", 0),
            "medium_count": by_sev.get("MEDIUM", 0),
            "by_type": by_type,
            "notes": self.notes,
        }


def _make_alert_id(
    ticker: str,
    event_date: date | None,
    alert_type: str,
    headline: str,
) -> str:
    dt_str = event_date.isoformat() if event_date else ""
    seed = f"{ticker.upper()}|{dt_str}|{alert_type}|{headline[:120].lower()}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]


def classify_announcement_alerts(
    ticker: str,
    announcements: list[dict[str, Any]],
    *,
    as_of_date: date,
    lookback_days: int = 30,
) -> list[CorporateAlert]:
    symbol = ticker.strip().upper()
    cutoff = as_of_date - timedelta(days=max(1, lookback_days))
    found: dict[str, CorporateAlert] = {}

    for item in announcements:
        if not isinstance(item, dict):
            continue
        ev_date = parse_date(
            item.get("an_dt")
            or item.get("sort_date")
            or item.get("date")
            or item.get("ex_date")
            or item.get("broadcast_date")
        )
        if ev_date is not None and (ev_date < cutoff or ev_date > as_of_date):
            continue

        parts = [
            str(item.get(k) or "").strip()
            for k in (
                "desc",
                "attchmntText",
                "subject",
                "purpose",
                "headline",
                "title",
                "description",
            )
        ]
        text = " ".join(p for p in parts if p).strip()
        if not text:
            continue
        url = str(
            item.get("attchmntFile") or item.get("attachment") or item.get("url") or ""
        ).strip()
        headline = text[:240]

        matches: list[tuple[AlertType, AlertSeverity]] = []
        if _AUDITOR_RE.search(text) and not _AUDITOR_NEG_RE.search(text):
            matches.append(("AUDITOR_RESIGNATION", "CRITICAL"))
        if _SEBI_RE.search(text):
            matches.append(("SEBI_ORDER", "CRITICAL"))
        if _PLEDGE_RE.search(text) and not _PLEDGE_RELEASE_RE.search(text):
            low = text.lower()
            sev: AlertSeverity = "CRITICAL" if "invocation" in low else "HIGH"
            matches.append(("PLEDGE_SPIKE", sev))
        if _KMP_EXIT_RE.search(text):
            matches.append(("KMP_EXIT", "HIGH"))
        if _DEMERGER_RE.search(text):
            matches.append(("DEMERGER_RESTRUCTURING", "MEDIUM"))
        if _PREF_ALLOT_RE.search(text):
            matches.append(("PREFERENTIAL_ALLOTMENT", "HIGH"))

        for alert_type, severity in matches:
            aid = _make_alert_id(symbol, ev_date, alert_type, headline)
            found[aid] = CorporateAlert(
                alert_id=aid,
                ticker=symbol,
                event_date=ev_date,
                alert_type=alert_type,
                severity=severity,
                headline=headline,
                source_url=url,
            )

    return sorted(
        found.values(),
        key=lambda a: (
            {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2}[a.severity],
            -(a.event_date.toordinal() if a.event_date else 0),
            a.ticker,
            a.alert_type,
        ),
    )


def detect_pledge_delta_alerts(
    prior_pledge_by_ticker: dict[str, float | None],
    current_pledge_by_ticker: dict[str, float | None],
    *,
    as_of_date: date,
    spike_threshold_pct: float = 5.0,
) -> list[CorporateAlert]:
    alerts: list[CorporateAlert] = []
    for raw_ticker, curr_val in sorted(current_pledge_by_ticker.items()):
        symbol = raw_ticker.strip().upper()
        prev_val = prior_pledge_by_ticker.get(symbol)
        if curr_val is None or prev_val is None:
            continue
        delta = curr_val - prev_val
        if delta >= spike_threshold_pct:
            headline = (
                f"Promoter pledge spiked +{delta:.1f}pp (from {prev_val:.1f}% to {curr_val:.1f}%)"
            )
            severity: AlertSeverity = "CRITICAL" if curr_val > 15.0 or delta >= 10.0 else "HIGH"
            alerts.append(
                CorporateAlert(
                    alert_id=_make_alert_id(symbol, as_of_date, "PLEDGE_SPIKE", headline),
                    ticker=symbol,
                    event_date=as_of_date,
                    alert_type="PLEDGE_SPIKE",
                    severity=severity,
                    headline=headline,
                )
            )
    return alerts


def _load_local_announcements(local_dir: Path, ticker: str) -> list[dict[str, Any]]:
    symbol = ticker.strip().upper()
    for candidate in (
        local_dir / "announcements" / f"{symbol}.json",
        local_dir / f"{symbol}_announcements.json",
    ):
        if candidate.exists():
            payload = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(payload, list):
                return [x for x in payload if isinstance(x, dict)]
            if isinstance(payload, dict):
                for key in ("data", "announcements", "events"):
                    val = payload.get(key)
                    if isinstance(val, list):
                        return [x for x in val if isinstance(x, dict)]
    return []


def monitor_portfolio_alerts(
    tickers: list[str],
    *,
    settings: PipelineSettings,
    source: str = "hybrid",
    as_of_date: date | None = None,
    lookback_days: int | None = None,
    local_dir: Path | None = None,
    db_path: Path | str | None = None,
    exchange_client: ExchangeFilingsClient | None = None,
    prior_pledge_by_ticker: dict[str, float | None] | None = None,
    current_pledge_by_ticker: dict[str, float | None] | None = None,
    persist: bool = True,
    force_refresh: bool = False,
) -> AlertScanResult:
    effective_date = as_of_date or date.today()
    days = lookback_days if lookback_days is not None else settings.portfolio.alert_lookback_days
    clean_tickers = sorted({t.strip().upper() for t in tickers if t.strip()})
    cache_dir = Path(settings.project.raw_dir)
    resolved_db = Path(db_path) if db_path is not None else Path(settings.project.db_path)
    from_date = effective_date - timedelta(days=max(1, days))

    all_alerts: list[CorporateAlert] = []
    notes: list[str] = []
    owned_client: ExchangeFilingsClient | None = None
    active_client = exchange_client

    try:
        if active_client is None and source in {"hybrid", "nse"}:
            owned_client = ExchangeFilingsClient()
            active_client = owned_client

        for symbol in clean_tickers:
            rows: list[dict[str, Any]] = []
            if local_dir is not None:
                rows = _load_local_announcements(local_dir, symbol)
            if not rows and active_client is not None and source in {"hybrid", "nse"}:
                try:
                    rows = active_client.fetch_announcements(
                        symbol,
                        from_date=from_date,
                        to_date=effective_date,
                        cache_dir=cache_dir,
                        force_refresh=force_refresh,
                    )
                except ExchangeFilingsError as exc:
                    notes.append(f"ALERT_FETCH_ERROR:{symbol}:{exc}")
            all_alerts.extend(
                classify_announcement_alerts(
                    symbol,
                    rows,
                    as_of_date=effective_date,
                    lookback_days=days,
                )
            )
    finally:
        if owned_client is not None:
            owned_client.close()

    if prior_pledge_by_ticker and current_pledge_by_ticker:
        all_alerts.extend(
            detect_pledge_delta_alerts(
                prior_pledge_by_ticker,
                current_pledge_by_ticker,
                as_of_date=effective_date,
                spike_threshold_pct=settings.portfolio.pledge_spike_threshold_pct,
            )
        )

    deduped = list({a.alert_id: a for a in all_alerts}.values())
    deduped.sort(
        key=lambda a: (
            {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2}[a.severity],
            -(a.event_date.toordinal() if a.event_date else 0),
            a.ticker,
            a.alert_type,
        )
    )

    if persist and deduped:
        conn = get_connection(resolved_db)
        try:
            save_portfolio_alerts(conn, deduped)
        finally:
            conn.close()

    return AlertScanResult(
        as_of_date=effective_date,
        lookback_days=days,
        monitored_tickers=clean_tickers,
        alerts=deduped,
        notes=notes,
    )


def export_portfolio_alerts(result: AlertScanResult, export_dir: Path | str) -> dict[str, Path]:
    target_dir = Path(export_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    fields = [
        "alert_id",
        "ticker",
        "event_date",
        "alert_type",
        "severity",
        "headline",
        "source_url",
    ]
    csv_path = target_dir / "portfolio_alerts.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for alert in result.alerts:
            writer.writerow(alert.model_dump(mode="json"))

    json_path = target_dir / "portfolio_alerts.json"
    json_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
    return {"alerts_csv": csv_path, "alerts_json": json_path}


def load_persisted_alerts_for_tickers(
    db_path: Path | str,
    tickers: list[str],
) -> list[CorporateAlert]:
    conn = get_connection(db_path)
    try:
        rows = load_portfolio_alerts(conn, tickers=tickers)
    finally:
        conn.close()
    return [
        CorporateAlert(
            alert_id=str(r["alert_id"]),
            ticker=str(r["ticker"]).upper(),
            event_date=parse_date(r.get("event_date")),
            alert_type=r["alert_type"],
            severity=r["severity"],
            headline=str(r.get("headline") or ""),
            source_url=str(r.get("source_url") or ""),
        )
        for r in rows
    ]
