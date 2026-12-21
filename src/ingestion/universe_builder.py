"""Stage 1: NSE #150-#500 universe builder with liquidity, ASM/GSM, IPO & BFSI gates."""

from __future__ import annotations

import csv
import re
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.config import PipelineSettings, UniverseConfig
from src.db import get_connection, save_universe_result
from src.ingestion.nse_client import (
    NSEClient,
    parse_amfi_file,
    parse_bhavcopy_csv,
    parse_bhavcopy_zip,
    parse_equity_master_csv,
    parse_float,
    parse_nifty500_csv,
    parse_surveillance_csv,
)

_ROMAN_TOKEN_RE = re.compile(r"\b([IVXLCDM]+)\b")
_ROMAN_VALUES: dict[str, int] = {
    "I": 1,
    "V": 5,
    "X": 10,
    "L": 50,
    "C": 100,
    "D": 500,
    "M": 1000,
}
_VALID_ROMAN_RE = re.compile(
    r"^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$"
)
_DIGIT_STAGE_RE = re.compile(r"\b(\d+)\b")


def _roman_to_int(token: str) -> int | None:
    if not token or not _VALID_ROMAN_RE.match(token):
        return None
    total = 0
    prev = 0
    for ch in reversed(token):
        val = _ROMAN_VALUES[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total if total > 0 else None


class RawEquityRecord(BaseModel):
    ticker: str
    isin: str = ""
    company_name: str = ""
    series: str = "EQ"
    sector: str = ""
    industry: str = ""
    basic_industry: str = ""
    mcap_cr: float | None = None
    mcap_rank: int | None = None
    listing_date: date | None = None
    median_60d_traded_val_cr: float | None = None
    trading_days_observed: int = 0
    asm_stage: int | None = None
    gsm_stage: int | None = None
    is_demerger_queue: bool = False


class UniverseSnapshotRow(BaseModel):
    quarter_id: str
    ticker: str
    isin: str
    mcap_rank: int
    sector: str
    value_chain_theme: str
    is_bfsi: bool
    is_demerger_queue: bool = False
    in_portfolio: bool = False


class UniverseExclusionRow(BaseModel):
    quarter_id: str
    ticker: str
    isin: str
    mcap_rank: int
    sector: str
    series: str
    listing_date: date | None = None
    median_60d_traded_val_cr: float | None = None
    trading_days_observed: int = 0
    asm_stage: int | None = None
    gsm_stage: int | None = None
    exclusion_reasons: list[str] = Field(default_factory=list)
    routed_to_ipo_watchlist: bool = False


class UniverseBuildResult(BaseModel):
    quarter_id: str
    as_of_date: date
    source: str
    mcap_basis: str
    total_candidates_in_band: int
    survivors: list[UniverseSnapshotRow]
    exclusions: list[UniverseExclusionRow]

    def summary_dict(self) -> dict[str, Any]:
        reason_counts: Counter[str] = Counter()
        for exc in self.exclusions:
            for reason in exc.exclusion_reasons:
                reason_counts[reason] += 1
        bfsi_count = sum(1 for r in self.survivors if r.is_bfsi)
        non_bfsi_count = len(self.survivors) - bfsi_count
        portfolio_count = sum(1 for r in self.survivors if r.in_portfolio)
        ipo_watchlist_count = sum(1 for e in self.exclusions if e.routed_to_ipo_watchlist)
        return {
            "quarter_id": self.quarter_id,
            "as_of_date": self.as_of_date.isoformat(),
            "source": self.source,
            "mcap_basis": self.mcap_basis,
            "candidates_in_band": self.total_candidates_in_band,
            "survivors_total": len(self.survivors),
            "non_bfsi_count": non_bfsi_count,
            "bfsi_count": bfsi_count,
            "portfolio_carryover_count": portfolio_count,
            "exclusions_total": len(self.exclusions),
            "ipo_watchlist_count": ipo_watchlist_count,
            "exclusion_reason_counts": dict(reason_counts),
        }


def parse_surveillance_stage(raw: Any) -> int | None:
    """Parse NSE ASM/GSM stage strings (digits or Roman numerals IV, III, II, I)."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return 1 if raw else None
    if isinstance(raw, int):
        return raw if raw >= 0 else None

    text = str(raw).strip().upper()
    if not text or text in {"-", "--", "NA", "N/A", "NONE", "NULL", "NO", "FALSE"}:
        return None

    for token in _ROMAN_TOKEN_RE.findall(text):
        val = _roman_to_int(token)
        if val is not None:
            return val

    match = _DIGIT_STAGE_RE.search(text)
    if match:
        return int(match.group(1))

    return 1


def parse_nse_date(raw: Any) -> date | None:
    """Parse NSE dates like '15-NOV-2019', '2019-11-15', '15/11/2019', or datetime."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = str(raw).strip()
    if not text or text in {"-", "NA", "N/A", "null"}:
        return None
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def compute_mcap_ranks(records: list[RawEquityRecord]) -> list[RawEquityRecord]:
    """Ensure every record has an integer mcap_rank, preserving pre-assigned AMFI ranks."""
    if not records:
        return []
    if all(r.mcap_rank is not None for r in records):
        return sorted(records, key=lambda r: (r.mcap_rank or 10**9, r.ticker))

    ranked = sorted(
        records,
        key=lambda r: (
            0 if r.mcap_cr is not None else 1,
            -(r.mcap_cr if r.mcap_cr is not None else 0.0),
            r.ticker,
        ),
    )
    out: list[RawEquityRecord] = []
    for idx, rec in enumerate(ranked, start=1):
        out.append(rec.model_copy(update={"mcap_rank": idx}))
    return out


def _keyword_in_text(keyword: str, text: str) -> bool:
    """Match a keyword on alphanumeric word boundaries to prevent substring collisions."""
    kw = keyword.strip().lower()
    if not kw or not text:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", text) is not None


def classify_bfsi(
    sector: str,
    industry: str,
    basic_industry: str,
    cfg: UniverseConfig,
    *,
    ticker: str = "",
    company_name: str = "",
) -> bool:
    """Tag lenders & insurers as BFSI; keep fee-based capital-market firms Non-BFSI."""
    ticker_u = ticker.strip().upper()
    if ticker_u:
        if ticker_u in {t.strip().upper() for t in cfg.bfsi_exclude_tickers}:
            return False
        if ticker_u in {t.strip().upper() for t in cfg.bfsi_include_tickers}:
            return True

    haystack = " ".join(
        part for part in (sector, industry, basic_industry, company_name) if part
    ).lower()
    if not haystack:
        return False
    for kw in cfg.bfsi_exclude_keywords:
        if _keyword_in_text(kw, haystack):
            return False
    return any(_keyword_in_text(kw, haystack) for kw in cfg.bfsi_include_keywords)


_FIN_THEME_NAMES = ("CAPITAL_MARKETS", "INSURANCE", "LENDING_BANKS", "LENDING_NBFC_HFC")


def assign_value_chain_theme(
    sector: str,
    industry: str,
    basic_industry: str,
    cfg: UniverseConfig,
    *,
    ticker: str = "",
    company_name: str = "",
    is_bfsi: bool | None = None,
) -> str:
    """Map sector/industry text to a value-chain theme using word-boundary matching."""
    ticker_u = ticker.strip().upper()
    if ticker_u and ticker_u in {t.strip().upper() for t in cfg.bfsi_exclude_tickers}:
        return "CAPITAL_MARKETS"

    sector_haystack = " ".join(
        part for part in (sector, industry, basic_industry) if part
    ).lower()
    for theme, keywords in cfg.value_chain_themes.items():
        if any(_keyword_in_text(kw, sector_haystack) for kw in keywords):
            return theme

    if company_name and (is_bfsi or _keyword_in_text("financial services", sector_haystack)):
        name_lower = company_name.lower()
        for theme in _FIN_THEME_NAMES:
            keywords = cfg.value_chain_themes.get(theme, [])
            if any(_keyword_in_text(kw, name_lower) for kw in keywords):
                return theme

    fallback = (sector or industry or "UNCLASSIFIED").strip().upper()
    return re.sub(r"[^A-Z0-9]+", "_", fallback).strip("_") or "UNCLASSIFIED"


def apply_universe_gates(
    records: list[RawEquityRecord],
    cfg: UniverseConfig,
    quarter_id: str,
    as_of_date: date,
    portfolio_tickers: set[str] | None = None,
) -> tuple[list[UniverseSnapshotRow], list[UniverseExclusionRow], int]:
    """Apply Stage 1 rank, series, liquidity, surveillance, and IPO gates."""
    portfolio_set = {t.strip().upper() for t in (portfolio_tickers or set()) if t.strip()}
    ranked = compute_mcap_ranks(records)

    survivors: list[UniverseSnapshotRow] = []
    exclusions: list[UniverseExclusionRow] = []
    in_band_count = 0

    for rec in ranked:
        ticker = rec.ticker.strip().upper()
        rank = rec.mcap_rank
        if rank is None:
            continue
        in_band = cfg.mcap_rank_min <= rank <= cfg.mcap_rank_max
        in_portfolio = ticker in portfolio_set

        if not in_band and not in_portfolio:
            continue
        if in_band:
            in_band_count += 1

        sector_label = (rec.sector or rec.industry or "UNKNOWN").strip()
        is_bfsi = classify_bfsi(
            rec.sector,
            rec.industry,
            rec.basic_industry,
            cfg,
            ticker=ticker,
            company_name=rec.company_name,
        )
        theme = assign_value_chain_theme(
            rec.sector,
            rec.industry,
            rec.basic_industry,
            cfg,
            ticker=ticker,
            company_name=rec.company_name,
            is_bfsi=is_bfsi,
        )

        if in_portfolio:
            survivors.append(
                UniverseSnapshotRow(
                    quarter_id=quarter_id,
                    ticker=ticker,
                    isin=rec.isin.strip().upper(),
                    mcap_rank=rank,
                    sector=sector_label,
                    value_chain_theme=theme,
                    is_bfsi=is_bfsi,
                    is_demerger_queue=rec.is_demerger_queue,
                    in_portfolio=True,
                )
            )
            continue

        reasons: list[str] = []
        routed_to_ipo = False

        if rec.series.strip().upper() != cfg.required_series.upper():
            reasons.append("NON_EQ_SERIES")

        if (
            rec.median_60d_traded_val_cr is None
            or rec.median_60d_traded_val_cr < cfg.min_median_60d_traded_val_cr
            or rec.trading_days_observed < cfg.min_trading_days_observed
        ):
            reasons.append("LIQUIDITY_BELOW_THRESHOLD")

        if rec.asm_stage is not None and rec.asm_stage >= cfg.exclude_asm_stage_min:
            reasons.append("ASM_STAGE_II_PLUS")

        if cfg.exclude_all_gsm and rec.gsm_stage is not None:
            reasons.append("GSM_SURVEILLANCE")

        if rec.listing_date is not None:
            listing_age_years = (as_of_date - rec.listing_date).days / 365.25
            if listing_age_years < cfg.min_listing_years:
                reasons.append("RECENT_IPO_WATCHLIST")
                routed_to_ipo = True

        if reasons:
            exclusions.append(
                UniverseExclusionRow(
                    quarter_id=quarter_id,
                    ticker=ticker,
                    isin=rec.isin.strip().upper(),
                    mcap_rank=rank,
                    sector=sector_label,
                    series=rec.series.strip().upper(),
                    listing_date=rec.listing_date,
                    median_60d_traded_val_cr=rec.median_60d_traded_val_cr,
                    trading_days_observed=rec.trading_days_observed,
                    asm_stage=rec.asm_stage,
                    gsm_stage=rec.gsm_stage,
                    exclusion_reasons=reasons,
                    routed_to_ipo_watchlist=routed_to_ipo,
                )
            )
        else:
            survivors.append(
                UniverseSnapshotRow(
                    quarter_id=quarter_id,
                    ticker=ticker,
                    isin=rec.isin.strip().upper(),
                    mcap_rank=rank,
                    sector=sector_label,
                    value_chain_theme=theme,
                    is_bfsi=is_bfsi,
                    is_demerger_queue=rec.is_demerger_queue,
                    in_portfolio=False,
                )
            )

    survivors.sort(key=lambda r: (r.mcap_rank, r.ticker))
    exclusions.sort(key=lambda e: (e.mcap_rank, e.ticker))
    return survivors, exclusions, in_band_count


def _load_universe_input_csv(path: Path) -> list[RawEquityRecord]:
    records: list[RawEquityRecord] = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            row = {str(k).strip().lower(): (v or "").strip() for k, v in raw.items() if k}
            ticker = (row.get("ticker") or row.get("symbol") or "").upper()
            if not ticker:
                continue
            rank_raw = parse_float(row.get("mcap_rank") or row.get("rank"))
            days_raw = parse_float(row.get("trading_days_observed") or row.get("trading_days"))
            records.append(
                RawEquityRecord(
                    ticker=ticker,
                    isin=row.get("isin", "").upper(),
                    company_name=row.get("company_name", ""),
                    series=(row.get("series") or "EQ").upper(),
                    sector=row.get("sector", ""),
                    industry=row.get("industry", ""),
                    basic_industry=row.get("basic_industry", ""),
                    mcap_cr=parse_float(row.get("mcap_cr")),
                    mcap_rank=int(rank_raw) if rank_raw is not None else None,
                    listing_date=parse_nse_date(row.get("listing_date")),
                    median_60d_traded_val_cr=parse_float(row.get("median_60d_traded_val_cr")),
                    trading_days_observed=int(days_raw) if days_raw is not None else 0,
                    asm_stage=parse_surveillance_stage(row.get("asm_stage")),
                    gsm_stage=parse_surveillance_stage(row.get("gsm_stage")),
                )
            )
    return records


def _load_local_bhavcopy_liquidity(
    bhav_dir: Path, required_series: str = "EQ"
) -> dict[str, tuple[float, int]]:
    daily_vals: dict[str, list[float]] = defaultdict(list)
    for file_path in sorted(bhav_dir.iterdir()):
        if file_path.suffix.lower() == ".zip":
            day_map = parse_bhavcopy_zip(file_path.read_bytes(), required_series=required_series)
        elif file_path.suffix.lower() == ".csv":
            day_map = parse_bhavcopy_csv(
                file_path.read_text(encoding="utf-8-sig"),
                required_series=required_series,
            )
        else:
            continue
        for ticker, val_cr in day_map.items():
            daily_vals[ticker].append(val_cr)
    return {
        ticker: (float(statistics.median(vals)), len(vals))
        for ticker, vals in daily_vals.items()
    }


def load_raw_records_from_local(
    local_dir: Path, cfg: UniverseConfig
) -> tuple[list[RawEquityRecord], str]:
    """Load raw universe inputs from a local directory."""
    unified_csv = local_dir / "universe_input.csv"
    if unified_csv.exists():
        return _load_universe_input_csv(unified_csv), "LOCAL_UNIVERSE_CSV"

    amfi_file = next(
        (p for p in (local_dir / "amfi_mcap.xlsx", local_dir / "amfi_mcap.csv") if p.exists()),
        None,
    )
    if amfi_file is None:
        raise FileNotFoundError(
            f"Expected universe_input.csv or amfi_mcap.(xlsx|csv) in {local_dir}"
        )

    mcap_rows = parse_amfi_file(amfi_file)
    eq_master: dict[str, dict[str, str]] = {}
    if (local_dir / "EQUITY_L.csv").exists():
        eq_master = parse_equity_master_csv(
            (local_dir / "EQUITY_L.csv").read_text(encoding="utf-8-sig")
        )
    nifty_meta: dict[str, dict[str, str]] = {}
    if (local_dir / "ind_nifty500list.csv").exists():
        nifty_meta = parse_nifty500_csv(
            (local_dir / "ind_nifty500list.csv").read_text(encoding="utf-8-sig")
        )
    liq_map: dict[str, tuple[float, int]] = {}
    if (local_dir / "bhavcopy").is_dir():
        liq_map = _load_local_bhavcopy_liquidity(local_dir / "bhavcopy", cfg.required_series)
    asm_map = (
        parse_surveillance_csv(local_dir / "asm.csv")
        if (local_dir / "asm.csv").exists()
        else {}
    )
    gsm_map = (
        parse_surveillance_csv(local_dir / "gsm.csv")
        if (local_dir / "gsm.csv").exists()
        else {}
    )

    records = _merge_raw_records(mcap_rows, eq_master, nifty_meta, liq_map, asm_map, gsm_map)
    return records, "AMFI_6M_AVG"


def _merge_raw_records(
    mcap_rows: list[dict[str, Any]],
    eq_master: dict[str, dict[str, str]],
    nifty_meta: dict[str, dict[str, str]],
    liq_map: dict[str, tuple[float, int]],
    asm_map: dict[str, str],
    gsm_map: dict[str, str],
) -> list[RawEquityRecord]:
    isin_to_ticker = {
        meta["isin"]: ticker for ticker, meta in eq_master.items() if meta.get("isin")
    }
    records: list[RawEquityRecord] = []
    for row in mcap_rows:
        isin = str(row.get("isin") or "").strip().upper()
        ticker = str(row.get("ticker") or "").strip().upper()
        if not ticker and isin:
            ticker = isin_to_ticker.get(isin, "")
        if not ticker:
            continue

        master = eq_master.get(ticker, {})
        nifty = nifty_meta.get(ticker, {})
        liq_val, liq_days = liq_map.get(ticker, (None, 0))
        industry = str(row.get("industry") or nifty.get("industry") or "").strip()

        records.append(
            RawEquityRecord(
                ticker=ticker,
                isin=isin or master.get("isin") or nifty.get("isin") or "",
                company_name=str(row.get("company_name") or master.get("company_name") or ""),
                series=(master.get("series") or row.get("series") or nifty.get("series") or "EQ")
                .strip()
                .upper(),
                sector=industry,
                industry=industry,
                mcap_cr=parse_float(row.get("mcap_cr")),
                mcap_rank=row.get("mcap_rank"),
                listing_date=parse_nse_date(master.get("listing_date")),
                median_60d_traded_val_cr=liq_val,
                trading_days_observed=liq_days,
                asm_stage=parse_surveillance_stage(asm_map.get(ticker)),
                gsm_stage=parse_surveillance_stage(gsm_map.get(ticker)),
            )
        )
    return records


def build_universe(
    quarter_id: str,
    settings: PipelineSettings,
    *,
    source: str = "nse",
    as_of_date: date | None = None,
    local_dir: Path | None = None,
    db_path: Path | None = None,
    portfolio_tickers: set[str] | None = None,
    force_refresh: bool = False,
) -> UniverseBuildResult:
    """Build Stage 1 universe snapshot and persist results in DuckDB."""
    effective_date = as_of_date or date.today()
    raw_dir = Path(settings.project.raw_dir)
    target_db = db_path or Path(settings.project.db_path)
    portfolio = (
        portfolio_tickers
        if portfolio_tickers is not None
        else set(settings.universe.portfolio_holdings)
    )

    if source == "local":
        input_dir = local_dir or (raw_dir / "universe")
        records, mcap_basis = load_raw_records_from_local(input_dir, settings.universe)
    elif source == "nse":
        with NSEClient() as client:
            mcap_rows, mcap_basis = client.fetch_mcap_rankings(
                raw_dir,
                as_of_date=effective_date,
                amfi_path=(local_dir / "amfi_mcap.xlsx") if local_dir else None,
                force_refresh=force_refresh,
            )
            eq_master = client.fetch_equity_master(raw_dir, force_refresh=force_refresh)
            nifty_meta = client.fetch_nifty500_constituents(raw_dir, force_refresh=force_refresh)
            liq_map = client.fetch_bhavcopy_liquidity(
                effective_date,
                settings.universe.liquidity_lookback_trading_days,
                raw_dir,
                required_series=settings.universe.required_series,
            )
            asm_map, gsm_map = client.fetch_surveillance_lists(
                raw_dir, local_dir=local_dir, force_refresh=force_refresh
            )
        records = _merge_raw_records(mcap_rows, eq_master, nifty_meta, liq_map, asm_map, gsm_map)
    else:
        raise ValueError(f"Unsupported source: {source!r} (expected 'nse' or 'local')")

    survivors, exclusions, in_band_count = apply_universe_gates(
        records=records,
        cfg=settings.universe,
        quarter_id=quarter_id,
        as_of_date=effective_date,
        portfolio_tickers=portfolio,
    )

    result = UniverseBuildResult(
        quarter_id=quarter_id,
        as_of_date=effective_date,
        source=source,
        mcap_basis=mcap_basis,
        total_candidates_in_band=in_band_count,
        survivors=survivors,
        exclusions=exclusions,
    )

    conn = get_connection(target_db)
    try:
        save_universe_result(conn, result)
    finally:
        conn.close()

    return result
