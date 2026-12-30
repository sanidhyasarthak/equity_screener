from __future__ import annotations

from src.qualitative.anonymizer import (
    EntitySpec,
    anonymize_text,
    assign_anonymous_ids,
    audit_anonymization_leakage,
    build_anonymization_map,
    deanonymize_text,
)


def test_assign_anonymous_ids_deterministic_and_rank_decoupled() -> None:
    tickers = ["ASTRAL", "DIVISLAB", "COFORGE", "AUBANK", "CHOLAFIN", "SBILIFE"]
    first = assign_anonymous_ids("FY27_Q3", tickers)
    second = assign_anonymous_ids("FY27_Q3", list(reversed(tickers)))
    other_q = assign_anonymous_ids("FY27_Q4", tickers)

    assert first == second
    assert len(set(first.values())) == len(tickers)
    assert all(val.startswith("COMPANY_") for val in first.values())
    assert [first[t] for t in sorted(tickers)] != sorted(first.values())
    assert first != other_q


def test_anonymize_redacts_entities_identifiers_and_preserves_doc_headers() -> None:
    spec = EntitySpec(
        ticker="ASTRAL",
        company_name="Astral Limited",
        isin="INE006I01046",
        promoters=["Mr. Sandeep Engineer"],
        brands=["Bondtite"],
        subsidiaries=["Seal It Services Limited"],
        domains=["astralpipes.com"],
    )
    amap = build_anonymization_map("FY27_Q3", "COMPANY_07", spec)
    raw = (
        "[DOC: FY26 AR | SECTION: MD&A]\n"
        "Astral Limited (NSE: ASTRAL, ISIN INE006I01046, CIN L25200GJ1996PLC029134) "
        "is led by Mr. Sandeep Engineer. Engineer highlighted strong Bondtite sales and "
        "recovery at Seal It Services Limited. Contact investor@astralpipes.com or visit "
        "https://www.astralpipes.com/investors and astralpipes.com."
    )
    blinded = anonymize_text(raw, amap, spec)

    assert "[DOC: FY26 AR | SECTION: MD&A]" in blinded
    assert "COMPANY_07" in blinded
    assert "PROMOTER_1" in blinded
    assert "BRAND_1" in blinded
    assert "SUBSIDIARY_1" in blinded
    assert "[REDACTED_ISIN]" in blinded
    assert "[REDACTED_CIN]" in blinded
    assert "[REDACTED_EMAIL]" in blinded
    assert "[REDACTED_URL]" in blinded
    assert audit_anonymization_leakage(blinded, spec) == []

    restored = deanonymize_text(blinded, amap)
    assert "ASTRAL" in restored or "Astral Limited" in restored
    assert "Sandeep Engineer" in restored
    assert "Bondtite" in restored


def test_short_ticker_uses_case_sensitive_word_boundary() -> None:
    spec = EntitySpec(ticker="BEL", company_name="Bharat Electronics Limited")
    amap = build_anonymization_map("FY27_Q3", "COMPANY_03", spec)
    raw = "BEL delivered margin gains below expectations while labels remained intact."
    blinded = anonymize_text(raw, amap, spec)

    assert blinded.startswith("COMPANY_03 delivered")
    assert "below expectations" in blinded
    assert "labels remained intact" in blinded
    assert audit_anonymization_leakage(blinded, spec) == []


def test_audit_anonymization_leakage_catches_missed_mentions() -> None:
    spec = EntitySpec(
        ticker="COFORGE",
        company_name="Coforge Limited",
        isin="INE591G01017",
        promoters=["Sudhir Singh"],
        brands=["Quasar"],
        domains=["coforge.com"],
    )
    leaks = audit_anonymization_leakage(
        "Unredacted mention of COFORGE, Sudhir Singh, and coforge.com",
        spec,
    )
    assert "TICKER:COFORGE" in leaks
    assert "PROMOTER:Sudhir Singh" in leaks
    assert "DOMAIN:coforge.com" in leaks
