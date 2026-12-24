# equity_screener

NSE Mid/Smallcap Equity Screener — **Phase 1: Universe Builder**.

For planned future phases, modules, schemas, and safeguards, see [ROADMAP.md](ROADMAP.md).

## Phase 1 Scope

- Builds the quarterly NSE market-cap rank `#150–#500` equity universe across four sources:
  - `hybrid` *(default)*: tries **Tapetide** first for market-cap screening, granular industry/sector metadata, and liquidity; when Tapetide is in `stub` mode (pending subscription), automatically falls back to public NSE archives and records a `TAPETIDE_STUB_FALLBACK` note.
  - `nse`: public NSE archives (`PR` daily full market-cap zip, `EQUITY_L.csv`, Nifty Total Market constituent list, 60-day UDiFF Bhavcopy, and ASM/GSM surveillance feeds).
  - `tapetide`: uses the Tapetide client (or local JSON fixtures in `tapetide.fixture_dir`) overlaid with NSE `EQUITY_L.csv` and ASM/GSM surveillance lists.
  - `local`: loads a local snapshot CSV (`universe_input.csv`) or modular AMFI/NSE files.
- Applies liquidity (`60d` median daily traded value `>= ₹5 Cr`, `>= 40` observed days), `SERIES == 'EQ'`, surveillance (exclude ASM Stage II+ and all GSM), and `< 3`-year IPO watchlist gates.
- Tags dual-track `is_bfsi` vs Non-BFSI (keeping fee-based capital-market intermediaries Non-BFSI) and assigns value-chain themes.
- Runs snapshot integrity checks (`validate_universe_snapshot`), persists `universe_snapshots`, `universe_exclusions`, and `pipeline_runs` into DuckDB (`data/pipeline.duckdb`), exports CSV splits, and diffs snapshots across quarters.

## Tapetide Configuration (Stubbed Until Subscription)

In [config/settings.yaml](config/settings.yaml):

```yaml
tapetide:
  mode: "stub"
  mcp_base_url: "https://mcp.tapetide.com"
  rest_base_url: "https://api.tapetide.com"
  token_env: "TAPETIDE_TOKEN"
  fixture_dir: "data/raw/tapetide"
```

- **`stub` (default):** Reads optional offline JSON fixtures (`{fixture_dir}/screen_stocks.json`, `{fixture_dir}/metadata/{TICKER}.json`, `{fixture_dir}/prices/{TICKER}.json`, `{fixture_dir}/identifiers/{TICKER}.json`), otherwise raises `TapetideSubscriptionRequiredError` (handled gracefully by `--source hybrid`). Price bars after `--as-of` are dropped.
- **`mcp`:** Set `TAPETIDE_TOKEN` and switch `tapetide.mode` to `"mcp"` to use the live Streamable HTTP JSON-RPC client against `https://mcp.tapetide.com/mcp`. It:
  - screens in 25-row pages (larger pages get cut by Tapetide's answer size limit) and stops with an error if a page still comes back truncated;
  - ranks by position on Tapetide's page, so dropping BSE-only rows leaves the other ranks unchanged;
  - reads metadata from `get_company_profile` (ISIN, listing date, `basic_industry`);
  - asks for prices in the `rows` layout with `end_date` set to the as-of date. The mcap ranking has no date argument, so a past `--as-of` run adds a `TAPETIDE_MCAP_NOT_ASOF` note;
  - saves each answer under `fixture_dir`, with the request stored alongside, and reuses it on the next run with the same request unless `--refresh` is passed.
- **`rest`:** Placeholder stub for Tapetide Pro+ REST endpoints; wire routes after subscription purchase.

## Setup & Usage

```bash
uv sync --group dev
uv run python run_quarterly.py --stage universe --quarter FY27_Q3 --source hybrid
```

Useful Phase 1 flags:

- `--as-of YYYY-MM-DD`: effective date for liquidity lookback and IPO age (also enables offline replay from cached archives).
- `--portfolio-file PATH`: optional CSV or newline-separated ticker file of existing holdings to force-include.
- `--show-ipo-watchlist`: display top 20 recent-IPO watchlist entries.
- `--export-dir PATH`: write `universe_survivors.csv`, `universe_non_bfsi.csv`, `universe_bfsi.csv`, `universe_exclusions.csv`, and `ipo_watchlist.csv`.
- `--diff-from QUARTER_ID`: print added, removed, and rank movers compared to a previously stored quarter.

## Verification

```bash
uv run ruff check src tests run_quarterly.py
uv run pytest -v
```

To see what each test checks, run `uv run pytest -v --log-cli-level=INFO` (or `DEBUG` for every input row). To add logs to a new test file, start from `tests/test_logging_template.py`.
