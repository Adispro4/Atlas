"""The two classes that trade a definition built from components, in the backtest and live (R60).

They add no rule of their own: what they do is in the definition, and what the
parts mean is in ``components.py``.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

import numpy as np

from src.indicators.adapter import DataFrameAdapter
from src.strategy.base import BaseStrategy, TimeframeLiteral
from src.strategy.base_universe import BaseUniverseStrategy, RebalanceFrequencyLiteral
from src.strategy.components import Market, ValueComponent
from src.strategy.definition import (
    AtLevel,
    AtPrice,
    CalmWeights,
    FixedShares,
    RankedDefinition,
    ShareOfCapital,
    Side,
    SingleDefinition,
)
from src.strategy.models import PortfolioTarget


if TYPE_CHECKING:
    import pandas as pd

    from src.strategy.components import Component
    from src.strategy.models import SignalDict


__all__: list[str] = ["RankedRuleStrategy", "RuleStrategy"]

_PERCENT = 100.0


class RuleStrategy(BaseStrategy):
    """Trades one symbol by a ``SingleDefinition``.

    While it holds a position it gives no new signal. The closing rule, the
    stop-loss or the target ends the position first. If the rules for long
    and short are true on the same day, it opens nothing.
    """

    Parameters = SingleDefinition

    def __init__(self, parameters: dict[str, Any] | None = None) -> None:
        super().__init__(parameters)
        self._definition = SingleDefinition.model_validate(self._parameters)

    @property
    def name(self) -> str:
        """The name that the strategy was given."""
        return self._definition.name

    @property
    def timeframe(self) -> TimeframeLiteral:
        """Built strategies trade on daily bars."""
        return "1 day"

    @property
    def min_warmup_bars(self) -> int:
        """Enough bars for every component."""
        return self._definition.bars_needed

    @property
    def extra_symbols(self) -> list[str]:
        """The other symbols in its conditions."""
        return self._definition.other_symbols

    def exit_reason(self, data: pd.DataFrame) -> str | None:
        """The closing rule of the side that is held."""
        held = self.position
        side = None if held is None else getattr(self._definition, held.side)
        if held is None or side is None:  # without rules for this side, its stop-loss and target end it
            return None
        if side.close_after is not None and held.sessions_held >= side.close_after:
            return f"held for {held.sessions_held} trading days"
        if side.close_when is not None and Market(data, self.other_bars).last(side.close_when) == 1:
            return f"closing rule: {side.close_when.text()}"
        return None

    def generate_signals(self, data: pd.DataFrame) -> SignalDict:
        """Open a position if the rules of exactly one side are true."""
        market = Market(data, self.other_bars)
        close = float(DataFrameAdapter.extract(data, "close")[-1])
        if self.position is not None:
            return _no_signal(close, "it holds a position")
        sides = ((1, self._definition.long), (-1, self._definition.short))
        wanted = [(sign, side) for sign, side in sides if side is not None and market.last(side.when) == 1]
        if len(wanted) != 1:
            return _no_signal(close, "the rules for long and short are both true" if wanted else "no rule is true")
        return self._open(*wanted[0], market, close)

    def on_fill(self, fill_event: dict[str, object]) -> None:
        """Nothing to do: the position comes with the next call."""

    def _open(self, sign: int, side: Side, market: Market, close: float) -> SignalDict:
        price = side.entry.price(market)
        entry = close if price is None else price
        stop = _level(side.stop, market, entry, -sign, math.nan)
        target = _level(side.target, market, entry, sign, abs(entry - stop))
        if not all(math.isfinite(price) and price > 0 for price in (entry, stop, target)):
            return _no_signal(close, "the entry, the stop-loss or the target cannot be calculated")
        if not stop * sign < entry * sign < target * sign:
            return _no_signal(
                close, f"the entry {entry:g} is not between the stop-loss {stop:g} and the target {target:g}"
            )

        size = self._definition.size
        share: float | None = None
        shares = 1.0
        if isinstance(size, FixedShares):
            shares = float(size.shares)
        elif isinstance(size, ShareOfCapital):
            share = size.percent / _PERCENT
        else:
            # What it may lose, divided by what each invested unit loses at the stop-loss. A share of the
            # capital buys at the last close, or at the most that an entry at a level can cost.
            cost = entry if isinstance(side.entry, AtLevel) else close
            share = min(size.percent / _PERCENT * cost / abs(entry - stop), 1.0)
        metadata: dict[str, Any] = {
            "stop_loss_price": stop,
            "take_profit_price": target,
            "values": _values(side.when, market),
        }
        if price is not None:
            metadata["entry_stop_price" if isinstance(side.entry, AtLevel) else "limit_price"] = price
        return {
            "signal": sign,
            "confidence": 1.0,
            "target_position_size": shares,
            "capital_share": share,
            "metadata": metadata,
        }


def _level(part: Any, market: Market, entry: float, sign: int, risk: float) -> float:
    """The price of a stop-loss or target on the side *sign* of the entry."""
    if isinstance(part, AtPrice):
        return market.last(part.at)
    return entry + sign * float(part.distance(market, entry, risk))


def _no_signal(close: float, reason: str) -> SignalDict:
    return {
        "signal": 0,
        "confidence": 0.0,
        "target_position_size": 0.0,
        "metadata": {"stop_loss_price": close, "take_profit_price": close, "reason": reason},
    }


def _values(part: Component, market: Market) -> dict[str, float]:
    """The numbers behind a condition, by their words, for the record of the signal."""
    found: dict[str, float] = {}
    for item in part.parts():
        if isinstance(item, ValueComponent):
            if item.unit != "number":
                found[item.text()] = market.last(item)
        else:
            found |= _values(item, market)
    return {text: value for text, value in found.items() if math.isfinite(value)}


class RankedRuleStrategy(BaseUniverseStrategy):
    """Holds the best symbols of a list by a ``RankedDefinition``.

    A symbol whose ranking or condition cannot be calculated does not
    qualify. If fewer qualify than it may hold, the rest stays in cash.
    """

    Parameters = RankedDefinition

    def __init__(self, parameters: dict[str, Any] | None = None) -> None:
        self._definition = RankedDefinition.model_validate(parameters or {})
        super().__init__(parameters)

    @property
    def name(self) -> str:
        """The name that the strategy was given."""
        return self._definition.name

    @property
    def universe_symbols(self) -> list[str]:
        """The list that it ranks."""
        return list(self._definition.symbols)

    @property
    def rebalance_frequency(self) -> RebalanceFrequencyLiteral:
        """How often it ranks them again."""
        return self._definition.frequency

    @property
    def min_warmup_bars(self) -> int:
        """Enough bars for every component."""
        return self._definition.bars_needed

    def generate_portfolio(self, universe_data: dict[str, pd.DataFrame]) -> PortfolioTarget:
        """Rank the symbols that qualify, and share the capital among the best."""
        rules = self._definition
        scores: dict[str, float] = {}
        for symbol in rules.symbols:
            if symbol not in universe_data:
                continue
            market = Market(universe_data[symbol])
            if rules.only_if is not None and market.last(rules.only_if) != 1:
                continue
            score = market.last(rules.rank_by)
            if math.isfinite(score):
                scores[symbol] = score
        sign = -1 if rules.best == "highest" else 1
        order = {symbol: place for place, symbol in enumerate(rules.symbols)}
        best = sorted(scores, key=lambda symbol: (sign * scores[symbol], order[symbol]))[: rules.hold]
        parts = self._parts({symbol: universe_data[symbol] for symbol in best})
        invested = rules.invested / _PERCENT * len(parts) / rules.hold
        return PortfolioTarget(
            positions={symbol: invested * part for symbol, part in parts.items()},
            confidence=1.0,
            metadata={"ranked_by": rules.rank_by.text(), "scores": {symbol: scores[symbol] for symbol in best}},
        )

    def on_fill(self, fill_event: dict[str, object]) -> None:
        """Nothing to do: the next ranking starts from the positions that are held."""

    def _parts(self, frames: dict[str, pd.DataFrame]) -> dict[str, float]:
        """How the invested capital is shared. The parts add up to 1."""
        weights = self._definition.weights
        if not isinstance(weights, CalmWeights):
            return {symbol: 1 / len(frames) for symbol in frames}
        calm: dict[str, float] = {}
        for symbol, frame in frames.items():
            close = DataFrameAdapter.extract(frame, "close")[-(weights.days + 1) :]
            swing = float(np.std(np.diff(np.log(close))))
            if swing > 0:
                calm[symbol] = 1 / swing
        total = math.fsum(calm.values())
        return {symbol: value / total for symbol, value in calm.items()}
