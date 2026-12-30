from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from src.config import PipelineSettings, TapetideConfig
from src.db import (
    get_connection,
    load_anonymization_maps,
    load_qualitative_dossiers,
    save_quant_result,
    save_universe_result,
)
from src.ingestion.doc_fetcher import (
    classify_document_type,
    fetch_documents_for_company,
    infer_period_label,
)
from src.ingestion.exchange_filings import ExchangeFilingsClient
from src.ingestion.tapetide_client import (
    StubTapetideClient,
    TapetideMCPClient,
    TapetideRESTClient,
)
from src.ingestion.universe_builder import UniverseBuildResult, UniverseSnapshotRow
from src.qualitative.anonymizer import EntitySpec, audit_anonymization_leakage
from src.qualitative.pipeline import build_qualitative_dossiers, export_qualitative_dossiers
from src.quant.pipeline import QuantBuildResult
from src.quant.ranker import QuantMetricRow


def _build_full_ar_text(name: str, ticker: str, promoter: str, brand: str, domain: str) -> str:
    mda_para = (
        f"{name} ({ticker}) delivered steady volume expansion driven by {brand} adoption, "
        f"export diversification, and operating leverage across manufacturing facilities. "
        f"Details are published at https://www.{domain}/annual-report. "
    )
    auditor_para = (
        f"The auditor issued an unmodified opinion on {name}. Under CARO 2020, "
        f"fixed asset verification was completed without material discrepancies. "
        f"Key Audit Matters focused on inventory valuation and revenue cut-off. "
    )
    rpt_para = (
        f"Transactions with {promoter} and group entities were executed at arm's length "
        f"and approved by the Audit Committee of {name}. "
    )
    cl_para = (
        f"Contingent liabilities of {name} relate mainly to pending indirect tax appeals "
        f"with bank guarantees adequately covered by cash reserves. "
    )
    return "\n\n".join(
        [
            "Management Discussion and Analysis",
            mda_para * 130,
            "Corporate Social Responsibility Report",
            "CSR outreach covered 12 villages with literacy and drinking water drives. " * 20,
            "Independent Auditor's Report",
            auditor_para * 60,
            "Related Party Transactions",
            rpt_para * 30,
            "Contingent Liabilities and Commitments",
            cl_para * 25,
        ]
    )


def _build_concall_text(name: str, ticker: str, promoter: str, quarter: str) -> str:
    opening = (
        f"Good evening everyone. Welcome to the {quarter} earnings call of {name} ({ticker}). "
        f"{promoter} will walk through key operational highlights and capital allocation. "
    ) * 45
    qa = (
        f"Analyst: Could {promoter} clarify pricing discipline and working capital trends?\n"
        f"Management: {name} maintained gross margins and expects steady demand recovery. "
    ) * 90
    return (
        f"Management Opening Remarks\n{opening}\n\n"
        f"Moderator: We will now begin the question-and-answer session.\n{qa}"
    )


def _build_ppt_text(name: str, brand: str, quarter: str) -> str:
    return (
        "--- Slide 1 ---\n"
        "Safe Harbor Statement\n"
        "This presentation contains forward-looking statements.\n\n"
        "--- Slide 2 ---\n"
        f"{quarter} Highlights for {name}\n"
        + (f"{brand} revenue mix expanded while net debt declined steadily. " * 55)
        + "\n\n--- Slide 3 ---\nThank you for your time."
    )


def test_tapetide_document_methods_stub_rest_and_mcp(tmp_path: Path) -> None:
    doc_dir = tmp_path / "documents"
    doc_dir.mkdir(parents=True)
    (doc_dir / "ASTRAL_list.json").write_text(
        json.dumps(
            {
                "documents": [
                    {
                        "document_id": "doc:ar/26",
                        "doc_type": "annual_report",
                        "title": "FY26 Annual Report",
                        "doc_date": "2026-06-30",
                    },
                    {
                        "document_id": "doc_ppt_1",
                        "doc_type": "investor_ppt",
                        "title": "Q2 FY27 Presentation",
                        "doc_date": "2026-10-20",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    (doc_dir / "doc_ar_26.json").write_text(
        json.dumps({"content": "Annual report text"}), encoding="utf-8"
    )
    stub = StubTapetideClient(fixture_dir=tmp_path)
    listed = stub.list_company_documents("ASTRAL", doc_types=["annual_report"])
    assert len(listed["documents"]) == 1
    assert stub.read_document("doc:ar/26")["content"] == "Annual report text"

    rest_cfg = TapetideConfig(
        mode="rest", fixture_dir=str(tmp_path / "rest_cache"), rate_limit_seconds=0
    )

    def _rest_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/stocks/ASTRAL/documents":
            return httpx.Response(
                200, json={"documents": [{"document_id": "d1", "doc_type": "concall"}]}
            )
        if request.url.path == "/v1/documents/d1":
            return httpx.Response(200, json={"content": "REST transcript"})
        return httpx.Response(404)

    rest_client = TapetideRESTClient(
        rest_cfg,
        token="tok",
        client=httpx.Client(
            base_url="https://api.tapetide.com", transport=httpx.MockTransport(_rest_handler)
        ),
    )
    try:
        assert rest_client.list_company_documents("ASTRAL")["documents"][0]["document_id"] == "d1"
        assert rest_client.read_document("d1")["content"] == "REST transcript"
    finally:
        rest_client.close()

    mcp_cfg = TapetideConfig(
        mode="mcp", fixture_dir=str(tmp_path / "mcp_cache"), rate_limit_seconds=0
    )

    def _mcp_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        tool = body["params"]["name"]
        payload: dict[str, Any] = (
            {"documents": [{"document_id": "m1", "doc_type": "annual_report"}]}
            if tool == "list_company_documents"
            else {"content": "MCP AR text"}
        )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            },
        )

    mcp_client = TapetideMCPClient(
        mcp_cfg,
        token="tok",
        client=httpx.Client(
            base_url="https://mcp.tapetide.com", transport=httpx.MockTransport(_mcp_handler)
        ),
    )
    try:
        assert mcp_client.list_company_documents("ASTRAL")["documents"][0]["document_id"] == "m1"
        assert mcp_client.read_document("m1")["content"] == "MCP AR text"
    finally:
        mcp_client.close()


def test_doc_fetcher_hybrid_falls_back_to_nse_and_tags_quant_only_watch(tmp_path: Path) -> None:
    assert classify_document_type("Q2 FY27 Earnings Call Transcript") == "concall"
    assert classify_document_type("Investor Presentation Q2 FY27") == "investor_ppt"
    assert classify_document_type("Annual Report 2025-26") == "annual_report"
    assert classify_document_type("CRISIL Credit Rating Rationale") == "credit_rating"
    assert infer_period_label("Annual Report 2025-26", "annual_report") == "FY26 AR"
    assert infer_period_label("Q2 FY27 Transcript", "concall") == "Q2 FY27 Concall"

    def _nse_handler(request: httpx.Request) -> httpx.Response:
        if "annual-reports" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "fromYr": "2025",
                            "toYr": "2026",
                            "fileName": "https://nsearchives.nseindia.com/ar_fy26.txt",
                        }
                    ]
                },
            )
        if "corporate-announcements" in str(request.url):
            return httpx.Response(
                200,
                json=[
                    {
                        "desc": "Earnings Call Transcript Q2 FY27",
                        "an_dt": "25-Oct-2026",
                        "attchmntFile": "https://nsearchives.nseindia.com/concall_q2.txt",
                    },
                    {
                        "desc": "Earnings Call Transcript Q1 FY27",
                        "an_dt": "25-Jul-2026",
                        "attchmntFile": "https://nsearchives.nseindia.com/concall_q1.txt",
                    },
                ],
            )
        return httpx.Response(200, text="Fetched filing body for NSE fallback.")

    exchange = ExchangeFilingsClient(
        rate_limit_seconds=0,
        client=httpx.Client(transport=httpx.MockTransport(_nse_handler)),
    )
    stub = StubTapetideClient(fixture_dir=tmp_path / "empty_tapetide")
    try:
        bundle = fetch_documents_for_company(
            "ALPHACO",
            source="hybrid",
            as_of_date=date(2026, 12, 30),
            tapetide_client=stub,
            exchange_client=exchange,
            cache_dir=tmp_path / "cache",
        )
    finally:
        exchange.close()

    assert bundle.coverage.disclosure_tier == "FULL"
    assert bundle.coverage.has_annual_report is True
    assert bundle.coverage.concall_count == 2
    assert any("TAPETIDE_STUB_FALLBACK" in note for note in bundle.notes)

    empty_bundle = fetch_documents_for_company(
        "QUIETCO",
        source="local",
        local_dir=tmp_path / "no_docs",
    )
    assert empty_bundle.coverage.disclosure_tier == "QUANT_ONLY_WATCH"
    assert "THIN_DISCLOSURE_QUANT_ONLY_WATCH" in empty_bundle.coverage.coverage_flags


def test_ten_sample_nse_tickers_milestone_gate_and_cli(tmp_path: Path) -> None:
    specs = [
        (
            "ASTRAL",
            "Astral Limited",
            "INE006I01046",
            "Sandeep Engineer",
            "Bondtite",
            "astralpipes.com",
            False,
            False,
            "FULL",
        ),
        (
            "COFORGE",
            "Coforge Limited",
            "INE591G01017",
            "Sudhir Singh",
            "Quasar",
            "coforge.com",
            False,
            False,
            "FULL",
        ),
        (
            "DIVISLAB",
            "Divi's Laboratories Limited",
            "INE361B01024",
            "Murali Divi",
            "Nutraceut",
            "divislabs.com",
            False,
            False,
            "FULL",
        ),
        (
            "CUMMINSIND",
            "Cummins India Limited",
            "INE298A01020",
            "Ashwath Ram",
            "PowerGen",
            "cumminsindia.com",
            False,
            False,
            "FULL",
        ),
        (
            "SUPREMEIND",
            "Supreme Industries Limited",
            "INE195A01028",
            "MP Taparia",
            "Silpaulin",
            "supreme.co.in",
            False,
            False,
            "FULL",
        ),
        (
            "AUBANK",
            "AU Small Finance Bank Limited",
            "INE949L01017",
            "Sanjay Agarwal",
            "AURoyale",
            "aubank.in",
            True,
            False,
            "FULL",
        ),
        (
            "CHOLAFIN",
            "Cholamandalam Investment Limited",
            "INE121A01024",
            "Vellayan Subbiah",
            "CholaOne",
            "cholamandalam.com",
            True,
            False,
            "FULL",
        ),
        (
            "ABBOTINDIA",
            "Abbott India Limited",
            "INE358A01014",
            "Vivek Kamath",
            "Thyronorm",
            "abbott.co.in",
            False,
            True,
            "FULL",
        ),
        (
            "QUIETONE",
            "Quiet One Industries Limited",
            "INE001Z01011",
            "Ramesh Rao",
            "QuietBrand",
            "quietone.in",
            False,
            False,
            "WATCH",
        ),
        (
            "QUIETTWO",
            "Quiet Two Logistics Limited",
            "INE002Z01019",
            "Suresh Nair",
            "SwiftBox",
            "quiettwo.in",
            False,
            False,
            "WATCH",
        ),
    ]

    docs_root = tmp_path / "local_docs"
    survivors: list[UniverseSnapshotRow] = []
    metrics: list[QuantMetricRow] = []
    entity_specs: dict[str, EntitySpec] = {}

    for idx, (ticker, name, isin, promoter, brand, domain, is_bfsi, is_demerger, tier) in enumerate(
        specs, 1
    ):
        entity_specs[ticker] = EntitySpec(
            ticker=ticker,
            company_name=name,
            isin=isin,
            promoters=[promoter],
            brands=[brand],
            domains=[domain],
        )
        survivors.append(
            UniverseSnapshotRow(
                quarter_id="FY27_Q3",
                ticker=ticker,
                isin=isin,
                mcap_rank=160 + idx * 5,
                sector="Financial Services" if is_bfsi else "Industrials",
                value_chain_theme="LENDING_BANKS" if is_bfsi else "EMS_ELECTRONICS",
                is_bfsi=is_bfsi,
                is_demerger_queue=is_demerger,
                in_portfolio=False,
            )
        )
        metrics.append(
            QuantMetricRow(
                quarter_id="FY27_Q3",
                ticker=ticker,
                is_bfsi=is_bfsi,
                is_demerger_queue=is_demerger,
                in_portfolio=False,
                sector="Financial Services" if is_bfsi else "Industrials",
                value_chain_theme="LENDING_BANKS" if is_bfsi else "EMS_ELECTRONICS",
                basis="CONSOLIDATED",
                fully_diluted_mcap=25000.0 + idx * 1000,
                blended_rank_score=80.0 - idx,
                quant_rank=None if is_demerger else idx,
                side_queue_rank=1 if is_demerger else None,
                selected_for_shortlist=not is_demerger,
                selection_reason="DEMERGER_SIDE_QUEUE" if is_demerger else "TOP_RANK_WITHIN_CAP",
            )
        )

        if tier == "FULL":
            tdir = docs_root / "docs" / ticker
            tdir.mkdir(parents=True)
            (tdir / "FY26_annual_report.md").write_text(
                _build_full_ar_text(name, ticker, promoter, brand, domain), encoding="utf-8"
            )
            doc_entries = [
                {
                    "doc_id": f"{ticker}_ar_26",
                    "doc_type": "annual_report",
                    "file": "FY26_annual_report.md",
                    "period_label": "FY26 AR",
                    "doc_date": "2026-06-30",
                },
                {
                    "doc_id": f"{ticker}_ppt_q2",
                    "doc_type": "investor_ppt",
                    "file": "Q2_FY27_investor_ppt.md",
                    "period_label": "Q2 FY27 Investor PPT",
                    "doc_date": "2026-10-25",
                },
            ]
            (tdir / "Q2_FY27_investor_ppt.md").write_text(
                _build_ppt_text(name, brand, "Q2 FY27"), encoding="utf-8"
            )
            for q_idx, q_label in enumerate(("Q2 FY27", "Q1 FY27", "Q4 FY26", "Q3 FY26")):
                fname = f"{q_label.replace(' ', '_')}_concall.md"
                (tdir / fname).write_text(
                    _build_concall_text(name, ticker, promoter, q_label), encoding="utf-8"
                )
                doc_entries.append(
                    {
                        "doc_id": f"{ticker}_cc_{q_idx}",
                        "doc_type": "concall",
                        "file": fname,
                        "period_label": f"{q_label} Concall",
                        "doc_date": f"2026-{10 - q_idx:02d}-15",
                    }
                )
            (tdir / "manifest.json").write_text(
                json.dumps(
                    {
                        "company_name": name,
                        "isin": isin,
                        "promoters": [promoter],
                        "brands": [brand],
                        "domains": [domain],
                        "documents": doc_entries,
                    }
                ),
                encoding="utf-8",
            )

    db_path = tmp_path / "phase3.duckdb"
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
            ),
        )
    finally:
        conn.close()

    settings = PipelineSettings()
    result = build_qualitative_dossiers(
        quarter_id="FY27_Q3",
        settings=settings,
        source="local",
        as_of_date=date(2026, 12, 30),
        local_dir=docs_root,
        db_path=db_path,
        persist=True,
    )
    summary = result.summary_dict()
    assert summary["evaluated_count"] == 10
    assert summary["full_disclosure_count"] == 8
    assert summary["quant_only_watch_count"] == 2
    assert summary["total_leaks"] == 0

    for d in result.dossiers:
        assert "[DOC: VERIFIED_FACT_SHEET | READ_ONLY_JSON]" in d.dossier_markdown
        assert audit_anonymization_leakage(d.dossier_markdown, entity_specs[d.ticker]) == []
        if d.disclosure_tier == "FULL":
            assert 25000 <= d.total_tokens <= 50000, f"{d.ticker}: {d.total_tokens}"
            assert d.budget_status == "WITHIN_BUDGET"
            assert "[DOC: FY26 AR |" in d.dossier_markdown
            assert "[DOC: Q2 FY27 Concall | SECTION: Q&A]" in d.dossier_markdown
        else:
            assert d.disclosure_tier == "QUANT_ONLY_WATCH"

    export_paths = export_qualitative_dossiers(result, tmp_path / "exports")
    assert export_paths["qualitative_dossier_manifest"].exists()
    assert export_paths["quant_only_watch"].exists()
    assert len(list(export_paths["dossiers_dir"].glob("COMPANY_*.md"))) == 10

    conn = get_connection(db_path)
    try:
        persisted = load_qualitative_dossiers(conn, "FY27_Q3")
        watch_only = load_qualitative_dossiers(conn, "FY27_Q3", disclosure_tier="QUANT_ONLY_WATCH")
        amaps = load_anonymization_maps(conn, "FY27_Q3")
    finally:
        conn.close()
    assert len(persisted) == 10
    assert len(watch_only) == 2
    assert len(amaps) == 10

    proc = subprocess.run(
        [
            sys.executable,
            "run_quarterly.py",
            "--stage",
            "dossiers",
            "--quarter",
            "FY27_Q3",
            "--source",
            "local",
            "--local-dir",
            str(docs_root),
            "--db",
            str(db_path),
            "--tickers",
            "ASTRAL,QUIETONE",
            "--export-dir",
            str(tmp_path / "cli_exports"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Stage 3 Dossier Summary" in proc.stdout
    assert (tmp_path / "cli_exports" / "qualitative_dossier_manifest.csv").exists()
    assert (tmp_path / "cli_exports" / "quant_only_watch.csv").exists()
