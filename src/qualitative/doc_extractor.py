from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.ingestion.doc_fetcher import FetchedDocument

BudgetStatus = Literal["WITHIN_BUDGET", "BELOW_MIN_BUDGET", "TRUNCATED_TO_MAX"]

_TRUNCATION_MARKER = "[... TRUNCATED TO TOKEN BUDGET ...]"
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[^\sA-Za-z0-9]")
_PAGE_NOISE_RE = re.compile(
    r"^\s*(?:page\s+\d+(?:\s+of\s+\d+)?|\d+\s*\|\s*page|"
    r"annual\s+report\s+\d{4}\s*[-\u2013]\s*\d{2,4}|\d{1,4})\s*$",
    re.IGNORECASE,
)

_BOILERPLATE_START_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:\d+(?:\.\d+)*\.?\s*)?(?:annexure\s+[ivx\d]+[\s:\u2013-]+)?"
    r"(?:annual\s+report\s+on\s+corporate\s+social\s+responsibility|"
    r"corporate\s+social\s+responsibility(?:\s+\(?csr\)?)?(?:\s+activities|\s+policy|\s+report)?|"
    r"business\s+responsibility\s+(?:and|&)\s+sustainability\s+report|"
    r"brsr(?:\s+report|\s+disclosures)?|"
    r"notice\s+of\s+(?:the\s+)?(?:\d+(?:st|nd|rd|th)\s+)?annual\s+general\s+meeting|"
    r"proxy\s+form|"
    r"attendance\s+slip|"
    r"secretarial\s+audit\s+report|"
    r"form\s+no\.?\s*mgt\s*[-\u2013]?\s*9|"
    r"extract\s+of\s+annual\s+return|"
    r"conservation\s+of\s+energy(?:,\s*technology\s+absorption)?|"
    r"details\s+of\s+remuneration(?:\s+under\s+section\s+197)?)\b.*$",
    re.IGNORECASE,
)

_AR_HEADING_PATTERNS: tuple[tuple[str, int, re.Pattern[str]], ...] = (
    (
        "AUDITOR_REPORT_CARO_KAM",
        1,
        re.compile(
            r"^(?:#{1,4}\s*)?(?:\d+(?:\.\d+)*\.?\s*)?"
            r"(?:independent\s+auditor['\u2019]?s?\s+report|"
            r"auditor['\u2019]?s?\s+report|"
            r"key\s+audit\s+matters?|"
            r"emphasis\s+of\s+matter|"
            r"annexure\s+.*\bcaro\b|"
            r"caro\s+20\d{2})\b.*$",
            re.IGNORECASE,
        ),
    ),
    (
        "RELATED_PARTY_TRANSACTIONS",
        1,
        re.compile(
            r"^(?:#{1,4}\s*)?(?:note\s+\d+[\s.:\u2013-]+|\d+(?:\.\d+)*\.?\s*)?"
            r"(?:related\s+party\s+(?:transactions?|disclosures?)|"
            r"ind\s+as\s+24\b.*related\s+part)\b.*$",
            re.IGNORECASE,
        ),
    ),
    (
        "CONTINGENT_LIABILITIES",
        1,
        re.compile(
            r"^(?:#{1,4}\s*)?(?:note\s+\d+[\s.:\u2013-]+|\d+(?:\.\d+)*\.?\s*)?"
            r"(?:contingent\s+liabilities?(?:\s+(?:and|&)\s+commitments?)?|"
            r"commitments?\s+(?:and|&)\s+contingent\s+liabilities?)\b.*$",
            re.IGNORECASE,
        ),
    ),
    (
        "MD&A",
        2,
        re.compile(
            r"^(?:#{1,4}\s*)?(?:\d+(?:\.\d+)*\.?\s*)?"
            r"(?:management\s+discussion\s+(?:and|&)\s+analysis|"
            r"md\s*&\s*a)\b.*$",
            re.IGNORECASE,
        ),
    ),
)

_TOC_ENTRY_RE = re.compile(r"(?:\.{2,}|\s{3,})\s*\d{1,4}\s*$")
_OTHER_MAJOR_HEADING_RE = re.compile(
    r"^(?:#\s+[A-Z]|"
    r"note\s+\d+[\s.:\u2013-]+[A-Z]|"
    r"(?:corporate\s+governance\s+report|board['\u2019]?s?\s+report|directors['\u2019]?\s+report|"
    r"standalone\s+balance\s+sheet|consolidated\s+balance\s+sheet|"
    r"statement\s+of\s+profit\s+and\s+loss|cash\s+flow\s+statement|"
    r"general\s+shareholder\s+information|investor\s+grievance)\b.*$)",
    re.IGNORECASE,
)

_QA_START_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,4}\s*)?(?:"
    r"question[- ]and[- ]answer(?:\s+session)?|"
    r"q\s*&\s*a(?:\s+session)?|"
    r"(?:moderator|operator)\s*:\s*.*?(?:open\s+the\s+floor|"
    r"question[- ]and[- ]answer|q\s*&\s*a|first\s+question)|"
    r"we\s+will\s+now\s+begin\s+the\s+question[- ]and[- ]answer|"
    r"floor\s+is\s+now\s+open\s+for\s+questions"
    r")",
    re.IGNORECASE,
)

_SLIDE_SPLIT_RE = re.compile(
    r"(?=(?:^|\n)(?:---\s*slide\s+\d+|#{1,3}\s*slide\s+\d+|slide\s+\d+\s*[:\-]))",
    re.IGNORECASE,
)
_PPT_BOILERPLATE_RE = re.compile(
    r"\b(?:safe\s+harbor|safe\s+harbour|forward[- ]looking\s+statements?|"
    r"disclaimer|no\s+representation\s+or\s+warranty|strictly\s+confidential|"
    r"thank\s+you(?:\s+for\s+your\s+time|\s+for\s+listening)?)\b",
    re.IGNORECASE,
)


class ExtractedSection(BaseModel):
    doc_ref: str
    doc_type: str
    section_name: str
    header: str
    priority: int
    text: str
    token_count: int
    was_truncated: bool = False


class ExtractedDossier(BaseModel):
    ticker: str
    sections: list[ExtractedSection] = Field(default_factory=list)
    markdown: str = ""
    total_tokens: int = 0
    section_tokens: dict[str, int] = Field(default_factory=dict)
    was_truncated: bool = False
    budget_status: BudgetStatus = "BELOW_MIN_BUDGET"
    warnings: list[str] = Field(default_factory=list)


def estimate_tokens(text: str) -> int:
    if not text or not text.strip():
        return 0
    count = 0
    for token in _TOKEN_RE.findall(text):
        length = len(token)
        if length <= 4:
            count += 1
        elif length <= 8:
            count += 2
        else:
            count += (length + 3) // 4
    return count


def _extract_json_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    if isinstance(payload, dict):
        for key in ("text", "content", "markdown", "body"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val
        data = payload.get("data")
        if isinstance(data, dict):
            return _extract_json_text(data)
        pages = payload.get("pages")
        if isinstance(pages, list):
            parts = [
                p.get("text", "") if isinstance(p, dict) else str(p) for p in pages if p is not None
            ]
            return "\n\n".join(p for p in parts if p.strip())
    return ""


def _table_rows_to_markdown(rows: list[list[Any]]) -> str:
    cleaned_rows = [[str(cell or "").replace("\n", " ").strip() for cell in row] for row in rows]
    cleaned_rows = [r for r in cleaned_rows if any(r)]
    if not cleaned_rows:
        return ""
    width = max(len(r) for r in cleaned_rows)
    padded = [r + [""] * (width - len(r)) for r in cleaned_rows]
    header = "| " + " | ".join(padded[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = ["| " + " | ".join(r) + " |" for r in padded[1:]]
    return "\n".join([header, sep, *body])


def extract_text_from_file(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".md", ".txt"}:
        return path.read_text(encoding="utf-8", errors="replace")
    if suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        return _extract_json_text(payload)
    if suffix == ".pdf":
        try:
            import fitz
        except ImportError as exc:
            try:
                from docling.document_converter import DocumentConverter
            except ImportError:
                raise RuntimeError(
                    "PyMuPDF (fitz) or Docling is required to extract PDF documents. "
                    "Install optional qualitative dependencies with: uv sync --extra qualitative"
                ) from exc
            converter = DocumentConverter()
            result = converter.convert(str(path))
            export_md = getattr(result.document, "export_to_markdown", None)
            return str(export_md() if callable(export_md) else "")
        chunks: list[str] = []
        with fitz.open(str(path)) as doc:
            for page in doc:
                page_text = page.get_text("text") or ""
                if page_text.strip():
                    chunks.append(page_text.strip())
                find_tables = getattr(page, "find_tables", None)
                if callable(find_tables):
                    found = find_tables()
                    tables = getattr(found, "tables", None) or []
                    for tbl in tables:
                        extract = getattr(tbl, "extract", None)
                        if callable(extract):
                            md_table = _table_rows_to_markdown(extract() or [])
                            if md_table:
                                chunks.append(md_table)
        return "\n\n".join(chunks)
    raise ValueError(f"Unsupported document format: {path.suffix!r} for {path}")


def _is_ar_keep_heading(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or len(stripped) > 160 or _TOC_ENTRY_RE.search(stripped):
        return None
    for section_name, _, pattern in _AR_HEADING_PATTERNS:
        if pattern.match(stripped):
            return section_name
    return None


def strip_boilerplate(text: str) -> str:
    if not text:
        return ""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    skipping = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if not skipping and kept and kept[-1] != "":
                kept.append("")
            continue
        if _PAGE_NOISE_RE.match(stripped) or _TOC_ENTRY_RE.search(stripped):
            continue

        is_keep_heading = _is_ar_keep_heading(stripped) is not None
        is_boilerplate_heading = len(stripped) <= 160 and _BOILERPLATE_START_RE.match(stripped)

        if is_boilerplate_heading and not is_keep_heading:
            skipping = True
            continue

        if skipping and (
            is_keep_heading or (len(stripped) <= 140 and _OTHER_MAJOR_HEADING_RE.match(stripped))
        ):
            skipping = False

        if not skipping:
            kept.append(line.rstrip())

    while kept and kept[-1] == "":
        kept.pop()
    return "\n".join(kept).strip()


def _make_section(
    doc_ref: str,
    doc_type: str,
    section_name: str,
    priority: int,
    text: str,
    *,
    was_truncated: bool = False,
) -> ExtractedSection:
    header = f"[DOC: {doc_ref} | SECTION: {section_name}]"
    body = text.strip()
    full_block = f"{header}\n{body}" if body else header
    return ExtractedSection(
        doc_ref=doc_ref,
        doc_type=doc_type,
        section_name=section_name,
        header=header,
        priority=priority,
        text=body,
        token_count=estimate_tokens(full_block),
        was_truncated=was_truncated,
    )


def extract_annual_report_sections(text: str, doc_ref: str) -> list[ExtractedSection]:
    cleaned = strip_boilerplate(text)
    if not cleaned:
        return []

    buckets: dict[str, list[str]] = {}
    priorities: dict[str, int] = {name: prio for name, prio, _ in _AR_HEADING_PATTERNS}
    current: str | None = None

    for line in cleaned.split("\n"):
        stripped = line.strip()
        if not stripped:
            if current is not None:
                buckets[current].append("")
            continue

        matched_name = _is_ar_keep_heading(stripped)
        if matched_name is not None:
            current = matched_name
            buckets.setdefault(current, []).append(stripped)
            continue

        if (
            current is not None
            and len(stripped) <= 140
            and (_BOILERPLATE_START_RE.match(stripped) or _OTHER_MAJOR_HEADING_RE.match(stripped))
        ):
            current = None
            continue

        if current is not None:
            buckets[current].append(line)

    sections: list[ExtractedSection] = []
    for name in (
        "AUDITOR_REPORT_CARO_KAM",
        "RELATED_PARTY_TRANSACTIONS",
        "CONTINGENT_LIABILITIES",
        "MD&A",
    ):
        raw_lines = buckets.get(name)
        if not raw_lines:
            continue
        body = "\n".join(raw_lines).strip()
        if body:
            sections.append(_make_section(doc_ref, "annual_report", name, priorities[name], body))

    if not sections:
        sections.append(_make_section(doc_ref, "annual_report", "GENERAL_EXCERPT", 3, cleaned))
    return sections


def extract_concall_sections(
    text: str,
    doc_ref: str,
    *,
    recency_rank: int = 0,
) -> list[ExtractedSection]:
    cleaned = strip_boilerplate(text)
    if not cleaned:
        return []

    match = _QA_START_RE.search(cleaned)
    if match is None:
        return [_make_section(doc_ref, "concall", "TRANSCRIPT", 2, cleaned)]

    split_idx = match.start()
    remarks = cleaned[:split_idx].strip()
    qa_text = cleaned[split_idx:].strip()
    qa_priority = 1 if recency_rank < 2 else 2

    sections: list[ExtractedSection] = []
    if qa_text:
        sections.append(_make_section(doc_ref, "concall", "Q&A", qa_priority, qa_text))
    if remarks:
        sections.append(_make_section(doc_ref, "concall", "PREPARED_REMARKS", 3, remarks))
    return sections


def extract_investor_ppt_sections(text: str, doc_ref: str) -> list[ExtractedSection]:
    cleaned = strip_boilerplate(text)
    if not cleaned:
        return []

    raw_slides = [chunk.strip() for chunk in _SLIDE_SPLIT_RE.split(cleaned) if chunk.strip()]
    if len(raw_slides) <= 1:
        paragraphs = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
        kept_paras = [p for p in paragraphs if not (len(p) < 600 and _PPT_BOILERPLATE_RE.search(p))]
        body = "\n\n".join(kept_paras).strip()
        if not body:
            return []
        return [_make_section(doc_ref, "investor_ppt", "SLIDES", 2, body)]

    kept_slides = [
        slide
        for slide in raw_slides
        if not (len(slide) < 900 and _PPT_BOILERPLATE_RE.search(slide))
    ]
    body = "\n\n".join(kept_slides).strip()
    if not body:
        return []
    return [_make_section(doc_ref, "investor_ppt", "SLIDES", 2, body)]


def extract_credit_rating_sections(text: str, doc_ref: str) -> list[ExtractedSection]:
    cleaned = strip_boilerplate(text)
    if not cleaned:
        return []
    return [_make_section(doc_ref, "credit_rating", "RATING_RATIONALE", 1, cleaned)]


def _truncate_text_to_tokens(text: str, target_tokens: int) -> str:
    marker_tokens = estimate_tokens(_TRUNCATION_MARKER) + 2
    budget = target_tokens - marker_tokens
    if budget <= 0:
        return ""

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    kept: list[str] = []
    used = 0
    for para in paragraphs:
        p_tokens = estimate_tokens(para)
        if used + p_tokens <= budget:
            kept.append(para)
            used += p_tokens
            continue
        remaining = budget - used
        if remaining >= 12 and not kept:
            sentences = re.split(r"(?<=[.!?])\s+", para)
            sent_kept: list[str] = []
            s_used = 0
            for sent in sentences:
                s_tokens = estimate_tokens(sent)
                if s_used + s_tokens <= remaining:
                    sent_kept.append(sent)
                    s_used += s_tokens
                else:
                    break
            if sent_kept:
                kept.append(" ".join(sent_kept))
            else:
                words = para.split()
                word_cap = max(1, int(remaining * 0.72))
                kept.append(" ".join(words[:word_cap]))
        elif remaining >= 20:
            sentences = re.split(r"(?<=[.!?])\s+", para)
            sent_kept = []
            s_used = 0
            for sent in sentences:
                s_tokens = estimate_tokens(sent)
                if s_used + s_tokens <= remaining:
                    sent_kept.append(sent)
                    s_used += s_tokens
                else:
                    break
            if sent_kept:
                kept.append(" ".join(sent_kept))
        break

    if not kept:
        return ""
    return "\n\n".join(kept) + f"\n\n{_TRUNCATION_MARKER}"


def assemble_dossier(
    ticker: str,
    documents: list[FetchedDocument],
    *,
    fact_sheet_tokens: int = 0,
    token_budget_min: int = 25000,
    token_budget_max: int = 50000,
) -> ExtractedDossier:
    symbol = ticker.strip().upper()
    warnings: list[str] = []
    raw_sections: list[ExtractedSection] = []
    concall_idx = 0

    for doc in documents:
        if doc.raw_text is not None and doc.raw_text.strip():
            text = doc.raw_text
        elif doc.file_path is not None and doc.file_path.exists():
            try:
                text = extract_text_from_file(doc.file_path)
            except Exception as exc:
                warnings.append(f"DOC_EXTRACT_ERROR:{doc.doc_id}:{exc}")
                continue
        else:
            warnings.append(f"DOC_EMPTY:{doc.doc_id}")
            continue

        doc_ref = doc.period_label or doc.doc_type.upper()
        if doc.doc_type == "annual_report":
            raw_sections.extend(extract_annual_report_sections(text, doc_ref))
        elif doc.doc_type == "concall":
            raw_sections.extend(extract_concall_sections(text, doc_ref, recency_rank=concall_idx))
            concall_idx += 1
        elif doc.doc_type == "investor_ppt":
            raw_sections.extend(extract_investor_ppt_sections(text, doc_ref))
        elif doc.doc_type == "credit_rating":
            raw_sections.extend(extract_credit_rating_sections(text, doc_ref))

    available = max(0, token_budget_max - max(0, fact_sheet_tokens))
    indexed_sorted = sorted(
        enumerate(raw_sections),
        key=lambda pair: (pair[1].priority, pair[0]),
    )

    kept_by_idx: dict[int, ExtractedSection] = {}
    used_tokens = 0
    was_truncated = False

    for orig_idx, sec in indexed_sorted:
        if used_tokens + sec.token_count <= available:
            kept_by_idx[orig_idx] = sec
            used_tokens += sec.token_count
            continue
        remaining = available - used_tokens
        header_tokens = estimate_tokens(sec.header) + 2
        if remaining > header_tokens + 20:
            trimmed = _truncate_text_to_tokens(sec.text, remaining - header_tokens)
            if trimmed:
                trimmed_sec = _make_section(
                    sec.doc_ref,
                    sec.doc_type,
                    sec.section_name,
                    sec.priority,
                    trimmed,
                    was_truncated=True,
                )
                if used_tokens + trimmed_sec.token_count <= available:
                    kept_by_idx[orig_idx] = trimmed_sec
                    used_tokens += trimmed_sec.token_count
        was_truncated = True

    final_sections = [kept_by_idx[i] for i in sorted(kept_by_idx)]
    markdown = "\n\n".join(
        f"{sec.header}\n{sec.text}" if sec.text else sec.header for sec in final_sections
    )
    total_tokens = estimate_tokens(markdown) if markdown else 0

    section_tokens: dict[str, int] = {}
    for sec in final_sections:
        key = f"{sec.doc_type}:{sec.section_name}"
        section_tokens[key] = section_tokens.get(key, 0) + sec.token_count

    combined_tokens = total_tokens + max(0, fact_sheet_tokens)
    if was_truncated:
        budget_status: BudgetStatus = "TRUNCATED_TO_MAX"
    elif combined_tokens < token_budget_min:
        budget_status = "BELOW_MIN_BUDGET"
        warnings.append(
            f"BELOW_MIN_TOKEN_BUDGET: combined={combined_tokens} < min={token_budget_min}"
        )
    else:
        budget_status = "WITHIN_BUDGET"

    return ExtractedDossier(
        ticker=symbol,
        sections=final_sections,
        markdown=markdown,
        total_tokens=total_tokens,
        section_tokens=section_tokens,
        was_truncated=was_truncated,
        budget_status=budget_status,
        warnings=warnings,
    )
