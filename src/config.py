from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator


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


class PipelineSettings(BaseModel):
    project: ProjectConfig = Field(default_factory=ProjectConfig)
    tapetide: TapetideConfig = Field(default_factory=TapetideConfig)
    universe: UniverseConfig = Field(default_factory=UniverseConfig)


def load_settings(path: Path | str = "config/settings.yaml") -> PipelineSettings:
    settings_path = Path(path)
    raw = yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {}
    return PipelineSettings.model_validate(raw)
