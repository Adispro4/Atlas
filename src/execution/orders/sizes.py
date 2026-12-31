"""How much of the full size a strategy trades (R103).

A strategy whose results have fallen can be set to open positions at half
size. A position keeps the share of the full size with which it was opened,
until it is closed: whatever the strategy wants for it is scaled alike. So the
strategy trades as it was tested, only smaller. It never learns of this. What
it is told about its position is the full size, because a rule such as "keep
what is held" would halve the position again on each day.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.order_rules import whole_shares


if TYPE_CHECKING:
    from src.execution.state.drift_records import DriftRecords


__all__: list[str] = ["PositionSizes", "Scaled"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_ZERO = Decimal(0)
_ONE = Decimal(1)


@dataclass(frozen=True)
class Scaled:
    """A wanted position in the size that is traded."""

    target: Decimal
    full: Decimal
    factor: Decimal


class PositionSizes:
    """The size factor of each strategy, and the share of each position that was opened with one."""

    def __init__(self, records: DriftRecords | None = None) -> None:
        self._records = records
        self._factors: dict[str, Decimal] = records.size_factors() if records is not None else {}
        self._positions: dict[tuple[str, str], tuple[Decimal, Decimal, Decimal]] = (
            records.position_sizes() if records is not None else {}
        )

    # ── The factor of new positions ──────────────────────────────────────

    def factor(self, name: str) -> Decimal:
        """The share of the full size that new positions of the strategy get."""
        return self._factors.get(name, _ONE)

    def set_factor(self, name: str, factor: Decimal) -> None:
        """Use *factor* for new positions from now on. ``DriftRecords.change_size()`` has saved it."""
        self._factors[name] = factor

    def fill_up(self, name: str) -> None:
        """Let the open positions go back to the full size at the next change that the strategy wants."""
        for (owner, symbol), (_factor, full, sent) in list(self._positions.items()):
            if owner == name:
                self._save(name, symbol, (_ONE, full, sent))

    # ── Orders ───────────────────────────────────────────────────────────

    def scaled(self, name: str, symbol: str, held: Decimal, wanted: Decimal) -> Scaled:
        """The position to trade if the strategy wants *wanted* and *held* is there. Both are signed."""
        same_side = held * wanted > _ZERO
        size = self._positions.get((name, symbol)) if same_side else None
        # A position without an entry of its own has the full size.
        factor = (size[0] if size is not None else _ONE) if same_side else self.factor(name)
        target = whole_shares(wanted * factor)
        if same_side and target == _ZERO:
            target = _ONE if wanted > _ZERO else -_ONE  # rounding must not close it
        return Scaled(target, wanted, factor)

    def remember(self, name: str, symbol: str, scaled: Scaled) -> None:
        """Keep what a position was meant to be. Call it before the order is sent.

        Raises ``sqlite3.Error`` if it cannot be saved: after a restart the
        strategy would be told of a position that it never wanted.
        """
        if scaled.target == _ZERO:
            return  # the drift check still needs the share of what closes now
        if scaled.target == scaled.full:
            if (name, symbol) in self._positions:
                self._save(name, symbol, None)
        else:
            self._save(name, symbol, (scaled.factor, abs(scaled.full), abs(scaled.target)))

    # ── What others are told ─────────────────────────────────────────────

    def as_wanted(self, name: str, symbol: str, held: Decimal) -> Decimal:
        """The position in the size that the strategy wanted."""
        size = self._positions.get((name, symbol))
        if size is None or size[0] == _ONE or held == _ZERO:
            return held
        _factor, full, sent = size
        return (held * full / sent).to_integral_value()

    def share(self, name: str, symbol: str) -> Decimal:
        """The share of the full size that an open or just closed position has."""
        size = self._positions.get((name, symbol))
        return _ONE if size is None else size[2] / size[1]

    def forget_closed(self, name: str, open_symbols: set[str]) -> None:
        """Remove what is known about positions that no longer exist."""
        for owner, symbol in list(self._positions):
            if owner == name and symbol not in open_symbols:
                try:
                    self._save(name, symbol, None)
                except sqlite3.Error as exc:
                    logger.warning("Could not tidy up the size of %s in %s: %s", name, symbol, exc, extra=_DOMAIN)

    def _save(self, name: str, symbol: str, size: tuple[Decimal, Decimal, Decimal] | None) -> None:
        if self._records is not None:
            self._records.save_position_size(name, symbol, size)
        if size is None:
            self._positions.pop((name, symbol), None)
        else:
            self._positions[name, symbol] = size
