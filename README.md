# equity_screener

NSE mid/smallcap equity screener covering universe construction (Phase 1), quantitative screening with forensic disqualifiers (Phase 2), and qualitative document extraction with entity anonymization (Phase 3).

## Pipeline Status

| Phase | Scope | Status | Details |
| --- | --- | --- | --- |
| Phase 1 | Universe Builder | Complete | Market-cap band `#150–#500`, liquidity/surveillance/IPO gates, BFSI split, DuckDB persistence, CSV export, and snapshot diffs |
| Phase 2 | Quantitative Engine | Code Complete (Live Validation Pending) | Full quant engine, REST/exchange/Screener adapters, hardened XBRL & auditor-flag parsers, demerger TTM side-queue, sub-sector PCR, freeze hash, and raw-filing graveyard gate implemented ([PHASE2_STATUS.md](PHASE2_STATUS.md)) |
| Phase 3 | Document Extraction & Anonymization | Code Complete (Live Validation Pending) | Document fetcher (`local`/`tapetide`/`nse`/`hybrid`), boilerplate-stripping extractor (`25k–50k` token budgets with `[DOC: ...]` stamps), deterministic entity anonymizer with leakage audit, read-only Verified Fact JSON, DuckDB persistence, CLI `--stage dossiers`, and 10-ticker milestone gate |

## Repository Layout

| Path | Purpose |
| --- | --- |
| `run_quarterly.py` | CLI entrypoint for `--stage universe`, `quant`, `dossiers`, or `all` |
| `config/settings.yaml` | Pipeline, Tapetide, universe, quant, and qualitative parameters |
| `config/graveyard_tickers.json` | Catalog of 18 historical NSE blowup tickers for forensic regression gating |
| `src/config.py` | Pydantic configuration schema, YAML loader, quant config hash, and quarter-ID comparator |
| `src/db.py` | DuckDB schema management (with `ALTER TABLE` migrations), persistence, snapshot queries, freeze-run lookups, diffs, and qualitative dossier storage |
| `src/utils.py` | Shared parsing, XML namespace stripping, surveillance-stage parsing, and period-sorting helpers |
| `src/ingestion/` | NSE archive client, Tapetide client (`stub`/`mcp`/`rest`), NSE exchange filings fetcher (including annual reports & document downloads), document fetcher, Screener.in CSV/XLSX adapter, universe builder, fundamentals, and corporate-action/XBRL parsers |
| `src/quant/` | Accounting guards, forensic disqualifiers, composite ranker & demerger TTM side-queue, granular sector feeder caps, and quant pipeline |
| `src/qualitative/` | Boilerplate-stripping document extractor, entity anonymizer & leakage auditor, read-only Verified Fact JSON builder, and Phase 3 dossier pipeline |
| `tests/` | Unit tests, raw-filing fixtures (`tests/fixtures/raw_filings/`), graveyard validation gate, and 350-stock dry-run scale test |
| `PHASE2_STATUS.md` | Detailed Phase 2 status, verification snapshot, and remaining live-environment checklist |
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

See [PHASE2_STATUS.md](PHASE2_STATUS.md) for the full Phase 2 breakdown and remaining live-environment validation steps.

### Components

| Component | Module(s) | Summary |
| --- | --- | --- |
| Ingestion & Parsers | `src/ingestion/fundamentals.py`, `src/ingestion/corp_actions.py`, `src/ingestion/tapetide_client.py`, `src/ingestion/exchange_filings.py`, `src/ingestion/screener_adapter.py` | Tapetide `stub`/`mcp`/`rest` clients (with price/share/dilution/TTM enrichment), session-warmed/throttled NSE filings fetcher (basis-isolated multi-filing XBRL, corporate actions, announcements), section-aware dual-basis Screener.in CSV/XLSX adapter, Ind-AS/decimals-aware/segment-filtered XBRL parsers, and automated auditor/NDU flag extraction |
| Accounting Guards | `src/quant/accounting_guards.py` | Consolidated vs. standalone fallback, period-aligned `SUBSIDIARY_DIVERGENCE` (`>= 15%`, `PERIOD_MISMATCH_SUBSIDIARY_CHECK` fallback), strict diluted EPS normalization, TTM synthesis, `SHARE_COUNT_JUMP_ANOMALY` (`> 5%`), `PRICE_JUMP_ANOMALY` (`> 20%`), `NDU_ENCUMBRANCE_CHECK`, Fully Diluted Market Cap, `GOVERNANCE_DILUTION_CHECK`, `CWIP_INFLECTION_EXEMPT` (`>= 0.20`), and `DEMERGER_QUEUE` |
| Forensic Disqualifiers | `src/quant/disqualifiers.py` | Non-BFSI and BFSI hard disqualifiers with sub-sector PCR medians (`BANK` vs. `NBFC_HFC`), `INSURANCE` separation from lending rules, and explicit `data_coverage_flags` for missing forensic inputs |
| Ranking, Side-Queue & Caps | `src/quant/ranker.py`, `src/quant/sector_caps.py`, `src/quant/pipeline.py` | Hazen mid-rank percentiles (no upward `50.0` missing-value bias), `missing_pillar_penalty_score` fallback, `op_margin` in Non-BFSI Quality, BFSI sub-sector relative ranking, dedicated TTM + balance-sheet `side_queue_rank` for demergers, granular Financial Services feeder caps (`sector::value_chain_theme`), automatic `ExchangeFilingsClient` wiring for `hybrid`/`nse`, `FY28_Q2` config hash freeze enforcement, DuckDB `quant_metrics` persistence (with `ndu_encumbrance_flag`), and CSV exports (including `quant_demerger_queue.csv`) |
| Graveyard Validation Gate | `config/graveyard_tickers.json`, `tests/test_graveyard_set.py`, `tests/fixtures/raw_filings/` | Regression gate verifying 18/18 historical blowups (zero hindsight auditor flags on `DHFL`, `BCG`, `RELCAPITAL`, `CGPOWER`), 0/6 real compounder false positives (`ASTRAL`, `COFORGE`, `DIVISLAB`, `AUBANK`, `CHOLAFIN`, `SBILIFE`), 2 cyclical peak traps, Ind-AS XBRL/dual-basis Screener/NDU regression tests, and end-to-end raw-filing parser ingestion |

## Phase 3: Document Extraction & Anonymization

Builds blinded, period-stamped `25k–50k` token Markdown dossiers and read-only Verified Fact JSON sheets for shortlisted (and surviving demerger-queue) stocks, ready for local LLM evaluation in Phase 4.

### Components

| Component | Module | Summary |
| --- | --- | --- |
| Document Fetcher | `src/ingestion/doc_fetcher.py` | Fetches annual reports, up to 4 concall transcripts, investor presentations, and credit rating rationales across `tapetide`, `nse` (`annual-reports` + `corporate-announcements`), `hybrid`, and `local` sources; tags thin-disclosure companies as `QUANT_ONLY_WATCH` |
| Document Extractor | `src/qualitative/doc_extractor.py` | Strips CSR/BRSR/AGM/statutory boilerplate, prioritizes CARO/KAM, RPTs, Contingent Liabilities, and recent concall Q&A over prepared remarks, enforces `25k–50k` token budgets, prepends `[DOC: ... \| SECTION: ...]` period stamps, and supports optional PyMuPDF PDF extraction (`uv sync --extra qualitative`) |
| Entity Anonymizer | `src/qualitative/anonymizer.py` | Assigns deterministic SHA-256 rank-decoupled `COMPANY_XX` IDs, blinds company names, tickers (word-boundary safe), promoters, brands, subsidiaries, ISINs, CINs, emails, and URLs while preserving `[DOC: ...]` headers, and audits blinded output for leakage |
| Verified Fact Sheet | `src/qualitative/fact_sheet.py` | Generates read-only Verified Fact JSON covering valuation/dilution, accounting & forensic flags, quant scores, disclosure coverage, multi-year financials, TTM snapshot, and BFSI lender metrics |
| Dossier Pipeline | `src/qualitative/pipeline.py` | Orchestrates extraction, anonymization, leakage auditing, DuckDB persistence (`entity_anonymization_maps`, `qualitative_dossiers`), and Markdown/JSON/CSV exports (`qualitative_dossier_manifest.csv`, `quant_only_watch.csv`) |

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
| `rest` | Set `TAPETIDE_TOKEN` and switch `tapetide.mode` to `"rest"` to use the authenticated Bearer REST client against `https://api.tapetide.com` with local JSON caching |

## Setup & Usage

Install dependencies (including dev tools):

```bash
uv sync --group dev
```

Run Phase 1 (Universe Builder):

```bash
uv run python run_quarterly.py --stage universe --quarter FY27_Q3 --source hybrid
```

Run Phase 2 (Quantitative Engine; requires a persisted universe snapshot for the quarter and supports `fundamentals.json`, `fundamentals/*.json`, `screener/*.csv|xlsx`, `xbrl/*.xml`, `corp_actions/*.json`, `announcements/*.json`, and `shareholding_xbrl/*.xml` under `--local-dir`):

```bash
uv run python run_quarterly.py --stage quant --quarter FY27_Q3 --source local --local-dir data/raw/quant
```

Run Phase 3 (Document Extraction & Anonymization; requires persisted `quant_metrics` for the quarter and works offline via `--local-dir` or via NSE fallback in `hybrid`/`nse` mode):

```bash
uv run python run_quarterly.py --stage dossiers --quarter FY27_Q3 --source local --local-dir data/raw/docs --export-dir data/processed/FY27_Q3
```

Run all stages together:

```bash
uv run python run_quarterly.py --stage all --quarter FY27_Q3 --source hybrid
```

### CLI Options

| Flag | Description |
| --- | --- |
| `--stage {universe,quant,dossiers,all}` | Pipeline stage to execute (default: `universe`) |
| `--quarter ID` | Required quarter identifier (e.g., `FY27_Q3`) |
| `--source {hybrid,nse,tapetide,local}` | Data source for pipeline execution (default: `hybrid`) |
| `--as-of YYYY-MM-DD` | Effective date for liquidity lookback, IPO age, and 36-month corporate-action lookback |
| `--local-dir PATH` | Directory containing local CSV/XLSX universe files, `asm.csv`/`gsm.csv`, Screener exports, XBRL XMLs, announcements, quant fixtures, or company documents |
| `--portfolio-file PATH` | Optional CSV or newline-separated ticker file of existing holdings to force-include |
| `--export-dir PATH` | Write CSV/Markdown/JSON exports for universe splits, quant outputs (including `quant_demerger_queue.csv`), and qualitative dossiers (`dossiers/`, `qualitative_dossier_manifest.csv`, `quant_only_watch.csv`) |
| `--show-ipo-watchlist` | Display top 20 recent-IPO watchlist entries |
| `--diff-from QUARTER_ID` | Print added, removed, and rank movers compared to a stored quarter |
| `--config PATH` | Path to settings YAML file (default: `config/settings.yaml`) |
| `--db PATH` | Override DuckDB path from `settings.yaml` |
| `--refresh` | Bypass cached API/CSV files and re-fetch from NSE |
| `--target-pool N` | Override target shortlist pool size for Phase 2 quant screening |
| `--tickers LIST` | Optional comma-separated ticker filter for Phase 3 dossier preparation |
| `--no-anonymize` | Disable entity anonymization when building Phase 3 qualitative dossiers |

## Verification

```bash
uv run ruff check src tests run_quarterly.py
uv run ruff format --check src tests run_quarterly.py
uv run pytest -v
```

## Related Documents

- [PHASE2_STATUS.md](PHASE2_STATUS.md) — Phase 2 component breakdown, verification snapshot, and remaining live-environment checklist.
- [biases_and_pitfalls.txt](biases_and_pitfalls.txt) — Screening bias and operational pitfall checklist.
