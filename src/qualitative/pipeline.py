from __future__ import annotations

import csv
import json
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.config import PipelineSettings
from src.db import (
    get_connection,
    load_company_fundamentals,
    load_quant_metrics,
    load_universe_snapshot,
    save_qualitative_result,
)
from src.ingestion.doc_fetcher import fetch_documents_for_universe
from src.ingestion.exchange_filings import ExchangeFilingsClient
from src.ingestion.fundamentals import CompanyFundamentals, load_fundamentals_for_universe
from src.ingestion.nse_client import parse_equity_master_csv
from src.ingestion.tapetide_client import create_tapetide_client
from src.qualitative.anonymizer import (
    EntityAnonymizationMap,
    EntitySpec,
    anonymize_text,
    assign_anonymous_ids,
    audit_anonymization_leakage,
    build_anonymization_map,
)
from src.qualitative.doc_extractor import (
    _truncate_text_to_tokens,
    assemble_dossier,
    estimate_tokens,
)
from src.qualitative.fact_sheet import build_verified_fact_sheet, render_fact_sheet_block
from src.quant.accounting_guards import evaluate_accounting_guards


class QualitativeDossierRecord(BaseModel):
    quarter_id: str
    ticker: str
    anon_id: str
    is_bfsi: bool = False
    is_demerger_queue: bool = False
    disclosure_tier: str
    coverage_flags: str = ""
    has_annual_report: bool = False
    concall_count: int = 0
    has_investor_ppt: bool = False
    has_credit_rating: bool = False
    budget_status: str
    fact_sheet_tokens: int = 0
    dossier_tokens: int = 0
    total_tokens: int = 0
    was_truncated: bool = False
    anonymized: bool = True
    leak_count: int = 0
    leaks: str = ""
    fact_sheet_json: str = "{}"
    dossier_markdown: str = ""
    section_tokens: dict[str, int] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


class QualitativePrepResult(BaseModel):
    quarter_id: str
    as_of_date: date
    source: str
    evaluated_count: int
    dossiers: list[QualitativeDossierRecord] = Field(default_factory=list)
    anonymization_maps: list[EntityAnonymizationMap] = Field(default_factory=list)
    provider_notes: list[str] = Field(default_factory=list)

    def summary_dict(self) -> dict[str, Any]:
        tier_counts = Counter(d.disclosure_tier for d in self.dossiers)
        budget_counts = Counter(d.budget_status for d in self.dossiers)
        token_values = [d.total_tokens for d in self.dossiers]
        return {
            "quarter_id": self.quarter_id,
            "as_of_date": self.as_of_date.isoformat(),
            "source": self.source,
            "evaluated_count": self.evaluated_count,
            "full_disclosure_count": tier_counts.get("FULL", 0),
            "partial_disclosure_count": tier_counts.get("PARTIAL", 0),
            "quant_only_watch_count": tier_counts.get("QUANT_ONLY_WATCH", 0),
            "within_budget_count": budget_counts.get("WITHIN_BUDGET", 0),
            "below_min_budget_count": budget_counts.get("BELOW_MIN_BUDGET", 0),
            "truncated_count": budget_counts.get("TRUNCATED_TO_MAX", 0),
            "total_leaks": sum(d.leak_count for d in self.dossiers),
            "dossiers_with_leaks": sum(1 for d in self.dossiers if d.leak_count > 0),
            "min_tokens": min(token_values) if token_values else 0,
            "max_tokens": max(token_values) if token_values else 0,
            "avg_tokens": (
                round(sum(token_values) / len(token_values), 1) if token_values else 0.0
            ),
            "tier_counts": dict(tier_counts),
            "budget_counts": dict(budget_counts),
            "provider_notes": self.provider_notes,
        }


def _select_target_rows(
    quant_rows: list[dict[str, Any]],
    *,
    include_demerger_queue: bool,
    tickers: list[str] | None,
) -> list[dict[str, Any]]:
    if tickers:
        wanted = {t.strip().upper() for t in tickers if t.strip()}
        return [r for r in quant_rows if str(r["ticker"]).upper() in wanted]
    return [
        row
        for row in quant_rows
        if row.get("selected_for_shortlist")
        or (include_demerger_queue and row.get("is_demerger_queue") and not row.get("disqualified"))
    ]


def build_qualitative_dossiers(
    *,
    quarter_id: str,
    settings: PipelineSettings,
    source: str = "hybrid",
    as_of_date: date | None = None,
    local_dir: Path | None = None,
    db_path: Path | str | None = None,
    tickers: list[str] | None = None,
    fundamentals_by_ticker: dict[str, CompanyFundamentals] | None = None,
    anonymize: bool | None = None,
    persist: bool = True,
    force_refresh: bool = False,
    exchange_client: ExchangeFilingsClient | None = None,
) -> QualitativePrepResult:
    if source not in {"hybrid", "nse", "tapetide", "local"}:
        raise ValueError(
            f"Unsupported source: {source!r} (expected 'hybrid', 'nse', 'tapetide', or 'local')"
        )
    effective_date = as_of_date or date.today()
    resolved_db = Path(db_path) if db_path is not None else Path(settings.project.db_path)
    q_cfg = settings.qualitative
    do_anonymize = q_cfg.anonymize_entities if anonymize is None else anonymize
    cache_dir = Path(settings.project.raw_dir)

    conn = get_connection(resolved_db)
    try:
        quant_rows = load_quant_metrics(conn, quarter_id)
        universe_rows = load_universe_snapshot(conn, quarter_id)
        persisted_fundamentals = load_company_fundamentals(conn, quarter_id)
    finally:
        conn.close()

    if not quant_rows:
        raise ValueError(
            f"No quant metrics found in {resolved_db} for quarter_id={quarter_id!r}. "
            "Run --stage quant first."
        )

    full_rows = _select_target_rows(
        quant_rows,
        include_demerger_queue=q_cfg.include_demerger_queue,
        tickers=None,
    )
    target_rows = _select_target_rows(
        quant_rows,
        include_demerger_queue=q_cfg.include_demerger_queue,
        tickers=tickers,
    )
    target_tickers = [str(r["ticker"]).upper() for r in target_rows]
    id_pool = sorted({str(r["ticker"]).upper() for r in full_rows} | set(target_tickers))
    universe_by_ticker = {str(r["ticker"]).upper(): r for r in universe_rows}
    anon_ids = assign_anonymous_ids(quarter_id, id_pool)

    notes: list[str] = []
    fund_map: dict[str, CompanyFundamentals] = dict(fundamentals_by_ticker or {})
    if not fund_map and persisted_fundamentals:
        for sym in target_tickers:
            raw_fund = persisted_fundamentals.get(sym)
            if raw_fund is not None:
                fund_map[sym] = CompanyFundamentals.model_validate(raw_fund)

    tapetide_client = None
    owned_exchange_client: ExchangeFilingsClient | None = None
    active_exchange_client = exchange_client
    try:
        if source in {"hybrid", "tapetide"}:
            tapetide_client = create_tapetide_client(settings.tapetide, force_refresh=force_refresh)
        if active_exchange_client is None and source in {"hybrid", "nse"}:
            owned_exchange_client = ExchangeFilingsClient()
            active_exchange_client = owned_exchange_client

        if not fund_map and source == "local" and local_dir is not None and target_tickers:
            subset_universe = [
                universe_by_ticker.get(
                    sym,
                    {
                        "ticker": sym,
                        "sector": "UNKNOWN",
                        "value_chain_theme": "UNCLASSIFIED",
                        "is_bfsi": False,
                        "in_portfolio": False,
                    },
                )
                for sym in target_tickers
            ]
            loaded_companies, load_notes = load_fundamentals_for_universe(
                subset_universe,
                source="local",
                as_of_date=effective_date,
                settings=settings,
                local_dir=local_dir,
                cache_dir=cache_dir,
                force_refresh=force_refresh,
            )
            fund_map = {c.ticker.upper(): c for c in loaded_companies}
            notes.extend(load_notes)

        bundles, doc_notes = fetch_documents_for_universe(
            target_tickers,
            source=source,
            as_of_date=effective_date,
            tapetide_client=tapetide_client,
            exchange_client=active_exchange_client,
            local_dir=local_dir,
            cache_dir=cache_dir,
            max_concalls=q_cfg.max_concalls,
            min_concalls_for_full=q_cfg.min_concalls_for_full_coverage,
            force_refresh=force_refresh,
        )
        notes.extend(doc_notes)
    finally:
        if tapetide_client is not None:
            tapetide_client.close()
        if owned_exchange_client is not None:
            owned_exchange_client.close()

    dossiers: list[QualitativeDossierRecord] = []
    amaps: list[EntityAnonymizationMap] = []

    equity_master_names: dict[str, str] = {}
    eq_master_path = cache_dir / "universe" / "EQUITY_L.csv"
    if eq_master_path.exists():
        try:
            eq_rows = parse_equity_master_csv(eq_master_path.read_text(encoding="utf-8-sig"))
            equity_master_names = {
                sym: info.get("company_name", "") for sym, info in eq_rows.items()
            }
        except OSError:
            equity_master_names = {}

    for row in target_rows:
        symbol = str(row["ticker"]).upper()
        anon_id = anon_ids[symbol]
        u_row = universe_by_ticker.get(symbol, {})
        bundle = bundles[symbol]
        comp = fund_map.get(symbol)
        guard = evaluate_accounting_guards(comp, settings.quant) if comp is not None else None

        entity_id = anon_id if do_anonymize else symbol
        fact_sheet = build_verified_fact_sheet(
            row,
            entity_id=entity_id,
            coverage=bundle.coverage,
            fundamentals=comp,
            guard=guard,
            crowding_bps_threshold=q_cfg.margin_cycle_crowding_bps,
        )
        fact_block = render_fact_sheet_block(fact_sheet)
        fact_tokens = estimate_tokens(fact_block)

        extracted = assemble_dossier(
            symbol,
            bundle.documents,
            fact_sheet_tokens=fact_tokens,
            token_budget_min=q_cfg.token_budget_min,
            token_budget_max=q_cfg.token_budget_max,
        )

        resolved_name = (
            bundle.company_name
            or str(u_row.get("company_name") or "").strip()
            or equity_master_names.get(symbol, "")
        )
        spec = EntitySpec(
            ticker=symbol,
            company_name=resolved_name,
            isin=bundle.isin or str(u_row.get("isin") or ""),
            promoters=bundle.promoters,
            brands=bundle.brands,
            subsidiaries=bundle.subsidiaries,
            domains=bundle.domains,
        )
        amap = build_anonymization_map(quarter_id, anon_id, spec)
        amaps.append(amap)

        was_truncated = extracted.was_truncated
        if do_anonymize:
            blinded_fact_block = anonymize_text(fact_block, amap, spec)
            blinded_narrative = (
                anonymize_text(extracted.markdown, amap, spec) if extracted.markdown else ""
            )
            final_fact_json = anonymize_text(
                json.dumps(fact_sheet.model_dump(mode="json"), indent=2),
                amap,
                spec,
            )
        else:
            blinded_fact_block = fact_block
            blinded_narrative = extracted.markdown
            final_fact_json = json.dumps(fact_sheet.model_dump(mode="json"), indent=2)

        blinded_fact_tokens = estimate_tokens(blinded_fact_block)
        max_narrative_budget = max(0, q_cfg.token_budget_max - blinded_fact_tokens)
        if blinded_narrative and estimate_tokens(blinded_narrative) > max_narrative_budget:
            blinded_narrative = _truncate_text_to_tokens(blinded_narrative, max_narrative_budget)
            was_truncated = True

        final_markdown = (
            f"{blinded_fact_block}\n\n{blinded_narrative}"
            if blinded_narrative
            else blinded_fact_block
        )

        if do_anonymize:
            leaks = audit_anonymization_leakage(final_markdown, spec)
            fact_leaks = audit_anonymization_leakage(final_fact_json, spec)
            leaks = list(dict.fromkeys([*leaks, *fact_leaks]))
        else:
            leaks = []

        dossier_tokens = estimate_tokens(blinded_narrative) if blinded_narrative else 0
        total_tokens = estimate_tokens(final_markdown)

        if was_truncated:
            budget_status = "TRUNCATED_TO_MAX"
        elif total_tokens < q_cfg.token_budget_min:
            budget_status = "BELOW_MIN_BUDGET"
        else:
            budget_status = "WITHIN_BUDGET"

        dossiers.append(
            QualitativeDossierRecord(
                quarter_id=quarter_id,
                ticker=symbol,
                anon_id=anon_id,
                is_bfsi=bool(row.get("is_bfsi", False)),
                is_demerger_queue=bool(row.get("is_demerger_queue", False)),
                disclosure_tier=bundle.coverage.disclosure_tier,
                coverage_flags=",".join(bundle.coverage.coverage_flags),
                has_annual_report=bundle.coverage.has_annual_report,
                concall_count=bundle.coverage.concall_count,
                has_investor_ppt=bundle.coverage.has_investor_ppt,
                has_credit_rating=bundle.coverage.has_credit_rating,
                budget_status=budget_status,
                fact_sheet_tokens=blinded_fact_tokens,
                dossier_tokens=dossier_tokens,
                total_tokens=total_tokens,
                was_truncated=was_truncated,
                anonymized=do_anonymize,
                leak_count=len(leaks),
                leaks=",".join(leaks),
                fact_sheet_json=final_fact_json,
                dossier_markdown=final_markdown,
                section_tokens=extracted.section_tokens,
                warnings=extracted.warnings,
            )
        )

    result = QualitativePrepResult(
        quarter_id=quarter_id,
        as_of_date=effective_date,
        source=source,
        evaluated_count=len(dossiers),
        dossiers=dossiers,
        anonymization_maps=amaps,
        provider_notes=notes,
    )

    if persist:
        conn = get_connection(resolved_db)
        try:
            save_qualitative_result(conn, result, replace_quarter=not bool(tickers))
        finally:
            conn.close()

    return result


def export_qualitative_dossiers(
    result: QualitativePrepResult,
    export_dir: Path | str,
) -> dict[str, Path]:
    target_dir = Path(export_dir)
    dossiers_dir = target_dir / "dossiers"
    dossiers_dir.mkdir(parents=True, exist_ok=True)

    for d in result.dossiers:
        (dossiers_dir / f"{d.anon_id}.md").write_text(d.dossier_markdown, encoding="utf-8")
        (dossiers_dir / f"{d.anon_id}_fact_sheet.json").write_text(
            d.fact_sheet_json, encoding="utf-8"
        )

    manifest_fields = [
        "quarter_id",
        "anon_id",
        "ticker",
        "is_bfsi",
        "is_demerger_queue",
        "disclosure_tier",
        "coverage_flags",
        "has_annual_report",
        "concall_count",
        "has_investor_ppt",
        "has_credit_rating",
        "budget_status",
        "fact_sheet_tokens",
        "dossier_tokens",
        "total_tokens",
        "was_truncated",
        "anonymized",
        "leak_count",
        "leaks",
    ]

    def _write_csv(path: Path, rows: list[QualitativeDossierRecord]) -> Path:
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=manifest_fields)
            writer.writeheader()
            for row in rows:
                data = row.model_dump(mode="json")
                writer.writerow({k: data[k] for k in manifest_fields})
        return path

    watch_rows = [d for d in result.dossiers if d.disclosure_tier == "QUANT_ONLY_WATCH"]
    return {
        "dossiers_dir": dossiers_dir,
        "qualitative_dossier_manifest": _write_csv(
            target_dir / "qualitative_dossier_manifest.csv", result.dossiers
        ),
        "quant_only_watch": _write_csv(target_dir / "quant_only_watch.csv", watch_rows),
    }
