# equity_screener

NSE Mid/Smallcap Equity Screener — **Phase 1: Universe Builder & Phase 2: Quantitative Engine**.

## Phase 1 Scope (Universe Builder)

- Builds the quarterly NSE market-cap rank `#150–#500` equity universe across four sources:
  - `hybrid` *(default)*: tries **Tapetide** first for market-cap screening, granular industry/sector metadata, and liquidity; when Tapetide is in `stub` mode (pending subscription), automatically falls back to public NSE archives and records a `TAPETIDE_STUB_FALLBACK` note.
  - `nse`: public NSE archives (`PR` daily full market-cap zip, `EQUITY_L.csv`, Nifty Total Market constituent list, 60-day UDiFF Bhavcopy, and ASM/GSM surveillance feeds).
  - `tapetide`: uses the Tapetide client (or local JSON fixtures in `data/raw/tapetide/`) overlaid with NSE `EQUITY_L.csv` and ASM/GSM surveillance lists.
  - `local`: loads a local snapshot CSV (`universe_input.csv`) or modular AMFI/NSE files.
- Applies liquidity (`60d` median daily traded value `>= ₹5 Cr`, `>= 40` observed days), `SERIES == 'EQ'`, surveillance (exclude ASM Stage II+ and all GSM), and `< 3`-year IPO watchlist gates.
- Tags dual-track `is_bfsi` vs Non-BFSI (keeping fee-based capital-market intermediaries Non-BFSI) and assigns value-chain themes.
- Runs snapshot integrity checks (`validate_universe_snapshot`), persists `universe_snapshots`, `universe_exclusions`, and `pipeline_runs` into DuckDB (`data/pipeline.duckdb`), exports CSV splits, and diffs snapshots across quarters.

## Phase 2: Quantitative Engine (In Progress)

See [PHASE2_STATUS.md](PHASE2_STATUS.md) for the full Phase 2 status breakdown, known gaps, and prioritized remaining checklist.

**Implemented:**

- **Ingestion (`src/ingestion/fundamentals.py`, `src/ingestion/corp_actions.py`):**
  - Extends `tapetide_client.py` with `get_financials`, `get_shareholding`, `get_promoter_pledge`, `get_corporate_actions`, and `get_lender_metrics` (stubbed until subscription, with offline JSON fixture support).
  - Initial parsers for BSE/NSE Shareholding Pattern XBRL XMLs (warrants, CCDs, OCDs, ESOPs, promoter holding & pledge), financial XBRL XMLs, and trailing 36-month corporate actions (demergers, schemes of arrangement, QIPs/preferential allotments/rights issues).
- **Accounting Guards (`src/quant/accounting_guards.py`):**
  - Programmatic Consolidated vs. Standalone fallback (never mixing bases across periods).
  - Flags `SUBSIDIARY_DIVERGENCE` when consolidated vs. standalone debt or cash diverges by `> 15%`.
  - Computes Fully Diluted Market Cap and flags `GOVERNANCE_DILUTION_CHECK` for `>= 5%` pending dilution or `>= 2` equity raises in 3 years.
  - Computes `CWIP / Gross Block` and marks `CWIP_INFLECTION_EXEMPT` when `>= 0.20`.
  - Passes through `is_demerger_queue` flag (`DEMERGER_QUEUE`).
- **Hard Forensic Disqualifiers (`src/quant/disqualifiers.py`):**
  - **Non-BFSI:** promoter pledge `> 15%` (exempting zero-promoter professionally managed firms), auditor qualification/resignation/going-concern doubt, negative 3-year cumulative CFO/EBITDA, `2+` consecutive years of negative CFO, receivable days expansion `> 25%`, and negative net worth.
  - **BFSI:** auditor qualification/resignation/going-concern doubt, promoter pledge `> 15%`, rising GNPA/NNPA trend, PCR below peer floor, and credit-cost spike `> 100 bps`.
- **Composite Ranking & Sector Caps (`src/quant/ranker.py`, `src/quant/sector_caps.py`, `src/quant/pipeline.py`):**
  - Ranks survivors separately within Non-BFSI and BFSI tracks using a 50/50 blend of universe percentile and sector-relative percentile across Quality (`30%`), Growth (`25%`), Valuation (`25%`, using Fully Diluted Market Cap), and Reinvestment (`20%`).
  - Applies sector feeder cap (max `7` per sector), targets a `40–60` stock shortlist, and force-includes existing portfolio holdings.
  - Persists results to `quant_metrics` and `pipeline_runs` in DuckDB and exports `quant_shortlist.csv`, `quant_all_metrics.csv`, and `quant_disqualified.csv`.
- **Graveyard Validation Gate (`config/graveyard_tickers.json`, `tests/test_graveyard_set.py`):**
  - Automated regression suite checking forensic disqualifiers against 18 historical NSE blowups and 5 synthetic control compounders (backed by reconstructed JSON fixtures in `tests/fixtures/graveyard_financials.json`).

**Remaining:**

- Live primary fundamental source activation/validation (Tapetide MCP/REST or Screener.in/commercial API adapter) plus automated BSE/NSE fetchers for XBRL financial/shareholding filings and 36-month corporate actions.
- Enriching `cmp`, `basic_mcap_cr`, `basic_shares`, and `pending_convertible_shares` on the Tapetide path, plus quarterly/TTM ingestion, strict diluted EPS extraction, and automated `auditor_flags` ingestion.
- Hardening XBRL parsers against real BSE/NSE filings (`contextRef`/`unitRef`/scale handling and fixing the context filter in `parse_shareholding_xbrl_xml`).
- Aligning `period_end` dates for subsidiary divergence and separating `is_demerger_queue` tickers into a dedicated TTM + balance-sheet-health side-queue.
- Segmenting BFSI peer PCR floors by sub-sector (and separating Insurers), surfacing missing forensic data-coverage flags, fixing missing-value imputation (`50.0`) and unused `op_margin`, verifying granular sector caps and cross-track ranking, and persisting/enforcing the `FY28_Q2` quant config hash.
- Backing graveyard fixtures with audited 1–2 year pre-collapse filings (removing hindsight `auditor_flags`), replacing synthetic controls with real compounders plus cyclical peak traps, and parsing representative filings through XBRL/corporate-action parsers.
- Executing a full live dry run against a ~350-stock quarterly snapshot (and running the 16 Phase 2 tests once dev dependencies are synced).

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

- **`stub` (default):** Reads optional offline JSON fixtures from `fixture_dir` (`screen_stocks.json`, `metadata/{TICKER}.json`, `prices/{TICKER}.json`, `identifiers/{TICKER}.json`, `financials/{TICKER}.json`, `shareholding/{TICKER}.json`, `pledge/{TICKER}.json`, `corp_actions/{TICKER}.json`, `lender_metrics/{TICKER}.json`), otherwise raises `TapetideSubscriptionRequiredError` (handled gracefully by `--source hybrid`).
- **`mcp`:** Set `TAPETIDE_TOKEN` and switch `tapetide.mode` to `"mcp"` to use the live Streamable HTTP JSON-RPC client against `https://mcp.tapetide.com/mcp`.
- **`rest`:** Placeholder stub for Tapetide Pro+ REST endpoints; wire routes after subscription purchase.

## Setup & Usage

```bash
uv sync --group dev

# Phase 1: Universe Builder
uv run python run_quarterly.py --stage universe --quarter FY27_Q3 --source hybrid

# Phase 2: Quant Engine (requires a persisted universe snapshot for the quarter)
uv run python run_quarterly.py --stage quant --quarter FY27_Q3 --source local --local-dir data/raw/quant

# Run both stages together
uv run python run_quarterly.py --stage all --quarter FY27_Q3 --source hybrid
```

Useful CLI flags:

- `--as-of YYYY-MM-DD`: effective date for liquidity lookback, IPO age, and 36-month corporate-action lookback.
- `--portfolio-file PATH`: optional CSV or newline-separated ticker file of existing holdings to force-include.
- `--show-ipo-watchlist`: display top 20 recent-IPO watchlist entries.
- `--export-dir PATH`: write CSV exports for universe splits and quant outputs.
- `--diff-from QUARTER_ID`: print added, removed, and rank movers compared to a previously stored quarter.
- `--target-pool N`: override target shortlist size for Phase 2 quant screening.

## Verification

```bash
uv run ruff check src tests run_quarterly.py
uv run pytest -v
```
