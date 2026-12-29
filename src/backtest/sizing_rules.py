"""Position sizing rule models — type definitions for the sizing evaluation framework.

Defines the Pydantic model hierarchy for four position sizing rules used in
post-screening evaluation. These are pure type definitions only — the execution
engine that applies these rules against OOS data is deferred to Feature 3.4b.

No imports from src/live/, src/dashboard/, or src/notifications/.

Sizing rules:
- FixedFractionalRule: Risk a fixed % of equity per trade
- ATRScaledRule: Volatility-adjusted sizing via rolling ATR
- VolatilityTargetingRule: Dynamic exposure normalized to target annualized vol
- FractionalKellyRule: Optimal fraction from trailing win rate and payoff ratio

Status: Models defined in Feature 3.1. Execution engine deferred to Feature 3.4b.
See: .kiro/steering/position_sizing_evaluation.md
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


__all__: list[str] = [
    "ATRScaledRule",
    "FixedFractionalRule",
    "FractionalKellyRule",
    "SizingComparisonReport",
    "SizingMetricsRow",
    "SizingRuleConfig",
    "VolatilityTargetingRule",
]


# ── Individual Sizing Rule Models ─────────────────────────────────────────────


class FixedFractionalRule(BaseModel):
    """Risk a fixed percentage of current equity per trade.

    Position size = (equity * risk_pct) / (entry_price - stop_loss_price)
    Requires stop-loss distance for each entry signal (computed from ATR
    by the sizing evaluator if not explicitly provided).
    """

    model_config = {"frozen": True}

    rule_type: Literal["fixed_fractional"] = "fixed_fractional"
    risk_pct: float = Field(default=0.02, gt=0.0, le=1.0)


class ATRScaledRule(BaseModel):
    """Position size inversely proportional to rolling ATR.

    Position size = (equity * risk_pct) / (ATR * atr_multiplier)
    Higher volatility = smaller position, lower volatility = larger position.
    """

    model_config = {"frozen": True}

    rule_type: Literal["atr_scaled"] = "atr_scaled"
    atr_period: int = Field(default=14, ge=2, le=200)
    risk_pct: float = Field(default=0.02, gt=0.0, le=1.0)
    atr_multiplier: float = Field(default=2.0, gt=0.0, le=10.0)


class VolatilityTargetingRule(BaseModel):
    """Dynamic portfolio exposure normalized to target annualized volatility.

    Position size = (target_vol / realized_vol) * base_position
    Dampens exposure in high-vol regimes, amplifies in low-vol.
    """

    model_config = {"frozen": True}

    rule_type: Literal["vol_targeting"] = "vol_targeting"
    target_vol: float = Field(default=0.15, gt=0.0, le=1.0)
    lookback_days: int = Field(default=20, ge=5, le=252)


class FractionalKellyRule(BaseModel):
    """Optimal fraction from trailing win rate and average payoff ratio.

    Full Kelly = win_rate - (1 - win_rate) / payoff_ratio
    Position size = equity * full_kelly * kelly_fraction
    Requires trailing trade history for win_rate and payoff estimation.
    """

    model_config = {"frozen": True}

    rule_type: Literal["kelly"] = "kelly"
    kelly_fraction: float = Field(default=0.25, gt=0.0, le=1.0)
    lookback_trades: int = Field(default=20, ge=5, le=200)


# ── Discriminated Union ───────────────────────────────────────────────────────


SizingRuleConfig = FixedFractionalRule | ATRScaledRule | VolatilityTargetingRule | FractionalKellyRule
"""Union of all sizing rule types for polymorphic deserialization."""


# ── Output Models ─────────────────────────────────────────────────────────────


class SizingMetricsRow(BaseModel):
    """Performance metrics for a single sizing rule evaluation."""

    model_config = {"frozen": True}

    rule_name: str
    rule_type: str
    parameters: dict[str, float | int]
    sharpe: float
    sortino: float
    max_drawdown: float
    calmar: float
    win_rate: float
    profit_factor: float


class SizingComparisonReport(BaseModel):
    """Comparison matrix of sizing rules against the all-in baseline.

    The baseline row uses rule_name="all_in" and represents the un-sized
    backtest result from the original screening run.
    """

    model_config = {"frozen": True}

    strategy_name: str
    symbol: str
    bar_size: str
    oos_bar_count: int
    baseline: SizingMetricsRow
    rules: list[SizingMetricsRow]
