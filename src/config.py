"""Pydantic configuration loader for config/settings.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, model_validator


class ProjectConfig(BaseModel):
    name: str = "nse-alpha-pipeline"
    db_path: str = "data/pipeline.duckdb"
    raw_dir: str = "data/raw"
    processed_dir: str = "data/processed"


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


class NonBFSIDisqualifiers(BaseModel):
    max_promoter_pledge_pct: float = 15.0
    require_positive_3y_cfo_to_ebitda: bool = True
    max_consecutive_negative_cfo_years: int = 2
    disqualify_on_auditor_qualification_or_resignation: bool = True
    max_receivable_days_drift_vs_rev_pct: float = 25.0


class BFSIDisqualifiers(BaseModel):
    disqualify_on_rising_gnpa_nnpa: bool = True
    min_pcr_vs_peer_floor_pct: float = 5.0
    max_credit_cost_spike_bps: int = 100
    disqualify_on_auditor_qualification_or_resignation: bool = True


class CompositeWeights(BaseModel):
    universe_percentile_weight: float = 0.50
    sector_percentile_weight: float = 0.50
    quality_weight: float = 0.30
    growth_weight: float = 0.25
    valuation_weight: float = 0.25
    reinvestment_weight: float = 0.20


class QuantConfig(BaseModel):
    frozen_until_quarter: str = "FY28_Q2"
    subsidiary_divergence_threshold_pct: float = 15.0
    pending_dilution_flag_pct: float = 5.0
    equity_raises_3y_flag_count: int = 2
    demerger_lookback_months: int = 36
    non_bfsi_disqualifiers: NonBFSIDisqualifiers = Field(default_factory=NonBFSIDisqualifiers)
    bfsi_disqualifiers: BFSIDisqualifiers = Field(default_factory=BFSIDisqualifiers)
    composite_weights: CompositeWeights = Field(default_factory=CompositeWeights)
    cwip_to_gross_block_exemption: float = 0.20
    sector_feeder_cap: int = 7
    stage3_pool_target: tuple[int, int] = (40, 60)


class QualitativeConfig(BaseModel):
    token_budget: tuple[int, int] = (25000, 50000)
    pass1_keep_count: int = 20
    finalist_count: int = 12
    mlx_model: str = "mlx-community/Llama-3.3-70B-Instruct-6bit"
    quote_fuzzy_threshold: float = 0.90
    anonymize_entities: bool = True


class PortfolioConfig(BaseModel):
    max_sector_weight_pct: float = 25.0
    max_stocks_per_value_chain: int = 2
    exit_rank_threshold: int = 45
    exit_consecutive_quarters: int = 2
    stcg_rate: float = 0.20
    ltcg_rate: float = 0.125
    ltcg_exemption_inr: int = 125000
    tax_gate_hold_months_range: tuple[int, int] = (9, 12)


class PipelineSettings(BaseModel):
    project: ProjectConfig = Field(default_factory=ProjectConfig)
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    quant: QuantConfig = Field(default_factory=QuantConfig)
    qualitative: QualitativeConfig = Field(default_factory=QualitativeConfig)
    portfolio: PortfolioConfig = Field(default_factory=PortfolioConfig)


def load_settings(path: Path | str = "config/settings.yaml") -> PipelineSettings:
    """Load and validate pipeline settings from a YAML file."""
    settings_path = Path(path)
    raw = yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {}
    return PipelineSettings.model_validate(raw)
