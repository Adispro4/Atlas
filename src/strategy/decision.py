"""One question to a single-symbol strategy, asked in the same way by the backtest and by live trading."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Mapping

    import pandas as pd

    from src.strategy.base import BaseStrategy
    from src.strategy.models import PositionView


__all__: list[str] = ["LESS_THAN_ONE_SHARE", "CloseRequest", "ask_strategy"]

LESS_THAN_ONE_SHARE = "its share of the capital buys less than one share"

_MAX_REASON_LENGTH = 200


@dataclass(frozen=True)
class CloseRequest:
    """The strategy's closing rule wants to be out of the position."""

    reason: str


def ask_strategy(
    strategy: BaseStrategy,
    bars: pd.DataFrame,
    position: PositionView | None,
    other_bars: Mapping[str, pd.DataFrame] | None = None,
) -> Any:
    """What the strategy wants on these closed bars.

    A held position is put to its closing rule first. If that closes it, the
    strategy is not asked for a signal, so it cannot open another position in
    the same run. Returns a ``CloseRequest``, or the answer of
    ``generate_signals()``, which the caller still has to validate. Raises
    whatever the strategy raises, and ``TypeError`` for an invalid reason.
    """
    strategy.position = position
    strategy.other_bars = dict(other_bars or {})
    if position is not None:
        reason = strategy.exit_reason(bars.copy())
        if reason is not None:
            if not isinstance(reason, str) or not reason.strip():
                msg = f"exit_reason() must return a text or None, not {reason!r}"
                raise TypeError(msg)
            return CloseRequest(reason.strip()[:_MAX_REASON_LENGTH])
    return strategy.generate_signals(bars)
