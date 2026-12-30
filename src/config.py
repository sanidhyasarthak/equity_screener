from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

_QUARTER_ID_RE = re.compile(r"^FY(\d{2,4})_Q([1-4])$", re.IGNORECASE)


class ProjectConfig(BaseModel):
    name: str = "nse-alpha-pipeline"
    db_path: str = "data/pipeline.duckdb"
    raw_dir: str = "data/raw"
    processed_dir: str = "data/processed"


class TapetideConfig(BaseModel):
    mode: Literal["stub", "mcp", "rest"] = "stub"
    mcp_base_url: str = "https://mcp.tapetide.com"
    rest_base_url: str = "https://api.tapetide.com"
    token_env: str = "TAPETIDE_TOKEN"
    fixture_dir: str = "data/raw/tapetide"
    timeout_seconds: float = Field(default=20.0, gt=0)
    rate_limit_seconds: float = Field(default=1.0, ge=0.0)


class UniverseConfig(BaseModel):
    mcap_rank_min: int = Field(default=150, ge=1)
    mcap_rank_max: int = Field(default=500, ge=1)
    min_median_60d_traded_val_cr: float = Field(default=5.0, ge=0.0)
    liquidity_lookback_trading_days: int = Field(default=60, ge=1)
    min_trading_days_observed: int = Field(default=40, ge=1)
    required_series: str = "EQ"
    exclude_asm_stage_min: int = Field(default=2, ge=1)
    exclude_all_gsm: bool = True
    min_listing_years: float = Field(default=3.0, ge=0.0)
    bfsi_include_keywords: list[str] = Field(default_factory=list)
    bfsi_exclude_keywords: list[str] = Field(default_factory=list)
    bfsi_include_tickers: list[str] = Field(default_factory=list)
    bfsi_exclude_tickers: list[str] = Field(default_factory=list)
    value_chain_themes: dict[str, list[str]] = Field(default_factory=dict)
    portfolio_holdings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_bounds(self) -> UniverseConfig:
        if self.mcap_rank_min >= self.mcap_rank_max:
            raise ValueError("mcap_rank_min must be strictly less than mcap_rank_max")
        if self.min_trading_days_observed > self.liquidity_lookback_trading_days:
            raise ValueError(
                "min_trading_days_observed cannot exceed liquidity_lookback_trading_days"
            )
        return self


class NonBfsiDisqualifierConfig(BaseModel):
    max_promoter_pledge_pct: float = Field(default=15.0, ge=0.0, le=100.0)
    require_positive_3y_cfo_to_ebitda: bool = True
    min_3y_cfo_to_ebitda: float = 0.0
    max_consecutive_negative_cfo_years: int = Field(default=2, ge=1)
    disqualify_on_auditor_qualification_or_resignation: bool = True
    max_receivable_days_drift_vs_rev_pct: float = Field(default=25.0, ge=0.0)
    min_receivable_days_for_drift_check: float = Field(default=45.0, ge=0.0)


class BfsiDisqualifierConfig(BaseModel):
    max_promoter_pledge_pct: float = Field(default=15.0, ge=0.0, le=100.0)
    disqualify_on_rising_gnpa_nnpa: bool = True
    min_pcr_vs_peer_floor_pct: float = Field(default=5.0, ge=0.0)
    min_pcr_absolute_floor_pct: float = Field(default=50.0, ge=0.0, le=100.0)
    max_credit_cost_spike_bps: float = Field(default=100.0, ge=0.0)
    disqualify_on_auditor_qualification_or_resignation: bool = True


class CompositeWeightsConfig(BaseModel):
    universe_percentile_weight: float = Field(default=0.50, ge=0.0, le=1.0)
    sector_percentile_weight: float = Field(default=0.50, ge=0.0, le=1.0)
    quality_weight: float = Field(default=0.30, ge=0.0, le=1.0)
    growth_weight: float = Field(default=0.25, ge=0.0, le=1.0)
    valuation_weight: float = Field(default=0.25, ge=0.0, le=1.0)
    reinvestment_weight: float = Field(default=0.20, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_sums(self) -> CompositeWeightsConfig:
        blend_sum = self.universe_percentile_weight + self.sector_percentile_weight
        if abs(blend_sum - 1.0) > 1e-6:
            raise ValueError(
                "universe_percentile_weight + sector_percentile_weight "
                f"must equal 1.0 (got {blend_sum})"
            )
        pillar_sum = (
            self.quality_weight
            + self.growth_weight
            + self.valuation_weight
            + self.reinvestment_weight
        )
        if abs(pillar_sum - 1.0) > 1e-6:
            raise ValueError(f"composite pillar weights must equal 1.0 (got {pillar_sum})")
        return self


class QuantConfig(BaseModel):
    frozen_until_quarter: str = "FY28_Q2"
    subsidiary_divergence_threshold_pct: float = Field(default=15.0, ge=0.0)
    pending_dilution_flag_pct: float = Field(default=5.0, ge=0.0)
    equity_raises_3y_flag_count: int = Field(default=2, ge=1)
    demerger_lookback_months: int = Field(default=36, ge=1)
    non_bfsi_disqualifiers: NonBfsiDisqualifierConfig = Field(
        default_factory=NonBfsiDisqualifierConfig
    )
    bfsi_disqualifiers: BfsiDisqualifierConfig = Field(default_factory=BfsiDisqualifierConfig)
    composite_weights: CompositeWeightsConfig = Field(default_factory=CompositeWeightsConfig)
    cwip_to_gross_block_exemption: float = Field(default=0.20, ge=0.0)
    sector_feeder_cap: int = Field(default=7, ge=1)
    shortlist_target_min: int = Field(default=40, ge=1)
    shortlist_target_max: int = Field(default=60, ge=1)
    share_count_jump_flag_pct: float = Field(default=5.0, ge=0.0)
    price_jump_anomaly_pct: float = Field(default=20.0, ge=0.0)
    missing_pillar_penalty_score: float = Field(default=25.0, ge=0.0, le=100.0)

    @model_validator(mode="after")
    def validate_targets(self) -> QuantConfig:
        if self.shortlist_target_min > self.shortlist_target_max:
            raise ValueError("shortlist_target_min cannot exceed shortlist_target_max")
        return self


class QualitativeConfig(BaseModel):
    token_budget_min: int = Field(default=25000, ge=100)
    token_budget_max: int = Field(default=50000, ge=100)
    max_concalls: int = Field(default=4, ge=1)
    min_concalls_for_full_coverage: int = Field(default=2, ge=0)
    pass1_keep_count: int = Field(default=20, ge=1)
    finalist_count: int = Field(default=12, ge=1)
    mlx_model: str = "mlx-community/Llama-3.3-70B-Instruct-6bit"
    quote_fuzzy_threshold: float = Field(default=0.90, ge=0.0, le=1.0)
    anonymize_entities: bool = True
    include_demerger_queue: bool = True
    prompts_dir: str = "config/prompts"
    tournament_rounds: int = Field(default=5, ge=1)
    tournament_initial_elo: float = Field(default=1500.0, gt=0.0)
    tournament_k_factor: float = Field(default=32.0, gt=0.0)
    margin_cycle_crowding_bps: float = Field(default=300.0, ge=0.0)
    llm_backend: Literal["mlx", "heuristic"] = "mlx"
    mlx_max_tokens: int = Field(default=2048, ge=128)
    mlx_temperature: float = Field(default=0.0, ge=0.0, le=2.0)

    @model_validator(mode="after")
    def validate_qualitative_bounds(self) -> QualitativeConfig:
        if self.token_budget_min > self.token_budget_max:
            raise ValueError("token_budget_min cannot exceed token_budget_max")
        if self.finalist_count > self.pass1_keep_count:
            raise ValueError("finalist_count cannot exceed pass1_keep_count")
        return self


class PortfolioConfig(BaseModel):
    max_sector_weight_pct: float = Field(default=25.0, gt=0.0, le=100.0)
    max_stocks_per_value_chain: int = Field(default=2, ge=1)
    exit_rank_threshold: int = Field(default=45, ge=1)
    exit_consecutive_quarters: int = Field(default=2, ge=1)
    stcg_rate_pct: float = Field(default=20.0, ge=0.0, le=100.0)
    ltcg_rate_pct: float = Field(default=12.5, ge=0.0, le=100.0)
    ltcg_exemption_inr_lakh: float = Field(default=1.25, ge=0.0)
    tax_gate_hold_start_days: int = Field(default=270, ge=0)
    ltcg_holding_days: int = Field(default=365, ge=1)
    pledge_spike_threshold_pct: float = Field(default=5.0, ge=0.0)
    alert_lookback_days: int = Field(default=30, ge=1)

    @model_validator(mode="after")
    def validate_portfolio_bounds(self) -> PortfolioConfig:
        if self.tax_gate_hold_start_days > self.ltcg_holding_days:
            raise ValueError("tax_gate_hold_start_days cannot exceed ltcg_holding_days")
        return self


class PipelineSettings(BaseModel):
    project: ProjectConfig = Field(default_factory=ProjectConfig)
    tapetide: TapetideConfig = Field(default_factory=TapetideConfig)
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    quant: QuantConfig = Field(default_factory=QuantConfig)
    qualitative: QualitativeConfig = Field(default_factory=QualitativeConfig)
    portfolio: PortfolioConfig = Field(default_factory=PortfolioConfig)


def compute_quant_config_hash(cfg: QuantConfig) -> str:
    canonical = json.dumps(cfg.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_quarter_key(quarter_id: str) -> tuple[int, int] | None:
    match = _QUARTER_ID_RE.match(quarter_id.strip())
    if not match:
        return None
    fy_num = int(match.group(1))
    if fy_num < 100:
        fy_num += 2000
    return (fy_num, int(match.group(2)))


def compare_quarter_ids(q1: str, q2: str) -> int:
    k1 = _parse_quarter_key(q1)
    k2 = _parse_quarter_key(q2)
    if k1 is not None and k2 is not None:
        return -1 if k1 < k2 else (1 if k1 > k2 else 0)
    s1, s2 = q1.strip().upper(), q2.strip().upper()
    return -1 if s1 < s2 else (1 if s1 > s2 else 0)


def load_settings(path: Path | str = "config/settings.yaml") -> PipelineSettings:
    settings_path = Path(path)
    raw = yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {}
    return PipelineSettings.model_validate(raw)
