from __future__ import annotations

import csv
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from src.config import PipelineSettings
from src.db import get_connection, load_universe_snapshot, save_quant_result
from src.ingestion.fundamentals import CompanyFundamentals, load_fundamentals_for_universe
from src.ingestion.tapetide_client import create_tapetide_client
from src.quant.accounting_guards import evaluate_accounting_guards
from src.quant.disqualifiers import compute_bfsi_peer_median_pcr, evaluate_disqualifiers
from src.quant.ranker import QuantMetricRow, rank_companies
from src.quant.sector_caps import apply_sector_caps


class QuantBuildResult(BaseModel):
    quarter_id: str
    as_of_date: date
    source: str
    evaluated_count: int
    metrics: list[QuantMetricRow] = Field(default_factory=list)
    provider_notes: list[str] = Field(default_factory=list)

    def summary_dict(self) -> dict[str, Any]:
        disq_reasons: Counter[str] = Counter()
        for m in self.metrics:
            if m.disqualified and m.disqualify_reason:
                for reason in m.disqualify_reason.split(","):
                    if reason:
                        disq_reasons[reason] += 1
        selected = [m for m in self.metrics if m.selected_for_shortlist]
        sector_dist = Counter(m.sector for m in selected)
        return {
            "quarter_id": self.quarter_id,
            "as_of_date": self.as_of_date.isoformat(),
            "source": self.source,
            "evaluated_count": self.evaluated_count,
            "survivors_count": sum(1 for m in self.metrics if not m.disqualified),
            "disqualified_count": sum(1 for m in self.metrics if m.disqualified),
            "shortlist_count": len(selected),
            "shortlist_non_bfsi": sum(1 for m in selected if not m.is_bfsi),
            "shortlist_bfsi": sum(1 for m in selected if m.is_bfsi),
            "portfolio_carryover_count": sum(1 for m in selected if m.in_portfolio),
            "demerger_queue_count": sum(1 for m in self.metrics if m.is_demerger_queue),
            "subsidiary_divergence_count": sum(
                1 for m in self.metrics if m.subsidiary_divergence_flag
            ),
            "governance_dilution_count": sum(
                1 for m in self.metrics if m.governance_dilution_flag
            ),
            "cwip_roce_exempt_count": sum(1 for m in self.metrics if m.cwip_roce_exempt),
            "disqualify_reason_counts": dict(disq_reasons),
            "shortlist_sector_counts": dict(sector_dist),
            "provider_notes": self.provider_notes,
        }


def score_fundamentals(
    quarter_id: str,
    companies: list[CompanyFundamentals],
    settings: PipelineSettings,
    *,
    target_pool_size: int | None = None,
) -> list[QuantMetricRow]:
    cfg = settings.quant
    bfsi_median_pcr = compute_bfsi_peer_median_pcr(companies)

    entries = []
    for comp in companies:
        guard = evaluate_accounting_guards(comp, cfg)
        disq = evaluate_disqualifiers(
            comp, guard, cfg, bfsi_peer_median_pcr=bfsi_median_pcr
        )
        entries.append((comp, guard, disq))

    ranked = rank_companies(quarter_id, entries, cfg)
    return apply_sector_caps(ranked, cfg, target_pool_size=target_pool_size)


def run_quant_screen(
    *,
    quarter_id: str,
    settings: PipelineSettings,
    source: str = "hybrid",
    as_of_date: date | None = None,
    local_dir: Path | None = None,
    db_path: Path | str | None = None,
    target_pool_size: int | None = None,
    persist: bool = True,
) -> QuantBuildResult:
    effective_date = as_of_date or date.today()
    resolved_db = Path(db_path) if db_path is not None else Path(settings.project.db_path)

    conn = get_connection(resolved_db)
    try:
        universe_rows = load_universe_snapshot(conn, quarter_id)
    finally:
        conn.close()

    if not universe_rows:
        raise ValueError(
            f"No universe snapshot found in {resolved_db} for quarter_id={quarter_id!r}. "
            "Run --stage universe first."
        )

    tapetide_client = None
    notes: list[str] = []
    try:
        if source in {"hybrid", "tapetide"}:
            tapetide_client = create_tapetide_client(settings.tapetide)
        companies, load_notes = load_fundamentals_for_universe(
            universe_rows,
            source=source,
            as_of_date=effective_date,
            settings=settings,
            tapetide_client=tapetide_client,
            local_dir=local_dir,
        )
        notes.extend(load_notes)
    finally:
        if tapetide_client is not None:
            tapetide_client.close()

    metrics = score_fundamentals(
        quarter_id,
        companies,
        settings,
        target_pool_size=target_pool_size,
    )
    result = QuantBuildResult(
        quarter_id=quarter_id,
        as_of_date=effective_date,
        source=source,
        evaluated_count=len(companies),
        metrics=metrics,
        provider_notes=notes,
    )

    if persist:
        conn = get_connection(resolved_db)
        try:
            save_quant_result(conn, result)
        finally:
            conn.close()

    return result


def export_quant_csvs(
    result: QuantBuildResult,
    export_dir: Path | str,
) -> dict[str, Path]:
    target_dir = Path(export_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    fields = list(QuantMetricRow.model_fields.keys())

    def _write(path: Path, rows: list[QuantMetricRow]) -> Path:
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            for r in rows:
                writer.writerow(r.model_dump(mode="json"))
        return path

    shortlist = [m for m in result.metrics if m.selected_for_shortlist]
    disqualified = [m for m in result.metrics if m.disqualified]

    return {
        "quant_shortlist": _write(target_dir / "quant_shortlist.csv", shortlist),
        "quant_all_metrics": _write(target_dir / "quant_all_metrics.csv", result.metrics),
        "quant_disqualified": _write(target_dir / "quant_disqualified.csv", disqualified),
    }
