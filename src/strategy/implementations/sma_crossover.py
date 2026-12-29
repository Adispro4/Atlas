"""SMA Crossover strategy — simple moving average crossover for parameter sweep testing.

Long entry when fast SMA crosses above slow SMA.
Exit after N bars (time-based exit).

parameter_space is defined as a plain dict to avoid importing from src/backtest/.
The sweep engine validates and converts it to a ParameterSpace model at runtime.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel, Field

from src.strategy.base import BaseStrategy, TimeframeLiteral


if TYPE_CHECKING:
    import pandas as pd

    from src.strategy.models import SignalDict, SignalOutput


class SMACrossover(BaseStrategy):
    """Simple Moving Average crossover strategy.

    Goes long when the fast SMA crosses above the slow SMA.
    Exits after a configurable number of bars (hold period).
    """

    class Parameters(BaseModel):
        """Strategy parameters validated via Pydantic."""

        fast_period: int = Field(default=10, ge=2, le=100)
        slow_period: int = Field(default=30, ge=5, le=200)
        hold_bars: int = Field(default=10, ge=1, le=100)

    @property
    def name(self) -> str:
        return "sma_crossover"

    @property
    def timeframe(self) -> TimeframeLiteral:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 50

    # Parameter space for the vectorbt screener (plain dict — no backtest imports).
    # The sweep engine validates this against the ParameterSpace Pydantic model.
    parameter_space: ClassVar[dict[str, object]] = {
        "parameters": {
            "fast_period": {"start": 5.0, "stop": 50.0, "step": 5.0},
            "slow_period": {"start": 50.0, "stop": 200.0, "step": 10.0},
            "hold_bars": {"start": 24.0, "stop": 48.0, "step": 6.0},
        },
        "indicators": [
            {
                "func": "sma",
                "input_col": "close",
                "param_key": "fast_period",
                "output_name": "fast_sma",
            },
            {
                "func": "sma",
                "input_col": "close",
                "param_key": "slow_period",
                "output_name": "slow_sma",
            },
        ],
        "entry_rule": {
            "rule_type": "cross_above",
            "indicator_a": "fast_sma",
            "indicator_b": "slow_sma",
        },
        "exit_rule": {
            "rule_type": "any_of",
            "rules": [
                {"rule_type": "cross_below", "indicator_a": "fast_sma", "indicator_b": "slow_sma"},
                {"rule_type": "time_in_bars", "bar_count_param": "hold_bars"},
            ],
        },
    }

    def generate_signals(self, data: pd.DataFrame) -> SignalDict | SignalOutput:  # noqa: ARG002
        """Generate signals — used by live path, not by parameter sweep."""
        return {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 1.0},
        }

    def on_fill(self, fill_event: dict[str, object]) -> None:
        """Handle fill notification."""
