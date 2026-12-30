from __future__ import annotations

import csv
import io
import json
import statistics
import time
import zipfile
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import openpyxl

from src.utils import parse_float, parse_surveillance_stage

NSE_HOME_URL = "https://www.nseindia.com"
EQUITY_MASTER_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
NIFTY_TOTAL_MARKET_URL = (
    "https://nsearchives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv"
)
NIFTY500_URL = "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"
ASM_API_URL = "https://www.nseindia.com/api/reportASM"
GSM_API_URL = "https://www.nseindia.com/api/reportGSM"
BHAVCOPY_UDIFF_URL = (
    "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip"
)
PR_ARCHIVE_URL = "https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{dmy}.zip"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
    "Connection": "keep-alive",
}


class NSEClientError(RuntimeError):
    pass


def _normalize_row(row: dict[str, Any]) -> dict[str, str]:
    return {
        str(k).strip().lower(): str(v).strip() if v is not None else ""
        for k, v in row.items()
        if k is not None
    }


def _stage_rank(raw: Any) -> int:
    stage = parse_surveillance_stage(raw)
    return stage if stage is not None else -1


def parse_equity_master_csv(text: str) -> dict[str, dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    out: dict[str, dict[str, str]] = {}
    for raw in reader:
        row = _normalize_row(raw)
        ticker = row.get("symbol", "").upper()
        if not ticker:
            continue
        out[ticker] = {
            "company_name": row.get("name of company", ""),
            "series": row.get("series", "").upper(),
            "listing_date": row.get("date of listing", ""),
            "isin": row.get("isin number", "").upper(),
        }
    return out


def parse_nifty500_csv(text: str) -> dict[str, dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    out: dict[str, dict[str, str]] = {}
    for raw in reader:
        row = _normalize_row(raw)
        ticker = row.get("symbol", "").upper()
        if not ticker:
            continue
        out[ticker] = {
            "company_name": row.get("company name", ""),
            "industry": row.get("industry", ""),
            "series": row.get("series", "").upper(),
            "isin": row.get("isin code", "").upper(),
        }
    return out


def parse_bhavcopy_csv(text: str, required_series: str = "EQ") -> dict[str, float]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    traded_values: dict[str, float] = {}
    target_series = required_series.upper()

    for raw in reader:
        row = _normalize_row(raw)
        ticker = (row.get("tckrsymb") or row.get("symbol") or "").upper()
        series = (row.get("sctysrs") or row.get("series") or "").upper()
        if not ticker or series != target_series:
            continue
        raw_val = row.get("ttltrfval") or row.get("tottrdval")
        val_inr = parse_float(raw_val)
        if val_inr is None:
            continue
        traded_values[ticker] = val_inr / 1e7
    return traded_values


def parse_bhavcopy_zip(data: bytes, required_series: str = "EQ") -> dict[str, float]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not csv_names:
            raise NSEClientError("Bhavcopy zip archive contains no CSV file")
        content = zf.read(csv_names[0]).decode("utf-8-sig", errors="replace")
    return parse_bhavcopy_csv(content, required_series=required_series)


def parse_pr_mcap_zip(data: bytes) -> list[dict[str, Any]]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        mcap_names = [
            n for n in zf.namelist() if n.lower().startswith("mcap") and n.lower().endswith(".csv")
        ]
        if not mcap_names:
            raise NSEClientError("PR zip archive contains no mcap*.csv file")
        content = zf.read(mcap_names[0]).decode("utf-8-sig", errors="replace")

    reader = csv.DictReader(io.StringIO(content))
    by_ticker: dict[str, dict[str, Any]] = {}
    for raw in reader:
        row = _normalize_row(raw)
        ticker = row.get("symbol", "").upper()
        if not ticker:
            continue
        category = row.get("category", "").lower()
        if category and category != "listed":
            continue
        series = row.get("series", "").upper()
        mcap_inr = parse_float(row.get("market cap(rs.)"))
        if mcap_inr is None or mcap_inr <= 0:
            continue
        record = {
            "ticker": ticker,
            "isin": "",
            "company_name": row.get("security name", ""),
            "industry": "",
            "series": series or "EQ",
            "mcap_cr": mcap_inr / 1e7,
            "mcap_rank": None,
        }
        existing = by_ticker.get(ticker)
        if existing is None or (existing["series"] != "EQ" and record["series"] == "EQ"):
            by_ticker[ticker] = record
    return list(by_ticker.values())


def _find_amfi_header_row(rows: list[tuple[Any, ...]]) -> tuple[int, dict[str, int]]:
    for idx, row in enumerate(rows[:20]):
        labels = [str(c).strip().lower() if c is not None else "" for c in row]
        joined = " | ".join(labels)
        if ("isin" in joined or "nse symbol" in joined) and (
            "market cap" in joined or "company name" in joined or "sr. no" in joined
        ):
            col_map: dict[str, int] = {}
            for col_idx, label in enumerate(labels):
                if label in {"sr. no.", "sr. no", "sr no", "rank", "mcap_rank"}:
                    col_map["rank"] = col_idx
                elif "company" in label:
                    col_map["company_name"] = col_idx
                elif "isin" in label:
                    col_map["isin"] = col_idx
                elif "nse symbol" in label or label in {"symbol", "ticker"}:
                    col_map["ticker"] = col_idx
                elif "average market cap" in label or ("avg" in label and "cap" in label):
                    col_map["mcap_cr"] = col_idx
                elif "mcap_cr" in label or "market cap" in label:
                    col_map.setdefault("mcap_cr", col_idx)
                elif "categorization" in label or "category" in label:
                    col_map["category"] = col_idx
            if "ticker" in col_map or "isin" in col_map:
                return idx, col_map
    raise NSEClientError("Could not locate header row in AMFI market-cap file")


def parse_amfi_file(path: Path) -> list[dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as fh:
            raw_rows = [tuple(r) for r in csv.reader(fh)]
    elif suffix in {".xlsx", ".xlsm"}:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        if ws is None:
            wb.close()
            raise NSEClientError(f"No active sheet in {path}")
        raw_rows = [tuple(r) for r in ws.iter_rows(values_only=True)]
        wb.close()
    else:
        raise NSEClientError(f"Unsupported AMFI file format: {path.suffix}")

    header_idx, col_map = _find_amfi_header_row(raw_rows)
    records: list[dict[str, Any]] = []
    for row in raw_rows[header_idx + 1 :]:
        if not row:
            continue

        def _get(key: str, _row: tuple[Any, ...] = row) -> Any:
            idx = col_map.get(key)
            if idx is None or idx >= len(_row):
                return None
            return _row[idx]

        ticker = str(_get("ticker") or "").strip().upper()
        isin = str(_get("isin") or "").strip().upper()
        if not ticker and not isin:
            continue
        rank_val = parse_float(_get("rank"))
        mcap_val = parse_float(_get("mcap_cr"))
        records.append(
            {
                "ticker": ticker,
                "isin": isin,
                "company_name": str(_get("company_name") or "").strip(),
                "mcap_rank": int(rank_val) if rank_val is not None else None,
                "mcap_cr": mcap_val,
                "category": str(_get("category") or "").strip(),
            }
        )
    return records


def parse_surveillance_csv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    with path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            row = _normalize_row(raw)
            ticker = (row.get("symbol") or row.get("ticker") or "").upper()
            if not ticker:
                continue
            stage = (
                row.get("stage")
                or row.get("asm_stage")
                or row.get("gsm_stage")
                or row.get("ltasm_stage")
                or row.get("category")
                or row.get("status")
                or "I"
            )
            out[ticker] = stage
    return out


class _BaseNSEHTTPClient:
    _error_cls: type[RuntimeError] = NSEClientError
    _default_headers: dict[str, str] = DEFAULT_HEADERS

    def __init__(
        self,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_seconds: float = 0.8,
        rate_limit_seconds: float = 0.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers=self._default_headers,
        )
        self._max_retries = max_retries
        self._backoff_seconds = backoff_seconds
        self._rate_limit_seconds = rate_limit_seconds
        self._last_call_ts = 0.0
        self._session_warmed = not self._owns_client

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> Any:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _throttle(self) -> None:
        if self._rate_limit_seconds <= 0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if elapsed < self._rate_limit_seconds:
            time.sleep(self._rate_limit_seconds - elapsed)
        self._last_call_ts = time.monotonic()

    def _ensure_session(self, *, force: bool = False) -> None:
        if not self._owns_client or (self._session_warmed and not force):
            return
        self._throttle()
        try:
            self._client.get(NSE_HOME_URL, headers=self._default_headers)
        except httpx.HTTPError:
            return
        self._session_warmed = True

    def _request(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        allow_404: bool = False,
        warm_session: bool = False,
    ) -> httpx.Response | None:
        if warm_session:
            self._ensure_session()
        last_error: Exception | None = None
        rewarmed = False
        req_headers = headers if headers is not None else self._default_headers
        for attempt in range(self._max_retries):
            self._throttle()
            try:
                resp = self._client.get(url, params=params, headers=req_headers)
                if allow_404 and resp.status_code == 404:
                    return None
                if (
                    warm_session
                    and resp.status_code in {401, 403}
                    and self._owns_client
                    and not rewarmed
                ):
                    rewarmed = True
                    self._ensure_session(force=True)
                    continue
                if resp.status_code in {429, 500, 502, 503, 504}:
                    last_error = self._error_cls(f"HTTP {resp.status_code} for {url}")
                    time.sleep(self._backoff_seconds * (2**attempt))
                    continue
                if resp.status_code >= 400:
                    raise self._error_cls(f"HTTP {resp.status_code} for {url}: {resp.text[:200]}")
                return resp
            except httpx.HTTPError as exc:
                last_error = exc
                time.sleep(self._backoff_seconds * (2**attempt))
        raise self._error_cls(f"Failed to fetch {url}: {last_error}")


class NSEClient(_BaseNSEHTTPClient):
    _error_cls = NSEClientError
    _default_headers = DEFAULT_HEADERS

    def __init__(
        self,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_seconds: float = 0.8,
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(
            timeout=timeout,
            max_retries=max_retries,
            backoff_seconds=backoff_seconds,
            rate_limit_seconds=0.0,
            client=client,
        )

    def __enter__(self) -> NSEClient:
        return self

    def _get_nse_api_json(self, url: str) -> Any:
        api_headers = {
            **DEFAULT_HEADERS,
            "Accept": "application/json, text/plain, */*",
        }
        resp = self._request(url, headers=api_headers, warm_session=True)
        if resp is None:
            raise NSEClientError(f"Empty response for {url}")
        try:
            return resp.json()
        except ValueError as exc:
            raise NSEClientError(
                f"Non-JSON response from {url} (possible Akamai challenge): {resp.text[:200]}"
            ) from exc

    def fetch_equity_master(
        self, cache_dir: Path, *, force_refresh: bool = False
    ) -> dict[str, dict[str, str]]:
        cache_path = cache_dir / "universe" / "EQUITY_L.csv"
        if cache_path.exists() and not force_refresh:
            text = cache_path.read_text(encoding="utf-8-sig")
        else:
            resp = self._request(EQUITY_MASTER_URL)
            if resp is None:
                raise NSEClientError(f"Equity master not found at {EQUITY_MASTER_URL}")
            text = resp.text
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(text, encoding="utf-8")
        return parse_equity_master_csv(text)

    def fetch_nifty500_constituents(
        self, cache_dir: Path, *, force_refresh: bool = False
    ) -> dict[str, dict[str, str]]:
        cache_path = cache_dir / "universe" / "ind_niftytotalmarket_list.csv"
        if cache_path.exists() and not force_refresh:
            return parse_nifty500_csv(cache_path.read_text(encoding="utf-8-sig"))

        resp = self._request(NIFTY_TOTAL_MARKET_URL, allow_404=True)
        if resp is not None:
            text = resp.text
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(text, encoding="utf-8")
            return parse_nifty500_csv(text)

        fallback_path = cache_dir / "universe" / "ind_nifty500list.csv"
        if fallback_path.exists() and not force_refresh:
            text = fallback_path.read_text(encoding="utf-8-sig")
        else:
            resp = self._request(NIFTY500_URL)
            if resp is None:
                raise NSEClientError(f"Nifty constituent list not found at {NIFTY500_URL}")
            text = resp.text
            fallback_path.parent.mkdir(parents=True, exist_ok=True)
            fallback_path.write_text(text, encoding="utf-8")
        return parse_nifty500_csv(text)

    def fetch_mcap_rankings(
        self,
        cache_dir: Path,
        *,
        as_of_date: date | None = None,
        amfi_path: Path | None = None,
        force_refresh: bool = False,
    ) -> tuple[list[dict[str, Any]], str]:
        candidate_amfi: list[Path] = []
        if amfi_path is not None:
            candidate_amfi.append(amfi_path)
        else:
            universe_dir = cache_dir / "universe"
            candidate_amfi.extend(
                [
                    universe_dir / "amfi_mcap.xlsx",
                    universe_dir / "amfi_mcap.csv",
                ]
            )
        for path in candidate_amfi:
            if path.exists():
                return parse_amfi_file(path), "AMFI_6M_AVG"

        target_date = as_of_date or date.today()
        pr_dir = cache_dir / "universe"
        pr_dir.mkdir(parents=True, exist_ok=True)
        current = target_date
        for _ in range(14):
            if current.weekday() >= 5:
                current -= timedelta(days=1)
                continue
            dmy = current.strftime("%d%m%y")
            zip_path = pr_dir / f"PR{dmy}.zip"
            if zip_path.exists() and not force_refresh:
                raw_bytes = zip_path.read_bytes()
                if zipfile.is_zipfile(io.BytesIO(raw_bytes)):
                    return parse_pr_mcap_zip(raw_bytes), "NSE_FULL_MCAP"
            url = PR_ARCHIVE_URL.format(dmy=dmy)
            resp = self._request(url, allow_404=True)
            if resp is not None and zipfile.is_zipfile(io.BytesIO(resp.content)):
                zip_path.write_bytes(resp.content)
                return parse_pr_mcap_zip(resp.content), "NSE_FULL_MCAP"
            current -= timedelta(days=1)

        raise NSEClientError(
            f"Could not find NSE PR full-mcap archive within 14 days of {target_date.isoformat()}"
        )

    def fetch_bhavcopy_liquidity(
        self,
        as_of_date: date,
        lookback_days: int,
        cache_dir: Path,
        *,
        required_series: str = "EQ",
    ) -> dict[str, tuple[float, int]]:
        bhav_dir = cache_dir / "bhavcopy"
        bhav_dir.mkdir(parents=True, exist_ok=True)

        daily_values: dict[str, list[float]] = defaultdict(list)
        collected = 0
        current = as_of_date
        max_calendar_steps = lookback_days * 2 + 25
        steps = 0

        while collected < lookback_days and steps < max_calendar_steps:
            steps += 1
            if current.weekday() >= 5:
                current -= timedelta(days=1)
                continue

            ymd = current.strftime("%Y%m%d")
            zip_path = bhav_dir / f"BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip"
            missing_marker = bhav_dir / f"{ymd}.holiday"
            day_map: dict[str, float] | None = None

            if zip_path.exists():
                raw_bytes = zip_path.read_bytes()
                if zipfile.is_zipfile(io.BytesIO(raw_bytes)):
                    day_map = parse_bhavcopy_zip(raw_bytes, required_series=required_series)
            elif not missing_marker.exists():
                url = BHAVCOPY_UDIFF_URL.format(ymd=ymd)
                resp = self._request(url, allow_404=True)
                if resp is None:
                    missing_marker.write_text("404\n", encoding="utf-8")
                elif zipfile.is_zipfile(io.BytesIO(resp.content)):
                    zip_path.write_bytes(resp.content)
                    day_map = parse_bhavcopy_zip(resp.content, required_series=required_series)

            if day_map is not None:
                collected += 1
                for ticker, val_cr in day_map.items():
                    daily_values[ticker].append(val_cr)

            current -= timedelta(days=1)

        if collected == 0:
            raise NSEClientError(
                f"Could not collect any bhavcopy files ending {as_of_date.isoformat()}"
            )

        return {
            ticker: (float(statistics.median(vals)), len(vals))
            for ticker, vals in daily_values.items()
        }

    def fetch_surveillance_lists(
        self,
        cache_dir: Path,
        *,
        local_dir: Path | None = None,
        force_refresh: bool = False,
    ) -> tuple[dict[str, str], dict[str, str]]:
        surv_dir = local_dir or (cache_dir / "surveillance")
        asm_csv = surv_dir / "asm.csv"
        gsm_csv = surv_dir / "gsm.csv"
        if asm_csv.exists() and gsm_csv.exists():
            return parse_surveillance_csv(asm_csv), parse_surveillance_csv(gsm_csv)

        cache_surv = cache_dir / "surveillance"
        cache_surv.mkdir(parents=True, exist_ok=True)
        asm_json = cache_surv / "asm.json"
        gsm_json = cache_surv / "gsm.json"

        if asm_json.exists() and not force_refresh:
            asm_payload = json.loads(asm_json.read_text(encoding="utf-8"))
        else:
            asm_payload = self._get_nse_api_json(ASM_API_URL)
            asm_json.write_text(json.dumps(asm_payload), encoding="utf-8")

        if gsm_json.exists() and not force_refresh:
            gsm_payload = json.loads(gsm_json.read_text(encoding="utf-8"))
        else:
            gsm_payload = self._get_nse_api_json(GSM_API_URL)
            gsm_json.write_text(json.dumps(gsm_payload), encoding="utf-8")

        return _extract_asm_map(asm_payload), _extract_gsm_map(gsm_payload)


def _iter_surveillance_rows(payload: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(payload, list):
        rows.extend(item for item in payload if isinstance(item, dict))
    elif isinstance(payload, dict):
        for value in payload.values():
            if isinstance(value, list):
                rows.extend(item for item in value if isinstance(item, dict))
            elif isinstance(value, dict):
                rows.extend(_iter_surveillance_rows(value))
    return rows


def _extract_asm_map(payload: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in _iter_surveillance_rows(payload):
        norm = _normalize_row(row)
        ticker = (norm.get("symbol") or norm.get("ticker") or "").upper()
        if not ticker:
            continue
        stage = (
            norm.get("asmsurvindicator")
            or norm.get("longterm")
            or norm.get("shortterm")
            or norm.get("stage")
            or norm.get("ltasm")
            or norm.get("stasm")
            or norm.get("category")
            or ""
        )
        candidate = stage or "I"
        if ticker not in out or _stage_rank(candidate) > _stage_rank(out[ticker]):
            out[ticker] = candidate
    return out


def _extract_gsm_map(payload: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in _iter_surveillance_rows(payload):
        norm = _normalize_row(row)
        ticker = (norm.get("symbol") or norm.get("ticker") or "").upper()
        if not ticker:
            continue
        stage = (
            norm.get("gsmstage")
            or norm.get("stage")
            or norm.get("gsm_stage")
            or norm.get("category")
            or "I"
        )
        out[ticker] = stage
    return out
