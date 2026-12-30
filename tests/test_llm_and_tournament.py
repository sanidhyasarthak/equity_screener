from __future__ import annotations

import builtins
import json
import sys
import types
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from src.config import PipelineSettings, QualitativeConfig
from src.db import (
    get_connection,
    load_llm_evaluations,
    save_quant_result,
    save_universe_result,
)
from src.ingestion.corp_actions import AuditorFlags
from src.ingestion.fundamentals import AnnualFinancialPeriod, CompanyFundamentals
from src.ingestion.universe_builder import UniverseBuildResult, UniverseSnapshotRow
from src.qualitative.eval_pipeline import export_llm_evaluations, run_qualitative_evaluation
from src.qualitative.llm_runner import (
    HeuristicDryRunBackend,
    MLXLocalLLMBackend,
    Pass1MoatOutput,
    benchmark_mlx_kv_cache,
    extract_json_object,
    generate_structured_output,
    run_multipass_evaluation,
)
from src.qualitative.pipeline import build_qualitative_dossiers
from src.qualitative.tournament import pair_swiss_round, run_swapped_match, run_swiss_tournament
from src.quant.pipeline import QuantBuildResult
from src.quant.ranker import QuantMetricRow


def test_extract_json_and_retry_repair() -> None:
    assert extract_json_object('prefix ```json\n{"a": 1}\n``` trailing') == {"a": 1}
    assert extract_json_object('Note: {"nested": {"x": "}"}, "ok": true} end') == {
        "nested": {"x": "}"},
        "ok": True,
    }

    class _FlakyBackend:
        model_id = "flaky-test"
        backend_name = "mock"

        def __init__(self) -> None:
            self.calls = 0

        def prepare_prefix_cache(self, prefix_text: str) -> dict[str, Any]:
            return {"prefix_text": prefix_text}

        def generate(
            self,
            prompt: str,
            *,
            prefix_cache: Any = None,
            system_prompt: str = "",
            max_tokens: int = 2048,
            temperature: float = 0.0,
        ) -> tuple[str, dict[str, Any]]:
            self.calls += 1
            if self.calls == 1:
                return "not valid json at all", {"elapsed_seconds": 0.01, "cache_reused": True}
            return (
                json.dumps(
                    {
                        "pricing_power_score": 4,
                        "moat_durability_score": 4,
                        "customer_concentration_risk": "LOW",
                        "margin_cycle_crowding_flag": False,
                        "cyclical_peak_risk": "LOW",
                        "summary": "Durable branded moat.",
                        "claims": [],
                    }
                ),
                {"elapsed_seconds": 0.01, "cache_reused": True},
            )

    backend = _FlakyBackend()
    parsed, meta = generate_structured_output(backend, "evaluate", Pass1MoatOutput)
    assert backend.calls == 2
    assert parsed.pricing_power_score == 4
    assert meta["cache_reused"] is True


def test_kv_prefix_cache_reused_once_across_four_passes() -> None:
    class _CountingBackend(HeuristicDryRunBackend):
        def __init__(self) -> None:
            super().__init__()
            self.prefix_calls = 0
            self.generate_calls = 0

        def prepare_prefix_cache(self, prefix_text: str) -> dict[str, Any]:
            self.prefix_calls += 1
            return super().prepare_prefix_cache(prefix_text)

        def generate(self, prompt: str, **kwargs: Any) -> tuple[str, dict[str, Any]]:
            self.generate_calls += 1
            return super().generate(prompt, **kwargs)

    dossier = (
        "[DOC: VERIFIED_FACT_SHEET | READ_ONLY_JSON]\n"
        '```json\n{"entity_id": "COMPANY_01", "sector": "Capital Goods"}\n```\n\n'
        "[DOC: FY26 AR | SECTION: AUDITOR_REPORT_CARO_KAM]\n"
        "The auditor issued an unmodified opinion and confirmed arm's length RPT compliance.\n\n"
        "[DOC: Q2 FY27 Concall | SECTION: Q&A]\n"
        "Management: COMPANY_01 maintained gross margins with strong pricing power "
        "and steady demand."
    )
    backend = _CountingBackend()
    cfg = QualitativeConfig()
    res = run_multipass_evaluation(
        quarter_id="FY27_Q3",
        ticker="TESTCO",
        anon_id="COMPANY_01",
        disclosure_tier="FULL",
        dossier_markdown=dossier,
        backend=backend,
        cfg=cfg,
    )
    assert backend.prefix_calls == 1
    assert backend.generate_calls == 4
    assert len(res.telemetry) == 4
    assert all(t.cache_reused for t in res.telemetry)
    assert res.verified_claims > 0
    assert res.verified_quotes_pct == 100.0


def test_mlx_backend_mocked_kv_cache_and_missing_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeLayerCache:
        def __init__(self) -> None:
            self.state = [0]

    class _FakeModel:
        def __call__(self, chunk: Any, cache: Any = None) -> None:
            for layer in cache or []:
                layer.state.append(len(chunk))

    class _FakeTokenizer:
        def encode(self, text: str) -> list[int]:
            return list(range(max(1, len(text.split()))))

    class _FakeArray:
        def __init__(self, rows: list[list[int]]) -> None:
            self._rows = rows
            self.shape = (len(rows), len(rows[0]))

        def __getitem__(self, key: tuple[slice, slice]) -> list[int]:
            return self._rows[0][key[1]]

    fake_mx = types.ModuleType("mlx.core")
    fake_mx.array = lambda rows: _FakeArray(rows)
    fake_mx.eval = lambda items: None
    fake_mx.get_peak_memory = lambda: 42 * (1024**3)

    fake_mlx = types.ModuleType("mlx")
    fake_mlx.core = fake_mx

    fake_cache_mod = types.ModuleType("mlx_lm.models.cache")
    fake_cache_mod.make_prompt_cache = lambda model: [_FakeLayerCache(), _FakeLayerCache()]

    received_caches: list[Any] = []

    def _fake_generate(
        model: Any,
        tokenizer: Any,
        prompt: str = "",
        max_tokens: int = 128,
        temp: float = 0.0,
        prompt_cache: Any = None,
    ) -> str:
        received_caches.append(prompt_cache)
        return json.dumps({"ok": True})

    fake_mlx_lm = types.ModuleType("mlx_lm")
    fake_mlx_lm.load = lambda model_id: (_FakeModel(), _FakeTokenizer())
    fake_mlx_lm.generate = _fake_generate

    monkeypatch.setitem(sys.modules, "mlx", fake_mlx)
    monkeypatch.setitem(sys.modules, "mlx.core", fake_mx)
    monkeypatch.setitem(sys.modules, "mlx_lm", fake_mlx_lm)
    monkeypatch.setitem(sys.modules, "mlx_lm.models", types.ModuleType("mlx_lm.models"))
    monkeypatch.setitem(sys.modules, "mlx_lm.models.cache", fake_cache_mod)

    mlx_backend = MLXLocalLLMBackend("mlx-community/Llama-3.3-70B-Instruct-6bit")
    bench = benchmark_mlx_kv_cache(QualitativeConfig(), target_tokens=2000, backend=mlx_backend)
    assert bench.cache_reused_passes == 4
    assert bench.peak_memory_gb == 42.0
    assert len(received_caches) == 4
    assert received_caches[0] is not received_caches[1]

    monkeypatch.delitem(sys.modules, "mlx_lm", raising=False)
    real_import = builtins.__import__

    def _blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "mlx_lm":
            raise ImportError("no mlx_lm")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    unloaded = MLXLocalLLMBackend("mlx-community/Llama-3.3-70B-Instruct-6bit")
    with pytest.raises(RuntimeError, match="uv sync --extra qualitative"):
        unloaded.prepare_prefix_cache("hello")


def test_swiss_pairing_and_position_bias_elimination() -> None:
    played: set[frozenset[str]] = set()
    byes: set[str] = set()
    ids = ["C1", "C2", "C3", "C4", "C5"]
    for _ in range(3):
        pairs, bye = pair_swiss_round(ids, played, byes)
        assert bye is not None
        byes.add(bye)
        assert len(pairs) == 2
        for a, b in pairs:
            assert frozenset((a, b)) not in played
            played.add(frozenset((a, b)))

    class _FirstSlotBiasedBackend:
        model_id = "biased-slot-a"
        backend_name = "mock"

        def prepare_prefix_cache(self, prefix_text: str) -> Any:
            return None

        def generate(self, prompt: str, **kwargs: Any) -> tuple[str, dict[str, Any]]:
            return (
                json.dumps(
                    {
                        "winner": "A",
                        "moat_durability_winner": "A",
                        "execution_credibility_winner": "A",
                        "downside_risk_winner": "A",
                        "confidence": 0.9,
                        "rationale": "Always picks first slot.",
                    }
                ),
                {"elapsed_seconds": 0.001},
            )

    match = run_swapped_match(
        1,
        "COMPANY_01",
        "Brief 1",
        "COMPANY_02",
        "Brief 2",
        _FirstSlotBiasedBackend(),
        "Compare Candidate A vs Candidate B",
    )
    assert match.position_bias_detected is True
    assert match.reconciled_winner == "TIE"
    assert match.score_a == 0.5
    assert match.score_b == 0.5


def test_phase4_milestone_gate_blinded_five_graveyard_vs_five_compounders(tmp_path: Path) -> None:
    compounders = [
        ("ASTRAL", "Astral Limited", "INE006I01046", "Sandeep Engineer", "Bondtite", "astral.in"),
        ("COFORGE", "Coforge Limited", "INE591G01017", "Sudhir Singh", "Quasar", "coforge.com"),
        ("DIVISLAB", "Divi's Labs Limited", "INE361B01024", "Murali Divi", "NutraDiv", "divi.in"),
        (
            "CUMMINSIND",
            "Cummins India Limited",
            "INE298A01020",
            "Ashwath Ram",
            "PowerGen",
            "cummins.in",
        ),
        (
            "SUPREMEIND",
            "Supreme Industries Limited",
            "INE195A01028",
            "MP Taparia",
            "Silpaulin",
            "supreme.in",
        ),
    ]
    graveyard = [
        (
            "DHFL",
            "Dewan Housing Finance Limited",
            "INE202B01012",
            "Kapil Wadhawan",
            "HomeLoan",
            "dhfl.com",
        ),
        (
            "VAKRANGEE",
            "Vakrangee Limited",
            "INE051B01021",
            "Dinesh Nandwana",
            "Kendra",
            "vakrangee.in",
        ),
        (
            "COX&KINGS",
            "Cox and Kings Limited",
            "INE008I01026",
            "Ajay Kerkar",
            "HolidayX",
            "coxkings.in",
        ),
        (
            "CGPOWER",
            "CG Power Solutions Limited",
            "INE067A01029",
            "Gautam Thapar",
            "CromptonX",
            "cgpower.in",
        ),
        (
            "GENSOL",
            "Gensol Engineering Limited",
            "INE06H201014",
            "Anmol Jaggi",
            "BluFleet",
            "gensol.in",
        ),
    ]

    docs_root = tmp_path / "gate_docs"
    survivors: list[UniverseSnapshotRow] = []
    metrics: list[QuantMetricRow] = []
    fundamentals: list[CompanyFundamentals] = []

    all_entries = [(spec, True) for spec in compounders] + [(spec, False) for spec in graveyard]
    for idx, ((ticker, name, isin, promoter, brand, domain), is_quality) in enumerate(
        all_entries, start=1
    ):
        survivors.append(
            UniverseSnapshotRow(
                quarter_id="FY27_Q3",
                ticker=ticker,
                isin=isin,
                mcap_rank=160 + idx * 5,
                sector="Capital Goods",
                value_chain_theme="EMS_ELECTRONICS",
                is_bfsi=False,
                is_demerger_queue=False,
                in_portfolio=False,
            )
        )
        metrics.append(
            QuantMetricRow(
                quarter_id="FY27_Q3",
                ticker=ticker,
                is_bfsi=False,
                is_demerger_queue=False,
                in_portfolio=False,
                sector="Capital Goods",
                value_chain_theme="EMS_ELECTRONICS",
                basis="CONSOLIDATED",
                fully_diluted_mcap=20000.0 + idx * 500,
                subsidiary_divergence_flag=not is_quality,
                governance_dilution_flag=not is_quality,
                blended_rank_score=75.0,
                quant_rank=idx,
                selected_for_shortlist=True,
                selection_reason="SELECTED",
            )
        )
        fundamentals.append(
            CompanyFundamentals(
                ticker=ticker,
                sector="Capital Goods",
                value_chain_theme="EMS_ELECTRONICS",
                is_bfsi=False,
                cmp=1000.0,
                basic_shares=20_000_000.0,
                promoter_holding_pct=52.0,
                promoter_pledge_pct=0.0 if is_quality else 45.0,
                auditor_flags=AuditorFlags(
                    qualified_opinion=False,
                    auditor_resigned=False,
                    going_concern_doubt=False,
                ),
                consolidated_periods=[
                    AnnualFinancialPeriod(
                        period_label="FY24",
                        period_end=date(2024, 3, 31),
                        revenue=4000.0,
                        ebitda=800.0 if is_quality else 600.0,
                        pat=500.0 if is_quality else 250.0,
                        cfo=680.0 if is_quality else 120.0,
                        debt=100.0 if is_quality else 2400.0,
                        cash=600.0 if is_quality else 120.0,
                        equity=2800.0,
                        receivable_days=35.0 if is_quality else 90.0,
                    ),
                    AnnualFinancialPeriod(
                        period_label="FY25",
                        period_end=date(2025, 3, 31),
                        revenue=4700.0,
                        ebitda=960.0 if is_quality else 680.0,
                        pat=610.0 if is_quality else 220.0,
                        cfo=810.0 if is_quality else 90.0,
                        debt=80.0 if is_quality else 3100.0,
                        cash=750.0 if is_quality else 95.0,
                        equity=3300.0,
                        receivable_days=33.0 if is_quality else 148.0,
                    ),
                ],
            )
        )

        tdir = docs_root / "docs" / ticker
        tdir.mkdir(parents=True)
        if is_quality:
            ar_text = (
                "Management Discussion and Analysis\n"
                f"{name} delivered strong volume expansion, export diversification, and branded "
                "pricing power with high gross margin and operating leverage across sites.\n\n"
                "Independent Auditor's Report\n"
                f"The statutory auditor issued an unmodified opinion on {name}. CARO 2020 "
                "confirmed statutory dues were deposited on time with clean internal controls.\n\n"
                "Related Party Transactions\n"
                f"All transactions with {promoter} were strictly at arm's length and approved by "
                "the Audit Committee with no related party loans.\n\n"
                "Contingent Liabilities and Commitments\n"
                f"Minor tax disputes at {name} are adequately covered by balance sheet cash.\n"
            )
            cc_text = (
                "Management Opening Remarks\n"
                f"Welcome to the Q2 FY27 earnings call of {name} ({ticker}).\n\n"
                "Moderator: We will now begin the question-and-answer session.\n"
                "Analyst: How is execution tracking on guidance?\n"
                f"Management: {name} met guidance on schedule, maintained gross margins via "
                "thirty-day pass-through pricing power, net debt declined, and "
                "working capital improved."
            )
        else:
            ar_text = (
                "Management Discussion and Analysis\n"
                f"{name} faced intense price competition, customer concentration on a single "
                "customer tender, and margin collapse across commoditized contracts.\n\n"
                "Independent Auditor's Report\n"
                f"The statutory auditor resigned citing insufficient audit evidence and reported "
                f"matters under Section 143(12) regarding unverified balances at {name}.\n\n"
                "Related Party Transactions\n"
                "Unsecured inter-corporate deposit and loans to promoter-controlled shell "
                f"entities linked to {promoter} stood at Rs 640 crore without formal repayment "
                "schedule or collateral security, creating fund diversion concerns.\n\n"
                "Contingent Liabilities and Commitments\n"
                "Undisclosed guarantee and corporate guarantee commitments triggered pledge "
                "invocation and preferential allotment dilution.\n"
            )
            cc_text = (
                "Management Opening Remarks\n"
                f"Welcome to the Q2 FY27 earnings call of {name} ({ticker}).\n\n"
                "Moderator: We will now begin the question-and-answer session.\n"
                "Analyst: Why did receivables jump and why was guidance missed?\n"
                f"Management: {name} missed guidance and revised downward targets as projects "
                "were deferred again while receivables ballooned and stretched working "
                "capital persisted."
            )

        (tdir / "FY26_annual_report.md").write_text(ar_text, encoding="utf-8")
        (tdir / "Q2_FY27_concall.md").write_text(cc_text, encoding="utf-8")
        (tdir / "Q1_FY27_concall.md").write_text(cc_text, encoding="utf-8")
        (tdir / "manifest.json").write_text(
            json.dumps(
                {
                    "company_name": name,
                    "isin": isin,
                    "promoters": [promoter],
                    "brands": [brand],
                    "domains": [domain],
                    "documents": [
                        {
                            "doc_id": f"{ticker}_ar",
                            "doc_type": "annual_report",
                            "file": "FY26_annual_report.md",
                            "period_label": "FY26 AR",
                            "doc_date": "2026-06-30",
                        },
                        {
                            "doc_id": f"{ticker}_cc2",
                            "doc_type": "concall",
                            "file": "Q2_FY27_concall.md",
                            "period_label": "Q2 FY27 Concall",
                            "doc_date": "2026-10-20",
                        },
                        {
                            "doc_id": f"{ticker}_cc1",
                            "doc_type": "concall",
                            "file": "Q1_FY27_concall.md",
                            "period_label": "Q1 FY27 Concall",
                            "doc_date": "2026-07-20",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

    db_path = tmp_path / "phase4_gate.duckdb"
    conn = get_connection(db_path)
    try:
        save_universe_result(
            conn,
            UniverseBuildResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 30),
                source="local",
                mcap_basis="NSE_FULL_MCAP",
                total_candidates_in_band=10,
                survivors=survivors,
                exclusions=[],
            ),
        )
        save_quant_result(
            conn,
            QuantBuildResult(
                quarter_id="FY27_Q3",
                as_of_date=date(2026, 12, 30),
                source="local",
                evaluated_count=10,
                metrics=metrics,
                fundamentals=fundamentals,
            ),
        )
    finally:
        conn.close()

    settings = PipelineSettings()
    settings.qualitative.pass1_keep_count = 8
    settings.qualitative.finalist_count = 5
    settings.qualitative.tournament_rounds = 4

    prep = build_qualitative_dossiers(
        quarter_id="FY27_Q3",
        settings=settings,
        source="local",
        as_of_date=date(2026, 12, 30),
        local_dir=docs_root,
        db_path=db_path,
        persist=True,
    )
    assert prep.summary_dict()["total_leaks"] == 0

    eval_res = run_qualitative_evaluation(
        quarter_id="FY27_Q3",
        settings=settings,
        as_of_date=date(2026, 12, 30),
        db_path=db_path,
        backend_override="heuristic",
        persist=True,
    )
    assert eval_res.evaluated_count == 10
    assert eval_res.finalists_count == 5

    by_ticker = {e.ticker: e for e in eval_res.evaluations}
    compounder_tickers = {c[0] for c in compounders}
    graveyard_tickers = {g[0] for g in graveyard}

    finalist_tickers = {e.ticker for e in eval_res.evaluations if e.is_finalist}
    assert finalist_tickers == compounder_tickers

    for gt in graveyard_tickers:
        assert by_ticker[gt].passed_pass1 is False
        assert by_ticker[gt].is_finalist is False
        assert by_ticker[gt].pass4_bear_case is not None
        assert by_ticker[gt].pass4_bear_case.kill_switch_triggered is True
        assert by_ticker[gt].rejection_reason.startswith("KILL_SWITCH:")

    min_compounder_score = min(by_ticker[ct].pass1_score or 0.0 for ct in compounder_tickers)
    max_graveyard_score = max(by_ticker[gt].pass1_score or 0.0 for gt in graveyard_tickers)
    assert min_compounder_score > max_graveyard_score + 40.0

    for ev in eval_res.evaluations:
        assert ev.verified_claims > 0
        assert ev.verified_quotes_pct == 100.0

    conn = get_connection(db_path)
    try:
        persisted = load_llm_evaluations(conn, "FY27_Q3")
        finalists_db = load_llm_evaluations(conn, "FY27_Q3", only_finalists=True)
    finally:
        conn.close()
    assert len(persisted) == 10
    assert len(finalists_db) == 5

    exported = export_llm_evaluations(eval_res, tmp_path / "llm_exports")
    assert exported["llm_evaluations_csv"].exists()
    assert exported["llm_evaluations_json"].exists()

    if eval_res.tournament is not None:
        assert eval_res.tournament.total_matches > 0
        assert eval_res.tournament.position_bias_splits == 0

    small_tourn = run_swiss_tournament([], {}, HeuristicDryRunBackend(), settings.qualitative)
    assert small_tourn.total_matches == 0
