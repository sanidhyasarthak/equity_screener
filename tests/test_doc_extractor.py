from __future__ import annotations

import builtins
import json
import sys
import types
from pathlib import Path

import pytest

from src.ingestion.doc_fetcher import FetchedDocument
from src.qualitative.doc_extractor import (
    assemble_dossier,
    estimate_tokens,
    extract_annual_report_sections,
    extract_concall_sections,
    extract_investor_ppt_sections,
    extract_text_from_file,
    strip_boilerplate,
)


def test_strip_boilerplate_removes_csr_brsr_agm_and_keeps_core_sections() -> None:
    raw = """
Page 1 of 120
Management Discussion and Analysis
Demand for high-voltage transformers accelerated across domestic utilities.

Corporate Social Responsibility Report
The company spent Rs 4.2 crore on rural school sanitation programs.

Business Responsibility and Sustainability Report
Scope 2 emissions totaled 14,200 tCO2e during the financial year.

Independent Auditor's Report
Key Audit Matters included revenue recognition on turnkey EPC contracts.

Notice of Annual General Meeting
Notice is hereby given that the 34th AGM will be held via video conferencing.

Proxy Form
Pursuant to section 105(6) of the Companies Act.

Note 38 Related Party Transactions
Sales to associate entity stood at Rs 18.5 crore on arm's length basis.
"""
    cleaned = strip_boilerplate(raw)
    assert "high-voltage transformers" in cleaned
    assert "Key Audit Matters" in cleaned
    assert "Related Party Transactions" in cleaned
    assert "rural school sanitation" not in cleaned
    assert "Scope 2 emissions" not in cleaned
    assert "34th AGM" not in cleaned
    assert "section 105(6)" not in cleaned
    assert "Page 1 of 120" not in cleaned


def test_extract_annual_report_sections_and_priorities() -> None:
    raw = """
Management Discussion and Analysis
EBITDA margin expanded 180 bps driven by export mix.

Independent Auditor's Report
Unmodified opinion issued. CARO 2020 reveals no disputed statutory dues.

Related Party Transactions
Remuneration to KMP was Rs 6.4 crore.

Contingent Liabilities and Commitments
Disputed income tax demands aggregate Rs 12.1 crore.
"""
    sections = extract_annual_report_sections(raw, "FY26 AR")
    by_name = {s.section_name: s for s in sections}
    assert set(by_name) == {
        "AUDITOR_REPORT_CARO_KAM",
        "RELATED_PARTY_TRANSACTIONS",
        "CONTINGENT_LIABILITIES",
        "MD&A",
    }
    assert by_name["AUDITOR_REPORT_CARO_KAM"].priority == 1
    assert by_name["RELATED_PARTY_TRANSACTIONS"].priority == 1
    assert by_name["CONTINGENT_LIABILITIES"].priority == 1
    assert by_name["MD&A"].priority == 2
    assert by_name["MD&A"].header == "[DOC: FY26 AR | SECTION: MD&A]"


def test_extract_concall_splits_qa_and_prioritizes_qa() -> None:
    transcript = """
Management Opening Remarks
Good evening everyone. Revenue grew 22 percent year on year in Q2 FY27.

Moderator: We will now begin the question-and-answer session.
Analyst A: Can you comment on working capital days and order book margins?
CFO: Receivable days improved from 68 to 54 days and margins remain resilient.
"""
    recent = extract_concall_sections(transcript, "Q2 FY27 Concall", recency_rank=0)
    older = extract_concall_sections(transcript, "Q4 FY26 Concall", recency_rank=3)

    recent_by_name = {s.section_name: s for s in recent}
    older_by_name = {s.section_name: s for s in older}
    assert recent_by_name["Q&A"].priority == 1
    assert recent_by_name["PREPARED_REMARKS"].priority == 3
    assert older_by_name["Q&A"].priority == 2
    assert "Receivable days improved" in recent_by_name["Q&A"].text
    assert "Revenue grew 22 percent" in recent_by_name["PREPARED_REMARKS"].text


def test_extract_investor_ppt_strips_safe_harbor_and_thank_you() -> None:
    ppt = """
--- Slide 1 ---
Safe Harbor Statement
This presentation contains forward-looking statements and carries no representation or warranty.

--- Slide 2 ---
Capacity Expansion Update
New plant commissioning in Q3 FY27 adds 40,000 MTPA capacity with Rs 240 crore capex.

--- Slide 3 ---
Thank you for your time.
"""
    sections = extract_investor_ppt_sections(ppt, "Q2 FY27 Investor PPT")
    assert len(sections) == 1
    assert "40,000 MTPA" in sections[0].text
    assert "forward-looking statements" not in sections[0].text
    assert "Thank you" not in sections[0].text


def test_assemble_dossier_budget_modes_and_qa_retention() -> None:
    para_qa = "Analyst asked about gross margin sustainability and pricing power. " * 140
    para_remarks = "Opening remarks repeated historical corporate milestones. " * 160
    doc = FetchedDocument(
        ticker="TESTCO",
        doc_id="d1",
        doc_type="concall",
        period_label="Q2 FY27 Concall",
        source="local",
        raw_text=(
            f"Management Opening Remarks\n{para_remarks}\n\n"
            f"Moderator: We will now begin the question-and-answer session.\n{para_qa}"
        ),
    )

    truncated = assemble_dossier(
        "TESTCO",
        [doc],
        fact_sheet_tokens=200,
        token_budget_min=500,
        token_budget_max=1800,
    )
    assert truncated.budget_status == "TRUNCATED_TO_MAX"
    assert truncated.was_truncated is True
    assert truncated.total_tokens + 200 <= 1800
    assert "[DOC: Q2 FY27 Concall | SECTION: Q&A]" in truncated.markdown
    assert "[... TRUNCATED TO TOKEN BUDGET ...]" in truncated.markdown

    short_doc = FetchedDocument(
        ticker="TESTCO",
        doc_id="d2",
        doc_type="credit_rating",
        period_label="FY26 Credit Rating",
        source="local",
        raw_text="Stable outlook supported by healthy cash accruals and low leverage.",
    )
    below = assemble_dossier(
        "TESTCO",
        [short_doc],
        fact_sheet_tokens=100,
        token_budget_min=25000,
        token_budget_max=50000,
    )
    assert below.budget_status == "BELOW_MIN_BUDGET"
    assert any("BELOW_MIN_TOKEN_BUDGET" in w for w in below.warnings)

    exact_tokens = estimate_tokens(below.markdown) + 100
    within = assemble_dossier(
        "TESTCO",
        [short_doc],
        fact_sheet_tokens=100,
        token_budget_min=exact_tokens,
        token_budget_max=exact_tokens + 200,
    )
    assert within.budget_status == "WITHIN_BUDGET"


def test_extract_text_from_json_and_pdf_mocked_and_missing_fitz(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    json_path = tmp_path / "doc.json"
    json_path.write_text(
        json.dumps({"data": {"pages": [{"text": "Page one"}, {"text": "Page two"}]}}),
        encoding="utf-8",
    )
    assert extract_text_from_file(json_path) == "Page one\n\nPage two"

    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 dummy")

    class _FakeTable:
        def extract(self) -> list[list[str]]:
            return [["Metric", "FY26"], ["Debt", "120"]]

    class _FakeTablesResult:
        def __init__(self) -> None:
            self.tables = [_FakeTable()]

    class _FakePage:
        def get_text(self, mode: str) -> str:
            assert mode == "text"
            return "PDF body narrative."

        def find_tables(self) -> _FakeTablesResult:
            return _FakeTablesResult()

    class _FakeDoc:
        def __enter__(self) -> _FakeDoc:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def __iter__(self):
            return iter([_FakePage()])

    fake_fitz = types.ModuleType("fitz")
    fake_fitz.open = lambda _: _FakeDoc()
    monkeypatch.setitem(sys.modules, "fitz", fake_fitz)
    extracted = extract_text_from_file(pdf_path)
    assert "PDF body narrative." in extracted
    assert "| Metric | FY26 |" in extracted
    assert "| Debt | 120 |" in extracted

    monkeypatch.delitem(sys.modules, "fitz", raising=False)
    real_import = builtins.__import__

    def _blocked_import(name: str, *args, **kwargs):
        if name == "fitz":
            raise ImportError("no fitz")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    with pytest.raises(RuntimeError, match="uv sync --extra qualitative"):
        extract_text_from_file(pdf_path)
