# Phase 2 Status — Quantitative Engine

## 1. Summary & Verification Snapshot

**Overall Status:** **In Progress**

Core quant engine, accounting guards, forensic disqualifiers, composite ranker, sector feeder caps, DuckDB persistence, and the synthetic graveyard regression suite are implemented. Live data wiring, real-filing parser validation, the demerger TTM side-queue, edge-case refinements, audited pre-collapse graveyard fixtures, and a full live dry run remain.

| Check | Status | Notes |
| --- | --- | --- |
| Lint (`ruff check src tests run_quarterly.py`) | Passed | `All checks passed!` |
| Extended lint (`ruff check --select E,F,I,W,B,UP,SIM,C4,PIE,RET,ERA,PERF,RUF src tests run_quarterly.py`) | Passed | `All checks passed!` |
| Format (`ruff format --check src tests run_quarterly.py`) | Passed | All 22 Python files formatted |
| Type check (`mypy --ignore-missing-imports src run_quarterly.py tests`) | Passed | `Success: no issues found in 22 source files` |
| Phase 2 test suite (16 tests across 3 files) | Not executed offline | `uv sync --group dev` failed due to DNS resolution failure reaching `files.pythonhosted.org` (`mdurl==0.1.2`); run `uv sync --group dev && uv run pytest -v tests/test_accounting_guards.py tests/test_quant_pipeline.py tests/test_graveyard_set.py` in a networked environment |

Phase 2 test files:

- `tests/test_accounting_guards.py` — 8 tests
- `tests/test_quant_pipeline.py` — 7 tests
- `tests/test_graveyard_set.py` — 1 test covering 18 graveyard tickers and 5 synthetic control companies

## 2. Component Overview

| Section | Module(s) | Status | Key Remaining Work |
| --- | --- | --- | --- |
| A. Data Ingestion & Parsers | `src/ingestion/fundamentals.py`, `src/ingestion/corp_actions.py`, `src/ingestion/tapetide_client.py` | In Progress | Live primary source, Tapetide market/share enrichment, BSE/NSE fetchers, real XBRL hardening, TTM/strict diluted EPS, automated auditor flags |
| B. Accounting Guards | `src/quant/accounting_guards.py` | In Progress | Match `period_end` dates for divergence, separate demerger TTM side-queue, optional anomaly fallback |
| C. Forensic Disqualifiers | `src/quant/disqualifiers.py` | In Progress | Sub-sector BFSI PCR floors, insurer separation, missing-data coverage flags, automated auditor/pledge inputs |
| D. Ranking, Caps & Freeze | `src/quant/ranker.py`, `src/quant/sector_caps.py`, `src/quant/pipeline.py`, `src/db.py`, `run_quarterly.py`, `config/settings.yaml` | In Progress | Enforce `FY28_Q2` config hash freeze, verify sector granularity and cross-track rank merging, fix `50.0` imputation and unused `op_margin`, run ~350-stock live dry run |
| E. Graveyard Validation Gate | `config/graveyard_tickers.json`, `tests/fixtures/graveyard_financials.json`, `tests/test_graveyard_set.py` | In Progress | Replace reconstructed fixtures with audited 1–2 year pre-collapse filings, replace synthetic controls with real compounders plus cyclical peak traps, parse representative filings through ingestion parsers |

## 3. Detailed Breakdown

### A. Data Ingestion & Parsers

**Modules:** `src/ingestion/fundamentals.py`, `src/ingestion/corp_actions.py`, `src/ingestion/tapetide_client.py`

#### Implemented

- Pydantic schemas: `AnnualFinancialPeriod`, `LenderPeriodMetrics`, `AuditorFlags`, `CompanyFundamentals`, `CorporateActionEvent`, `ShareholdingDilutionInfo`, and `CorporateActionsSummary`.
- Tapetide Phase 2 client interface (`get_financials`, `get_shareholding`, `get_promoter_pledge`, `get_corporate_actions`, `get_lender_metrics`) across `StubTapetideClient` (offline JSON fixtures), `TapetideMCPClient` (JSON-RPC), and `TapetideRESTClient` (placeholder stub).
- Tapetide payload parsers: `parse_tapetide_financials`, `parse_tapetide_lender_metrics`, and `parse_tapetide_shareholding_and_pledge`.
- Local file loaders: `load_fundamentals_from_local` (`fundamentals.json`, `fundamentals/*.json`, `xbrl/*.xml`) and `load_corp_actions_for_universe` (`corp_actions/*.json`, `shareholding_xbrl/*.xml`).
- Initial XML parsers: `parse_financial_xbrl_xml` and `parse_shareholding_xbrl_xml` (extracting basic shares, warrants, CCDs/OCDs/convertibles, ESOPs, promoter holding %, and pledge %).
- Corporate action classifier (`classify_corporate_action`) and 36-month lookback parser (`parse_corporate_actions_events`) tagging demergers/schemes of arrangement/amalgamations and equity raises (QIPs, preferential allotments, warrants, rights issues, CCDs/OCDs/FCCBs).

#### Remaining

- **Activate and validate live primary fundamental source:** `tapetide.mode` is currently `"stub"` in `config/settings.yaml`, and `TapetideRESTClient` is unimplemented. Wire and verify live Tapetide MCP/REST payloads or add a Screener.in export (CSV/XLSX) / commercial API (CMOTS / Accord / Capitaline) adapter.
- **Fix missing market-price, share-count, and dilution enrichment on the Tapetide path:** In `load_fundamentals_for_universe` (`src/ingestion/fundamentals.py`), `CompanyFundamentals` constructed from Tapetide does not populate `cmp`, `basic_mcap_cr`, `basic_shares`, or `pending_convertible_shares`, and `parse_tapetide_shareholding_and_pledge` only extracts promoter holding % and pledge %. Without these fields, `fully_diluted_mcap` resolves to `None` on live Tapetide runs, breaking valuation ratios (P/E, EV/EBITDA, P/B).
- **Build live BSE/NSE fetchers for Phase 2 inputs:** Automate fetching and caching of BSE/NSE quarterly financial XBRL XMLs, Shareholding Pattern XBRL XMLs, and 36-month NSE/BSE corporate actions (currently only read from `--local-dir` or Tapetide).
- **Harden XBRL parsers against real BSE/NSE filings:**
  - `parse_financial_xbrl_xml` currently parses one period per file without inspecting XBRL `contextRef` (quarterly vs. annual, current vs. prior period, consolidated vs. standalone) or `unitRef`/scale multipliers (Rupees vs. Lakhs vs. Crores).
  - `parse_shareholding_xbrl_xml` does not yet filter warrant/convertible tags by `contextRef` and has only been tested on synthetic XML; validate it against real downloaded BSE/NSE `in-bse-shp` XBRL filings.
- **Ingest quarterly results and post-restatement TTM figures:** `parse_tapetide_financials` currently skips `TTM` columns and only loads annual periods; add quarterly/TTM parsing for post-restatement run-rates.
- **Ensure strict Diluted EPS extraction:** `parse_tapetide_financials` maps generic `"eps"` / `"eps in rs"` into `diluted_eps` when an explicit diluted EPS row is absent; verify or compute diluted EPS strictly from diluted share counts.
- **Automate `auditor_flags` ingestion:** Neither `src/ingestion/fundamentals.py` nor `src/ingestion/corp_actions.py` populates `AuditorFlags` (`qualified_opinion`, `auditor_resigned`, `going_concern_doubt`) from any live source or exchange announcement/XBRL feed; currently only populated from local JSON fixtures.

### B. Accounting Edge-Case Guards

**Module:** `src/quant/accounting_guards.py`

#### Implemented

- Programmatic Consolidated vs. Standalone fallback (`CONSOLIDATED` if subsidiaries exist and `Consol_Rev > 0`, else `STANDALONE`) without mixing bases across periods.
- `SUBSIDIARY_DIVERGENCE` flag (stored in `quant_metrics`) when consolidated vs. standalone debt or cash diverges by `> 15%`.
- Fully Diluted Shares and Fully Diluted Market Cap `(Basic Shares + Pending Convertible Shares) * CMP / 1e7` (with `basic_mcap_cr` fallback) and `GOVERNANCE_DILUTION_CHECK` flag when pending dilution `>= 5%` or `>= 2` equity raises in 3 years.
- Capex inflection ratio `CWIP / Gross Block` and `CWIP_INFLECTION_EXEMPT` when `>= 0.20`.
- `DEMERGER_QUEUE` flag passthrough.

#### Remaining

- **Align reporting periods before computing subsidiary divergence:** `evaluate_accounting_guards` currently compares `latest_consol` vs. `latest_stand` without verifying matching `period_end` dates (could compare mismatched fiscal years if one series lags).
- **Complete the Demerger & Restructuring side-queue:** `is_demerger_queue` tickers still stay inside the main annual ranking pool, still incur trailing annual ROCE scoring, and substitute annual `op_margin`/`roe` instead of being routed to a dedicated side-queue screened strictly on post-restatement TTM run-rates and balance-sheet health (and BFSI demergers leave growth as `None`).
- **Optional fallback anomaly check for unadjusted demergers/dilution:** Add share-count jump (`> 5%` YoY) / unadjusted price-jump detection as a secondary guard if corporate-action feeds miss a restructuring or allotment.

### C. Hard Forensic Disqualifiers

**Module:** `src/quant/disqualifiers.py`

#### Implemented

- **Non-BFSI:** Promoter pledge `> 15%` (exempting zero-promoter professionally managed firms), auditor qualification/resignation/going-concern doubt, negative net worth, `2+` consecutive negative CFO years, negative 3-year cumulative `CFO / EBITDA` (bypassed for demergers with `< 3` periods), and receivable days expansion `> 25%` YoY (when `>= 45` days).
- **BFSI:** Auditor qualification/resignation/going-concern doubt, promoter pledge `> 15%`, rising GNPA/NNPA trend (3-period streak or sharp single-period jump), PCR below peer floor (peer median minus 5% or 50% absolute floor), and credit-cost spike `> 100 bps`.

#### Remaining

- **Segment BFSI peer PCR floors by sub-sector:** `compute_bfsi_peer_median_pcr` computes one median across all BFSI firms together instead of peer sub-groups (Banks vs. NBFCs/HFCs), and Insurers are not separated from lending asset-quality rules.
- **Surface missing forensic data coverage:** Missing CFO, receivables, pledge, auditor, or lender fields silently pass disqualifier checks instead of emitting explicit data-coverage warnings/flags.
- **Connect automated auditor and pledge/NDU inputs:** Wire live auditor qualification/resignation feeds so `AUDITOR_QUALIFICATION_OR_RESIGNATION` triggers automatically outside manual fixtures.

### D. Composite Ranking, Sector Feeder Caps, Persistence & Parameter Freeze

**Modules:** `src/quant/ranker.py`, `src/quant/sector_caps.py`, `src/quant/pipeline.py`, `src/db.py`, `run_quarterly.py`, `config/settings.yaml`

#### Implemented

- Dual-track Non-BFSI and BFSI scoring using a 50/50 blend of universe percentile and sector-relative percentile across Quality (`30%`), Growth (`25%`), Valuation (`25%`, using Fully Diluted Market Cap), and Reinvestment (`20%`).
- CWIP ROCE exemption flooring ROCE percentile at `50.0` when `CWIP / Gross Block >= 0.20`.
- Sector feeder cap (`sector_feeder_cap: 7`), `40–60` stock shortlist target (default `50`), and forced portfolio carryover (`PORTFOLIO_CARRYOVER` / `PORTFOLIO_CARRYOVER_DISQUALIFIED_ALERT`).
- DuckDB `quant_metrics` and `pipeline_runs` persistence plus CSV exports (`quant_shortlist.csv`, `quant_all_metrics.csv`, `quant_disqualified.csv`) and CLI `--stage quant` / `--target-pool` support.
- Freeze target `quant.frozen_until_quarter: "FY28_Q2"` declared in `config/settings.yaml`.

#### Remaining

- **Audit and enforce the 4-quarter weight/threshold freeze:** Persist `frozen_until_quarter` and a deterministic config hash of `settings.quant` into `pipeline_runs`, and warn if parameters change before `FY28_Q2`.
- **Verify sector granularity and cross-track capping on live data:** Confirm that `sector` maps to granular NSE Basic Industry/Sector so `sector_feeder_cap = 7` does not artificially compress all BFSI sub-industries into a single bucket, and review how Non-BFSI and BFSI percentile scores merge into the unified `quant_rank`.
- **Handle missing metric imputation and unused `op_margin`:** `_percentile_ranks` currently assigns `50.0` to missing values (risking upward bias for sparse records), and `op_margin` is ranked in `_score_track` for Non-BFSI without feeding `_pillar_scores`.
- **Execute end-to-end live dry run:** Run `run_quarterly.py --stage quant` against a full real ~350-stock quarterly snapshot (currently only tested on a 2-stock synthetic local run and the 18+5 graveyard/control fixture run; no local `data/pipeline.duckdb` run exists yet) and verify `40–60` shortlist sizing, flag rates, and sector distribution.

### E. Milestone Gate: Graveyard Validation Set

**Files:** `config/graveyard_tickers.json`, `tests/fixtures/graveyard_financials.json`, `tests/test_graveyard_set.py`

#### Implemented

- 18 historical NSE blowups cataloged in `config/graveyard_tickers.json` (`DHFL`, `YESBANK`, `PCJEWELLER`, `VAKRANGEE`, `KWALITY`, `MANPASAND`, `COX&KINGS`, `JETAIRWAYS`, `RCOM`, `VIDEOIND`, `SINTEX`, `RELCAPITAL`, `HDIL`, `BCG`, `CGPOWER`, `SITI`, `MCLEODRUSS`, `GENSOL`).
- Structured fixtures in `tests/fixtures/graveyard_financials.json` (18 graveyard + 5 synthetic control companies) and automated gate test `tests/test_graveyard_set.py` checking 100% blowup disqualification, 0% control false positives, and accounting guard flags (`SUBSIDIARY_DIVERGENCE`, `GOVERNANCE_DILUTION_CHECK`, `DEMERGER_QUEUE`, `CWIP_INFLECTION_EXEMPT`).

#### Remaining

- **Back graveyard fixtures with audited pre-collapse filings (1–2 years prior to blowup):** Current `tests/fixtures/graveyard_financials.json` uses hand-reconstructed JSON rather than verified historical pre-collapse filings and includes hindsight-coded `auditor_flags` on cases like `DHFL` (FY18) and `BCG` (FY22). Verify each ticker's numbers strictly as-reported 1–2 years pre-collapse.
- **Replace synthetic controls with real historical NSE compounders and add cyclical peak traps:** Current controls are synthetic (`CTRL_*`), and cyclical peak traps are not yet explicitly tested.
- **Run graveyard inputs through Phase 2 ingestion parsers:** Extend the gate so at least a representative subset of graveyard/control filings are parsed from raw XBRL/shareholding XML and corporate-action payloads rather than pre-built `CompanyFundamentals` JSON.

## 4. Prioritized Completion Checklist

1. [ ] **Verify existing Phase 2 test suite:** Run `uv sync --group dev && uv run pytest -v tests/test_accounting_guards.py tests/test_quant_pipeline.py tests/test_graveyard_set.py` in a networked environment and confirm all 16 tests pass.
2. [ ] **Wire and validate live fundamental data source:** Enable Tapetide MCP/REST (or add a Screener.in export / commercial API adapter) and fix missing `cmp`, `basic_mcap_cr`, `basic_shares`, and `pending_convertible_shares` enrichment on the Tapetide path.
3. [ ] **Add live BSE/NSE fetchers and harden XBRL parsers:** Automate fetching/caching of financial XBRL XMLs, Shareholding Pattern XBRL XMLs, and 36-month corporate actions; add `contextRef`/`unitRef`/scale handling to `parse_financial_xbrl_xml`; filter warrant/convertible tags by `contextRef` in `parse_shareholding_xbrl_xml` and validate against real `in-bse-shp` filings.
4. [ ] **Add quarterly/TTM ingestion, strict Diluted EPS, and automated `auditor_flags`:** Support TTM run-rates in `parse_tapetide_financials`, enforce strict diluted EPS extraction, and wire live auditor qualification/resignation/going-concern ingestion.
5. [ ] **Refine accounting guards and demerger side-queue:** Match `period_end` dates before computing subsidiary divergence; separate `is_demerger_queue` tickers into a dedicated TTM + balance-sheet-health side-queue (including BFSI handling); optionally add share-count/price-jump anomaly fallback.
6. [ ] **Harden disqualifiers and ranking:** Segment BFSI peer PCR floors by sub-sector (and separate Insurers), surface missing forensic data-coverage flags, resolve `50.0` missing-value imputation and unused `op_margin`, verify granular sector feeder caps and cross-track rank merging, and persist/enforce the `FY28_Q2` quant config hash in `pipeline_runs`.
7. [ ] **Complete milestone gate on real filings:** Back `tests/fixtures/graveyard_financials.json` with audited 1–2 year pre-collapse filings (removing hindsight `auditor_flags`), replace synthetic `CTRL_*` controls with real compounders plus cyclical peak traps, and parse representative filings through the XBRL/corporate-action parsers.
8. [ ] **Execute full live dry run:** Run `run_quarterly.py --stage quant` against a real ~350-stock quarterly snapshot and confirm `40–60` shortlist sizing, flag rates, sector distribution, and DuckDB/CSV outputs.
