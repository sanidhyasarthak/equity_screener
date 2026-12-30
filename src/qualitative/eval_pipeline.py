from __future__ import annotations

import csv
import json
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.config import PipelineSettings
from src.db import (
    get_connection,
    load_anonymization_maps,
    load_llm_evaluations,
    load_qualitative_dossiers,
    save_llm_evaluations,
    upsert_llm_evaluation,
)
from src.qualitative.anonymizer import EntityAnonymizationMap, deanonymize_text
from src.qualitative.llm_runner import (
    BearRiskItem,
    CompanyMultiPassResult,
    LLMBackend,
    Pass1MoatOutput,
    Pass2GovernanceOutput,
    Pass3GuidanceOutput,
    Pass4BearCaseOutput,
    create_llm_backend,
    prune_pass1_candidates,
    run_multipass_evaluation,
)
from src.qualitative.tournament import TournamentResult, run_swiss_tournament


class LLMEvaluationRecord(BaseModel):
    quarter_id: str
    ticker: str
    anon_id: str
    disclosure_tier: str
    pass1_rubric: Pass1MoatOutput | None = None
    pass2_governance: Pass2GovernanceOutput | None = None
    pass3_guidance: Pass3GuidanceOutput | None = None
    pass4_bear_case: Pass4BearCaseOutput | None = None
    pass1_score: float | None = None
    passed_pass1: bool = False
    total_claims: int = 0
    verified_claims: int = 0
    verified_quotes_pct: float = 0.0
    tournament_elo: float | None = None
    tournament_wins: float = 0.0
    tournament_losses: float = 0.0
    tournament_ties: float = 0.0
    final_rank: int | None = None
    is_finalist: bool = False
    rejection_reason: str = ""
    top_3_bear_risks: list[BearRiskItem] = Field(default_factory=list)
    bull_summary: str = ""
    model_id: str = ""


class QualitativeEvalResult(BaseModel):
    quarter_id: str
    as_of_date: date
    backend_name: str
    model_id: str
    evaluated_count: int
    skipped_quant_only_watch: int = 0
    pass1_survivors_count: int = 0
    finalists_count: int = 0
    evaluations: list[LLMEvaluationRecord] = Field(default_factory=list)
    tournament: TournamentResult | None = None
    notes: list[str] = Field(default_factory=list)

    def summary_dict(self) -> dict[str, Any]:
        verified_rates = [e.verified_quotes_pct for e in self.evaluations if e.total_claims > 0]
        avg_verified = (
            round(sum(verified_rates) / len(verified_rates), 2) if verified_rates else 0.0
        )
        return {
            "quarter_id": self.quarter_id,
            "as_of_date": self.as_of_date.isoformat(),
            "backend_name": self.backend_name,
            "model_id": self.model_id,
            "evaluated_count": self.evaluated_count,
            "skipped_quant_only_watch": self.skipped_quant_only_watch,
            "pass1_survivors_count": self.pass1_survivors_count,
            "finalists_count": self.finalists_count,
            "avg_verified_quotes_pct": avg_verified,
            "tournament_rounds": self.tournament.rounds_played if self.tournament else 0,
            "tournament_matches": self.tournament.total_matches if self.tournament else 0,
            "position_bias_splits": (
                self.tournament.position_bias_splits if self.tournament else 0
            ),
            "position_bias_rate": self.tournament.position_bias_rate if self.tournament else 0.0,
            "notes": self.notes,
        }


def _load_amap_lookup(rows: list[dict[str, Any]]) -> dict[str, EntityAnonymizationMap]:
    out: dict[str, EntityAnonymizationMap] = {}
    for row in rows:
        ticker = str(row["ticker"]).upper()
        fwd_raw = row.get("forward_map_json")
        rev_raw = row.get("reverse_map_json")
        fwd = json.loads(fwd_raw) if isinstance(fwd_raw, str) else dict(fwd_raw or {})
        rev = json.loads(rev_raw) if isinstance(rev_raw, str) else dict(rev_raw or {})
        out[ticker] = EntityAnonymizationMap(
            quarter_id=str(row["quarter_id"]),
            ticker=ticker,
            anon_id=str(row["anon_id"]),
            company_name=str(row.get("company_name") or ""),
            forward_map=fwd,
            reverse_map=rev,
        )
    return out


def _deanonymize_bear_risks(
    risks: list[BearRiskItem],
    amap: EntityAnonymizationMap | None,
) -> list[BearRiskItem]:
    if amap is None:
        return list(risks)
    return [
        r.model_copy(
            update={
                "title": deanonymize_text(r.title, amap),
                "explanation": deanonymize_text(r.explanation, amap),
                "verbatim_quote": deanonymize_text(r.verbatim_quote, amap),
            }
        )
        for r in risks
    ]


def _record_to_multipass(row: dict[str, Any]) -> CompanyMultiPassResult | None:
    try:
        p1_raw = row.get("pass1_rubric_json")
        p2_raw = row.get("pass2_governance_json")
        p3_raw = row.get("pass3_guidance_json")
        p4_raw = row.get("pass4_bear_case_json")
        if not (p1_raw and p2_raw and p3_raw and p4_raw):
            return None
        p1 = Pass1MoatOutput.model_validate(
            json.loads(p1_raw) if isinstance(p1_raw, str) else p1_raw
        )
        p2 = Pass2GovernanceOutput.model_validate(
            json.loads(p2_raw) if isinstance(p2_raw, str) else p2_raw
        )
        p3 = Pass3GuidanceOutput.model_validate(
            json.loads(p3_raw) if isinstance(p3_raw, str) else p3_raw
        )
        p4 = Pass4BearCaseOutput.model_validate(
            json.loads(p4_raw) if isinstance(p4_raw, str) else p4_raw
        )
        total = int(row.get("total_claims") or 0)
        verified = int(row.get("verified_claims") or 0)
        return CompanyMultiPassResult(
            quarter_id=str(row["quarter_id"]),
            ticker=str(row["ticker"]).upper(),
            anon_id=str(row["anon_id"]),
            disclosure_tier=str(row.get("disclosure_tier") or "FULL"),
            model_id=str(row.get("model_id") or ""),
            pass1_rubric=p1,
            pass2_governance=p2,
            pass3_guidance=p3,
            pass4_bear_case=p4,
            total_claims=total,
            verified_claims=verified,
            rejected_claims=max(0, total - verified),
            verified_quotes_pct=float(row.get("verified_quotes_pct") or 0.0),
            pass1_score=float(row.get("pass1_score") or 0.0),
        )
    except Exception:
        return None


def run_qualitative_evaluation(
    *,
    quarter_id: str,
    settings: PipelineSettings,
    as_of_date: date | None = None,
    db_path: Path | str | None = None,
    backend: LLMBackend | None = None,
    backend_override: str | None = None,
    model_override: str | None = None,
    tickers: list[str] | None = None,
    persist: bool = True,
    deanonymize_outputs: bool = True,
    resume: bool = False,
) -> QualitativeEvalResult:
    effective_date = as_of_date or date.today()
    resolved_db = Path(db_path) if db_path is not None else Path(settings.project.db_path)
    q_cfg = settings.qualitative
    if model_override:
        q_cfg = q_cfg.model_copy(update={"mlx_model": model_override})

    conn = get_connection(resolved_db)
    try:
        dossier_rows = load_qualitative_dossiers(conn, quarter_id)
        amap_rows = load_anonymization_maps(conn, quarter_id)
        prior_eval_rows = load_llm_evaluations(conn, quarter_id) if resume else []
    finally:
        conn.close()

    if not dossier_rows:
        raise ValueError(
            f"No qualitative dossiers found in {resolved_db} for quarter_id={quarter_id!r}. "
            "Run --stage dossiers first."
        )

    if tickers:
        wanted = {t.strip().upper() for t in tickers if t.strip()}
        dossier_rows = [r for r in dossier_rows if str(r["ticker"]).upper() in wanted]

    prior_mp_by_ticker: dict[str, CompanyMultiPassResult] = {}
    for row in prior_eval_rows:
        parsed_mp = _record_to_multipass(row)
        if parsed_mp is not None:
            prior_mp_by_ticker[parsed_mp.ticker] = parsed_mp

    amap_by_ticker = _load_amap_lookup(amap_rows)
    active_backend = backend or create_llm_backend(q_cfg, backend_override=backend_override)

    evaluated_raw: list[CompanyMultiPassResult] = []
    skipped_records: list[LLMEvaluationRecord] = []
    error_records: list[LLMEvaluationRecord] = []
    fact_sheets_by_ticker: dict[str, str] = {}
    notes: list[str] = []

    for row in dossier_rows:
        ticker = str(row["ticker"]).upper()
        anon_id = str(row["anon_id"])
        tier = str(row["disclosure_tier"])
        fact_raw = row.get("fact_sheet_json")
        fact_json = fact_raw if isinstance(fact_raw, str) else json.dumps(fact_raw or {})
        fact_sheets_by_ticker[ticker] = fact_json

        if tier == "QUANT_ONLY_WATCH":
            skipped_records.append(
                LLMEvaluationRecord(
                    quarter_id=quarter_id,
                    ticker=ticker,
                    anon_id=anon_id,
                    disclosure_tier=tier,
                    passed_pass1=False,
                    is_finalist=False,
                    rejection_reason="QUANT_ONLY_WATCH: Thin disclosure excluded from LLM scoring",
                    model_id=active_backend.model_id,
                )
            )
            continue

        if resume and ticker in prior_mp_by_ticker:
            evaluated_raw.append(prior_mp_by_ticker[ticker])
            notes.append(f"RESUMED_FROM_DB:{ticker}")
            continue

        try:
            mp_res = run_multipass_evaluation(
                quarter_id=quarter_id,
                ticker=ticker,
                anon_id=anon_id,
                disclosure_tier=tier,
                dossier_markdown=str(row.get("dossier_markdown") or ""),
                backend=active_backend,
                cfg=q_cfg,
            )
            evaluated_raw.append(mp_res)
            if persist:
                conn = get_connection(resolved_db)
                try:
                    upsert_llm_evaluation(
                        conn,
                        LLMEvaluationRecord(
                            quarter_id=quarter_id,
                            ticker=mp_res.ticker,
                            anon_id=mp_res.anon_id,
                            disclosure_tier=mp_res.disclosure_tier,
                            pass1_rubric=mp_res.pass1_rubric,
                            pass2_governance=mp_res.pass2_governance,
                            pass3_guidance=mp_res.pass3_guidance,
                            pass4_bear_case=mp_res.pass4_bear_case,
                            pass1_score=mp_res.pass1_score,
                            total_claims=mp_res.total_claims,
                            verified_claims=mp_res.verified_claims,
                            verified_quotes_pct=mp_res.verified_quotes_pct,
                            model_id=mp_res.model_id,
                        ),
                    )
                finally:
                    conn.close()
        except Exception as exc:
            notes.append(f"LLM_EVAL_ERROR:{ticker}:{exc}")
            error_records.append(
                LLMEvaluationRecord(
                    quarter_id=quarter_id,
                    ticker=ticker,
                    anon_id=anon_id,
                    disclosure_tier=tier,
                    passed_pass1=False,
                    is_finalist=False,
                    rejection_reason=f"LLM_EVAL_ERROR: {str(exc)[:160]}",
                    model_id=active_backend.model_id,
                )
            )

    pruned = prune_pass1_candidates(evaluated_raw, keep_count=q_cfg.pass1_keep_count)
    pass1_survivors = [r for r in pruned if r.passed_pass1]

    tournament_res = run_swiss_tournament(
        pass1_survivors,
        fact_sheets_by_ticker,
        active_backend,
        q_cfg,
        num_rounds=q_cfg.tournament_rounds,
        finalist_count=q_cfg.finalist_count,
    )
    standing_by_ticker = {s.ticker: s for s in tournament_res.standings}

    final_records: list[LLMEvaluationRecord] = []
    for mp in pruned:
        standing = standing_by_ticker.get(mp.ticker)
        amap = amap_by_ticker.get(mp.ticker) if deanonymize_outputs else None
        bear_risks = _deanonymize_bear_risks(mp.pass4_bear_case.top_3_bear_risks, amap)
        bull_text = (
            deanonymize_text(mp.pass4_bear_case.bull_thesis_summary, amap)
            if amap is not None
            else mp.pass4_bear_case.bull_thesis_summary
        )
        rej = mp.rejection_reason
        if standing is not None and not standing.is_finalist and not rej:
            rej = (
                f"TOURNAMENT_NEAR_MISS(rank=#{standing.final_rank}, "
                f"elo={standing.elo:.1f}, W-L-T={standing.wins:.0f}-"
                f"{standing.losses:.0f}-{standing.ties:.0f})"
            )
        final_records.append(
            LLMEvaluationRecord(
                quarter_id=quarter_id,
                ticker=mp.ticker,
                anon_id=mp.anon_id,
                disclosure_tier=mp.disclosure_tier,
                pass1_rubric=mp.pass1_rubric,
                pass2_governance=mp.pass2_governance,
                pass3_guidance=mp.pass3_guidance,
                pass4_bear_case=mp.pass4_bear_case,
                pass1_score=mp.pass1_score,
                passed_pass1=mp.passed_pass1,
                total_claims=mp.total_claims,
                verified_claims=mp.verified_claims,
                verified_quotes_pct=mp.verified_quotes_pct,
                tournament_elo=standing.elo if standing else None,
                tournament_wins=standing.wins if standing else 0.0,
                tournament_losses=standing.losses if standing else 0.0,
                tournament_ties=standing.ties if standing else 0.0,
                final_rank=standing.final_rank if standing else None,
                is_finalist=standing.is_finalist if standing else False,
                rejection_reason=rej,
                top_3_bear_risks=bear_risks,
                bull_summary=bull_text,
                model_id=mp.model_id,
            )
        )

    final_records.extend(error_records)
    final_records.extend(skipped_records)
    final_records.sort(
        key=lambda r: (
            0 if r.final_rank is not None else 1,
            r.final_rank if r.final_rank is not None else 10**9,
            -(r.pass1_score if r.pass1_score is not None else -1.0),
            r.ticker,
        )
    )

    result = QualitativeEvalResult(
        quarter_id=quarter_id,
        as_of_date=effective_date,
        backend_name=active_backend.backend_name,
        model_id=active_backend.model_id,
        evaluated_count=len(evaluated_raw),
        skipped_quant_only_watch=len(skipped_records),
        pass1_survivors_count=len(pass1_survivors),
        finalists_count=sum(1 for r in final_records if r.is_finalist),
        evaluations=final_records,
        tournament=tournament_res,
        notes=notes,
    )

    if persist:
        conn = get_connection(resolved_db)
        try:
            save_llm_evaluations(conn, result, replace_quarter=not bool(tickers))
        finally:
            conn.close()

    return result


def export_llm_evaluations(
    result: QualitativeEvalResult,
    export_dir: Path | str,
) -> dict[str, Path]:
    target_dir = Path(export_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    fields = [
        "quarter_id",
        "final_rank",
        "is_finalist",
        "ticker",
        "anon_id",
        "disclosure_tier",
        "pass1_score",
        "passed_pass1",
        "verified_claims",
        "total_claims",
        "verified_quotes_pct",
        "tournament_elo",
        "tournament_wins",
        "tournament_losses",
        "tournament_ties",
        "rejection_reason",
        "model_id",
    ]

    csv_path = target_dir / "llm_evaluations.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for ev in result.evaluations:
            data = ev.model_dump(mode="json")
            writer.writerow({k: data[k] for k in fields})

    json_path = target_dir / "llm_evaluations.json"
    json_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")

    return {
        "llm_evaluations_csv": csv_path,
        "llm_evaluations_json": json_path,
    }
