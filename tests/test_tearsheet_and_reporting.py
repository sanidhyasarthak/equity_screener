from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from src.config import PipelineSettings
from src.db import (
    get_connection,
    save_llm_evaluations,
    save_qualitative_result,
    save_quant_result,
)
from src.ingestion.fundamentals import AnnualFinancialPeriod, CompanyFundamentals
from src.qualitative.anonymizer import EntityAnonymizationMap
from src.qualitative.eval_pipeline import LLMEvaluationRecord, QualitativeEvalResult
from src.qualitative.llm_runner import (
    BearRiskItem,
    Pass1MoatOutput,
    Pass2GovernanceOutput,
    Pass3GuidanceOutput,
    Pass4BearCaseOutput,
)
from src.qualitative.pipeline import QualitativeDossierRecord, QualitativePrepResult
from src.quant.pipeline import QuantBuildResult
from src.quant.ranker import QuantMetricRow
from src.reporting.tearsheet_gen import generate_stage4_package


def _build_10y_periods() -> list[AnnualFinancialPeriod]:
    rows: list[AnnualFinancialPeriod] = []
    for idx, yr in enumerate(range(2016, 2026)):
        is_stress = yr in {2019, 2020, 2021}
        rev = 1800.0 + idx * 420.0 - (120.0 if yr == 2021 else 0.0)
        ebitda = rev * (0.165 if is_stress else 0.195)
        rows.append(
            AnnualFinancialPeriod(
                period_label=f"FY{yr % 100:02d}",
                period_end=date(yr, 3, 31),
                revenue=rev,
                ebitda=ebitda,
                pat=ebitda * 0.58,
                cfo=ebitda * 0.78,
                capex=180.0,
                debt=210.0 if is_stress else 120.0,
                cash=340.0 + idx * 45.0,
                equity=1100.0 + idx * 240.0,
                gross_block=950.0 + idx * 140.0,
                cwip=90.0,
                receivable_days=42.0 if is_stress else 32.0,
                roce_pct=21.5 if is_stress else 25.0,
                roe_pct=17.5 if is_stress else 20.5,
            )
        )
    return rows


def test_stage4_kill_switch_tearsheet_bear_first_10y_stress_and_near_miss_audit(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stage4.duckdb"
    settings = PipelineSettings()

    quant_rows: list[QuantMetricRow] = []
    dossiers: list[QualitativeDossierRecord] = []
    amaps: list[EntityAnonymizationMap] = []
    evals: list[LLMEvaluationRecord] = []
    funds: list[CompanyFundamentals] = []

    for idx in range(1, 21):
        ticker = f"STK{idx:02d}"
        is_finalist = idx <= 12
        is_near_miss = 13 <= idx <= 16
        is_llm_reject = idx >= 17
        quant_rows.append(
            QuantMetricRow(
                quarter_id="FY27_Q3",
                ticker=ticker,
                is_bfsi=False,
                is_demerger_queue=False,
                in_portfolio=False,
                sector="Capital Goods",
                value_chain_theme="POWER_T_AND_D",
                basis="CONSOLIDATED",
                fully_diluted_mcap=18000.0 + idx * 500,
                subsidiary_divergence_flag=(idx == 1),
                debt_divergence_pct=28.5 if idx == 1 else 2.0,
                cash_divergence_pct=12.0,
                quality_score=85.0 - idx,
                growth_score=82.0 - idx,
                valuation_score=74.0,
                reinvestment_score=78.0,
                blended_rank_score=84.0 - idx,
                quant_rank=idx,
                selected_for_shortlist=True,
                selection_reason="SELECTED",
            )
        )
        dossiers.append(
            QualitativeDossierRecord(
                quarter_id="FY27_Q3",
                ticker=ticker,
                anon_id=f"COMPANY_{idx:02d}",
                disclosure_tier="FULL",
                budget_status="WITHIN_BUDGET",
                total_tokens=32000,
                fact_sheet_json=json.dumps(
                    {
                        "entity_id": f"COMPANY_{idx:02d}",
                        "cycle_and_cashflow_checks": {
                            "margin_cycle_crowding_flag": idx == 1,
                            "margin_vs_7y_avg_bps": 340.0 if idx == 1 else 40.0,
                        },
                    }
                ),
                dossier_markdown="Dossier body",
            )
        )
        amaps.append(
            EntityAnonymizationMap(
                quarter_id="FY27_Q3",
                ticker=ticker,
                anon_id=f"COMPANY_{idx:02d}",
                company_name=f"Sample Corp {idx:02d} Limited",
            )
        )
        funds.append(
            CompanyFundamentals(
                ticker=ticker,
                sector="Capital Goods",
                value_chain_theme="POWER_T_AND_D",
                promoter_holding_pct=56.4,
                promoter_pledge_pct=0.0,
                consolidated_periods=_build_10y_periods(),
            )
        )
        bear_items = [
            BearRiskItem(
                title="Margin Normalization Risk",
                risk_category="MARGIN_CYCLE",
                severity="HIGH",
                explanation="Current EBITDA margins sit above 7Y mean.",
                verbatim_quote="EBITDA margins benefited from benign resin prices this fiscal.",
                doc_ref="Q2 FY27 Concall",
                verified=True,
                match_score=1.0,
            ),
            BearRiskItem(
                title="Subsidiary Leverage Watch",
                risk_category="ACCOUNTING",
                severity="MEDIUM",
                explanation="Consolidated debt exceeds standalone debt across overseas unit.",
                verbatim_quote="Overseas subsidiary carries working capital lines of Rs 140 crore.",
                doc_ref="FY26 AR",
                verified=True,
                match_score=1.0,
            ),
        ]
        evals.append(
            LLMEvaluationRecord(
                quarter_id="FY27_Q3",
                ticker=ticker,
                anon_id=f"COMPANY_{idx:02d}",
                disclosure_tier="FULL",
                pass1_rubric=Pass1MoatOutput(
                    pricing_power_score=4,
                    moat_durability_score=4,
                    margin_cycle_crowding_flag=(idx == 1),
                    summary="Branded distribution leadership.",
                ),
                pass2_governance=Pass2GovernanceOutput(
                    rpt_cleanliness_score=5 if not is_llm_reject else 1,
                    auditor_caro_clean=not is_llm_reject,
                    summary="Clean arm's length RPTs." if not is_llm_reject else "CARO red flag.",
                ),
                pass3_guidance=Pass3GuidanceOutput(
                    guidance_hit_rate_score=4,
                    capex_execution_credibility=4,
                    working_capital_candor=4,
                    summary="Consistent execution.",
                ),
                pass4_bear_case=Pass4BearCaseOutput(
                    top_3_bear_risks=bear_items,
                    downside_severity_score=2 if is_finalist else 4,
                    kill_switch_triggered=is_llm_reject,
                    kill_switch_reason="Adverse RPT loans" if is_llm_reject else "",
                    bull_thesis_summary="Strong distribution scale and high cash conversion.",
                ),
                pass1_score=88.0 - idx if not is_llm_reject else 22.0,
                passed_pass1=not is_llm_reject,
                total_claims=6,
                verified_claims=6,
                verified_quotes_pct=100.0,
                tournament_elo=1620.0 - idx * 8.0 if (is_finalist or is_near_miss) else None,
                tournament_wins=4.0 if is_finalist else 1.0,
                tournament_losses=1.0 if is_finalist else 3.0,
                tournament_ties=0.0,
                final_rank=idx if (is_finalist or is_near_miss) else None,
                is_finalist=is_finalist,
                rejection_reason=(
                    ""
                    if is_finalist
                    else (
                        f"TOURNAMENT_NEAR_MISS(rank=#{idx})"
                        if is_near_miss
                        else "KILL_SWITCH: Adverse RPT loans"
                    )
                ),
                top_3_bear_risks=bear_items,
                bull_summary="Strong distribution scale and high cash conversion.",
                model_id="test-model",
            )
        )

    conn = get_connection(db_path)
    try:
        save_quant_result(
            conn,
            QuantBuildResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 30),
                source="local",
                evaluated_count=len(quant_rows),
                metrics=quant_rows,
                fundamentals=funds,
            ),
        )
        save_qualitative_result(
            conn,
            QualitativePrepResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 30),
                source="local",
                evaluated_count=len(dossiers),
                dossiers=dossiers,
                anonymization_maps=amaps,
            ),
        )
        save_llm_evaluations(
            conn,
            QualitativeEvalResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 30),
                backend_name="heuristic",
                model_id="test-model",
                evaluated_count=len(evals),
                pass1_survivors_count=16,
                finalists_count=12,
                evaluations=evals,
            ),
        )
    finally:
        conn.close()

    pkg = generate_stage4_package(
        quarter_id="FY27_Q3",
        settings=settings,
        as_of_date=date(2026, 12, 30),
        db_path=db_path,
        output_dir=tmp_path / "stage4_out",
    )
    assert pkg.finalist_count == 12
    assert pkg.near_miss_count == 4
    assert pkg.top_quant_rejects_count == 4
    assert len(pkg.tearsheet_markdown_paths) == 12
    assert len(pkg.tearsheet_html_paths) == 12
    assert pkg.near_miss_markdown_path is not None and pkg.near_miss_markdown_path.exists()
    assert pkg.near_miss_html_path is not None and pkg.near_miss_html_path.exists()
    assert pkg.index_html_path is not None and pkg.index_html_path.exists()

    top_md = pkg.tearsheet_markdown_paths[0].read_text(encoding="utf-8")
    bear_pos = top_md.index("KILL-SWITCH: TOP 3 BEAR-CASE / FORENSIC RISKS")
    stress_pos = top_md.index("10-YEAR STRESS VIEW")
    bull_pos = top_md.index("BULL THESIS SUMMARY")
    assert bear_pos < stress_pos < bull_pos
    assert "FY18 [STRESS]" in top_md
    assert "FY19 [STRESS]" in top_md
    assert "FY20 [STRESS]" in top_md
    assert "FY21 [STRESS]" in top_md
    assert "SUBSIDIARY_DIVERGENCE" in top_md
    assert "MARGIN_CYCLE_CROWDING" in top_md
    assert "benign resin prices" in top_md

    top_html = pkg.tearsheet_html_paths[0].read_text(encoding="utf-8")
    assert top_html.index("KILL-SWITCH") < top_html.index("Bull Thesis Summary")

    nm_md = pkg.near_miss_markdown_path.read_text(encoding="utf-8")
    assert "STK13" in nm_md
    assert "STK16" in nm_md
    assert "STK17" in nm_md
    assert "KILL_SWITCH: Adverse RPT loans" in nm_md
