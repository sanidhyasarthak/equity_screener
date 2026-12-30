# equity_screener

NSE mid/smallcap equity screener covering universe construction (Phase 1), quantitative screening with forensic disqualifiers (Phase 2), qualitative document extraction & anonymization (Phase 3), local MLX LLM rubric & Swiss pairwise tournament (Phase 4), and Kill-Switch tear-sheets, hysteresis tax-gate & inter-quarter alerts (Phase 5).

## Pipeline Status

| Phase | Scope | Status | Details |
| --- | --- | --- | --- |
| Phase 1 | Universe Builder | Complete | Market-cap band `#150–#500`, liquidity/surveillance/IPO gates, BFSI split, DuckDB persistence, CSV export, and snapshot diffs |
| Phase 2 | Quantitative Engine | Code Complete (Live Validation Pending) | Full quant engine, REST/exchange/Screener adapters, hardened XBRL & auditor-flag parsers, demerger TTM side-queue, sub-sector PCR, freeze hash, persisted multi-year fundamentals, and raw-filing graveyard gate |
| Phase 3 | Document Extraction & Anonymization | Code Complete (Live Validation Pending) | Document fetcher (`local`/`tapetide`/`nse`/`hybrid`), boilerplate-stripping extractor (`PyMuPDF`/`Docling`, `25k–50k` token budgets with `[DOC: ...]` stamps), deterministic entity anonymizer with leakage audit, 10Y + 7Y margin-crowding Verified Fact JSON, DuckDB persistence, and 10-ticker milestone gate |
| Phase 4 | Local MLX LLM & Swiss Tournament | Code Complete (MLX Benchmark Ready) | 5 prompt templates (`config/prompts/`), 4-pass KV-prefix-cached `mlx-lm` runner (`MLXLocalLLMBackend` + offline `HeuristicDryRunBackend`), deterministic quote verifier (`>= 0.90` fuzzy threshold), Pass 1 rubric pruning (`50 -> 20`), A/B-swapped Swiss pairwise tournament (`20 -> 10–12`), DuckDB `llm_evaluations`, and blinded 5-graveyard vs 5-compounder milestone gate |
| Phase 5 | Reporting, Hysteresis & Alerts | Complete (End-to-End Dry Run Verified) | Kill-Switch Tear-Sheets (Bear Case First, Markdown + HTML, 10-year 2018–2020 & FY21 stress view), 1-page Near-Miss Audit (`#13–#20` + Top 5 Quant Rejects), asymmetric hysteresis + sector/value-chain caps + Indian STCG/LTCG tax-gate, 6-trigger inter-quarter corporate alert monitor, and full `--stage all` CLI orchestrator |

## Repository Layout

| Path | Purpose |
| --- | --- |
| `run_quarterly.py` | Master CLI orchestrator for `--stage universe`, `quant`, `dossiers`, `llm`, `report`, `alerts`, `benchmark`, or `all` |
| `config/settings.yaml` | Pipeline, Tapetide, universe, frozen quant, qualitative, and portfolio/tax-gate parameters |
| `config/graveyard_tickers.json` | Catalog of 18 historical NSE blowup tickers for forensic regression gating |
| `config/prompts/` | Prompt templates (`pass1_moat_biz.txt`, `pass2_governance.txt`, `pass3_guidance_audit.txt`, `pass4_bear_case.txt`, `pairwise_compare.txt`) |
| `src/config.py` | Pydantic configuration schema, YAML loader, quant config hash, and quarter-ID comparator |
| `src/db.py` | DuckDB schema management (`universe_snapshots`, `quant_metrics`, `company_fundamentals`, `entity_anonymization_maps`, `qualitative_dossiers`, `llm_evaluations`, `portfolio_positions`, `portfolio_alerts`) |
| `src/utils.py` | Shared parsing, XML namespace stripping, surveillance-stage parsing, and period-sorting helpers |
| `src/ingestion/` | NSE archive client, Tapetide client (`stub`/`mcp`/`rest`), NSE exchange filings fetcher, document fetcher, Screener.in adapter, universe builder, fundamentals, and corporate-action/XBRL parsers |
| `src/quant/` | Accounting guards, forensic disqualifiers, composite ranker & demerger TTM side-queue, granular sector feeder caps, and quant pipeline |
| `src/qualitative/` | Boilerplate-stripping document extractor, entity anonymizer, Verified Fact JSON builder, multi-pass KV-cached MLX LLM runner, quote verifier, Swiss pairwise tournament, and Stage 3 pipelines |
| `src/portfolio/` | Asymmetric hysteresis & Indian STCG/LTCG tax-gate (`hysteresis.py`), plus 6-trigger inter-quarter corporate announcement alert monitor (`alerts.py`) |
| `src/reporting/` | Stage 4 Kill-Switch Tear-Sheet (Markdown + HTML), 10-year stress view, and 10-minute Near-Miss Audit generator (`tearsheet_gen.py`) |
| `tests/` | Unit tests, raw-filing fixtures, graveyard validation gate, Phase 3 10-ticker gate, Phase 4 blinded separation gate, Stage 4 reporting, hysteresis/tax-gate, alert monitor, and full `--stage all` CLI dry-run tests |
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

### Components

| Component | Module(s) | Summary |
| --- | --- | --- |
| Ingestion & Parsers | `src/ingestion/fundamentals.py`, `src/ingestion/corp_actions.py`, `src/ingestion/tapetide_client.py`, `src/ingestion/exchange_filings.py`, `src/ingestion/screener_adapter.py` | Tapetide `stub`/`mcp`/`rest` clients (with price/share/dilution/TTM enrichment), session-warmed/throttled NSE filings fetcher (basis-isolated multi-filing XBRL, corporate actions, announcements), section-aware dual-basis Screener.in CSV/XLSX adapter, Ind-AS/decimals-aware/segment-filtered XBRL parsers, and automated auditor/NDU flag extraction |
| Accounting Guards | `src/quant/accounting_guards.py` | Consolidated vs. standalone fallback, period-aligned `SUBSIDIARY_DIVERGENCE` (`>= 15%`, `PERIOD_MISMATCH_SUBSIDIARY_CHECK` fallback), strict diluted EPS normalization, TTM synthesis, `SHARE_COUNT_JUMP_ANOMALY` (`> 5%`), `PRICE_JUMP_ANOMALY` (`> 20%`), `NDU_ENCUMBRANCE_CHECK`, Fully Diluted Market Cap, `GOVERNANCE_DILUTION_CHECK`, `CWIP_INFLECTION_EXEMPT` (`>= 0.20`), and `DEMERGER_QUEUE` |
| Forensic Disqualifiers | `src/quant/disqualifiers.py` | Non-BFSI and BFSI hard disqualifiers with sub-sector PCR medians (`BANK` vs. `NBFC_HFC`), `INSURANCE` separation from lending rules, and explicit `data_coverage_flags` for missing forensic inputs |
| Ranking, Side-Queue & Caps | `src/quant/ranker.py`, `src/quant/sector_caps.py`, `src/quant/pipeline.py` | Hazen mid-rank percentiles (no upward `50.0` missing-value bias), `missing_pillar_penalty_score` fallback, `op_margin` in Non-BFSI Quality, BFSI sub-sector relative ranking, dedicated TTM + balance-sheet `side_queue_rank` for demergers, granular Financial Services feeder caps (`sector::value_chain_theme`), automatic `ExchangeFilingsClient` wiring for `hybrid`/`nse`, `FY28_Q2` config hash freeze enforcement, DuckDB `quant_metrics` persistence (with `ndu_encumbrance_flag`), and CSV exports (including `quant_demerger_queue.csv`) |
| Graveyard Validation Gate | `config/graveyard_tickers.json`, `tests/test_graveyard_set.py`, `tests/fixtures/raw_filings/` | Regression gate verifying 18/18 historical blowups (zero hindsight auditor flags on `DHFL`, `BCG`, `RELCAPITAL`, `CGPOWER`), 0/6 real compounder false positives (`ASTRAL`, `COFORGE`, `DIVISLAB`, `AUBANK`, `CHOLAFIN`, `SBILIFE`), 2 cyclical peak traps, Ind-AS XBRL/dual-basis Screener/NDU regression tests, and end-to-end raw-filing parser ingestion |

## Phase 3: Document Extraction & Anonymization

Builds blinded, period-stamped `25k–50k` token Markdown dossiers and read-only Verified Fact JSON sheets for shortlisted (and surviving demerger-queue) stocks, persisted to DuckDB for Stage 3 local LLM evaluation.

### Components

| Component | Module | Summary |
| --- | --- | --- |
| Document Fetcher | `src/ingestion/doc_fetcher.py` | Fetches annual reports, up to 4 concall transcripts, investor presentations, and credit rating rationales across `tapetide`, `nse` (`annual-reports` + `corporate-announcements`), `hybrid`, and `local` sources; tags thin-disclosure companies as `QUANT_ONLY_WATCH` |
| Document Extractor | `src/qualitative/doc_extractor.py` | Strips CSR/BRSR/AGM/statutory boilerplate, prioritizes CARO/KAM, RPTs, Contingent Liabilities, and recent concall Q&A over prepared remarks, enforces `25k–50k` token budgets, prepends `[DOC: ... \| SECTION: ...]` period stamps, and supports optional `PyMuPDF` / `Docling` PDF extraction (`uv sync --extra qualitative`) |
| Entity Anonymizer | `src/qualitative/anonymizer.py` | Assigns deterministic SHA-256 rank-decoupled `COMPANY_XX` IDs, blinds company names, tickers (word-boundary safe), promoters, brands, subsidiaries (full + stripped core names), ISINs, CINs, emails, and URLs while preserving `[DOC: ...]` headers, and audits blinded output for leakage |
| Verified Fact Sheet | `src/qualitative/fact_sheet.py` | Generates read-only Verified Fact JSON covering valuation/dilution, accounting & forensic flags, pre-computed 7-year margin-cycle crowding (`margin_vs_7y_avg_bps`, `> 300 bps` flag) & 3Y `CFO/EBITDA`, quant scores, disclosure coverage, up to 10-year annual financials, TTM snapshot, and BFSI lender metrics |
| Dossier Pipeline | `src/qualitative/pipeline.py` | Loads persisted `company_fundamentals` from DuckDB, orchestrates extraction, separate fact/narrative anonymization, post-anonymization token ceiling enforcement, leakage auditing, DuckDB persistence (`entity_anonymization_maps`, `qualitative_dossiers`), and Markdown/JSON/CSV exports (`qualitative_dossier_manifest.csv`, `quant_only_watch.csv`) |

## Phase 4: Local LLM Engine & Swiss Pairwise Tournament

Evaluates blinded dossiers through a 4-pass KV-prefix-cached rubric (`50 -> 20`), verifies every citation programmatically, and runs an A/B-swapped Swiss pairwise tournament (`20 -> 10–12`) before de-anonymizing final results.

### Components

| Component | Module(s) | Summary |
| --- | --- | --- |
| Prompt Templates | `config/prompts/` | Structured prompts enforcing read-only Verified Fact JSON adherence and verbatim quotes across `pass1_moat_biz.txt`, `pass2_governance.txt`, `pass3_guidance_audit.txt`, `pass4_bear_case.txt`, and `pairwise_compare.txt` |
| Multi-Pass MLX Runner | `src/qualitative/llm_runner.py` | Pydantic schemas for Passes 1–4 + pairwise output, JSON extraction with schema-repair retries, `MLXLocalLLMBackend` with chunked KV prefix prefill and per-pass cache cloning (`mlx_lm.models.cache.make_prompt_cache`), offline `HeuristicDryRunBackend`, deterministic Pass 1 rubric scoring & kill-switch pruning, and `benchmark_mlx_kv_cache` |
| Quote Verifier | `src/qualitative/quote_verifier.py` | Deterministic exact, normalized-exact, and sliding-window fuzzy (`>= 0.90`) verification against the blinded dossier with `[DOC: ...]` header alignment; auto-discards unverified claims and bear risks |
| Swiss Tournament | `src/qualitative/tournament.py` | Non-rematch Swiss-system pairing with mandatory A/B & B/A order swapping (neutralizing position-inconsistent splits to `0.5/0.5` ties with bias telemetry) and Elo standings |
| Stage 3 Eval Pipeline | `src/qualitative/eval_pipeline.py` | Runs multi-pass evaluation, excludes `QUANT_ONLY_WATCH` from LLM penalties, runs tournament narrowing, de-anonymizes only post-ranking, persists `llm_evaluations` to DuckDB, and exports `llm_evaluations.csv`/`.json` |
| Blinded Separation Gate | `tests/test_llm_and_tournament.py` | Milestone gate running 5 historical Graveyard blowups vs. 5 Quality compounders blinded end-to-end, verifying clean ranking separation, 100% quote verification, and 0 entity leaks |

## Phase 5: Stage 4 Reporting, Hysteresis & Inter-Quarter Alerts

Generates manual 10-year review packages, enforces asymmetric entry/exit and Indian equity tax-gate rules, and monitors existing holdings for inter-quarter corporate red flags.

### Components

| Component | Module | Summary |
| --- | --- | --- |
| Kill-Switch Tear-Sheets & Near-Miss Audit | `src/reporting/tearsheet_gen.py` | Renders Markdown + standalone HTML Kill-Switch Tear-Sheets opening with Top 3 Bear-Case / Forensic Risks (verified quotes + active accounting flags) before Bull Thesis, a 10-year stress table highlighting `FY18–FY21` (`[STRESS]`), and a 1-page Near-Miss Audit (`#13–#20`, Top 5 Quant Rejects with one-line reasons, `QUANT_ONLY_WATCH`, and Demerger Side-Queue) |
| Hysteresis & Indian Tax-Gate | `src/portfolio/hysteresis.py` | Enforces Top `10–12` entry, `25%` sector cap, max `2` stocks per narrow value-chain theme, `2`-consecutive-quarter `< Rank #45` exit hysteresis, and Indian equity taxation (`20%` STCG `<= 12m` vs. `12.5%` LTCG `> 12m` above `₹1.25L/yr`), defaulting profitable months `9–12` holdings to `HOLD_TAX_GATE` unless overridden by a hard forensic/thesis break |
| Inter-Quarter Alerts | `src/portfolio/alerts.py` | Lightweight daily/weekly announcement monitor detecting `AUDITOR_RESIGNATION`, `PLEDGE_SPIKE` (including pledge-delta checks), `SEBI_ORDER`, `KMP_EXIT`, `DEMERGER_RESTRUCTURING`, and `PREFERENTIAL_ALLOTMENT`, with negation guards and idempotent DuckDB `portfolio_alerts` persistence |

## Current Verification & Live-Environment Checklist

### Verified Offline (Automated)

- **Test Suite:** `92/92` tests passing (`pytest -v`), covering Phase 1 universe builder, Phase 2 accounting guards, 18/18 graveyard forensic gate + raw-filing XBRL/Screener parsers + 350-stock scale dry run, Phase 3 10-ticker extraction/anonymization gate, Phase 4 quote verification + KV-cache reuse + A/B position-bias neutralization + 5-graveyard vs. 5-compounder blinded separation gate, Phase 5 Kill-Switch tear-sheets + hysteresis/tax-gate + 6-trigger alerts + full `--stage all` CLI dry run, and hardening regression tests (retries, URL encoding, standalone fallback, corrupt XML/zip isolation, XBRL 6M/9M & SHP sub-category guards, chat-template KV caching, mid-run LLM checkpointing, and idempotent hysteresis).
- **Code Quality:** `ruff check`, extended `ruff check --select E,F,I,W,B,UP,SIM,C4,PIE,RET,ERA,PERF,RUF`, and `ruff format --check` all pass across 48 Python files (zero comments, zero docstrings).
- **Live Data Persisted:** Phase 1 `FY27_Q3` universe snapshot persisted in `data/pipeline.duckdb` (`264` survivors, `87` exclusions).

### Pending Live-Environment Validation

1. Install optional PDF and MLX dependencies: `uv sync --group dev --extra qualitative`.
2. Run the local MLX KV-cache benchmark against a downloaded 6-bit/8-bit 70B MLX model (`--stage benchmark --llm-backend mlx`).
3. Provision `TAPETIDE_TOKEN` (and set `tapetide.mode` to `"mcp"` or `"rest"`) or supply live Screener.in / NSE XBRL exports, then validate live response shapes against real exchange filings.
4. Execute a full live quarterly run (`run_quarterly.py --stage all --quarter FY27_Q3 --source hybrid`) and review shortlist sizing, coverage flag rates, verified quote percentages, and Stage 4 tear-sheets.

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
| `stub` *(default)* | Reads offline JSON fixtures from `fixture_dir` (`screen_stocks.json`, `metadata/{TICKER}.json`, `prices/{TICKER}.json`, `financials/{TICKER}.json`, `shareholding/{TICKER}.json`, `pledge/{TICKER}.json`, `corp_actions/{TICKER}.json`, `lender_metrics/{TICKER}.json`), otherwise raises `TapetideSubscriptionRequiredError` (handled gracefully by `--source hybrid`) |
| `mcp` | Set `TAPETIDE_TOKEN` and switch `tapetide.mode` to `"mcp"` to use the live Streamable HTTP JSON-RPC client against `https://mcp.tapetide.com/mcp` |
| `rest` | Set `TAPETIDE_TOKEN` and switch `tapetide.mode` to `"rest"` to use the authenticated Bearer REST client against `https://api.tapetide.com` with local JSON caching |

## Setup & Usage

Install dependencies (core + dev tools, plus optional `pymupdf` and `mlx-lm` for PDF extraction and local MLX inference):

```bash
uv sync --group dev
uv sync --group dev --extra qualitative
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

Run Stage 3 Local LLM Rubric & Swiss Pairwise Tournament (use `--llm-backend mlx` after `uv sync --extra qualitative`, or `--llm-backend heuristic` for offline dry runs):

```bash
uv run python run_quarterly.py --stage llm --quarter FY27_Q3 --llm-backend mlx --export-dir data/processed/FY27_Q3
```

Benchmark local MLX KV prefix caching:

```bash
uv run python run_quarterly.py --stage benchmark --quarter FY27_Q3 --llm-backend mlx --benchmark-tokens 30000
```

Generate Stage 4 Kill-Switch Tear-Sheets, 10-Minute Near-Miss Audit, and Portfolio Hysteresis / Tax-Gate Review:

```bash
uv run python run_quarterly.py --stage report --quarter FY27_Q3 --positions-file data/positions.csv --report-dir data/processed/FY27_Q3/stage4_reports
```

Run Inter-Quarter Portfolio Corporate Announcement Alerts (daily/weekly cron):

```bash
uv run python run_quarterly.py --stage alerts --quarter FY27_Q3 --source hybrid --portfolio-file data/portfolio.txt --alert-days 30
```

Run all stages end-to-end:

```bash
uv run python run_quarterly.py --stage all --quarter FY27_Q3 --source hybrid
```

### CLI Options

| Flag | Description |
| --- | --- |
| `--stage {universe,quant,dossiers,llm,report,alerts,benchmark,all}` | Pipeline stage to execute (default: `universe`) |
| `--quarter ID` | Required quarter identifier (e.g., `FY27_Q3`) |
| `--source {hybrid,nse,tapetide,local}` | Data source for pipeline execution (default: `hybrid`) |
| `--as-of YYYY-MM-DD` | Effective date for liquidity lookback, IPO age, corporate-action lookback, and STCG/LTCG tax-gate |
| `--local-dir PATH` | Directory containing local CSV/XLSX universe files, `asm.csv`/`gsm.csv`, Screener exports, XBRL XMLs, announcements, quant fixtures, or company documents |
| `--portfolio-file PATH` | Optional CSV or newline-separated ticker file of existing holdings to force-include |
| `--positions-file PATH` | Optional CSV/JSON file of portfolio positions (entry date, cost basis, current value) for hysteresis and STCG/LTCG tax-gate |
| `--export-dir PATH` | Write CSV/Markdown/JSON exports across all stages |
| `--report-dir PATH` | Output directory for Stage 4 Kill-Switch Tear-Sheets (Markdown + HTML) and Near-Miss Audit |
| `--show-ipo-watchlist` | Display top 20 recent-IPO watchlist entries |
| `--diff-from QUARTER_ID` | Print added, removed, and rank movers compared to a stored quarter |
| `--config PATH` | Path to settings YAML file (default: `config/settings.yaml`) |
| `--db PATH` | Override DuckDB path from `settings.yaml` |
| `--refresh` | Bypass cached API/CSV files and re-fetch from NSE |
| `--target-pool N` | Override target shortlist pool size for Phase 2 quant screening |
| `--tickers LIST` | Optional comma-separated ticker filter for dossiers, llm, or alerts stages |
| `--no-anonymize` | Disable entity anonymization when building Phase 3 qualitative dossiers |
| `--llm-backend {mlx,heuristic}` | Override local LLM backend (`mlx` for Apple Silicon `mlx-lm`, `heuristic` for offline dry runs) |
| `--mlx-model MODEL_ID` | Override MLX model ID from `settings.yaml` |
| `--resume` | Resume Stage 3 LLM evaluation from persisted DuckDB rows for the quarter |
| `--alert-days N` | Lookback window in days for inter-quarter corporate announcement alerts |
| `--benchmark-tokens N` | Synthetic dossier token count for `--stage benchmark` (default: `30000`) |

## Verification

```bash
uv run ruff check src tests run_quarterly.py
uv run ruff format --check src tests run_quarterly.py
uv run pytest -v
```

## Related Documents

- [biases_and_pitfalls.txt](biases_and_pitfalls.txt) — Screening bias and operational pitfall checklist.
