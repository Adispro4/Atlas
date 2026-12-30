"""What becomes of a universe strategy's answer, shared by live trading and the strategy backtest."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from src.core.precision import to_execution_decimal
from src.indicators.core import atr as compute_atr
from src.strategy.models import PortfolioTarget


if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    import pandas as pd

    from src.core.config import UniverseBracketOverrideConfig
    from src.strategy.base_universe import BaseUniverseStrategy


__all__: list[str] = ["AtrBracket", "atr_bracket_of", "atr_bracket_prices", "within_universe"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}


@dataclass(frozen=True)
class AtrBracket:
    """How far the stop-loss and target of a universe strategy's entries are away, in average true ranges."""

    atr_period: int = 14
    stop_loss_atr_multiplier: float = 2.0
    take_profit_atr_multiplier: float = 3.0


def atr_bracket_of(
    strategy: BaseUniverseStrategy, name: str, overrides: Mapping[str, UniverseBracketOverrideConfig]
) -> AtrBracket | None:
    """The brackets a strategy uses, or ``None`` if it has none. ``universe_bracket_overrides`` goes first."""
    override = overrides.get(name)
    if override is not None:
        if override.bracket_policy != "atr_bracket":
            return None
        return AtrBracket(
            atr_period=override.atr_period,
            stop_loss_atr_multiplier=override.stop_loss_atr_multiplier,
            take_profit_atr_multiplier=override.take_profit_atr_multiplier,
        )
    return AtrBracket() if getattr(strategy, "bracket_policy", "exempt") == "atr_bracket" else None


def atr_bracket_prices(
    symbol: str, action: str, price: float, bars: pd.DataFrame, bracket: AtrBracket
) -> tuple[float, float]:
    """Stop-loss and target of an entry at *price*.

    If there is no usable range, both are 0.01, which the bracket check of the entry refuses.
    """
    try:
        high = bars["high"].to_numpy(dtype=np.float64)
        low = bars["low"].to_numpy(dtype=np.float64)
        close = bars["close"].to_numpy(dtype=np.float64)

        if len(high) < bracket.atr_period + 1:
            logger.warning(
                "Insufficient data for ATR on %s (%d bars < %d+1) — using sentinel",
                symbol,
                len(high),
                bracket.atr_period,
                extra=_DOMAIN,
            )
            return 0.01, 0.01

        latest_atr = float(compute_atr(high, low, close, bracket.atr_period)[-1])
        if not math.isfinite(latest_atr) or latest_atr <= 0:
            return 0.01, 0.01

        side = 1 if action == "BUY" else -1
        stop = float(to_execution_decimal(price - side * latest_atr * bracket.stop_loss_atr_multiplier))
        target = float(to_execution_decimal(price + side * latest_atr * bracket.take_profit_atr_multiplier))
        return max(stop, 0.01), max(target, 0.01)

    except (TypeError, ValueError, IndexError, KeyError, ArithmeticError) as exc:
        logger.warning("ATR bracket computation failed for %s: %s — using sentinel", symbol, exc, extra=_DOMAIN)
        return 0.01, 0.01


def within_universe(target: PortfolioTarget, symbols: Collection[str], name: str) -> PortfolioTarget:
    """The target without symbols that are not in the strategy's universe."""
    for symbol in target.positions.keys() - set(symbols):
        logger.warning("Filtered out-of-universe position %s from %s", symbol, name, extra=_DOMAIN)
    return PortfolioTarget(
        positions={symbol: weight for symbol, weight in target.positions.items() if symbol in symbols},
        confidence=target.confidence,
        metadata=target.metadata,
        limit_prices=target.limit_prices,
    )
