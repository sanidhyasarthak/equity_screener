# Phase 2 Status — Quantitative Engine

## 1. Summary & Verification Snapshot

**Overall Status:** **Code Complete — Live-Environment Validation Pending**

All Phase 2 code modules, ingestion adapters (`TapetideRESTClient`, `ExchangeFilingsClient`, `screener_adapter`), section-aware field matching (eliminating Screener/Tapetide label collisions), dual-basis Screener merging, hardened multi-context/Ind-AS/decimals-aware/segment-filtered XBRL parsers, basis-isolated NSE XBRL multi-filing fetching with session warming & throttling, automated auditor & NDU flag propagation (through DuckDB & CLI), period-aligned subsidiary divergence (`>= 15%`), strict diluted EPS, fallback jump-anomaly guards, dedicated demerger TTM side-queue, sub-sector BFSI PCR segmentation & sub-sector relative ranking, Insurer separation, missing forensic data-coverage flags, Hazen mid-rank percentiles with missing-pillar penalty, granular Financial Services feeder caps, `FY28_Q2` config hash freeze enforcement, zero-hindsight graveyard fixtures, raw-filing parser gate, and a 350-stock synthetic dry-run test are implemented.

| Check | Status | Notes |
| --- | --- | --- |
| Lint (`ruff check src tests run_quarterly.py`) | Passed | `All checks passed!` |
| Extended lint (`ruff check --select E,F,I,W,B,UP,SIM,C4,PIE,RET,ERA,PERF,RUF src tests run_quarterly.py`) | Passed | `All checks passed!` |
| Format (`ruff format --check src tests run_quarterly.py`) | Passed | All 24 Python files formatted |
| Type check (`mypy --ignore-missing-imports src run_quarterly.py tests`) | Passed | `Success: no issues found in 24 source files` |
| Comment & docstring audit | Passed | 0 comments, 0 docstrings across all 24 Python files; 0 config comments |
| Offline Phase 2 pytest suites | Passed (31/31 executed) | Executed `test_accounting_guards.py` (14), `test_graveyard_set.py` (3), and `test_quant_pipeline.py` (14 pure-Python/Pydantic/YAML tests including 350-stock dry run, BFSI sub-sector ranking, and NSE dual-basis XBRL loading) plus mocked `ExchangeFilingsClient` basis-isolation & multi-filing cache check with stubs for absent binary deps (`duckdb`, `httpx`, `openpyxl`, `rich`) |
| Full `uv sync --group dev && uv run pytest -v` | Pending networked env | `files.pythonhosted.org` is unreachable in this sandbox; run in a networked env to verify `duckdb`, `httpx`, `openpyxl`, and `rich` integration tests (`test_quant_pipeline_duckdb_persistence_and_cli_local`, `test_tapetide_client.py`, `test_universe_builder.py`) |

## 2. Component Overview

| Section | Module(s) | Status | Remaining Live-Environment Work |
| --- | --- | --- | --- |
| A. Data Ingestion & Parsers | `src/ingestion/fundamentals.py`, `src/ingestion/corp_actions.py`, `src/ingestion/tapetide_client.py`, `src/ingestion/exchange_filings.py`, `src/ingestion/screener_adapter.py` | Code Complete | Enable paid Tapetide token / validate live MCP, REST, NSE XBRL, and Screener.in payloads |
| B. Accounting Guards | `src/quant/accounting_guards.py` | Complete | Validate anomaly thresholds on live quarterly snapshots |
| C. Forensic Disqualifiers | `src/quant/disqualifiers.py` | Complete | Review live data-coverage flag rates once feeds are active |
| D. Ranking, Caps & Freeze | `src/quant/ranker.py`, `src/quant/sector_caps.py`, `src/quant/pipeline.py`, `src/db.py`, `run_quarterly.py`, `config/settings.yaml` | Code Complete | Run full live-feed ~350-stock quarterly snapshot in DuckDB |
| E. Graveyard Validation Gate | `config/graveyard_tickers.json`, `tests/fixtures/graveyard_financials.json`, `tests/fixtures/raw_filings/`, `tests/test_graveyard_set.py` | Code Complete | Cross-check historical numbers against official downloaded BSE/NSE filings |

## 3. Detailed Breakdown

### A. Data Ingestion & Parsers

**Modules:** `src/ingestion/fundamentals.py`, `src/ingestion/corp_actions.py`, `src/ingestion/tapetide_client.py`, `src/ingestion/exchange_filings.py`, `src/ingestion/screener_adapter.py`

#### Implemented

- Complete `TapetideRESTClient` implementation with Bearer auth, throttling, HTTP error mapping, and local JSON caching across all 9 protocol methods (alongside `StubTapetideClient` and `TapetideMCPClient`).
- Hardened `ExchangeFilingsClient` fetcher with NSE homepage session warming, `Referer` header, throttling, 401/403 single re-warm retry, annual-over-quarterly filing selection, strict Consolidated/Standalone basis isolation (no cross-basis fallback), and multi-filing `fetch_financial_xbrl_files` caching (`{symbol}_{basis}.xml` + `{symbol}_{basis}_{idx}.xml`), plus `force_refresh` threaded across `run_quarterly.py`, `pipeline.py`, `fundamentals.py`, and `corp_actions.py`.
- Section-scoped `screener_adapter` (`_SECTION_LINE_MAPS`, trailing `+/-` normalization, ratio-row rejection, exact-then-word-boundary matching eliminating `Cash from Operating Activity -> cash`, `Fixed Assets Purchased -> gross_block`, and `Debtor Days -> debt` collisions), `basis_hint` detection from filenames, and dual-basis merging (`_merge_screener_companies`) keeping quarters/TTM strictly Consolidated when Consolidated data exists.
- Hardened `parse_tapetide_financials` / `_match_field` with exact-then-word-boundary matching, `equity share capital` mapping, and ratio-row filtering; Tapetide enrichment populates `cmp`, `basic_shares`, `basic_mcap_cr`, `pending_convertible_shares`, `max_abs_daily_return_pct`, `ttm_period`, and `quarterly_periods`.
- `parse_tapetide_shareholding_and_pledge` extraction of `basic_shares`, `pending_dilution_shares`, and `promoter_pledged_shares`.
- Hardened `parse_shareholding_xbrl_xml` with `<xbrli:context>` dimension-member classification, total-context warrant/convertible precedence, and decimal-fraction percentage normalization.
- Hardened `parse_financial_xbrl_periods` with `<xbrli:context>` duration/instant matching, `is_segmented` sub-context filtering, Ind-AS component rollups (`BorrowingsNoncurrent + BorrowingsCurrent`, `EquityShareCapital + OtherEquity`, `PBT + FinanceCosts + Depreciation`, `TradeReceivablesCurrent + Noncurrent`, continuing-operations PAT/EPS aliases), `decimals`-aware INR scaling (overriding `LevelOfRoundingUsedInFinancialStatements` when `unitRef` is `iso4217:INR` with `decimals`), deduplicated period merging (`_merge_period_lists`), Consolidated-only quarter/TTM protection, and `parse_auditor_flags_from_xbrl`.
- Automated `parse_auditor_flags_from_announcements` detecting auditor resignation / Section 143(12), qualified/adverse/modified opinions (ignoring `"unmodified"`/`"unqualified"`), going-concern uncertainty (ignoring `"no material uncertainty"`), and NDU encumbrance flags (`has_ndu_encumbrance`) wired through `CompanyFundamentals`.
- Automatic dual-basis XBRL fetching (Consolidated + Standalone) in `load_fundamentals_for_universe` when `exchange_client` is active (including `source="nse"` and Standalone top-up for `SUBSIDIARY_DIVERGENCE`).

#### Remaining (External / Live Environment)

- Provision `TAPETIDE_TOKEN` and switch `tapetide.mode` from `"stub"` to `"mcp"` or `"rest"`, then verify live response shapes against real Tapetide endpoints.
- Validate `ExchangeFilingsClient` and both XBRL parsers against live downloaded BSE/NSE filings (checking exchange rate limits/Akamai behavior and real taxonomy edge cases).

### B. Accounting Edge-Case Guards

**Module:** `src/quant/accounting_guards.py`

#### Implemented

- Consolidated vs. standalone fallback without mixing bases across periods.
- Period-aligned subsidiary divergence (`>= 15%`) matching identical `period_end` (or `period_label`), emitting `PERIOD_MISMATCH_SUBSIDIARY_CHECK` when both series exist with no overlapping period.
- Strict diluted EPS normalization from `pat / diluted_shares` or dilution-adjusted `basic_eps` when explicit diluted EPS is absent.
- `ttm_period` resolution and normalization via `synthesize_ttm_period`.
- Fallback anomaly guards: `SHARE_COUNT_JUMP_ANOMALY` (`> 5%` YoY, also triggering `GOVERNANCE_DILUTION_CHECK`) and `PRICE_JUMP_ANOMALY` (`> 20%` single-day move).
- `ndu_encumbrance_flag` and `NDU_ENCUMBRANCE_CHECK` flag propagated from exchange announcements.
- Fully Diluted Market Cap, `CWIP_INFLECTION_EXEMPT` (`>= 0.20`), and `DEMERGER_QUEUE`.

### C. Hard Forensic Disqualifiers

**Module:** `src/quant/disqualifiers.py`

#### Implemented

- Non-BFSI checks (pledge `> 15%` exempting zero-promoter firms, auditor flags, negative net worth, `2+` consecutive negative CFO years, negative 3-year cumulative `CFO / EBITDA`, receivable days expansion `> 25%` YoY).
- BFSI sub-sector PCR segmentation (`classify_bfsi_subsector` separating `BANK`, `NBFC_HFC`, and `INSURANCE`) via `compute_bfsi_peer_median_pcr_by_subsector`.
- `INSURANCE` separation applying auditor, promoter-pledge, and negative net-worth checks without lending GNPA/NNPA/PCR/credit-cost rules.
- Explicit `data_coverage_flags` on `DisqualifierResult` surfacing missing promoter holding, pledge, financial periods, equity, CFO, EBITDA/CFO pairs, receivables, lender metrics, NPA, PCR, or credit-cost inputs.

### D. Composite Ranking, Sector Feeder Caps, Persistence & Parameter Freeze

**Modules:** `src/quant/ranker.py`, `src/quant/sector_caps.py`, `src/quant/pipeline.py`, `src/db.py`, `run_quarterly.py`, `config/settings.yaml`

#### Implemented

- Hazen mid-rank empirical percentiles returning `None` for missing values (eliminating upward `50.0` bias) and `missing_pillar_penalty_score` (`25.0`) when an entire pillar is missing.
- `op_margin` wired into the Non-BFSI Quality pillar alongside `roce` and `roe`.
- BFSI sub-sector relative ranking (`Financial Services::BANK`, `::NBFC_HFC`, `::INSURANCE`) so banks and NBFCs/insurers compare against peer sub-sectors (with `< 3` peer fallback to universe percentiles).
- `INSURANCE` scoring path using `fin_latest` (`roe`, `pe_inv`, `pb_inv`, `pat_growth`).
- Dedicated `_score_demerger_side_queue` scoring surviving demerger candidates strictly on post-restatement TTM run-rates and balance-sheet health (`side_queue_rank`), isolated from main `quant_rank` and routed to `DEMERGER_SIDE_QUEUE` (exported in `quant_demerger_queue.csv` and rendered in CLI output).
- Granular Financial Services feeder cap buckets (`sector::value_chain_theme`) preventing Banks, NBFCs/HFCs, Insurers, and Capital Markets from collapsing into one cap bucket.
- `ndu_encumbrance_flag` persisted in DuckDB (`ALTER TABLE` migration + `save_quant_result`/`load_quant_metrics`) and summarized in `pipeline.py` and `run_quarterly.py`.
- `run_quant_screen` source validation, automatic `ExchangeFilingsClient` creation/cleanup for `hybrid` and `nse` sources, and `force_refresh` propagation from `--refresh`.
- Deterministic SHA-256 `compute_quant_config_hash` and `compare_quarter_ids` persisted into `pipeline_runs` (`config_hash`, `frozen_until_quarter`) with `ALTER TABLE` migrations and `QUANT_FREEZE_VIOLATION` warnings before `FY28_Q2`.
- Synthetic 350-stock quarterly dry-run test (`test_350_stock_dry_run_scale_and_caps`) verifying `40–60` shortlist sizing, sector caps, and demerger isolation.

#### Remaining (External / Live Environment)

- Run `run_quarterly.py --stage all` against a live ~350-stock quarterly snapshot in DuckDB and audit shortlist sizing, coverage flag rates, and sector mix.

### E. Milestone Gate: Graveyard Validation Set

**Files:** `config/graveyard_tickers.json`, `tests/fixtures/graveyard_financials.json`, `tests/fixtures/raw_filings/`, `tests/test_graveyard_set.py`

#### Implemented

- All 18 historical NSE blowups pass forensic disqualification with hindsight `auditor_flags` removed on `DHFL`, `BCG`, `RELCAPITAL`, and `CGPOWER` (caught strictly on pre-collapse ratios/pledges/cashflows/receivables).
- Synthetic `CTRL_*` controls replaced by 6 real NSE compounder profiles (`ASTRAL`, zero-promoter `COFORGE`, CWIP-exempt `DIVISLAB`, `AUBANK`, `CHOLAFIN`, and insurer `SBILIFE`) with 0% false positives.
- Added 2 cyclical peak traps (`PEAK_STEEL_TRAP` disqualified; `PEAK_CHEM_TRAP` ranked below top compounders).
- Strengthened `test_graveyard_raw_filing_parser_gate` verifying exact parsed `ASTRAL` and `DIVISLAB` `cfo`/`capex`/`cash`/`gross_block`/`debt`/`receivable_days` and empty `data_coverage_flags`, plus added `test_ind_as_xbrl_rollups_segment_filter_and_screener_dual_basis` validating Ind-AS rollups, `decimals` scaling, segment filtering, dual-basis Screener merge, and NDU propagation.

#### Remaining (External / Live Environment)

- Audit the numeric entries in `tests/fixtures/graveyard_financials.json` directly against official archived BSE/NSE annual report filings.

## 4. Completion Checklist

1. [x] **Implement remaining Phase 2 ingestion adapters:** `TapetideRESTClient`, `ExchangeFilingsClient` (with session warming, throttling, basis isolation, and multi-filing XBRL fetch), and section-aware dual-basis `screener_adapter` (CSV/XLSX), plus Tapetide `cmp`/`basic_shares`/`basic_mcap_cr`/`pending_convertible_shares`/TTM/quarterly enrichment.
2. [x] **Harden XBRL parsers & automate auditor/NDU flags:** Multi-context/Ind-AS/decimals-aware/segment-filtered financial XBRL, deduplicated period merging, Consolidated-only quarter/TTM protection, context-filtered shareholding XBRL with decimal-fraction normalization, XBRL/announcement auditor & NDU flag propagation through DuckDB and CLI, and strict diluted EPS mapping.
3. [x] **Refine accounting guards & demerger side-queue:** Period-aligned subsidiary divergence (`>= 15%`), `NDU_ENCUMBRANCE_CHECK`, `SHARE_COUNT_JUMP_ANOMALY`/`PRICE_JUMP_ANOMALY` fallbacks, strict diluted EPS normalization, and dedicated TTM + balance-sheet-health demerger side-queue (Non-BFSI + BFSI).
4. [x] **Harden disqualifiers, ranking, caps & freeze enforcement:** Sub-sector BFSI PCR floors and relative ranking, Insurer separation, missing forensic `data_coverage_flags`, Hazen percentiles without `50.0` missing-value bias, `op_margin` in Quality, granular Financial Services feeder caps, automatic `ExchangeFilingsClient` wiring for `hybrid`/`nse`, `force_refresh` threading, and `FY28_Q2` config hash freeze persistence/warnings.
5. [x] **Upgrade graveyard gate & 350-stock dry-run test:** Zero-hindsight flags on `DHFL`/`BCG`/`RELCAPITAL`/`CGPOWER`, 6 real NSE compounder profiles, 2 cyclical peak traps, exact raw-filing parser assertions, Ind-AS/dual-basis/NDU regression test, and 350-stock scale test passing offline (31/31 executed tests + mocked `ExchangeFilingsClient` check).
6. [ ] **Run full networked test suite:** Execute `uv sync --group dev && uv run pytest -v` in a networked environment to verify `duckdb`, `httpx`, `openpyxl`, and `rich` integration tests alongside the 31 offline-verified Phase 2 tests.
7. [ ] **Validate live feeds & official filings:** Activate `TAPETIDE_TOKEN` (MCP/REST), test `ExchangeFilingsClient` and XBRL parsers against live downloaded BSE/NSE filings, and cross-check graveyard fixture figures against archived official annual reports.
8. [ ] **Execute live-data ~350-stock dry run:** Run `run_quarterly.py --stage all` against real quarterly data and confirm `40–60` shortlist sizing, coverage flag rates, sector distribution, and DuckDB/CSV outputs.
