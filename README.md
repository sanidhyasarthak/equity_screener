# equity_screener

NSE Mid/Smallcap Equity Screener — **Phase 1: Universe Builder**.

For planned future phases, modules, schemas, and safeguards, see [ROADMAP.md](ROADMAP.md).

## Phase 1 Scope

- Builds the quarterly NSE market-cap rank `#150–#500` equity universe using public NSE archives (`PR` daily full market-cap zip, `EQUITY_L.csv`, Nifty Total Market constituent list, 60-day UDiFF Bhavcopy, and ASM/GSM surveillance feeds) or local CSV/XLSX inputs.
- Applies liquidity (`60d` median daily traded value `>= ₹5 Cr`, `>= 40` observed days), `SERIES == 'EQ'`, surveillance (exclude ASM Stage II+ and all GSM), and `< 3`-year IPO watchlist gates.
- Tags dual-track `is_bfsi` vs Non-BFSI (keeping fee-based capital-market intermediaries Non-BFSI) and assigns value-chain themes.
- Persists `universe_snapshots`, `universe_exclusions`, and `pipeline_runs` into DuckDB (`data/pipeline.duckdb`).

## Setup & Usage

```bash
uv sync --group dev
uv run python run_quarterly.py --stage universe --quarter FY27_Q3 --source nse
```

## Verification

```bash
uv run ruff check src tests run_quarterly.py
uv run pytest -v
```
