"""EMA Momentum strategy — test fixture for pipeline integration testing.

Long entry when fast EMA crosses above slow EMA and price is above the slow EMA.
Exit when fast EMA crosses below slow EMA.
Optional short entry/exit rules for bidirectional testing.

Designed to produce a reasonable number of trades on 5-min AAPL data (2024-2025)
with the default parameter space, making it suitable for exercising every stage
of the research pipeline.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel, Field

from src.strategy.base import BaseStrategy


if TYPE_CHECKING:
    import pandas as pd


class EMAMomentum(BaseStrategy):
    """EMA crossover momentum strategy for pipeline integration tests."""

    class Parameters(BaseModel):
        """Strategy parameters validated via Pydantic."""

        fast_period: int = Field(default=8, ge=2, le=50)
        slow_period: int = Field(default=21, ge=5, le=100)
        hold_bars: int = Field(default=12, ge=1, le=50)

    @property
    def name(self) -> str:
        return "ema_momentum"

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 30

    # Parameter space for the vectorbt screener (plain dict — no backtest imports).
    parameter_space: ClassVar[dict] = {
        "parameters": {
            "fast_period": {"start": 5.0, "stop": 20.0, "step": 5.0},
            "slow_period": {"start": 20.0, "stop": 50.0, "step": 10.0},
            "hold_bars": {"start": 6.0, "stop": 18.0, "step": 6.0},
        },
        "indicators": [
            {
                "func": "ema",
                "input_col": "close",
                "param_key": "fast_period",
                "output_name": "fast_ema",
            },
            {
                "func": "ema",
                "input_col": "close",
                "param_key": "slow_period",
                "output_name": "slow_ema",
            },
        ],
        "entry_rule": {
            "rule_type": "cross_above",
            "indicator_a": "fast_ema",
            "indicator_b": "slow_ema",
        },
        "exit_rule": {
            "rule_type": "any_of",
            "rules": [
                {"rule_type": "cross_below", "indicator_a": "fast_ema", "indicator_b": "slow_ema"},
                {"rule_type": "time_in_bars", "bar_count_param": "hold_bars"},
            ],
        },
    }

    def generate_signals(self, data: pd.DataFrame) -> dict:
        """Generate signals — used by live path, not by parameter sweep."""
        return {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 1.0},
        }

    def on_fill(self, fill_event: dict) -> None:
        """Handle fill notification."""
