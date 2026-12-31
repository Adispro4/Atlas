"""BaseStrategy abstract base class and TimeframeLiteral type.

Defines the polymorphic interface that ALL trading strategies must implement.
Both AI-generated and manually-authored strategies inherit from BaseStrategy.
"""

import abc
import copy
import typing
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

import pandas as pd

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN


if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.strategy.models import PositionView, SignalDict, SignalOutput


__all__: list[str] = ["BaseStrategy", "NAME_MAX_LENGTH", "NAME_PATTERN", "TimeframeLiteral", "VALID_TIMEFRAMES"]  # noqa: RUF022

TimeframeLiteral = Literal[
    "1 min",
    "5 mins",
    "15 mins",
    "1 hour",
    "4 hours",
    "1 day",
]
"""Valid timeframe values for strategy operating intervals."""

VALID_TIMEFRAMES: frozenset[str] = frozenset(typing.get_args(TimeframeLiteral))
"""Runtime-accessible set derived from TimeframeLiteral — single source of truth."""


class BaseStrategy(abc.ABC):
    """Abstract base class for all trading strategies.

    All strategies MUST inherit from this class and implement every
    abstract method/property. Python's ABC mechanism raises TypeError
    at instantiation time if any abstract member is missing.

    Contract guarantees:
    - generate_signals() and exit_reason() MUST be deterministic: given
      the same input DataFrame (identical row values and index), position
      and other_bars, they MUST return a byte-identical answer.
    - They MUST perform no I/O (network, disk, database) and MUST NOT
      access the system clock or environment variables.
    - They MUST NOT remember anything between calls. What they need to know
      about their position is in ``position``, which survives a restart.
    - on_fill() is informational only — returns None. The execution
      manager owns bracket lifecycle and virtual ledger updates.
    - parameters exposes the active parameter set as a read-only,
      JSON-serializable dict. Subclasses that override __init__ MUST
      call super().__init__() — omitting it leaves the backing store
      unset and any parameters access raises AttributeError rather
      than silently reporting an empty parameter set.
    """

    position: "PositionView | None" = None
    """The position in the traded symbol, or ``None`` without one. The runner sets it before each call."""

    other_bars: "Mapping[str, pd.DataFrame]" = MappingProxyType({})
    """Closed bars of each of ``extra_symbols``, up to the last session before the day of the decision in its own market.

    The runner sets them before each call.
    """

    def __init__(self, parameters: dict[str, Any] | None = None) -> None:
        """Store the active parameter set for this strategy instance.

        Zero-argument construction remains valid — every strategy authored
        before this constructor existed, and every determinism check that
        instantiates with no arguments, keeps working and reports an empty
        parameter set.

        Parameters
        ----------
        parameters : dict[str, Any] | None
            Parameter values for this instance, nested if needed. Backtest
            and live pass them checked by the strategy's ``Parameters``
            model (``parameters.py``). Copied defensively, so a caller
            mutating its own dict afterwards cannot alter this instance.
            None yields an empty dict.
        """
        self._parameters: dict[str, Any] = {} if parameters is None else copy.deepcopy(dict(parameters))

    @property
    def parameters(self) -> dict[str, Any]:
        """Active parameter set for this instance (read-only).

        Returns a defensive copy on every access — callers cannot mutate
        internal strategy state through the returned dict. The result is
        JSON-serializable, which is what the portfolio engine requires
        when it persists the parameter set to the Strategy Registry DB.
        """
        return copy.deepcopy(self._parameters)

    @property
    def extra_symbols(self) -> list[str]:
        """Symbols whose bars the strategy reads in ``other_bars`` but does not trade."""
        return []

    def exit_reason(self, data: pd.DataFrame) -> str | None:  # noqa: ARG002 — for strategies that override it
        """The closing rule: why the position must be closed at the next open, or ``None`` to hold it.

        Called only while a position is held, before ``generate_signals()``
        and on the same bars. ``self.position`` describes the position. The
        text is saved with the order and the trade. Stop-loss and target work
        at the broker and need no rule.
        """
        return None

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """Unique strategy identifier.

        Must be 1-64 characters matching pattern [a-z][a-z0-9_]*.
        """
        ...

    @property
    @abc.abstractmethod
    def timeframe(self) -> TimeframeLiteral:
        """Operating bar interval for this strategy.

        Must return one of the TimeframeLiteral values.
        """
        ...

    @property
    @abc.abstractmethod
    def min_warmup_bars(self) -> int:
        """Minimum historical bars required before signal generation.

        Must return an integer >= 1.
        """
        ...

    @abc.abstractmethod
    def generate_signals(self, data: pd.DataFrame) -> "SignalDict | SignalOutput":
        """Compute trading signals from market data.

        Parameters
        ----------
        data : pd.DataFrame
            OHLCV DataFrame with columns: open, high, low, close, volume.
            Index is a DatetimeIndex (UTC). Contains at least
            min_warmup_bars rows.

        Returns
        -------
        SignalDict | SignalOutput
            Either a plain dict matching the SignalDict TypedDict schema
            (validated externally by the execution layer), OR a SignalOutput
            Pydantic model instance (pre-validated at construction time).
            Both are accepted by the execution layer.
            - "confidence": float in [0.0, 1.0]
            - "target_position_size": float >= 0.0
            - "metadata": dict (must include stop_loss_price, take_profit_price)
        """
        ...

    @abc.abstractmethod
    def on_fill(self, fill_event: dict[str, object]) -> None:
        """Handle a fill notification from the execution engine.

        Informational only — the execution manager retains exclusive
        control over order and bracket lifecycles. Strategies may use
        this for internal bookkeeping (e.g., adjusting next signal).

        Parameters
        ----------
        fill_event : dict
            Fill details: perm_id, avg_price, filled_qty, timestamp.
        """
        ...
