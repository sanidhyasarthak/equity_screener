# Future Roadmap — NSE Mid/Smallcap Screening Pipeline

This document captures all planned work beyond **Phase 1 (Stage 1: Universe Builder)**. The active repository currently contains only Phase 1 code, configs, schemas, and tests.

## Target System Overview

End-to-end target funnel (automating ~350 NSE stocks → 40–60 quant-verified candidates → 10–12 qualitatively vetted finalists for manual 10-year review):

- **Target Environment:** macOS (Apple Silicon M5 Max, 128 GB Unified Memory)
- **Target Market:** NSE Equities (Rank #150–#500 by Market Cap)
- **Cadence:** Quarterly (Event-Driven, 2–3 weeks post-SEBI results deadline)
- **Planned Stack Additions:** `pymupdf>=1.24`, `docling`, `mlx-lm>=0.20`

```
[Stage 1: Universe]     NSE #150–#500 + Liquidity/ASM/GSM Gates (Dual-Track: Non-BFSI & BFSI)  [IMPLEMENTED]
         │
         ▼
[Stage 2: Quant Engine] Standalone/Consol Fallback + Demerger Queue + Warrant Dilution         [PLANNED]
         │              Hard Forensic Disqualifiers + Blended Sector/Universe Ranking
         │              (Output: 40–60 stocks + Existing Portfolio Holdings)
         ▼
[Stage 3: Local LLM]    PDF/Transcript Extractor (25k–50k tokens/stock) → Entity Anonymization [PLANNED]
         │              Verified Fact JSON + Multi-Pass KV-Cached Rubric (`mlx-lm`)
         │              Verbatim Quote Verification → Pairwise Tournament (50 → 20 → 10–12)
         ▼
[Stage 4: Manual Prep]  Kill-Switch Tear-Sheet (Bear Case First) + 10-Year Stress Data         [PLANNED]
                        + 1-Page Near-Miss Audit (#13–#20 & Top Quant Rejects)
```

---

## Planned Repository Additions

```
config/
├── graveyard_tickers.json         # 18 historical NSE blowups for Stage 2/3 validation
└── prompts/
    ├── pass1_moat_biz.txt         # Business model, moat durability & margin-cycle crowding
    ├── pass2_governance.txt       # Governance, CARO/KAM, RPTs & contingent liabilities
    ├── pass3_guidance_audit.txt   # Management guidance vs delivery (last 4 concalls)
    ├── pass4_bear_case.txt        # Top 3 bear-case / forensic kill-switch risks
    └── pairwise_compare.txt       # Swiss-system A vs B / B vs A comparison
src/
├── ingestion/
│   ├── fundamentals.py            # API/Screener + BSE/NSE XBRL parser
│   ├── corp_actions.py            # Demergers, warrants, CCDs, shareholding XML parser
│   └── doc_fetcher.py             # Annual reports, concall transcripts, investor PPTs
├── quant/
│   ├── accounting_guards.py       # Consol/Standalone fallback, divergence flags, diluted mcap
│   ├── disqualifiers.py           # Hard forensic/viability cutoffs (Non-BFSI & BFSI)
│   ├── ranker.py                  # Blended universe/sector percentile + CWIP exemption
│   └── sector_caps.py             # Sector feeder caps & value-chain clustering
├── qualitative/
│   ├── doc_extractor.py           # PyMuPDF/Docling high-signal section extractor
│   ├── anonymizer.py              # Regex entity blinding (COMPANY_X, PROMOTER_1)
│   ├── fact_sheet.py              # Read-only Verified Financial JSON generator
│   ├── llm_runner.py              # mlx-lm multi-pass runner with KV prefix caching
│   ├── quote_verifier.py          # Programmatic substring/fuzzy verification of citations
│   └── tournament.py              # Swiss-system pairwise comparator (A/B order swapped)
├── portfolio/
│   ├── hysteresis.py              # Asymmetric entry/exit bands & tax-gate (STCG/LTCG)
│   └── alerts.py                  # Inter-quarter corporate announcement monitor
└── reporting/
    └── tearsheet_gen.py           # Stage 4 Markdown/HTML tear-sheets + Near-Miss Audit
tests/
├── test_accounting_guards.py
├── test_graveyard_set.py          # Survivorship-bias validation suite
└── test_quote_verifier.py
```

---

## Stage 2: Quantitative Data, Accounting Guards & Hard Filter (Phase 2)

- **Data Sources:**
  - **Selected API Provider: Tapetide** (Pro+ REST / MCP). Phase 1 already includes a Tapetide subscription stub (`src/ingestion/tapetide_client.py`) configured via `tapetide.mode` in `config/settings.yaml`.
  - Relevant Tapetide tools for upcoming phases: `get_financials`, `get_shareholding`, `get_promoter_pledge`, `get_corporate_actions`, `get_lender_metrics`, `get_forecasts`, `list_company_documents`, `read_document`, `get_credit_ratings`, `get_stock_events`.
  - Secondary / supplemental fallback: direct BSE/NSE XBRL XML parsers for quarterly results, shareholding patterns, and corporate actions (plus NSE `reportASM`/`reportGSM` surveillance and `EQUITY_L.csv` series metadata, which Tapetide does not carry).
  - Note from Phase 1: NSE's `ind_niftytotalmarket_list.csv` only exposes macro `Industry` (e.g., `"Financial Services"`, `"Capital Goods"`). Once the Tapetide subscription is active, `--source hybrid` / `--source tapetide` will automatically enrich granular `industry` / `sector` classifications and fill the remaining 9 `UNKNOWN` names (`3MINDIA`, `TVSHLTD`, `APLLTD`, `GUJENERGY`, `PGHH`, `FINEORG`, `LMW`, `ALIVUS`, `ASTRAZEN`).
- **Accounting Edge-Case Fixes (`accounting_guards.py`):**
  - **Standalone vs. Consolidated:** Use Consolidated if subsidiaries exist and `Consol_Rev > 0` else Standalone. Never mix Standalone and Consolidated in TTM calculations. Compute `|Consol_Debt - Standalone_Debt|` and `|Consol_Cash - Standalone_Cash|`; if divergence exceeds `15.0%`, attach `SUBSIDIARY_DIVERGENCE` flag for Stage 3.
  - **Demergers & Restructurings:** Parse trailing 36-month NSE/BSE corporate actions for demerger, scheme of arrangement, or amalgamation. Flagged tickers bypass multi-year CAGR/ROCE filters and route to a side-queue screened only on post-restatement TTM run-rates and balance-sheet health.
  - **Warrants, CCDs, OCDs & QIPs:** Always use Diluted EPS. Parse quarterly Shareholding Pattern XMLs for outstanding convertible securities/warrants. Flag tickers with `>= 5.0%` pending dilution or `>= 2` equity raises in 3 years as `GOVERNANCE_DILUTION_CHECK`.
- **Hard Forensic Disqualifiers (`disqualifiers.py`):**
  - **Non-BFSI:** Promoter pledge `> 15.0%`; negative 3-year cumulative CFO/EBITDA; negative CFO for `2+` consecutive years; qualified auditor opinion or sudden auditor resignation; receivable days expanding sharply faster than revenue (`> 25.0%` drift).
  - **BFSI:** Rising GNPA/NNPA trend; PCR below peer floor (`5.0%` tolerance); sudden credit-cost spike (`> 100 bps`); auditor qualification or resignation.
- **Composite Ranking (`ranker.py` & `sector_caps.py`):**
  - Blended score: `50%` Universe Percentile + `50%` Sector-Relative Percentile across Quality (`30%`, ROCE/RoE), Growth (`25%`), Valuation (`25%`, using Fully Diluted Market Cap), and Reinvestment (`20%`).
  - **Capex Inflection Exemption:** If `CWIP / Gross Block >= 0.20`, exempt the stock from trailing ROCE penalties.
  - **Sector Feeder Cap:** Cap at max `6–7` stocks per NSE Basic Industry/Sector entering the `40–60` stock Stage 3 pool.
  - **Portfolio Carryover:** Always force-include existing portfolio holdings into Stage 3 regardless of minor quant rank dips.

---

## Stage 3: Qualitative Pipeline & Local LLM (Phases 3–4)

- **Storage:** Structured Markdown dossiers and JSON outputs in DuckDB / SQLite. No VectorDB.
- **Document Extraction (`doc_extractor.py`):**
  - Use PyMuPDF or Docling to strip CSR, BRSR, and statutory boilerplate.
  - Target `25k–50k` tokens per company containing:
    - Last 4 Concall Transcripts (prioritize Q&A over prepared remarks).
    - Latest Annual Report: MD&A, Auditor's Report (CARO, Key Audit Matters, Emphasis of Matter), Related Party Transactions (RPT) table, Contingent Liabilities.
    - Latest Investor Presentation (text + tables).
  - **Period Stamping:** Prepend explicit metadata headers (`[DOC: FY26 AR]`, `[DOC: Q2 FY27 Concall]`) to prevent filing-lag confusion.
- **Entity Anonymization (`anonymizer.py`):**
  - Regex-replace company name, ticker, brand names, and promoter surnames with `COMPANY_X`, `PROMOTER_1`, etc., to neutralize LLM pretraining reputation bias. Store mapping in DuckDB for post-shortlist de-anonymization.
- **Verified Fact JSON (`fact_sheet.py`):**
  - Inject a code-generated, read-only JSON of verified financials (margins, working capital days, debt, capex, dilution flags) at the top of the prompt.
  - Rule: The LLM must never calculate ratios or recall numbers from weights; it only audits management narrative against the Verified Fact JSON and tracks guidance vs. delivery across the 4 concalls.
- **Local Inference Strategy (`llm_runner.py`):**
  - Target model: 70B-class dense model (6-bit or 8-bit MLX quantization, e.g. `mlx-community/Llama-3.3-70B-Instruct-6bit`) or high-capability MoE via `mlx-lm` on 128 GB M5 Max.
  - **Multi-Pass KV Prefix Caching:** Load Stock A's dossier once into the prompt prefix, then run 4–5 focused passes reusing the KV cache before moving to Stock B:
    1. `pass1_moat_biz.txt` — Business Model, Moat Durability & Margin-Cycle Crowding
    2. `pass2_governance.txt` — Governance, CARO / Key Audit Matters, RPTs & Contingent Liabilities
    3. `pass3_guidance_audit.txt` — Management Guidance vs Delivery Audit across last 4 concalls
    4. `pass4_bear_case.txt` — Top 3 Bear-Case / Kill-Switch Forensic Risks with verbatim quotes
    5. `pairwise_compare.txt` — Swiss-system head-to-head comparison (A vs B and B vs A)
- **Strict Output & Quote Verification (`quote_verifier.py`):**
  - Enforce Pydantic JSON schemas. Every qualitative claim must include `verbatim_quote` and `doc_ref`.
  - Run a deterministic substring / fuzzy-match check (`threshold: 0.90`) against the raw extracted dossier; automatically discard any claim whose quote fails verification.
- **Two-Step Narrowing (`50 → 20 → 10–12`, `tournament.py`):**
  - **Pass 1 (Rubric Pruning, 50 → ~20):** Score discrete, falsifiable flags (pricing power, customer concentration, RPT cleanliness, guidance hit-rate, margin-cycle crowding vs 7Y average).
  - **Pass 2 (Pairwise Tournament, ~20 → 10–12):** Swiss-system head-to-head comparisons on moat durability, execution credibility, and downside risk. Always run each pair twice (`A vs B` and `B vs A`) to eliminate position bias.

---

## Stage 4: Manual 10-Year Review Package (Phase 5)

- **Kill-Switch Tear-Sheet (`tearsheet_gen.py`):** Opens with the Top 3 Bear-Case / Forensic Risks (with verified quotes) before showing any bull thesis.
- **10-Year Stress View:** Pull 10-year financials highlighting margin, working capital, debt, and promoter behavior during the 2018–2020 mid/smallcap bear market and FY21 shock.
- **10-Minute Near-Miss Audit:** 1-page summary table of ranks `#13–#20` plus the Top 5 Quant Scorers rejected by the LLM with one-line rejection reasons.

---

## Cross-Cutting Safeguards & Portfolio Rules

- **Lookahead Prevention:** Freeze Stage 2 quant weights and thresholds for at least 4 quarters (e.g., until `FY28_Q2`) before tuning.
- **Sector & Theme Crowding:** Portfolio hard cap `20–25%` max per sector and max `2` stocks per narrow value chain.
- **Asymmetric Hysteresis (`hysteresis.py`):**
  - Entry: Must finish Top 10–12 in Stage 3 and pass manual 10-year review.
  - Exit: Existing holdings are not flagged for exit unless they drop below Rank `#40–#50` (`exit_rank_threshold: 45`) for `2` consecutive quarters OR trigger a hard forensic/thesis-break alert.
- **Tax-Gate:** Account for Indian equity taxation (`20%` STCG ≤ 12 months vs. `12.5%` LTCG > 12 months above ₹1.25L/yr). For profitable holdings in months `9–12`, default to holding past 12 months unless a hard thesis break occurs.
- **Inter-Quarter Alerts (`alerts.py`):** Lightweight daily/weekly cron checking NSE/BSE corporate announcements for existing holdings: auditor resignation, pledge spike, SEBI order, KMP exit, demerger, or preferential allotment.

### Graveyard Validation Set (18 Historical NSE Blowups)

Collect pre-collapse filings (1–2 years prior to blowup) and run Stage 2 + Stage 3 as an automated `pytest` suite (`tests/test_graveyard_set.py`). Any blowup that passes cleanly reveals a gap in forensic rules or the LLM rubric.

| Ticker | Company Name | Blowup Year | Pre-Collapse FY | Failure Category | Notes |
| --- | --- | --- | --- | --- | --- |
| `DHFL` | Dewan Housing Finance Corporation Limited | 2019 | `FY18` | `ACCOUNTING_FRAUD_AND_ALM_MISMATCH` | Alleged fund diversion via shell entities, commercial paper rollover freeze, insolvency resolution. |
| `YESBANK` | Yes Bank Limited | 2020 | `FY19` | `ASSET_QUALITY_AND_GOVERNANCE` | Under-reported corporate NPAs, divergence from RBI audit, regulatory moratorium and reconstruction. |
| `PCJEWELLER` | PC Jeweller Limited | 2018 | `FY17` | `CORPORATE_GOVERNANCE_AND_WORKING_CAPITAL` | Governance concerns, related-party/buyback withdrawal, rising inventory/receivables, debt restructuring. |
| `VAKRANGEE` | Vakrangee Limited | 2018 | `FY17` | `AUDITOR_RESIGNATION_AND_CASHFLOW` | Sudden PwC resignation citing insufficient audit evidence on cash/sales; severe de-rating. |
| `KWALITY` | Kwality Limited | 2018 | `FY17` | `WORKING_CAPITAL_AND_PLEDGE_SPIRAL` | Rapidly rising receivables, high debt, promoter pledge invocation, insolvency liquidation. |
| `MANPASAND` | Manpasand Beverages Limited | 2018 | `FY17` | `AUDITOR_RESIGNATION_AND_FRAUD` | Deloitte resigned citing non-cooperation; subsequent GST fraud allegations and delisting. |
| `COX&KINGS` | Cox & Kings Limited | 2019 | `FY18` | `FUND_SIPHONING_AND_DEBT_DEFAULT` | Fictitious receivables/sales, commercial paper defaults, NCLT liquidation. |
| `JETAIRWAYS` | Jet Airways (India) Limited | 2019 | `FY18` | `LEVERAGE_AND_NEGATIVE_CFO` | Negative net worth, recurring cash burn, auditor going-concern doubts, grounded fleet and liquidation. |
| `RCOM` | Reliance Communications Limited | 2017 | `FY16` | `LEVERAGE_AND_ASSET_STRESS` | Unsustainable debt load, collapsing EBITDA/CFO, covenant breaches, insolvency proceedings. |
| `VIDEOIND` | Videocon Industries Limited | 2017 | `FY16` | `LEVERAGE_AND_RPT_CONCERNS` | High consolidated debt, cross-collateralized group loans, poor cash conversion, NCLT. |
| `SINTEX` | Sintex Industries Limited | 2019 | `FY18` | `PLEDGE_SPIRAL_AND_FCCB_DILUTION` | Heavy promoter pledging, repeated FCCB/equity dilution, demerger complexity, insolvency. |
| `RELCAPITAL` | Reliance Capital Limited | 2019 | `FY18` | `HOLDCO_DEBT_AND_AUDITOR_RESIGNATION` | Inter-corporate deposits to group entities, PwC resignation under Section 143(12), NCLT. |
| `HDIL` | Housing Development and Infrastructure Limited | 2019 | `FY18` | `RPT_FRAUD_AND_PLEDGE_SPIRAL` | PMC Bank exposure scandal, promoter pledging, stalled inventory, insolvency. |
| `BCG` | Brightcom Group Limited | 2023 | `FY22` | `ACCOUNTING_FRAUD_AND_SEBI_ORDER` | SEBI interim order citing overstated profits, impaired intangible assets, preferential allotment irregularities. |
| `CGPOWER` | CG Power and Industrial Solutions Limited | 2019 | `FY18` | `UNAUTHORIZED_RPT_AND_OFF_BS_LIABILITIES` | Undisclosed guarantees/advances to related parties, material restatement before Tube Investments takeover. |
| `SITI` | Siti Networks Limited | 2019 | `FY18` | `PROMOTER_PLEDGE_AND_DEBT_DEFAULT` | High promoter pledge within Essel group, continuous losses, debt defaults, CIRP. |
| `MCLEODRUSS` | McLeod Russel India Limited | 2019 | `FY18` | `SUBSIDIARY_DIVERGENCE_AND_PLEDGE` | Group inter-corporate advances, promoter pledge cascade, debt default and restructuring. |
| `GENSOL` | Gensol Engineering Limited | 2025 | `FY24` | `DILUTION_RPT_AND_FUND_DIVERSION` | Frequent warrant/equity raises, related-party transactions, debt servicing stress, SEBI enforcement. |

---

## Planned DuckDB Tables

To be added to `src/db.py` when Phases 2–4 are built:

```sql
CREATE TABLE IF NOT EXISTS quant_metrics (
    quarter_id VARCHAR,
    ticker VARCHAR,
    basis VARCHAR,
    fully_diluted_mcap DOUBLE,
    pending_dilution_pct DOUBLE,
    subsidiary_divergence_flag BOOLEAN,
    cwip_to_gross_block DOUBLE,
    disqualified BOOLEAN,
    disqualify_reason VARCHAR,
    blended_rank_score DOUBLE,
    quant_rank INTEGER,
    PRIMARY KEY (quarter_id, ticker)
);

CREATE TABLE IF NOT EXISTS llm_evaluations (
    quarter_id VARCHAR,
    ticker VARCHAR,
    anon_id VARCHAR,
    pass1_rubric_json JSON,
    verified_quotes_pct DOUBLE,
    tournament_elo DOUBLE,
    final_rank INTEGER,
    top_3_bear_risks JSON,
    PRIMARY KEY (quarter_id, ticker)
);
```

---

## Planned `config/settings.yaml` Sections

```yaml
quant:
  frozen_until_quarter: "FY28_Q2"
  subsidiary_divergence_threshold_pct: 15.0
  pending_dilution_flag_pct: 5.0
  equity_raises_3y_flag_count: 2
  demerger_lookback_months: 36
  non_bfsi_disqualifiers:
    max_promoter_pledge_pct: 15.0
    require_positive_3y_cfo_to_ebitda: true
    max_consecutive_negative_cfo_years: 2
    disqualify_on_auditor_qualification_or_resignation: true
    max_receivable_days_drift_vs_rev_pct: 25.0
  bfsi_disqualifiers:
    disqualify_on_rising_gnpa_nnpa: true
    min_pcr_vs_peer_floor_pct: 5.0
    max_credit_cost_spike_bps: 100
    disqualify_on_auditor_qualification_or_resignation: true
  composite_weights:
    universe_percentile_weight: 0.50
    sector_percentile_weight: 0.50
    quality_weight: 0.30
    growth_weight: 0.25
    valuation_weight: 0.25
    reinvestment_weight: 0.20
  cwip_to_gross_block_exemption: 0.20
  sector_feeder_cap: 7
  stage3_pool_target: [40, 60]

qualitative:
  token_budget: [25000, 50000]
  pass1_keep_count: 20
  finalist_count: 12
  mlx_model: "mlx-community/Llama-3.3-70B-Instruct-6bit"
  quote_fuzzy_threshold: 0.90
  anonymize_entities: true

portfolio:
  max_sector_weight_pct: 25.0
  max_stocks_per_value_chain: 2
  exit_rank_threshold: 45
  exit_consecutive_quarters: 2
  stcg_rate: 0.20
  ltcg_rate: 0.125
  ltcg_exemption_inr: 125000
  tax_gate_hold_months_range: [9, 12]
```

Planned optional dependencies in `pyproject.toml`:

```toml
[project.optional-dependencies]
qualitative = [
    "pymupdf>=1.24",
    "mlx-lm>=0.20",
]
```

---

## Phased Build Order & Milestone Gates

- **Phase 2: Quant Engine, Accounting Guards & Graveyard Test**
  - Build `fundamentals.py`, `corp_actions.py`, `accounting_guards.py`, `disqualifiers.py`, `ranker.py`, `sector_caps.py`.
  - **Milestone Gate:** Assemble pre-collapse filings for the 18 graveyard tickers and pass `pytest tests/test_graveyard_set.py` before proceeding.
- **Phase 3: Document Extraction & Anonymization**
  - Build `doc_fetcher.py`, `doc_extractor.py`, `anonymizer.py`, `fact_sheet.py`.
  - Validate `25k–50k` token counts on 10 sample NSE tickers with explicit period-stamping headers.
- **Phase 4: Local LLM Engine on M5 Max**
  - Benchmark 70B MLX models (6-bit/8-bit) with `mlx-lm` for prompt-processing speed and KV-cache reuse.
  - Build `llm_runner.py`, `quote_verifier.py`, `tournament.py`.
  - **Milestone Gate:** Run Stage 3 blinded on 5 graveyard companies + 5 quality compounders and verify ranking separation.
- **Phase 5: Reporting, Hysteresis & Orchestration**
  - Build `tearsheet_gen.py`, `hysteresis.py`, `alerts.py`, and wire end-to-end orchestration in `run_quarterly.py`.

---

## Archived Notes

- **Phase 0 Data Vendor Audit:** The earlier `phase0_audit.py` script was removed from the working tree (still available in git history at commit `56629b1`).
