# equity_screener

NSE mid/smallcap equity screener covering universe construction (Phase 1) and quantitative screening with forensic disqualifiers (Phase 2).

## Pipeline Status

| Phase | Scope | Status | Details |
| --- | --- | --- | --- |
| Phase 1 | Universe Builder | Complete | Market-cap band `#150–#500`, liquidity/surveillance/IPO gates, BFSI split, DuckDB persistence, CSV export, and snapshot diffs |
| Phase 2 | Quantitative Engine | In Progress | Core engine, accounting guards, disqualifiers, ranking, sector caps, and graveyard gate implemented; live wiring and real-filing validation remain ([PHASE2_STATUS.md](PHASE2_STATUS.md)) |

## Repository Layout

| Path | Purpose |
| --- | --- |
| `run_quarterly.py` | CLI entrypoint for `--stage universe`, `quant`, or `all` |
| `config/settings.yaml` | Pipeline, Tapetide, universe, and quant parameters |
| `config/graveyard_tickers.json` | Catalog of 18 historical NSE blowup tickers for forensic regression gating |
| `src/config.py` | Pydantic configuration schema and YAML loader |
| `src/db.py` | DuckDB schema management, persistence, snapshot queries, and diffs |
| `src/utils.py` | Shared parsing, XML namespace stripping, surveillance-stage parsing, and period-sorting helpers |
| `src/ingestion/` | NSE public archive client, Tapetide client, universe builder, fundamentals, and corporate-action/XBRL parsers |
| `src/quant/` | Accounting guards, forensic disqualifiers, composite ranker, sector feeder caps, and quant pipeline |
| `tests/` | Unit tests, synthetic fixtures, and graveyard validation gate |
| `PHASE2_STATUS.md` | Detailed Phase 2 status, known gaps, and completion checklist |
| `biases_and_pitfalls.txt` | Concise checklist of screening biases and operational safeguards |

## Phase 1: Universe Builder

Builds the quarterly NSE market-cap rank `#150–#500` equity universe and persists snapshots to DuckDB (`data/pipeline.duckdb`).

### Data Sources

| Source | Behavior |
| --- | --- |
| `hybrid` *(default)* | Tries Tapetide first for market-cap screening, granular sector/industry metadata, and liquidity; when Tapetide is in `stub` mode, falls back to public NSE archives and records `TAPETIDE_STUB_FALLBACK` |
| `nse` | Public NSE archives (`PR` daily full market-cap zip, `EQUITY_L.csv`, Nifty Total Market constituent list, 60-day UDiFF Bhavcopy, and ASM/GSM surveillance feeds) |
| `tapetide` | Tapetide client (or offline JSON fixtures in `data/raw/tapetide/`) overlaid with NSE `EQUITY_L.csv` and ASM/GSM surveillance lists |
| `local` | Local snapshot CSV (`universe_input.csv`) or modular AMFI/NSE files |

### Processing Rules & Outputs

- Applies liquidity (`60d` median daily traded value `>= ₹5 Cr`, `>= 40` observed days), `SERIES == 'EQ'`, surveillance (exclude ASM Stage II+ and all GSM), and `< 3`-year IPO watchlist gates.
- Tags dual-track `is_bfsi` vs. Non-BFSI (keeping fee-based capital-market intermediaries Non-BFSI) and assigns value-chain themes.
- Runs snapshot integrity checks (`validate_universe_snapshot`), persists `universe_snapshots`, `universe_exclusions`, and `pipeline_runs` to DuckDB, exports CSV splits, and supports quarter-over-quarter diffs.

## Phase 2: Quantitative Engine

See [PHASE2_STATUS.md](PHASE2_STATUS.md) for the full Phase 2 breakdown, known gaps, and prioritized completion checklist.

### Components

| Component | Module(s) | Summary |
| --- | --- | --- |
| Ingestion & Parsers | `src/ingestion/fundamentals.py`, `src/ingestion/corp_actions.py`, `src/ingestion/tapetide_client.py` | Tapetide Phase 2 interfaces (stubbed with offline JSON fixture support), local loaders, initial financial/shareholding XBRL XML parsers, and 36-month corporate-action classification |
| Accounting Guards | `src/quant/accounting_guards.py` | Consolidated vs. standalone fallback (never mixing bases), `SUBSIDIARY_DIVERGENCE` (`> 15%` debt/cash divergence), Fully Diluted Market Cap, `GOVERNANCE_DILUTION_CHECK` (`>= 5%` pending dilution or `>= 2` equity raises in 3 years), `CWIP_INFLECTION_EXEMPT` (`>= 0.20`), and `DEMERGER_QUEUE` passthrough |
| Forensic Disqualifiers | `src/quant/disqualifiers.py` | Non-BFSI: promoter pledge `> 15%` (zero-promoter firms exempt), auditor flags, negative 3-year cumulative `CFO / EBITDA`, `2+` consecutive negative CFO years, receivable days expansion `> 25%`, negative net worth. BFSI: auditor flags, promoter pledge `> 15%`, rising GNPA/NNPA trend, PCR below peer floor, credit-cost spike `> 100 bps` |
| Ranking & Sector Caps | `src/quant/ranker.py`, `src/quant/sector_caps.py`, `src/quant/pipeline.py` | Dual-track 50/50 blend of universe and sector percentiles across Quality (`30%`), Growth (`25%`), Valuation (`25%`, using Fully Diluted Market Cap), and Reinvestment (`20%`); max `7` names per sector, `40–60` target shortlist, forced portfolio carryover, DuckDB `quant_metrics` persistence, and CSV exports |
| Graveyard Validation Gate | `config/graveyard_tickers.json`, `tests/test_graveyard_set.py` | Regression gate checking forensic disqualifiers against 18 historical NSE blowups and 5 synthetic control compounders (`tests/fixtures/graveyard_financials.json`) |

## Tapetide Configuration

Configured in [config/settings.yaml](config/settings.yaml):

```yaml
tapetide:
  mode: "stub"
  mcp_base_url: "https://mcp.tapetide.com"
  rest_base_url: "https://api.tapetide.com"
  token_env: "TAPETIDE_TOKEN"
  fixture_dir: "data/raw/tapetide"
```

| Mode | Behavior |
| --- | --- |
| `stub` *(default)* | Reads offline JSON fixtures from `fixture_dir` (`screen_stocks.json`, `metadata/{TICKER}.json`, `prices/{TICKER}.json`, `identifiers/{TICKER}.json`, `financials/{TICKER}.json`, `shareholding/{TICKER}.json`, `pledge/{TICKER}.json`, `corp_actions/{TICKER}.json`, `lender_metrics/{TICKER}.json`), otherwise raises `TapetideSubscriptionRequiredError` (handled gracefully by `--source hybrid`) |
| `mcp` | Set `TAPETIDE_TOKEN` and switch `tapetide.mode` to `"mcp"` to use the live Streamable HTTP JSON-RPC client against `https://mcp.tapetide.com/mcp` |
| `rest` | Placeholder stub for Tapetide Pro+ REST endpoints; wire routes after subscription purchase |

## Setup & Usage

Install dependencies (including dev tools):

```bash
uv sync --group dev
```

Run Phase 1 (Universe Builder):

```bash
uv run python run_quarterly.py --stage universe --quarter FY27_Q3 --source hybrid
```

Run Phase 2 (Quantitative Engine; requires a persisted universe snapshot for the quarter):

```bash
uv run python run_quarterly.py --stage quant --quarter FY27_Q3 --source local --local-dir data/raw/quant
```

Run both stages together:

```bash
uv run python run_quarterly.py --stage all --quarter FY27_Q3 --source hybrid
```

### CLI Options

| Flag | Description |
| --- | --- |
| `--stage {universe,quant,all}` | Pipeline stage to execute (default: `universe`) |
| `--quarter ID` | Required quarter identifier (e.g., `FY27_Q3`) |
| `--source {hybrid,nse,tapetide,local}` | Data source for pipeline execution (default: `hybrid`) |
| `--as-of YYYY-MM-DD` | Effective date for liquidity lookback, IPO age, and 36-month corporate-action lookback |
| `--local-dir PATH` | Directory containing local CSV/XLSX universe files, `asm.csv`/`gsm.csv`, or quant fixtures |
| `--portfolio-file PATH` | Optional CSV or newline-separated ticker file of existing holdings to force-include |
| `--export-dir PATH` | Write CSV exports for universe splits and quant outputs |
| `--show-ipo-watchlist` | Display top 20 recent-IPO watchlist entries |
| `--diff-from QUARTER_ID` | Print added, removed, and rank movers compared to a stored quarter |
| `--config PATH` | Path to settings YAML file (default: `config/settings.yaml`) |
| `--db PATH` | Override DuckDB path from `settings.yaml` |
| `--refresh` | Bypass cached API/CSV files and re-fetch from NSE |
| `--target-pool N` | Override target shortlist pool size for Phase 2 quant screening |

## Verification

```bash
uv run ruff check src tests run_quarterly.py
uv run ruff format --check src tests run_quarterly.py
uv run pytest -v
```

## Related Documents

- [PHASE2_STATUS.md](PHASE2_STATUS.md) — Phase 2 component breakdown, known gaps, and prioritized completion checklist.
- [biases_and_pitfalls.txt](biases_and_pitfalls.txt) — Screening bias and operational pitfall checklist.
