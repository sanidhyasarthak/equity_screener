from __future__ import annotations

from src.qualitative.quote_verifier import (
    CitedClaim,
    verify_claims,
    verify_quote_against_dossier,
)

SAMPLE_DOSSIER = """
[DOC: VERIFIED_FACT_SHEET | READ_ONLY_JSON]
```json
{"entity_id": "COMPANY_01", "sector": "Capital Goods"}
```

[DOC: FY26 AR | SECTION: AUDITOR_REPORT_CARO_KAM]
The statutory auditor issued an unmodified opinion on COMPANY_01. Under CARO 2020,
no material discrepancies were noticed on physical verification of fixed assets.

[DOC: FY26 AR | SECTION: RELATED_PARTY_TRANSACTIONS]
Loans and advances to promoter-controlled entity SUBSIDIARY_1 stood at Rs 185 crore
without formal repayment schedule or collateral security.

[DOC: Q2 FY27 Concall | SECTION: Q&A]
Analyst: How resilient are gross margins if resin prices rebound by 15 percent?
Management: We pass through raw material cost increases within thirty days across all branded SKUs.
""".strip()


def test_exact_and_normalized_quote_verification_with_doc_ref() -> None:
    exact = verify_quote_against_dossier(
        "We pass through raw material cost increases within thirty days across all branded SKUs.",
        SAMPLE_DOSSIER,
        doc_ref="Q2 FY27 Concall",
    )
    assert exact.verified is True
    assert exact.match_mode == "EXACT"
    assert exact.match_score == 1.0
    assert exact.doc_ref_matched is True

    normalized = verify_quote_against_dossier(
        "Loans and advances to promoter\u2013controlled entity "
        "**SUBSIDIARY_1**   stood at Rs 185 crore",
        SAMPLE_DOSSIER,
        doc_ref="FY26 AR",
    )
    assert normalized.verified is True
    assert normalized.match_mode == "NORMALIZED_EXACT"
    assert normalized.doc_ref_matched is True


def test_fuzzy_quote_threshold_accepts_minor_typo_and_rejects_hallucination() -> None:
    near_match = verify_quote_against_dossier(
        "We pass through raw material cost increase within thirty days across all branded SKUs.",
        SAMPLE_DOSSIER,
        doc_ref="Q2 FY27 Concall",
        fuzzy_threshold=0.90,
    )
    assert near_match.verified is True
    assert near_match.match_mode == "FUZZY"
    assert near_match.match_score >= 0.90
    assert near_match.doc_ref_matched is True

    hallucinated = verify_quote_against_dossier(
        "Management announced a 500 crore share buyback and zero debt target by FY28.",
        SAMPLE_DOSSIER,
        doc_ref="Q2 FY27 Concall",
        fuzzy_threshold=0.90,
    )
    assert hallucinated.verified is False
    assert hallucinated.match_mode == "REJECTED"

    too_short = verify_quote_against_dossier("Rs 185 cr", SAMPLE_DOSSIER)
    assert too_short.verified is False
    assert too_short.match_mode == "REJECTED"


def test_verify_claims_discards_unverified_and_computes_ratio() -> None:
    claims = [
        CitedClaim(
            claim="Company has 30-day RM pass-through pricing power",
            verbatim_quote=(
                "We pass through raw material cost increases within thirty days "
                "across all branded SKUs."
            ),
            doc_ref="Q2 FY27 Concall",
            severity="LOW",
        ),
        CitedClaim(
            claim="Uncollateralized RPT loans to related entity",
            verbatim_quote=(
                "Loans and advances to promoter-controlled entity SUBSIDIARY_1 "
                "stood at Rs 185 crore without formal repayment schedule or collateral security."
            ),
            doc_ref="FY26 AR",
            severity="CRITICAL",
        ),
        CitedClaim(
            claim="Fabricated revenue guidance claim",
            verbatim_quote="We expect revenue to double in the next six months guaranteed.",
            doc_ref="Q2 FY27 Concall",
            severity="HIGH",
        ),
    ]
    report = verify_claims(claims, SAMPLE_DOSSIER, fuzzy_threshold=0.90)
    assert report.total_claims == 3
    assert report.verified_claims == 2
    assert report.rejected_claims == 1
    assert report.verified_quotes_pct == 66.67
    assert len(report.kept) == 2
    assert len(report.discarded) == 1
    assert all(c.verified for c in report.kept)
    assert not report.discarded[0].verified
