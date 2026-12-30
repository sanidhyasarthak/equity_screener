from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Literal

from pydantic import BaseModel, Field

SeverityLevel = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
MatchMode = Literal["EXACT", "NORMALIZED_EXACT", "FUZZY", "REJECTED"]

_DOC_HEADER_RE = re.compile(r"^\[DOC:\s*([^\]]+)\]\s*$", re.MULTILINE)
_SMART_QUOTES_TRANS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u00a0": " ",
    }
)
_MD_EMPH_RE = re.compile(r"(\*\*|__|`)")
_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[a-z0-9]+")


class CitedClaim(BaseModel):
    claim: str
    verbatim_quote: str
    doc_ref: str = ""
    severity: SeverityLevel = "MEDIUM"
    verified: bool = False
    match_score: float = 0.0
    doc_ref_matched: bool = False


class QuoteCheckResult(BaseModel):
    verified: bool
    match_score: float
    match_mode: MatchMode
    doc_ref_matched: bool = False
    matched_doc_header: str = ""


class QuoteVerificationReport(BaseModel):
    total_claims: int
    verified_claims: int
    rejected_claims: int
    verified_quotes_pct: float
    kept: list[CitedClaim] = Field(default_factory=list)
    discarded: list[CitedClaim] = Field(default_factory=list)


def normalize_quote_text(text: str) -> str:
    if not text:
        return ""
    cleaned = text.translate(_SMART_QUOTES_TRANS)
    cleaned = _MD_EMPH_RE.sub("", cleaned)
    return _WS_RE.sub(" ", cleaned).strip().lower()


def _split_dossier_sections(dossier_markdown: str) -> list[tuple[str, str]]:
    if not dossier_markdown:
        return []
    matches = list(_DOC_HEADER_RE.finditer(dossier_markdown))
    if not matches:
        return [("", dossier_markdown)]
    sections: list[tuple[str, str]] = []
    if matches[0].start() > 0:
        preamble = dossier_markdown[: matches[0].start()].strip()
        if preamble:
            sections.append(("", preamble))
    for idx, m in enumerate(matches):
        header = m.group(1).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(dossier_markdown)
        body = dossier_markdown[start:end].strip()
        sections.append((header, body))
    return sections


def _doc_ref_matches_header(doc_ref: str, header: str) -> bool:
    ref = normalize_quote_text(doc_ref)
    hdr = normalize_quote_text(header)
    if not ref or not hdr:
        return False
    if ref in hdr or hdr in ref:
        return True
    ref_tokens = set(_WORD_RE.findall(ref))
    hdr_tokens = set(_WORD_RE.findall(hdr))
    if not ref_tokens:
        return False
    overlap = len(ref_tokens & hdr_tokens) / len(ref_tokens)
    return overlap >= 0.65


def _best_fuzzy_window_score(norm_quote: str, norm_corpus: str, threshold: float) -> float:
    q_words = norm_quote.split()
    c_words = norm_corpus.split()
    if not q_words or not c_words:
        return 0.0
    if len(c_words) <= len(q_words) + 2:
        return SequenceMatcher(None, norm_quote, norm_corpus).ratio()

    q_len = len(q_words)
    q_token_set = set(_WORD_RE.findall(norm_quote))
    if not q_token_set:
        return 0.0
    min_token_overlap = max(0.50, threshold - 0.30)

    c_token_sets = [set(_WORD_RE.findall(w)) for w in c_words]
    best = 0.0
    win_sizes = tuple(sorted({max(1, q_len - 1), q_len, q_len + 1}))

    for win in win_sizes:
        if win > len(c_words):
            continue
        for start in range(len(c_words) - win + 1):
            w_tokens: set[str] = set()
            for idx in range(start, start + win):
                w_tokens.update(c_token_sets[idx])
            overlap = len(q_token_set & w_tokens) / len(q_token_set)
            if overlap < min_token_overlap:
                continue
            cand = " ".join(c_words[start : start + win])
            matcher = SequenceMatcher(None, norm_quote, cand)
            if matcher.quick_ratio() < max(best, threshold - 0.02):
                continue
            score = matcher.ratio()
            if score > best:
                best = score
                if best >= 0.995:
                    return best
    return best


def verify_quote_against_dossier(
    quote: str,
    dossier_markdown: str,
    *,
    doc_ref: str = "",
    fuzzy_threshold: float = 0.90,
    min_quote_chars: int = 12,
) -> QuoteCheckResult:
    raw_quote = (quote or "").strip()
    norm_quote = normalize_quote_text(raw_quote)
    if len(norm_quote) < min_quote_chars or not dossier_markdown:
        return QuoteCheckResult(verified=False, match_score=0.0, match_mode="REJECTED")

    sections = _split_dossier_sections(dossier_markdown)

    for header, body in sections:
        if raw_quote and raw_quote in body:
            return QuoteCheckResult(
                verified=True,
                match_score=1.0,
                match_mode="EXACT",
                doc_ref_matched=_doc_ref_matches_header(doc_ref, header),
                matched_doc_header=header,
            )

    if raw_quote and raw_quote in dossier_markdown:
        return QuoteCheckResult(
            verified=True,
            match_score=1.0,
            match_mode="EXACT",
            doc_ref_matched=False,
            matched_doc_header="",
        )

    for header, body in sections:
        if norm_quote in normalize_quote_text(body):
            return QuoteCheckResult(
                verified=True,
                match_score=1.0,
                match_mode="NORMALIZED_EXACT",
                doc_ref_matched=_doc_ref_matches_header(doc_ref, header),
                matched_doc_header=header,
            )

    norm_full = normalize_quote_text(dossier_markdown)
    if norm_quote in norm_full:
        return QuoteCheckResult(
            verified=True,
            match_score=1.0,
            match_mode="NORMALIZED_EXACT",
            doc_ref_matched=False,
            matched_doc_header="",
        )

    best_score = 0.0
    best_header = ""
    for header, body in sections:
        score = _best_fuzzy_window_score(norm_quote, normalize_quote_text(body), fuzzy_threshold)
        if score > best_score:
            best_score = score
            best_header = header

    if best_score >= fuzzy_threshold:
        return QuoteCheckResult(
            verified=True,
            match_score=round(best_score, 4),
            match_mode="FUZZY",
            doc_ref_matched=_doc_ref_matches_header(doc_ref, best_header),
            matched_doc_header=best_header,
        )

    return QuoteCheckResult(
        verified=False,
        match_score=round(best_score, 4),
        match_mode="REJECTED",
        doc_ref_matched=False,
        matched_doc_header=best_header,
    )


def verify_claims(
    claims: list[CitedClaim],
    dossier_markdown: str,
    *,
    fuzzy_threshold: float = 0.90,
    min_quote_chars: int = 12,
) -> QuoteVerificationReport:
    kept: list[CitedClaim] = []
    discarded: list[CitedClaim] = []

    for item in claims:
        check = verify_quote_against_dossier(
            item.verbatim_quote,
            dossier_markdown,
            doc_ref=item.doc_ref,
            fuzzy_threshold=fuzzy_threshold,
            min_quote_chars=min_quote_chars,
        )
        updated = item.model_copy(
            update={
                "verified": check.verified,
                "match_score": check.match_score,
                "doc_ref_matched": check.doc_ref_matched,
            }
        )
        if check.verified:
            kept.append(updated)
        else:
            discarded.append(updated)

    total = len(claims)
    verified_count = len(kept)
    pct = round((verified_count / total) * 100.0, 2) if total > 0 else 0.0
    return QuoteVerificationReport(
        total_claims=total,
        verified_claims=verified_count,
        rejected_claims=len(discarded),
        verified_quotes_pct=pct,
        kept=kept,
        discarded=discarded,
    )


def verify_cited_models[BearLikeT: BaseModel](
    items: list[BearLikeT],
    dossier_markdown: str,
    *,
    fuzzy_threshold: float = 0.90,
    min_quote_chars: int = 12,
) -> tuple[list[BearLikeT], list[BearLikeT]]:
    kept: list[BearLikeT] = []
    discarded: list[BearLikeT] = []
    for item in items:
        quote = str(getattr(item, "verbatim_quote", "") or "")
        doc_ref = str(getattr(item, "doc_ref", "") or "")
        check = verify_quote_against_dossier(
            quote,
            dossier_markdown,
            doc_ref=doc_ref,
            fuzzy_threshold=fuzzy_threshold,
            min_quote_chars=min_quote_chars,
        )
        updates: dict[str, object] = {}
        if "verified" in type(item).model_fields:
            updates["verified"] = check.verified
        if "match_score" in type(item).model_fields:
            updates["match_score"] = check.match_score
        if "doc_ref_matched" in type(item).model_fields:
            updates["doc_ref_matched"] = check.doc_ref_matched
        updated = item.model_copy(update=updates) if updates else item
        if check.verified:
            kept.append(updated)
        else:
            discarded.append(updated)
    return kept, discarded
