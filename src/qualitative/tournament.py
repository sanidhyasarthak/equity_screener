from __future__ import annotations

import json

from pydantic import BaseModel, Field

from src.config import QualitativeConfig
from src.qualitative.llm_runner import (
    CompanyMultiPassResult,
    LLMBackend,
    PairwiseComparisonOutput,
    generate_structured_output,
    load_prompt_template,
)


class PairwiseMatchResult(BaseModel):
    round_number: int
    anon_id_a: str
    anon_id_b: str
    forward_winner: str
    reverse_winner: str
    reconciled_winner: str
    score_a: float
    score_b: float
    position_bias_detected: bool
    confidence: float
    rationale: str = ""


class TournamentStanding(BaseModel):
    ticker: str
    anon_id: str
    elo: float
    wins: float = 0.0
    losses: float = 0.0
    ties: float = 0.0
    matches_played: int = 0
    pass1_score: float = 0.0
    final_rank: int = 0
    is_finalist: bool = False


class TournamentResult(BaseModel):
    rounds_played: int
    total_matches: int
    position_bias_splits: int
    position_bias_rate: float
    standings: list[TournamentStanding] = Field(default_factory=list)
    matches: list[PairwiseMatchResult] = Field(default_factory=list)


def render_candidate_comparison_brief(
    eval_res: CompanyMultiPassResult,
    fact_sheet_json: str = "{}",
) -> str:
    try:
        fs = json.loads(fact_sheet_json) if fact_sheet_json else {}
    except json.JSONDecodeError:
        fs = {}
    cycle = fs.get("cycle_and_cashflow_checks") or {}
    flags = fs.get("accounting_and_forensic_flags") or {}
    val = fs.get("valuation_and_dilution") or {}

    p1 = eval_res.pass1_rubric
    p2 = eval_res.pass2_governance
    p3 = eval_res.pass3_guidance
    p4 = eval_res.pass4_bear_case

    verified_quotes = [
        f'- [{c.doc_ref}] ({c.severity}) {c.claim} :: "{c.verbatim_quote}"'
        for c in [*p1.claims[:2], *p2.claims[:2], *p3.claims[:2]]
        if c.verified
    ]
    bear_lines = [
        f"- ({r.severity} / {r.risk_category}) {r.title}: {r.explanation} [{r.doc_ref}]"
        for r in p4.top_3_bear_risks[:3]
    ]

    lines = [
        f"ENTITY_ID: {eval_res.anon_id}",
        f"SECTOR: {fs.get('sector', 'UNKNOWN')} | TRACK: {fs.get('track', 'NON_BFSI')}",
        f"PASS1_RUBRIC_SCORE: {eval_res.pass1_score:.2f}",
        f"VERIFIED_QUOTES_PCT: {eval_res.verified_quotes_pct:.1f}%",
        f"MOAT_DURABILITY_SCORE: {p1.moat_durability_score}",
        f"PRICING_POWER_SCORE: {p1.pricing_power_score}",
        f"RPT_CLEANLINESS_SCORE: {p2.rpt_cleanliness_score}",
        f"GUIDANCE_HIT_RATE_SCORE: {p3.guidance_hit_rate_score}",
        f"DOWNSIDE_SEVERITY_SCORE: {p4.downside_severity_score}",
        (
            f"FLAGS: margin_crowding={p1.margin_cycle_crowding_flag}, "
            f"margin_vs_7y_bps={cycle.get('margin_vs_7y_avg_bps')}, "
            f"cfo_ebitda_3y={cycle.get('cfo_to_ebitda_3y')}, "
            f"sub_divergence={flags.get('subsidiary_divergence_flag')}, "
            f"dilution_flag={flags.get('governance_dilution_flag')}, "
            f"pending_dilution_pct={val.get('pending_dilution_pct')}, "
            f"narrative_drift={p3.narrative_drift_detected}"
        ),
        f"MOAT_SUMMARY: {p1.summary}",
        f"GOVERNANCE_SUMMARY: {p2.summary}",
        f"GUIDANCE_SUMMARY: {p3.summary}",
        f"BULL_SUMMARY: {p4.bull_thesis_summary}",
        "TOP_BEAR_RISKS:",
        *(bear_lines or ["- None verified"]),
        "VERIFIED_EVIDENCE:",
        *(verified_quotes or ["- None"]),
    ]
    return "\n".join(lines)


def update_elo(
    elo_a: float,
    elo_b: float,
    score_a: float,
    *,
    k_factor: float = 32.0,
) -> tuple[float, float]:
    expected_a = 1.0 / (1.0 + 10.0 ** ((elo_b - elo_a) / 400.0))
    expected_b = 1.0 - expected_a
    score_b = 1.0 - score_a
    new_a = round(elo_a + k_factor * (score_a - expected_a), 2)
    new_b = round(elo_b + k_factor * (score_b - expected_b), 2)
    return new_a, new_b


def pair_swiss_round(
    ordered_ids: list[str],
    played_pairs: set[frozenset[str]],
    bye_history: set[str],
) -> tuple[list[tuple[str, str]], str | None]:
    pool = list(ordered_ids)
    bye_id: str | None = None
    if len(pool) % 2 == 1:
        for cid in reversed(pool):
            if cid not in bye_history:
                bye_id = cid
                break
        if bye_id is None:
            bye_id = pool[-1]
        pool.remove(bye_id)

    def _backtrack(rem: list[str]) -> list[tuple[str, str]] | None:
        if not rem:
            return []
        first = rem[0]
        for idx in range(1, len(rem)):
            opp = rem[idx]
            if frozenset((first, opp)) in played_pairs:
                continue
            rest = rem[1:idx] + rem[idx + 1 :]
            tail = _backtrack(rest)
            if tail is not None:
                return [(first, opp), *tail]
        return None

    paired = _backtrack(pool)
    if paired is not None:
        return paired, bye_id

    greedy: list[tuple[str, str]] = []
    used: set[str] = set()
    for idx, first in enumerate(pool):
        if first in used:
            continue
        chosen: str | None = None
        for opp in pool[idx + 1 :]:
            if opp not in used and frozenset((first, opp)) not in played_pairs:
                chosen = opp
                break
        if chosen is None:
            for opp in pool[idx + 1 :]:
                if opp not in used:
                    chosen = opp
                    break
        if chosen is not None:
            used.add(first)
            used.add(chosen)
            greedy.append((first, chosen))
    return greedy, bye_id


def run_swapped_match(
    round_number: int,
    anon_id_a: str,
    brief_a: str,
    anon_id_b: str,
    brief_b: str,
    backend: LLMBackend,
    prompt_template: str,
    *,
    max_tokens: int = 1024,
    temperature: float = 0.0,
) -> PairwiseMatchResult:
    fwd_prompt = (
        f"{prompt_template}\n\n=== CANDIDATE A ===\n{brief_a}\n\n=== CANDIDATE B ===\n{brief_b}"
    )
    rev_prompt = (
        f"{prompt_template}\n\n=== CANDIDATE A ===\n{brief_b}\n\n=== CANDIDATE B ===\n{brief_a}"
    )

    fwd_out, _ = generate_structured_output(
        backend,
        fwd_prompt,
        PairwiseComparisonOutput,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    rev_out, _ = generate_structured_output(
        backend,
        rev_prompt,
        PairwiseComparisonOutput,
        max_tokens=max_tokens,
        temperature=temperature,
    )

    fwd_choice = (
        anon_id_a if fwd_out.winner == "A" else (anon_id_b if fwd_out.winner == "B" else "TIE")
    )
    rev_choice = (
        anon_id_b if rev_out.winner == "A" else (anon_id_a if rev_out.winner == "B" else "TIE")
    )

    if fwd_choice == rev_choice and fwd_choice == anon_id_a:
        reconciled = anon_id_a
        score_a, score_b = 1.0, 0.0
        bias = False
    elif fwd_choice == rev_choice and fwd_choice == anon_id_b:
        reconciled = anon_id_b
        score_a, score_b = 0.0, 1.0
        bias = False
    elif fwd_choice == "TIE" and rev_choice == "TIE":
        reconciled = "TIE"
        score_a, score_b = 0.5, 0.5
        bias = False
    else:
        reconciled = "TIE"
        score_a, score_b = 0.5, 0.5
        bias = True

    avg_conf = round((fwd_out.confidence + rev_out.confidence) / 2.0, 3)
    rationale = (
        f"POSITION_BIAS_SPLIT(fwd={fwd_choice}, rev={rev_choice}); {fwd_out.rationale}"
        if bias
        else fwd_out.rationale
    )
    return PairwiseMatchResult(
        round_number=round_number,
        anon_id_a=anon_id_a,
        anon_id_b=anon_id_b,
        forward_winner=fwd_choice,
        reverse_winner=rev_choice,
        reconciled_winner=reconciled,
        score_a=score_a,
        score_b=score_b,
        position_bias_detected=bias,
        confidence=avg_conf,
        rationale=rationale,
    )


def run_swiss_tournament(
    entrants: list[CompanyMultiPassResult],
    fact_sheets_by_ticker: dict[str, str],
    backend: LLMBackend,
    cfg: QualitativeConfig,
    *,
    num_rounds: int | None = None,
    finalist_count: int | None = None,
) -> TournamentResult:
    if not entrants:
        return TournamentResult(
            rounds_played=0,
            total_matches=0,
            position_bias_splits=0,
            position_bias_rate=0.0,
        )

    keep_finalists = finalist_count if finalist_count is not None else cfg.finalist_count
    standings_map: dict[str, TournamentStanding] = {
        e.anon_id: TournamentStanding(
            ticker=e.ticker,
            anon_id=e.anon_id,
            elo=cfg.tournament_initial_elo,
            pass1_score=e.pass1_score,
        )
        for e in entrants
    }
    briefs: dict[str, str] = {
        e.anon_id: render_candidate_comparison_brief(e, fact_sheets_by_ticker.get(e.ticker, "{}"))
        for e in entrants
    }

    if len(entrants) == 1:
        only = next(iter(standings_map.values())).model_copy(
            update={"final_rank": 1, "is_finalist": keep_finalists >= 1}
        )
        return TournamentResult(
            rounds_played=0,
            total_matches=0,
            position_bias_splits=0,
            position_bias_rate=0.0,
            standings=[only],
        )

    prompt_template = load_prompt_template(cfg.prompts_dir, "pairwise_compare.txt")
    desired_rounds = num_rounds if num_rounds is not None else cfg.tournament_rounds
    effective_rounds = min(max(1, desired_rounds), max(1, len(entrants) - 1))

    played_pairs: set[frozenset[str]] = set()
    bye_history: set[str] = set()
    all_matches: list[PairwiseMatchResult] = []

    for round_num in range(1, effective_rounds + 1):
        ordered_ids = [
            s.anon_id
            for s in sorted(
                standings_map.values(),
                key=lambda item: (-item.elo, -item.pass1_score, item.anon_id),
            )
        ]
        pairs, bye_id = pair_swiss_round(ordered_ids, played_pairs, bye_history)
        if bye_id is not None:
            bye_history.add(bye_id)

        for id_a, id_b in pairs:
            played_pairs.add(frozenset((id_a, id_b)))
            try:
                match = run_swapped_match(
                    round_num,
                    id_a,
                    briefs[id_a],
                    id_b,
                    briefs[id_b],
                    backend,
                    prompt_template,
                    max_tokens=min(1024, cfg.mlx_max_tokens),
                    temperature=cfg.mlx_temperature,
                )
            except Exception as exc:
                match = PairwiseMatchResult(
                    round_number=round_num,
                    anon_id_a=id_a,
                    anon_id_b=id_b,
                    forward_winner="TIE",
                    reverse_winner="TIE",
                    reconciled_winner="TIE",
                    score_a=0.5,
                    score_b=0.5,
                    position_bias_detected=False,
                    confidence=0.0,
                    rationale=f"MATCH_ERROR: {str(exc)[:180]}",
                )
            all_matches.append(match)

            st_a = standings_map[id_a]
            st_b = standings_map[id_b]
            new_elo_a, new_elo_b = update_elo(
                st_a.elo,
                st_b.elo,
                match.score_a,
                k_factor=cfg.tournament_k_factor,
            )
            st_a.elo = new_elo_a
            st_b.elo = new_elo_b
            st_a.matches_played += 1
            st_b.matches_played += 1
            if match.score_a == 1.0:
                st_a.wins += 1.0
                st_b.losses += 1.0
            elif match.score_b == 1.0:
                st_b.wins += 1.0
                st_a.losses += 1.0
            else:
                st_a.ties += 1.0
                st_b.ties += 1.0

    ranked = sorted(
        standings_map.values(),
        key=lambda item: (-item.elo, -item.wins, -item.pass1_score, item.anon_id),
    )
    final_standings: list[TournamentStanding] = []
    for rank, st in enumerate(ranked, start=1):
        final_standings.append(
            st.model_copy(update={"final_rank": rank, "is_finalist": rank <= keep_finalists})
        )

    bias_splits = sum(1 for m in all_matches if m.position_bias_detected)
    total_matches = len(all_matches)
    bias_rate = round((bias_splits / total_matches) * 100.0, 2) if total_matches > 0 else 0.0

    return TournamentResult(
        rounds_played=effective_rounds,
        total_matches=total_matches,
        position_bias_splits=bias_splits,
        position_bias_rate=bias_rate,
        standings=final_standings,
        matches=all_matches,
    )
