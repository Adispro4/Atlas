"""RSI Mean Reversion strategy — buy oversold, sell overbought.

Long entry when RSI drops below an oversold threshold (mean reversion).
Exit when RSI rises above an overbought threshold or after a max hold period.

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


class RSIMeanReversion(BaseStrategy):
    """RSI-based mean reversion strategy.

    Goes long when RSI crosses below an oversold threshold, expecting
    a reversion to the mean. Exits when RSI crosses above an overbought
    threshold or after a configurable maximum hold period.
    """

    class Parameters(BaseModel):
        """Strategy parameters validated via Pydantic."""

        rsi_period: int = Field(default=14, ge=2, le=50)
        entry_threshold: float = Field(default=30.0, ge=10.0, le=50.0)
        exit_threshold: float = Field(default=70.0, ge=50.0, le=95.0)
        hold_bars: int = Field(default=36, ge=6, le=96)

    @property
    def name(self) -> str:
        return "rsi_mean_reversion"

    @property
    def timeframe(self) -> TimeframeLiteral:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 60

    # Parameter space for the vectorbt screener (plain dict — no backtest imports).
    # The sweep engine validates this against the ParameterSpace Pydantic model.
    parameter_space: ClassVar[dict[str, object]] = {
        "parameters": {
            "rsi_period": {"start": 6.0, "stop": 30.0, "step": 4.0},
            "entry_threshold": {"start": 20.0, "stop": 40.0, "step": 5.0},
            "exit_threshold": {"start": 60.0, "stop": 85.0, "step": 5.0},
            "hold_bars": {"start": 12.0, "stop": 48.0, "step": 12.0},
        },
        "indicators": [
            {
                "func": "rsi",
                "input_col": "close",
                "param_key": "rsi_period",
                "output_name": "rsi_val",
            },
        ],
        "entry_rule": {
            "rule_type": "threshold_below",
            "indicator": "rsi_val",
            "threshold_param": "entry_threshold",
        },
        "exit_rule": {
            "rule_type": "any_of",
            "rules": [
                {
                    "rule_type": "threshold_above",
                    "indicator": "rsi_val",
                    "threshold_param": "exit_threshold",
                },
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
