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
from src.ingestion.tapetide_client import (
    TapetideClient,
    TapetideSubscriptionRequiredError,
    compute_tapetide_liquidity,
    create_tapetide_client,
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
_VALID_ROMAN_RE = re.compile(r"^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")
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
    provider_notes: list[str] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)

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
            "provider_notes": self.provider_notes,
            "validation_warnings": self.validation_warnings,
        }


def parse_surveillance_stage(raw: Any) -> int | None:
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
    ticker_u = ticker.strip().upper()
    if ticker_u and ticker_u in {t.strip().upper() for t in cfg.bfsi_exclude_tickers}:
        return "CAPITAL_MARKETS"

    sector_haystack = " ".join(part for part in (sector, industry, basic_industry) if part).lower()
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
        ticker: (float(statistics.median(vals)), len(vals)) for ticker, vals in daily_vals.items()
    }


def load_raw_records_from_local(
    local_dir: Path, cfg: UniverseConfig
) -> tuple[list[RawEquityRecord], str]:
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
        parse_surveillance_csv(local_dir / "asm.csv") if (local_dir / "asm.csv").exists() else {}
    )
    gsm_map = (
        parse_surveillance_csv(local_dir / "gsm.csv") if (local_dir / "gsm.csv").exists() else {}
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


def validate_universe_snapshot(
    result: UniverseBuildResult,
    cfg: UniverseConfig,
) -> list[str]:
    warnings: list[str] = []

    survivor_tickers = [r.ticker for r in result.survivors]
    exclusion_tickers = [e.ticker for e in result.exclusions]

    dup_survivors = sorted({t for t in survivor_tickers if survivor_tickers.count(t) > 1})
    if dup_survivors:
        warnings.append(f"DUPLICATE_SURVIVORS: {','.join(dup_survivors)}")

    dup_exclusions = sorted({t for t in exclusion_tickers if exclusion_tickers.count(t) > 1})
    if dup_exclusions:
        warnings.append(f"DUPLICATE_EXCLUSIONS: {','.join(dup_exclusions)}")

    overlap = sorted(set(survivor_tickers) & set(exclusion_tickers))
    if overlap:
        warnings.append(f"SURVIVOR_EXCLUSION_OVERLAP: {','.join(overlap)}")

    out_of_band = [
        r.ticker
        for r in result.survivors
        if not r.in_portfolio and not (cfg.mcap_rank_min <= r.mcap_rank <= cfg.mcap_rank_max)
    ]
    if out_of_band:
        warnings.append(f"OUT_OF_BAND_SURVIVORS: {','.join(out_of_band)}")

    if result.survivors:
        unknown_count = sum(1 for r in result.survivors if r.sector.upper() == "UNKNOWN")
        if unknown_count / len(result.survivors) > 0.10:
            warnings.append(f"HIGH_UNKNOWN_SECTOR_SHARE: {unknown_count}/{len(result.survivors)}")
        bfsi_count = sum(1 for r in result.survivors if r.is_bfsi)
        if len(result.survivors) > 50 and bfsi_count == 0:
            warnings.append("ZERO_BFSI_SURVIVORS: verify industry classification feed")

    for note in result.provider_notes:
        if "TAPETIDE_STUB_FALLBACK" in note:
            warnings.append("TAPETIDE_NOT_ACTIVE: built with NSE public archive fallback")
            break

    return warnings


def export_universe_csvs(
    result: UniverseBuildResult,
    export_dir: Path | str,
) -> dict[str, Path]:
    target_dir = Path(export_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    survivor_fields = [
        "quarter_id",
        "ticker",
        "isin",
        "mcap_rank",
        "sector",
        "value_chain_theme",
        "is_bfsi",
        "is_demerger_queue",
        "in_portfolio",
    ]
    exclusion_fields = [
        "quarter_id",
        "ticker",
        "isin",
        "mcap_rank",
        "sector",
        "series",
        "listing_date",
        "median_60d_traded_val_cr",
        "trading_days_observed",
        "asm_stage",
        "gsm_stage",
        "exclusion_reasons",
        "routed_to_ipo_watchlist",
    ]

    def _write_rows(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> Path:
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        return path

    survivor_dicts = [r.model_dump(mode="json") for r in result.survivors]
    non_bfsi_dicts = [r for r in survivor_dicts if not r["is_bfsi"]]
    bfsi_dicts = [r for r in survivor_dicts if r["is_bfsi"]]

    exclusion_dicts = []
    ipo_dicts = []
    for exc in result.exclusions:
        data = exc.model_dump(mode="json")
        data["exclusion_reasons"] = ",".join(exc.exclusion_reasons)
        exclusion_dicts.append(data)
        if exc.routed_to_ipo_watchlist:
            ipo_dicts.append(data)

    return {
        "survivors": _write_rows(
            target_dir / "universe_survivors.csv", survivor_fields, survivor_dicts
        ),
        "non_bfsi": _write_rows(
            target_dir / "universe_non_bfsi.csv", survivor_fields, non_bfsi_dicts
        ),
        "bfsi": _write_rows(target_dir / "universe_bfsi.csv", survivor_fields, bfsi_dicts),
        "exclusions": _write_rows(
            target_dir / "universe_exclusions.csv", exclusion_fields, exclusion_dicts
        ),
        "ipo_watchlist": _write_rows(target_dir / "ipo_watchlist.csv", exclusion_fields, ipo_dicts),
    }


def _load_nse_overlays(
    raw_dir: Path,
    local_dir: Path | None,
    *,
    force_refresh: bool,
) -> tuple[dict[str, dict[str, str]], dict[str, str], dict[str, str]]:
    if local_dir is not None and (local_dir / "EQUITY_L.csv").exists():
        eq_master = parse_equity_master_csv(
            (local_dir / "EQUITY_L.csv").read_text(encoding="utf-8-sig")
        )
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
        return eq_master, asm_map, gsm_map

    with NSEClient() as client:
        eq_master = client.fetch_equity_master(raw_dir, force_refresh=force_refresh)
        asm_map, gsm_map = client.fetch_surveillance_lists(
            raw_dir, local_dir=local_dir, force_refresh=force_refresh
        )
    return eq_master, asm_map, gsm_map


def _build_records_from_tapetide(
    tapetide_client: TapetideClient,
    cfg: UniverseConfig,
    raw_dir: Path,
    local_dir: Path | None,
    *,
    as_of_date: date,
    force_refresh: bool,
) -> tuple[list[RawEquityRecord], str, list[str]]:
    screener_rows = tapetide_client.screen_by_mcap(cfg.mcap_rank_min, cfg.mcap_rank_max)
    eq_master, asm_map, gsm_map = _load_nse_overlays(
        raw_dir, local_dir, force_refresh=force_refresh
    )
    notes: list[str] = [f"TAPETIDE_PRIMARY: mode={tapetide_client.mode}"]
    if as_of_date < date.today():
        # screen_stocks takes no date, so a historical run still ranks by today's mcap.
        notes.append(f"TAPETIDE_MCAP_NOT_ASOF: mcap ranks are current, not {as_of_date}")
    records: list[RawEquityRecord] = []

    for row in screener_rows:
        ticker = row.symbol.strip().upper()
        master = eq_master.get(ticker, {})
        meta = None
        try:
            meta = tapetide_client.get_stock_metadata(ticker)
        except TapetideSubscriptionRequiredError:
            raise
        except Exception as exc:
            notes.append(f"TAPETIDE_METADATA_MISS:{ticker}:{exc}")

        liq_val: float | None = None
        liq_days = 0
        try:
            bars = tapetide_client.get_price_history(
                ticker,
                days=cfg.liquidity_lookback_trading_days * 2,
                end_date=as_of_date,
                interval="daily",
            )
            liq_val, liq_days = compute_tapetide_liquidity(
                bars, lookback_days=cfg.liquidity_lookback_trading_days
            )
        except TapetideSubscriptionRequiredError:
            raise
        except Exception as exc:
            notes.append(f"TAPETIDE_LIQUIDITY_MISS:{ticker}:{exc}")

        sector = (meta.macro_sector or meta.sector) if meta else ""
        industry = meta.industry if meta else ""
        listing_dt = (meta.listing_date if meta and meta.listing_date else None) or parse_nse_date(
            master.get("listing_date")
        )
        isin = (meta.isin if meta and meta.isin else "") or master.get("isin", "")
        company_name = (
            (meta.name if meta and meta.name else "") or row.name or master.get("company_name", "")
        )
        records.append(
            RawEquityRecord(
                ticker=ticker,
                isin=isin.upper(),
                company_name=company_name,
                series=(master.get("series") or "EQ").strip().upper(),
                sector=sector,
                industry=industry,
                basic_industry=(meta.basic_industry if meta else "") or industry,
                mcap_cr=row.mcap_cr,
                mcap_rank=row.mcap_rank,
                listing_date=listing_dt,
                median_60d_traded_val_cr=liq_val,
                trading_days_observed=liq_days,
                asm_stage=parse_surveillance_stage(asm_map.get(ticker)),
                gsm_stage=parse_surveillance_stage(gsm_map.get(ticker)),
            )
        )
    return records, "TAPETIDE_MCAP", notes


def _enrich_records_with_tapetide(
    records: list[RawEquityRecord],
    tapetide_client: TapetideClient,
    cfg: UniverseConfig,
) -> int:
    enriched = 0
    for idx, rec in enumerate(records):
        rank = rec.mcap_rank
        if rank is None or not (cfg.mcap_rank_min <= rank <= cfg.mcap_rank_max):
            continue
        needs_meta = (
            not rec.sector
            or rec.sector.upper() == "UNKNOWN"
            or (rec.sector.strip().lower() == "financial services" and not rec.basic_industry)
        )
        if not needs_meta:
            continue
        try:
            meta = tapetide_client.get_stock_metadata(rec.ticker)
        except TapetideSubscriptionRequiredError:
            break
        except Exception:
            continue
        if meta is None:
            continue
        records[idx] = rec.model_copy(
            update={
                "sector": meta.macro_sector or meta.sector or rec.sector,
                "industry": meta.industry or rec.industry,
                "basic_industry": meta.basic_industry or meta.industry or rec.basic_industry,
                "isin": meta.isin or rec.isin,
                "company_name": meta.name or rec.company_name,
            }
        )
        enriched += 1
    return enriched


def _fetch_nse_records(
    raw_dir: Path,
    local_dir: Path | None,
    effective_date: date,
    cfg: UniverseConfig,
    *,
    force_refresh: bool,
) -> tuple[list[RawEquityRecord], str]:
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
            cfg.liquidity_lookback_trading_days,
            raw_dir,
            required_series=cfg.required_series,
        )
        asm_map, gsm_map = client.fetch_surveillance_lists(
            raw_dir, local_dir=local_dir, force_refresh=force_refresh
        )
    return _merge_raw_records(mcap_rows, eq_master, nifty_meta, liq_map, asm_map, gsm_map), (
        mcap_basis
    )


def build_universe(
    quarter_id: str,
    settings: PipelineSettings,
    *,
    source: str = "hybrid",
    as_of_date: date | None = None,
    local_dir: Path | None = None,
    db_path: Path | None = None,
    portfolio_tickers: set[str] | None = None,
    force_refresh: bool = False,
    tapetide_client: TapetideClient | None = None,
) -> UniverseBuildResult:
    effective_date = as_of_date or date.today()
    raw_dir = Path(settings.project.raw_dir)
    target_db = db_path or Path(settings.project.db_path)
    portfolio = (
        portfolio_tickers
        if portfolio_tickers is not None
        else set(settings.universe.portfolio_holdings)
    )
    provider_notes: list[str] = []

    if source == "local":
        input_dir = local_dir or (raw_dir / "universe")
        records, mcap_basis = load_raw_records_from_local(input_dir, settings.universe)
    elif source == "nse":
        records, mcap_basis = _fetch_nse_records(
            raw_dir, local_dir, effective_date, settings.universe, force_refresh=force_refresh
        )
    elif source == "tapetide":
        owns_client = tapetide_client is None
        client = tapetide_client or create_tapetide_client(
            settings.tapetide, force_refresh=force_refresh
        )
        try:
            records, mcap_basis, provider_notes = _build_records_from_tapetide(
                client,
                settings.universe,
                raw_dir,
                local_dir,
                as_of_date=effective_date,
                force_refresh=force_refresh,
            )
        finally:
            if owns_client:
                client.close()
    elif source == "hybrid":
        owns_client = tapetide_client is None
        client = tapetide_client or create_tapetide_client(
            settings.tapetide, force_refresh=force_refresh
        )
        try:
            try:
                records, mcap_basis, provider_notes = _build_records_from_tapetide(
                    client,
                    settings.universe,
                    raw_dir,
                    local_dir,
                    as_of_date=effective_date,
                    force_refresh=force_refresh,
                )
            except TapetideSubscriptionRequiredError as exc:
                provider_notes.append(
                    "TAPETIDE_STUB_FALLBACK: using NSE public archives until subscription is active"
                )
                provider_notes.append(f"TAPETIDE_DETAIL: {exc}")
                records, mcap_basis = _fetch_nse_records(
                    raw_dir,
                    local_dir,
                    effective_date,
                    settings.universe,
                    force_refresh=force_refresh,
                )
                records = compute_mcap_ranks(records)
                enriched = _enrich_records_with_tapetide(records, client, settings.universe)
                if enriched:
                    provider_notes.append(f"TAPETIDE_ENRICHED_TICKERS: {enriched}")
        finally:
            if owns_client:
                client.close()
    else:
        raise ValueError(
            f"Unsupported source: {source!r} (expected 'hybrid', 'nse', 'tapetide', or 'local')"
        )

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
        provider_notes=provider_notes,
    )
    result.validation_warnings = validate_universe_snapshot(result, settings.universe)

    conn = get_connection(target_db)
    try:
        save_universe_result(conn, result)
    finally:
        conn.close()

    return result
