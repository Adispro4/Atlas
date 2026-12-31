"""Execution manager — signal intake, order construction, fill processing.

This module defines the data structures, ``VirtualLedger``, and
``ExecutionManager`` for the live execution engine.

Module layout (Feature 4.4):
  - ``VirtualPosition`` — frozen dataclass for per-strategy position snapshots.
  - ``OrderResult``     — frozen dataclass returned by ``submit_signal()``.
  - ``VirtualLedger``   — in-memory per-strategy position tracker (FIFO cost basis).
  - ``ExecutionManager`` — orchestrator: signal validation, risk gate, order
    construction, audit persistence, fill processing, emergency liquidation.

Dependency constraints:
  - No imports from ``src/backtest/`` (enforced by import-linter).
  - Imports ``GateResult``, ``RiskGate``, ``BracketPolicy`` from ``src/execution/risk``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import sqlite3
from collections import deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError as _PydanticValidationError

from src.core.alerts import alert
from src.core.const import ORPHAN_STRATEGY_NAME, STOP_ENTRY_TYPES, WORKING_ORDER_STATUSES
from src.core.currency import NO_PROFIT, VIEW_CURRENCIES, FillInViews, MissingRateError, Profit, Valuation, split_profit
from src.core.entry_fills import stop_entry_fill
from src.core.errors import PrecisionError, StateTransitionError
from src.core.events import ErrorEvent, ExecDetailsEvent, OrderStatusEvent
from src.core.order_rules import US_STEPS, brackets_fit_entry, derived_entry_price, to_tick, whole_shares
from src.core.position_sizes import PositionSizes
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    from src.core.context import LiveContext
    from src.core.contracts import EquityContract
    from src.core.markets import Market
    from src.core.order_rules import PriceSteps
    from src.core.types import SymbolPriceProvider
    from src.execution.orders.position_changes import PositionChange, Protection
    from src.execution.orders.price_steps import PriceRules
    from src.execution.orders.risk import GateResult, RiskGate
    from src.execution.orders.trading_hours import TradingHours


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag for execution operations (product_requirements.md §3)."""

_ZERO: Decimal = Decimal("0")
_ONE: Decimal = Decimal(1)
"""Reusable zero constant for Decimal comparisons and defaults."""


# ── VirtualPosition ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class VirtualPosition:
    """Immutable snapshot of a per-strategy, per-symbol position.

    Updated exclusively on confirmed fill callbacks (``filled > 0``).
    No other event type (submission, acknowledgment, cancellation,
    rejection) mutates virtual positions.

    All monetary fields (``quantity``, ``avg_entry_price``,
    ``unrealized_pnl``, ``realized_pnl``) use ``decimal.Decimal``
    per ``tech_constraints.md`` section 1 (Hybrid Split — Money Path).

    Attributes:
        strategy_name: Strategy that owns this position.  Matches
            ``BaseStrategy.name`` regex ``[a-z][a-z0-9_]*``, 1-64 chars.
        symbol: Instrument ticker (e.g. ``"AAPL"``).
        side: Current position direction — ``"LONG"``, ``"SHORT"``,
            or ``"FLAT"``.  Set to ``"FLAT"`` when ``quantity`` is zero.
        quantity: Signed position size.  Positive for long, negative for
            short, zero for flat.
        avg_entry_price: Weighted-average entry price of the current
            position (FIFO cost basis).  Zero when flat.
        entry_time: UTC timestamp of the first fill that opened this
            position.
        last_update_time: UTC timestamp of the most recent fill that
            modified this position.
        perm_id: IBKR permanent order ID from the most recent fill.
            ``None`` if no fill has been processed yet.
        unrealized_pnl: Mark-to-market unrealized PnL of the current
            open position.
        realized_pnl: Cumulative realized PnL from all closed portions
            of this strategy+symbol pair.  Retained even when flat
            (Req 7 AC-9).
        close_reason: Why this position was intentionally closed, or
            ``None`` if the position was not deliberately flattened.
            Valid values: ``"strategy_exit"``, ``"kill_switch"``,
            ``"operator_flatten"``, ``"reconciliation_adopt"``.
            Set once at construction time (frozen dataclass).
            Used by boot reconciliation to distinguish intentional closes
            from unexpected discrepancies.
        sec_type: IBKR contract security type for this position.
            Populated from the ``Contract.secType`` field when fills are
            processed.  Used by ``_build_emergency_order()`` (Feature 5.4)
            to determine emergency order type and collar width.
            Defaults to ``"STK"`` for backward compatibility with
            existing positions that predate this field.
    """

    strategy_name: str
    symbol: str
    side: str
    quantity: Decimal
    avg_entry_price: Decimal
    entry_time: datetime
    last_update_time: datetime
    perm_id: int | None
    unrealized_pnl: Decimal
    realized_pnl: Decimal
    close_reason: str | None = None
    sec_type: str = "STK"
    currency: str = "USD"
    """Of the prices and of the profit in this record."""
    entry_rates: Mapping[str, Decimal] | None = None
    """What one unit of ``currency`` was worth in each view currency at entry, weighted by cost."""


class LedgerRates(Protocol):
    """Currencies and rates for the ledger. ``LiveRates`` implements it."""

    def currency_of(self, symbol: str) -> str: ...

    def in_views(self, currency: str) -> Mapping[str, Decimal]: ...


# ── OrderResult ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class OrderResult:
    """Immutable result from ``ExecutionManager.submit_signal()``.

    Every call to ``submit_signal()`` returns an ``OrderResult``
    regardless of outcome — validation errors, risk gate rejections,
    and successful submissions all produce one.

    Attributes:
        status: Outcome descriptor.  One of:

            - ``"submitted"`` — order(s) sent to the gateway.
            - ``"rejected"`` — risk gate blocked the order.
            - ``"validation_error"`` — input failed pre-gate validation
              (bad strategy name, invalid signal, NaN price, etc.).
            - ``"no_action"`` — signal was flat (``signal == 0``).
            - ``"no_delta"`` — target position matches current position.
            - ``"aborted_kill_switch"`` — kill switch activated between
              audit write and gateway submission.
            - ``"submit_failed"`` — gateway raised ``IBKRConnectionError``
              during ``place_order()`` call.
            - ``"audit_write_failed"`` — SQLite write-ahead audit insert
              failed; order NOT sent to gateway (EC-2).

        order_id: Parent order ID allocated by ``OrderIdDispenser``.
            ``None`` for non-submitted outcomes.
        perm_id: IBKR persistent order ID.  ``None`` until the first
            ``order_status`` callback populates it.
        rejection_reason: Human-readable reason string for ``"rejected"``
            and ``"validation_error"`` outcomes.  ``None`` otherwise.
        gate_result: The ``GateResult`` from risk gate evaluation, if
            the signal reached the gate pipeline.  ``None`` for
            validation errors and flat/no-delta shortcuts.
    """

    status: str
    order_id: int | None = None
    perm_id: int | None = None
    rejection_reason: str | None = None
    gate_result: GateResult | None = None


# ── VirtualLedger ─────────────────────────────────────────────────────────────


@dataclass
class _FillLot:
    """Internal FIFO entry lot for cost basis tracking.

    NOT frozen — quantity is consumed as closing fills drain the lot.
    This is a private implementation detail of ``VirtualLedger``;
    external callers see only the immutable ``VirtualPosition`` snapshot.
    """

    price: Decimal
    remaining: Decimal  # unsigned; decremented as lots are consumed
    rates: Mapping[str, Decimal]  # when it was bought, for each view currency


type SavedEntry = tuple[VirtualPosition | None, tuple[_FillLot, ...], dict[str, Profit] | None]


class VirtualLedger:
    """In-memory per-strategy position tracker with FIFO cost basis.

    Updated exclusively on confirmed fill callbacks.  No other event type
    (submission, acknowledgment, cancellation, rejection) mutates
    virtual positions (Req 7.2, Property 4).

    All monetary arithmetic uses ``decimal.Decimal`` throughout —
    ``float`` never appears in any intermediate computation
    (``tech_constraints.md`` §1, Property 3).

    Prices and profit of a position are in the currency it trades in.
    ``valuation()`` gives them in a view currency, with the exchange rates of
    each entry. Without *rates*, everything is in dollars at a rate of 1.
    """

    def __init__(self, rates: LedgerRates | None = None) -> None:
        self._rates = rates
        self._positions: dict[str, dict[str, VirtualPosition]] = {}
        self._fill_lots: dict[str, dict[str, deque[_FillLot]]] = {}
        self._realized: dict[tuple[str, str], dict[str, Profit]] = {}

    def currency_of(self, symbol: str) -> str:
        """The currency that *symbol* trades in."""
        return "USD" if self._rates is None else self._rates.currency_of(symbol)

    def _rates_now(self, symbol: str) -> Mapping[str, Decimal]:
        return self.in_views(self.currency_of(symbol))

    def in_views(self, currency: str) -> Mapping[str, Decimal]:
        """What one unit of *currency* is worth now in each view currency."""
        return dict.fromkeys(VIEW_CURRENCIES, _ONE) if self._rates is None else self._rates.in_views(currency)

    # ── Public read API ──────────────────────────────────────────────────

    def get_position(
        self,
        strategy_name: str,
        symbol: str,
    ) -> VirtualPosition:
        """Return the current position snapshot for *strategy_name* + *symbol*.

        If no position record exists, returns a default FLAT position
        with ``quantity=0``, ``avg_entry_price=0``, and zeroed PnL.
        """
        strat_positions = self._positions.get(strategy_name)
        if strat_positions is not None:
            pos = strat_positions.get(symbol)
            if pos is not None:
                return pos
        # Default FLAT position — no record exists yet
        now = datetime.now(UTC)
        return VirtualPosition(
            strategy_name=strategy_name,
            symbol=symbol,
            side="FLAT",
            quantity=_ZERO,
            avg_entry_price=_ZERO,
            entry_time=now,
            last_update_time=now,
            perm_id=None,
            unrealized_pnl=_ZERO,
            realized_pnl=_ZERO,
        )

    def get_all_positions(self) -> dict[str, dict[str, VirtualPosition]]:
        """Return a shallow copy of all tracked positions.

        The outer dict is copied so mutations by the caller do not
        affect internal state.  The inner dicts are also copied.
        ``VirtualPosition`` values are frozen dataclasses and safe
        to share.
        """
        return {strat: dict(symbols) for strat, symbols in self._positions.items()}

    def get_positions_for_strategy(self, strategy_name: str) -> dict[str, VirtualPosition]:
        """Return a shallow copy of positions for a single strategy.

        More efficient than ``get_all_positions()`` when only one
        strategy's positions are needed — avoids copying the outer
        dict and all other strategies' inner dicts.

        Returns an empty dict if the strategy has no tracked positions.
        ``VirtualPosition`` values are frozen dataclasses and safe
        to share.
        """
        strat_positions = self._positions.get(strategy_name)
        if strat_positions is None:
            return {}
        return dict(strat_positions)

    # ── Rehydration API ────────────────────────────────────────────────

    def restore_position(
        self,
        position: VirtualPosition,
        lots: Iterable[tuple[Decimal, Decimal, Mapping[str, Decimal] | None]] | None = None,
        realized: Mapping[str, Profit] | None = None,
    ) -> VirtualPosition:
        """Inject a persisted position during startup rehydration.

        Called exclusively by ``StatePersistence.rehydrate_positions()``
        (Feature 4.5) to reconstruct the in-memory ledger from
        ``live_state.sqlite`` on process restart.

        Creates a single synthetic ``_FillLot`` with
        ``price=position.avg_entry_price`` and
        ``remaining=abs(position.quantity)`` so that subsequent
        ``on_fill()`` calls compute correct FIFO cost basis against
        the rehydrated entry price.  With *lots*, the price, size and
        exchange rates of each entry that is still open, oldest first, cost
        basis and average entry price go on exactly as before the restart.

        Without entry rates, those of the position it replaces count, else
        today's. *realized* replaces the profit taken so far, for each view
        currency. Without it that profit stays, and for a new position it is
        worked out from ``realized_pnl``. Returns the position as the ledger holds it.

        Does NOT trigger any persistence operations — this IS the
        rehydration path.

        Parameters
        ----------
        position : VirtualPosition
            A position snapshot previously persisted to
            ``strategy_positions``.  For the rehydration-from-SQLite
            path, callers should filter zero-quantity rows before
            calling (no fill lot to reconstruct).  Runtime ledger
            corrections (e.g. ``PositionMonitor._apply_ledger_adjustment``
            in Feature 9.2) may legitimately pass zero-quantity
            positions to record a full close — this is handled
            correctly.
        """
        strategy = position.strategy_name
        symbol = position.symbol

        # Create nested dicts if absent
        if strategy not in self._positions:
            self._positions[strategy] = {}
            self._fill_lots[strategy] = {}

        rates = position.entry_rates
        if rates is None and symbol in self._positions[strategy]:
            rates = self._positions[strategy][symbol].entry_rates
        if rates is None:
            rates = self._rates_now(symbol)
        if realized is not None:
            self._realized[strategy, symbol] = dict(realized)
        elif (strategy, symbol) not in self._realized and position.realized_pnl:
            self._realized[strategy, symbol] = {
                view: Profit(position.realized_pnl * rate, _ZERO) for view, rate in rates.items()
            }

        # Create a single synthetic FIFO lot from the persisted average
        # entry price so subsequent on_fill() calls compute correct
        # realized PnL against the rehydrated cost basis.
        if position.quantity == _ZERO:
            lots = ()
        elif lots is None:
            lots = [(position.avg_entry_price, abs(position.quantity), rates)]
        restored = deque(_FillLot(price=price, remaining=size, rates=known or rates) for price, size, known in lots)
        self._fill_lots[strategy][symbol] = restored
        position = replace(position, currency=self.currency_of(symbol), entry_rates=_entry_rates(restored) or rates)
        self._positions[strategy][symbol] = position
        return position

    def entry(self, strategy_name: str, symbol: str) -> SavedEntry:
        """A position with all that belongs to it, for ``put_entry()``."""
        return (
            self._positions.get(strategy_name, {}).get(symbol),
            tuple(replace(lot) for lot in self._fill_lots.get(strategy_name, {}).get(symbol, ())),
            self._realized.get((strategy_name, symbol)),
        )

    def put_entry(self, strategy_name: str, symbol: str, entry: SavedEntry) -> None:
        """Replace a position by an earlier state of it, or by one that was worked out again."""
        position, lots, realized = entry
        if position is None:
            self._positions.get(strategy_name, {}).pop(symbol, None)
            self._fill_lots.get(strategy_name, {}).pop(symbol, None)
        else:
            self._positions[strategy_name][symbol] = position
            self._fill_lots[strategy_name][symbol] = deque(lots)
        if realized is None:
            self._realized.pop((strategy_name, symbol), None)
        else:
            self._realized[strategy_name, symbol] = realized

    # ── Valuation ────────────────────────────────────────────────────────

    def open_symbols(self) -> set[str]:
        """Symbols with an open position in any strategy."""
        return {
            symbol
            for positions in self._positions.values()
            for symbol, position in positions.items()
            if position.quantity != _ZERO
        }

    def mark_to_market(self, get_price: Callable[[str], Decimal | None]) -> None:
        """Set the unrealised profit of every open position from current prices.

        A position whose price is unknown keeps the value it has.
        """
        for positions in self._positions.values():
            for symbol, position in positions.items():
                price = get_price(symbol) if position.quantity != _ZERO else None
                if price is not None:
                    profit = (price - position.avg_entry_price) * position.quantity
                    positions[symbol] = replace(position, unrealized_pnl=profit)

    def realized(self, strategy_name: str, symbol: str) -> Mapping[str, Profit]:
        """Profit taken so far, for each view currency."""
        return self._realized.get((strategy_name, symbol), dict.fromkeys(VIEW_CURRENCIES, NO_PROFIT))

    def valuation(self, strategy_name: str, view: str) -> Valuation:
        """Results of a strategy in *view*, at the prices of the last ``mark_to_market()`` and today's rates."""
        realized = unrealized = NO_PROFIT
        market_value = exposure = _ZERO
        count = 0
        for symbol, position in self._positions.get(strategy_name, {}).items():
            realized += self.realized(strategy_name, symbol)[view]
            if position.quantity == _ZERO:
                continue
            rate = self._rates_now(symbol)[view]
            price = position.avg_entry_price + position.unrealized_pnl / position.quantity
            unrealized += self._open_profit(position, price, view)
            value = position.quantity * price * rate
            market_value += value
            exposure += abs(value)
            count += 1
        return Valuation(realized, unrealized, market_value, exposure, count)

    def open_profit(self, strategy_name: str, view: str, prices: Mapping[str, Decimal]) -> dict[str, Decimal]:
        """What each open position of a strategy has won or lost in *view* at *prices* and today's rates.

        Raises ``KeyError`` if the price of one is missing.
        """
        return {
            symbol: self._open_profit(position, prices[symbol], view).total
            for symbol, position in self._positions.get(strategy_name, {}).items()
            if position.quantity != _ZERO
        }

    def _open_profit(self, position: VirtualPosition, price: Decimal, view: str) -> Profit:
        sign, rate = 1 if position.quantity > _ZERO else -1, self._rates_now(position.symbol)[view]
        lots = self._fill_lots[position.strategy_name][position.symbol]
        return sum(
            (split_profit(sign * lot.remaining, lot.price, price, lot.rates[view], rate) for lot in lots), NO_PROFIT
        )

    def valuations(self, view: str) -> dict[str, Valuation]:
        """``valuation()`` of every strategy that has, or had, a position."""
        return {name: self.valuation(name, view) for name in self._positions}

    def values(self, view: str) -> dict[tuple[str, str], Decimal]:
        """Signed value of every open position in *view*, by strategy and symbol."""
        return {
            (name, symbol): (position.quantity * position.avg_entry_price + position.unrealized_pnl)
            * self._rates_now(symbol)[view]
            for name, positions in self._positions.items()
            for symbol, position in positions.items()
            if position.quantity != _ZERO
        }

    # ── Fill processing ──────────────────────────────────────────────────

    def on_fill(
        self,
        *,
        strategy_name: str,
        symbol: str,
        fill_qty: Decimal,
        fill_price: Decimal,
        perm_id: int,
        timestamp: datetime,
        close_reason: str | None = None,
        sec_type: str = "STK",
    ) -> VirtualPosition:
        """Process a confirmed broker fill and update the virtual position.

        Parameters
        ----------
        strategy_name : str
            Name of the strategy that owns the order.
        symbol : str
            Instrument ticker.
        fill_qty : Decimal
            Signed fill quantity — positive for BUY, negative for SELL.
        fill_price : Decimal
            Execution price for this fill.
        perm_id : int
            IBKR permanent order ID for this fill.
        timestamp : datetime
            UTC timestamp of the fill event.
        close_reason : str or None
            If provided and the fill reduces the position to zero,
            the resulting FLAT ``VirtualPosition`` will carry this
            value (e.g. ``"kill_switch"``, ``"strategy_exit"``).
            Ignored when the fill does not zero the position.
        sec_type : str
            IBKR contract security type (e.g. ``"STK"``, ``"FUT"``,
            ``"OPT"``, ``"CASH"``).  Propagated to the resulting
            ``VirtualPosition.sec_type`` field for use by emergency
            liquidation collar logic (Feature 5.4).  Defaults to
            ``"STK"`` for backward compatibility.

        Returns
        -------
        VirtualPosition
            Updated immutable position snapshot after applying the fill.
        """
        # ── Auto-create FLAT entry if unknown strategy+symbol (EC-1) ─────
        if strategy_name not in self._positions:
            self._positions[strategy_name] = {}
            self._fill_lots[strategy_name] = {}
        if symbol not in self._positions[strategy_name]:
            logger.warning(
                "Auto-creating FLAT position for strategy=%s symbol=%s (first fill for this pair)",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            now = datetime.now(UTC)
            self._positions[strategy_name][symbol] = VirtualPosition(
                strategy_name=strategy_name,
                symbol=symbol,
                side="FLAT",
                quantity=_ZERO,
                avg_entry_price=_ZERO,
                entry_time=now,
                last_update_time=now,
                perm_id=None,
                unrealized_pnl=_ZERO,
                realized_pnl=_ZERO,
                sec_type=sec_type,
                currency=self.currency_of(symbol),
            )
            self._fill_lots[strategy_name][symbol] = deque()

        current = self._positions[strategy_name][symbol]
        lots = self._fill_lots[strategy_name][symbol]

        old_qty = current.quantity
        new_qty = old_qty + fill_qty

        # Determine if this fill increases, reduces, or reverses the position
        realized_delta = _ZERO
        rates = self._rates_now(symbol)

        if old_qty == _ZERO:
            # ── Opening from FLAT: pure entry ────────────────────────────
            lots.append(_FillLot(price=fill_price, remaining=abs(fill_qty), rates=rates))

        elif _same_sign(old_qty, fill_qty):
            # ── Increasing: add to position ──────────────────────────────
            lots.append(_FillLot(price=fill_price, remaining=abs(fill_qty), rates=rates))

        else:
            # ── Reducing, closing, or reversing ──────────────────────────
            closing_qty = min(abs(fill_qty), abs(old_qty))
            realized_delta = self._realize_fifo((strategy_name, symbol), closing_qty, fill_price, old_qty, rates)

            remainder = abs(fill_qty) - closing_qty
            if remainder > _ZERO:
                # Direction reversal — open new position with remainder
                lots.clear()
                lots.append(_FillLot(price=fill_price, remaining=remainder, rates=rates))

        # ── Compute new avg_entry_price from remaining lots ──────────────
        avg_entry = self._compute_avg_entry(lots)

        # ── Determine side ───────────────────────────────────────────────
        if new_qty > _ZERO:
            side = "LONG"
        elif new_qty < _ZERO:
            side = "SHORT"
        else:
            side = "FLAT"

        # ── Determine entry_time ─────────────────────────────────────────
        # Keep original entry_time if position is still open;
        # reset to fill timestamp if opening from flat or on the other side
        entry_time = timestamp if old_qty * new_qty <= _ZERO and new_qty != _ZERO else current.entry_time

        # ── Build new accumulated realized PnL ───────────────────────────
        total_realized = current.realized_pnl + realized_delta

        # ── Construct updated snapshot ───────────────────────────────────
        # Apply close_reason only when the fill zeroes the position
        effective_close_reason = close_reason if new_qty == _ZERO and close_reason is not None else None
        updated = VirtualPosition(
            strategy_name=strategy_name,
            symbol=symbol,
            side=side,
            quantity=new_qty,
            avg_entry_price=avg_entry,
            entry_time=entry_time,
            last_update_time=timestamp,
            perm_id=perm_id,
            unrealized_pnl=_ZERO,  # Updated externally via mark-to-market
            realized_pnl=total_realized,
            close_reason=effective_close_reason,
            sec_type=sec_type,
            currency=self.currency_of(symbol),
            entry_rates=_entry_rates(lots),
        )
        self._positions[strategy_name][symbol] = updated
        return updated

    def flatten_position(
        self,
        strategy_name: str,
        symbol: str,
        close_reason: str,
    ) -> VirtualPosition:
        """Zero a position and mark it with an intentional close reason.

        Used by boot reconciliation and kill switch to record that a
        position was deliberately closed, preventing future reconciliation
        from treating the absence as a discrepancy.

        Parameters
        ----------
        strategy_name : str
            Strategy that owns the position.
        symbol : str
            Instrument ticker.
        close_reason : str
            Why the position was closed (e.g. ``"kill_switch"``,
            ``"operator_flatten"``, ``"reconciliation_adopt"``).

        Returns
        -------
        VirtualPosition
            The new FLAT position with ``quantity=0`` and the provided
            ``close_reason``.

        Raises
        ------
        KeyError
            If no position exists for *strategy_name* + *symbol*.
        """
        strat_positions = self._positions.get(strategy_name)
        if strat_positions is None or symbol not in strat_positions:
            msg = f"No position for strategy={strategy_name!r}, symbol={symbol!r}"
            raise KeyError(msg)

        current = strat_positions[symbol]
        now = datetime.now(UTC)

        flat = VirtualPosition(
            strategy_name=strategy_name,
            symbol=symbol,
            side="FLAT",
            quantity=_ZERO,
            avg_entry_price=current.avg_entry_price,
            entry_time=current.entry_time,
            last_update_time=now,
            perm_id=current.perm_id,
            unrealized_pnl=_ZERO,
            realized_pnl=current.realized_pnl,
            close_reason=close_reason,
            sec_type=current.sec_type,
            currency=current.currency,
        )

        # Replace in ledger and clear FIFO lots
        self._positions[strategy_name][symbol] = flat
        strat_lots = self._fill_lots.get(strategy_name)
        if strat_lots is not None and symbol in strat_lots:
            strat_lots[symbol].clear()

        return flat

    # ── FIFO internals ───────────────────────────────────────────────────

    def _realize_fifo(
        self,
        key: tuple[str, str],
        closing_qty: Decimal,
        fill_price: Decimal,
        old_qty: Decimal,
        rates: Mapping[str, Decimal],
    ) -> Decimal:
        """Consume FIFO lots and compute realized PnL delta.

        Walks the lot queue front-to-back (earliest first), realizing
        PnL against each lot's entry price until *closing_qty* is
        fully consumed.

        The sign convention for PnL depends on the position direction:
          - LONG (old_qty > 0): profit = (fill_price - lot.price) * consumed
          - SHORT (old_qty < 0): profit = (lot.price - fill_price) * consumed

        Parameters
        ----------
        key : tuple[str, str]
            Strategy and symbol, whose lots are consumed.
        closing_qty : Decimal
            Unsigned quantity to close.
        fill_price : Decimal
            Execution price of the closing fill.
        old_qty : Decimal
            Signed position quantity before this fill (for PnL sign).
        rates : Mapping[str, Decimal]
            Exchange rates of this fill, for each view currency.

        Returns
        -------
        Decimal
            Realized PnL delta from this closing operation, in the currency
            of the prices. ``realized()`` has it in the view currencies.
        """
        lots = self._fill_lots[key[0]][key[1]]
        in_views = dict(self.realized(*key))
        sign = 1 if old_qty > _ZERO else -1
        remaining_to_close = closing_qty
        realized = _ZERO

        while remaining_to_close > _ZERO and lots:
            lot = lots[0]
            consumed = min(lot.remaining, remaining_to_close)

            realized += sign * (fill_price - lot.price) * consumed
            for view, taken in in_views.items():
                in_views[view] = taken + split_profit(
                    sign * consumed, lot.price, fill_price, lot.rates[view], rates[view]
                )

            lot.remaining -= consumed
            remaining_to_close -= consumed

            if lot.remaining == _ZERO:
                lots.popleft()

        self._realized[key] = in_views
        return realized

    @staticmethod
    def _compute_avg_entry(lots: deque[_FillLot]) -> Decimal:
        """Compute weighted-average entry price from remaining lots.

        Returns ``Decimal("0")`` if no lots remain (flat position).
        """
        total_qty = _ZERO
        total_cost = _ZERO
        for lot in lots:
            total_qty += lot.remaining
            total_cost += lot.price * lot.remaining
        if total_qty == _ZERO:
            return _ZERO
        return total_cost / total_qty


def _entry_rates(lots: Iterable[_FillLot]) -> dict[str, Decimal] | None:
    """Average exchange rates of *lots*, weighted by cost. ``None`` without any cost."""
    costs = [(lot.price * lot.remaining, lot.rates) for lot in lots]
    total = sum((cost for cost, _rates in costs), _ZERO)
    if total == _ZERO:
        return None
    return {view: sum((cost * rates[view] for cost, rates in costs), _ZERO) / total for view in VIEW_CURRENCIES}


def _same_sign(a: Decimal, b: Decimal) -> bool:
    """Return True if both values are strictly positive or strictly negative."""
    return (a > _ZERO and b > _ZERO) or (a < _ZERO and b < _ZERO)


def _parse_execution_time(text: str) -> datetime | None:
    """Read the time of an execution, such as ``20261229 09:30:01 US/Eastern``.

    A time joined with a hyphen is UTC. Returns ``None`` if it cannot be read
    for certain, which includes a time without a zone.
    """
    try:
        if "-" in text and " " not in text:
            return datetime.strptime(text, "%Y%m%d-%H:%M:%S").replace(tzinfo=UTC)
        day, clock, zone = text.split()
        return datetime.strptime(f"{day} {clock}", "%Y%m%d %H:%M:%S").replace(tzinfo=ZoneInfo(zone)).astimezone(UTC)
    except (ValueError, ZoneInfoNotFoundError):
        return None


_UNSET_AMOUNT: float = 1e100
_ERROR_CANCEL_NOT_FOUND: int = 10147
_PROTECTION_REASONS: dict[str, str] = {"STP": "stop_loss", "LMT": "take_profit"}
"""Why a position closes when one of these orders fills, by order type."""
NOT_TRIGGERED: str = "not_triggered"
"""Why a stop entry ended without a fill, if its day is over."""
_DRY_RUN_WAITING: str = "DRY_RUN_WAITING"
"""Status of a stop entry in a dry run, until the bar of its day says whether it filled."""

_OCA_REDUCE_WITH_BLOCK: int = 2
"""IBKR's one-cancels-all type in which a partial fill of one order reduces the others."""


@dataclass(frozen=True)
class AuditedOrder:
    """One of our orders, as recorded in ``order_audit``."""

    order_id: int
    perm_id: int | None
    strategy_name: str
    symbol: str
    action: str
    quantity: float
    filled_qty: float
    status: str
    parent_id: int | None
    limit_price: float | None
    aux_price: float | None
    order_type: str
    timeframe: str
    exit_reason: str | None = None
    release_id: str | None = None
    created_at: str = ""


_AUDITED_ORDER_QUERY: str = (
    "SELECT order_id, perm_id, strategy_name, symbol, action, quantity, filled_qty, status, "
    "parent_id, limit_price, aux_price, order_type, timeframe, exit_reason, release_id, created_at FROM order_audit "
)

# ── ExecutionManager ──────────────────────────────────────────────────────────

# SQL DDL for the order_audit table (execution_live.md §11).
_ORDER_AUDIT_DDL: str = """
CREATE TABLE IF NOT EXISTS order_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    perm_id INTEGER,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action TEXT NOT NULL,
    order_type TEXT NOT NULL,
    quantity REAL NOT NULL,
    limit_price REAL,
    aux_price REAL,
    status TEXT NOT NULL,
    filled_qty REAL NOT NULL DEFAULT 0.0,
    remaining_qty REAL NOT NULL,
    avg_fill_price REAL,
    last_fill_price REAL,
    parent_id INTEGER,
    timeframe TEXT NOT NULL,
    error_code INTEGER,
    rejection_reason TEXT,
    rebalance_id TEXT,
    exit_reason TEXT,
    release_id TEXT,
    created_at TEXT NOT NULL,
    submitted_at TEXT,
    last_updated_at TEXT NOT NULL,
    UNIQUE(order_id)
)
"""


class ExecutionManager:
    """Live execution engine — signal intake, risk gate, order submission, fill processing.

    Sits between the strategy dispatcher (Feature 5.1) and the TWS
    gateway (Feature 4.1).  Receives validated signals, evaluates them
    through the 10-gate ``RiskGate``, constructs bracket orders, submits
    to IBKR via the gateway, and processes fill callbacks to update the
    ``VirtualLedger``.

    All constructor dependencies are injected via ``LiveContext`` and
    explicit parameters — no global singletons.
    """

    def __init__(  # noqa: PLR0913
        self,
        context: LiveContext,
        gateway: Any,
        kill_switch_event: asyncio.Event,
        risk_gate: RiskGate,
        notifier: Any | None = None,
        state_persistence: Any | None = None,
        ledger: VirtualLedger | None = None,
        shutdown_event: asyncio.Event | None = None,
        symbol_adjustment_locks: dict[str, asyncio.Event] | None = None,
        price_provider: SymbolPriceProvider | None = None,
        trading_hours: TradingHours | None = None,
        release_ids: Mapping[str, str] | None = None,
        price_rules: PriceRules | None = None,
        sizes: PositionSizes | None = None,
    ) -> None:
        from src.execution.orders.position_changes import PositionChanger

        self._config = context.config
        self._gateway: Any = gateway
        self._kill_switch_event: asyncio.Event = kill_switch_event
        self._risk_gate: RiskGate = risk_gate
        self._notifier: Any | None = notifier

        # Shutdown guard — Feature 5.5 (None until wired)
        self._shutdown_event: asyncio.Event | None = shutdown_event

        # Symbol adjustment locks — Feature 9.2 (shared with PositionMonitor).
        # When a symbol is being adjusted by the position monitor,
        # submit_signal() blocks until the adjustment is complete.
        # Empty dict when no monitor is configured (default — no blocking).
        self._symbol_adjustment_locks: dict[str, asyncio.Event] = (
            symbol_adjustment_locks if symbol_adjustment_locks is not None else {}
        )

        # Extract infrastructure from context
        self._order_id_dispenser = context.order_id_dispenser
        self._rate_limiter = context.rate_limiter
        self._audit_db_path: Path | None = context.audit_db_path

        # Virtual ledger — use injected instance if provided (boot
        # reconciliation populates the ledger before passing it here),
        # otherwise create a fresh empty ledger (backward compatible).
        self._ledger: VirtualLedger = ledger if ledger is not None else VirtualLedger()

        # State persistence — Feature 4.5 (None until wired)
        self._state_persistence: Any | None = state_persistence

        # Liquidation guard
        self._liquidation_in_progress: bool = False

        # Idempotent fill detection (EC-5): tracks (perm_id -> (filled, remaining))
        self._last_seen_fills: dict[int, tuple[float, float]] = {}

        # Broker executions already applied, or refused as corrections. The
        # database holds the same IDs and is asked too, because a restart
        # empties this set.
        self._applied_exec_ids: set[str] = set()
        self._early_commissions: dict[str, tuple[Decimal, str]] = {}

        # Expiry monitor tasks for time_bound orders
        self._expiry_tasks: dict[int, asyncio.Task[None]] = {}

        # Order → sec_type mapping for fill-time propagation (Feature 5.4).
        # Populated in submit_signal() from the contract's sec_type;
        # consumed in on_order_status() to pass sec_type to ledger.on_fill().
        self._order_sec_types: dict[int, str] = {}

        # Dry run state (Feature 9.1)
        self._is_dry_run: bool = context.config.ibkr.trading_mode == "dry_run"
        self._dry_run_perm_id_counter: int = 0
        self._dry_run_slippage_bps: int = context.config.backtest.default_slippage_bps
        self._stop_entries = context.config.risk.stop_entries
        if self._stop_entries.limit_pct is None:
            logger.warning(
                "risk.entry_stop_limit_pct is off: a stop entry without a limit of its own buys at any price "
                "after a gap, which can be more than the risk gate set aside",
                extra=_DOMAIN,
            )

        # Cached audit DB connection (B-031) — lazy-initialized on first call
        self._audit_conn: sqlite3.Connection | None = None

        self.sizes = sizes if sizes is not None else PositionSizes()
        """The share of the full size that each strategy and position has."""
        self._changer = PositionChanger(self, price_provider)
        self._price_provider = price_provider
        self._release_ids = release_ids or {}
        self._trading_hours = trading_hours
        self._price_rules = price_rules
        self._order_waiters: set[asyncio.Event] = set()

        # Strategy registry for on_fill callbacks (populated externally)
        self._strategy_registry: dict[str, Any] = {}

    # ── Shutdown event control (Feature 5.5) ────────────────────────────

    def set_shutdown_event(self, event: asyncio.Event | None) -> None:
        """Replace the shutdown event reference.

        Called by ``ShutdownManager.resume()`` after creating a new
        ``asyncio.Event`` so that ``submit_signal()`` stops rejecting
        signals.  Accepts ``None`` to clear the guard entirely.
        """
        self._shutdown_event = event

    # ── Strategy registry encapsulation (Decision T3, Feature 5.1) ────

    def register_strategy(self, name: str, instance: Any) -> None:
        """Register a strategy instance for ``on_fill`` callbacks.

        Called by ``StrategyDispatcher`` during strategy activation.
        Overwrites silently if the name is already registered.
        """
        self._strategy_registry[name] = instance
        logger.info("Strategy '%s' registered in execution manager", name, extra=_DOMAIN)

    def deregister_strategy(self, name: str) -> None:
        """Remove a strategy instance from the ``on_fill`` callback registry.

        No-op if *name* is not currently registered.
        """
        removed = self._strategy_registry.pop(name, None)
        if removed is not None:
            logger.info("Strategy '%s' deregistered from execution manager", name, extra=_DOMAIN)

    def is_strategy_registered(self, name: str) -> bool:
        """Return ``True`` if *name* is in the on_fill callback registry.

        Public accessor that avoids external code reaching into the
        private ``_strategy_registry`` dict (contracts.md §1).
        """
        return name in self._strategy_registry

    def get_strategy_ranking_params(self, name: str) -> dict[str, Any]:
        """Return the strategy's ``parameters`` dict for ranking overrides.

        Used by ``SignalRanker._execute_ranking()`` (Feature 9.6) to
        retrieve per-strategy ``ranking_weights`` and
        ``ranking_lookback_periods`` overrides from the strategy
        instance's parameter set.

        Returns an empty dict if the strategy is not registered or
        has no parameters.
        """
        instance = self._strategy_registry.get(name)
        if instance is None:
            return {}
        try:
            return instance.parameters
        except AttributeError:
            return {}

    # ── Audit DB ─────────────────────────────────────────────────────────

    def _get_audit_conn(self) -> sqlite3.Connection:
        """Return the cached audit DB connection, creating it on first call.

        Uses ``open_audit_connection()`` for consistent WAL + NORMAL pragmas.

        Raises ``sqlite3.Error`` if the path is not set or connection fails.
        """
        if self._audit_conn is not None:
            return self._audit_conn
        if self._audit_db_path is None:
            msg = "audit_db_path is not configured"
            raise sqlite3.OperationalError(msg)
        from src.core.db import open_audit_connection

        self._audit_conn = open_audit_connection(self._audit_db_path)
        return self._audit_conn

    def close_audit_connection(self) -> None:
        """Close the cached audit DB connection if open.

        Should be called during graceful shutdown to release the
        SQLite file handle.
        """
        if self._audit_conn is not None:
            self._audit_conn.close()
            self._audit_conn = None

    def _write_risk_event(
        self,
        *,
        strategy_name: str,
        symbol: str,
        event_type: str,
        reason: str,
        error_code: int | None = None,
        gate_number: int | None = None,
    ) -> None:
        """Write a rejection event to the ``risk_events`` table.

        Delegates to ``StatePersistence.write_risk_event()`` if a state
        persistence instance is available.  Falls back to DEBUG logging
        if ``state_persistence is None`` (pre-Feature 4.5 wiring).

        Parameters
        ----------
        strategy_name
            Strategy that produced the rejected signal or order.
        symbol
            Instrument ticker.
        event_type
            Category — ``"risk_gate_rejection"`` or ``"ibkr_rejection"``.
        reason
            Human-readable rejection reason (e.g. ``"kill_switch_active"``).
        error_code
            IBKR error code (for broker rejections). ``None`` for risk gate rejections.
        gate_number
            Gate number that triggered the rejection. ``None`` for broker rejections.
        """
        if self._state_persistence is not None:
            self._state_persistence.write_risk_event(
                strategy_name=strategy_name,
                symbol=symbol,
                event_type=event_type,
                reason=reason,
                error_code=error_code,
                gate_number=gate_number,
            )
        else:
            logger.debug(
                "risk_event (no persistence): strategy=%s symbol=%s type=%s reason=%s error_code=%s gate=%s",
                strategy_name,
                symbol,
                event_type,
                reason,
                error_code,
                gate_number,
                extra=_DOMAIN,
            )

    def initialize_audit_db(self) -> None:
        """Create the ``order_audit`` table if it does not exist.

        Sets WAL journal mode and ``synchronous=NORMAL`` (SR-06).
        Must be called once during startup before any order submission.
        """
        conn = self._get_audit_conn()
        conn.execute(_ORDER_AUDIT_DDL)
        conn.commit()
        # Idempotent migration for databases created before these columns existed.
        existing = {row[1] for row in conn.execute("PRAGMA table_info(order_audit)")}
        for column in ("rebalance_id", "exit_reason", "release_id"):
            if column not in existing:
                conn.execute(f"ALTER TABLE order_audit ADD COLUMN {column} TEXT")
                conn.commit()
                logger.info("Migrated order_audit: added %s column", column, extra=_DOMAIN)
        logger.info("Audit DB initialized at %s", self._audit_db_path, extra=_DOMAIN)

    def mark_burned_orders(self) -> None:
        """Mark ``PENDING_SUBMIT`` orders without ``perm_id`` as ``BURNED``.

        Called at startup to identify orders that were persisted to the
        audit DB but never reached the broker (crash between write-ahead
        INSERT and ``place_order()`` call).

        Feature 4.6 (Boot Reconciliation) uses the ``BURNED`` status to
        distinguish unsubmitted orders from prior crashes.
        """
        conn = self._get_audit_conn()
        cursor = conn.execute(
            "SELECT order_id FROM order_audit WHERE status = ? AND perm_id IS NULL",
            ("PENDING_SUBMIT",),
        )
        burned_ids = [row[0] for row in cursor.fetchall()]

        if not burned_ids:
            logger.info("No burned orders found during startup", extra=_DOMAIN)
            return

        now_iso = datetime.now(UTC).isoformat()
        for order_id in burned_ids:
            conn.execute(
                "UPDATE order_audit SET status = ?, last_updated_at = ? "
                "WHERE order_id = ? AND status = ? AND perm_id IS NULL",
                ("BURNED", now_iso, order_id, "PENDING_SUBMIT"),
            )
            logger.warning(
                "Burned order_id=%d (PENDING_SUBMIT with no perm_id)",
                order_id,
                extra=_DOMAIN,
            )
        conn.commit()
        logger.info(
            "Marked %d burned orders during startup",
            len(burned_ids),
            extra=_DOMAIN,
        )

    @property
    def ledger(self) -> VirtualLedger:
        """Public read access to the virtual ledger."""
        return self._ledger

    # ── Signal submission ────────────────────────────────────────────────

    async def submit_signal(  # noqa: PLR0911, PLR0912, PLR0913, PLR0915
        self,
        strategy_name: str,
        signal: Any,
        contract: Any,
        last_price: float,
        bar_close_time: datetime,
        timeframe: str,
        bracket_policy: Any = None,
        allow_outside_rth: bool = False,
        rebalance_id: str | None = None,
        strategy_type: str = "single_symbol",
        is_exit_order: bool = False,
        before_open: bool = False,
        exit_reason: str | None = None,
    ) -> OrderResult:
        """Submit a validated signal for risk evaluation and order submission.

        Validates the signal and hands the wanted position to
        ``PositionChanger``, which compares it with the ledger to decide
        whether to open, add, reduce, close or reverse. *is_exit_order*
        only restricts that: a change that would open or add is refused.
        *before_open* marks a decision that was made before the open even if
        the order goes out after it. Before the open it is always assumed.
        *exit_reason* is saved with an order that reduces or closes. By
        default it is ``target_weight`` for a universe strategy, else
        ``signal``. A reversal always has ``reversal``.

        Returns an ``OrderResult`` for every outcome — validation errors,
        flat signals, zero-delta, risk gate rejections, and successful
        submissions all produce one.
        """
        import math

        from pydantic import ValidationError

        from src.core.contracts import (
            EquityContract,
            ForexContract,
            FutureContract,
            OptionContract,
        )
        from src.execution.orders.position_changes import PositionChange
        from src.execution.orders.risk import BracketPolicy
        from src.strategy.base import NAME_MAX_LENGTH, NAME_PATTERN, VALID_TIMEFRAMES
        from src.strategy.models import SignalOutput

        # Resolve default for bracket_policy (deferred import)
        if bracket_policy is None:
            bracket_policy = BracketPolicy.MANDATORY

        # ── Shutdown guard (Feature 5.5, Req 7.5) ───────────────────
        if self._shutdown_event is not None and self._shutdown_event.is_set():
            reason = "shutdown_in_progress"
            logger.info(
                "Signal rejected: %s for strategy=%s symbol=%s",
                reason,
                strategy_name,
                getattr(contract, "symbol", "?"),
                extra=_DOMAIN,
            )
            return OrderResult(status="validation_error", rejection_reason=reason)

        # ── Step 1: Strategy name validation ─────────────────────────
        if (
            not isinstance(strategy_name, str)
            or len(strategy_name) > NAME_MAX_LENGTH
            or not NAME_PATTERN.match(strategy_name)
        ):
            reason = f"Invalid strategy_name: {strategy_name!r}"
            logger.error("Signal validation failed: %s", reason, extra=_DOMAIN)
            return OrderResult(status="validation_error", rejection_reason=reason)

        # Determine symbol from contract for logging
        symbol = getattr(contract, "symbol", "?")

        # ── Step 2: Signal validation ────────────────────────────────
        if isinstance(signal, SignalOutput):
            validated_signal = signal
        else:
            try:
                validated_signal = SignalOutput.model_validate(signal)
            except ValidationError as exc:
                first_error = exc.errors()[0]["msg"] if exc.errors() else str(exc)
                reason = f"Signal validation failed: {first_error}"
                logger.error(
                    "Signal validation failed for strategy=%s: %s",
                    strategy_name,
                    first_error,
                    extra=_DOMAIN,
                )
                return OrderResult(status="validation_error", rejection_reason=reason)

        if validated_signal.capital_share is not None:
            # Only the dispatcher knows the capital, and target_position_size is not a size here.
            reason = "capital_share was not turned into shares"
            logger.error("Signal validation failed: %s", reason, extra=_DOMAIN)
            return OrderResult(status="validation_error", rejection_reason=reason)

        # ── Step 3: Contract validation ──────────────────────────────
        _contract_types = (EquityContract, FutureContract, OptionContract, ForexContract)
        if not isinstance(contract, _contract_types):
            reason = f"Invalid contract: expected ContractModel, got {type(contract).__name__}"
            logger.error("Signal validation failed: %s", reason, extra=_DOMAIN)
            return OrderResult(status="validation_error", rejection_reason=reason)

        symbol = contract.symbol

        # ── Step 4: last_price validation ────────────────────────────
        if not isinstance(last_price, int | float):
            reason = f"Invalid last_price: expected float, got {type(last_price).__name__}"
            logger.error("Signal validation failed: %s", reason, extra=_DOMAIN)
            return OrderResult(status="validation_error", rejection_reason=reason)

        if math.isnan(last_price) or math.isinf(last_price) or last_price <= 0:
            reason = f"Invalid last_price: {last_price!r} (must be finite and positive)"
            logger.error("Signal validation failed: %s", reason, extra=_DOMAIN)
            return OrderResult(status="validation_error", rejection_reason=reason)

        # ── Step 5: bar_close_time validation ────────────────────────
        if not isinstance(bar_close_time, datetime):
            reason = f"Invalid bar_close_time: expected datetime, got {type(bar_close_time).__name__}"
            logger.error("Signal validation failed: %s", reason, extra=_DOMAIN)
            return OrderResult(status="validation_error", rejection_reason=reason)

        if bar_close_time.tzinfo is None:
            reason = "Invalid bar_close_time: timezone-naive (must be UTC)"
            logger.error("Signal validation failed: %s", reason, extra=_DOMAIN)
            return OrderResult(status="validation_error", rejection_reason=reason)

        if bar_close_time.tzinfo is not UTC and str(bar_close_time.tzinfo) != "UTC":
            reason = f"Invalid bar_close_time: timezone is {bar_close_time.tzinfo!r} (must be UTC)"
            logger.error("Signal validation failed: %s", reason, extra=_DOMAIN)
            return OrderResult(status="validation_error", rejection_reason=reason)

        # ── Step 6: Timeframe validation ─────────────────────────────
        if timeframe not in VALID_TIMEFRAMES:
            reason = f"Invalid timeframe: {timeframe!r}"
            logger.error("Signal validation failed: %s", reason, extra=_DOMAIN)
            return OrderResult(status="validation_error", rejection_reason=reason)

        # ── Step 7: Flat signal shortcut ─────────────────────────────
        if validated_signal.signal == 0:
            logger.debug(
                "Flat signal (no action) — strategy=%s symbol=%s",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            return OrderResult(status="no_action")

        # ── Step 8: Carry out the position change ─────────────────────
        metadata = validated_signal.metadata
        change = PositionChange(
            strategy_name=strategy_name,
            contract=contract,
            target=whole_shares(to_execution_decimal(validated_signal.signal * validated_signal.target_position_size)),
            last_price=to_execution_decimal(last_price),
            bar_close_time=bar_close_time,
            timeframe=timeframe,
            bracket_policy=bracket_policy,
            limit_price=to_execution_decimal(metadata.limit_price) if metadata.limit_price is not None else None,
            entry_stop=self.round_price(symbol, to_execution_decimal(metadata.entry_stop_price))
            if metadata.entry_stop_price is not None
            else None,
            stop_price=to_execution_decimal(metadata.stop_loss_price) if metadata.stop_loss_price else None,
            target_price=to_execution_decimal(metadata.take_profit_price) if metadata.take_profit_price else None,
            allow_outside_rth=allow_outside_rth,
            rebalance_id=rebalance_id,
            strategy_type=strategy_type,
            only_reduce=is_exit_order,
            before_open=before_open or self.next_open(symbol) is not None,
            exit_reason=exit_reason or ("target_weight" if strategy_type == "universe" else "signal"),
        )
        return await self._carry_out(change)

    async def close_position(
        self,
        *,
        strategy_name: str,
        contract: Any,
        last_price: float,
        bar_close_time: datetime,
        timeframe: str,
        reason: str,
        rebalance_id: str | None = None,
    ) -> OrderResult:
        """Close a single-symbol position because its strategy's closing rule says so.

        Takes the same way as a signal that closes: stop and target are
        cancelled first, and the order passes the risk gate as an exit.
        """
        from src.execution.orders.position_changes import PositionChange
        from src.execution.orders.risk import BracketPolicy

        if self.is_shutting_down:
            return OrderResult(status="validation_error", rejection_reason="shutdown_in_progress")
        return await self._carry_out(
            PositionChange(
                strategy_name=strategy_name,
                contract=contract,
                target=_ZERO,
                last_price=to_execution_decimal(last_price),
                bar_close_time=bar_close_time,
                timeframe=timeframe,
                bracket_policy=BracketPolicy.MANDATORY,
                rebalance_id=rebalance_id,
                only_reduce=True,
                before_open=self.next_open(contract.symbol) is not None,
                exit_reason=reason,
            )
        )

    async def _carry_out(self, change: PositionChange) -> OrderResult:
        try:
            return await self._changer.change(change)
        except sqlite3.Error as exc:
            logger.critical(
                "Audit read failed — order NOT submitted: strategy=%s symbol=%s error=%s",
                change.strategy_name,
                change.symbol,
                exc,
                extra=_DOMAIN | alert("records_failed", change.strategy_name),
            )
            return OrderResult(status="audit_write_failed")

    async def wait_for_exits(self, strategy_name: str, symbols: Iterable[str]) -> None:
        """Wait until the exits of these positions have filled or given up."""
        await self._changer.wait_for_exits(strategy_name, symbols)

    def reserved_capital(self, strategy_name: str, *, except_symbol: str) -> Decimal:
        """Capital that a strategy's working entries will use, leaving out one symbol."""
        pending = self._risk_gate.pending_exposure(self.working_orders(strategy_name), self._ledger)
        return sum((amount for (_name, symbol), amount in pending.items() if symbol != except_symbol), _ZERO)

    async def finish_position_changes(self, timeout: float) -> None:
        """Wait for exits that are under way, so that no position is left without its stop."""
        await self._changer.finish(timeout)

    async def restore_protection(self) -> None:
        """Give every single-symbol position its stop and target back, or pause its strategy.

        Call it when orders may have changed unseen: after startup, after a
        lost connection, and after a position changed outside Atlas.
        """
        if self.is_dry_run or self.is_killed:
            return
        for strategy_name in await self._changer.restore_protection(self._without_brackets):
            if self.is_killed or self._state_persistence is None:
                return
            try:
                if self._state_persistence.get_state(strategy_name) == "active":
                    self._state_persistence.transition_state(strategy_name, "paused", reason="position_without_stop")
            except (KeyError, StateTransitionError):
                logger.exception("Could not pause %s", strategy_name, extra=_DOMAIN)

    @property
    def _without_brackets(self) -> set[str]:
        return {ORPHAN_STRATEGY_NAME, *self._config.execution.universe_strategies}

    async def withdraw_entries(self, strategy_name: str) -> list[str]:
        """Cancel the working entries of a strategy that the risk gate already lets open nothing.

        Returns the symbols for which IBKR did not confirm it. Stops, targets
        and orders that close stay as they are.
        """
        if self.is_killed:
            return []
        needs_protection = strategy_name not in self._without_brackets
        return await self._changer.withdraw_entries(strategy_name, needs_protection=needs_protection)

    async def withdraw_entries_of_paused(self) -> None:
        """Repeat what pausing does, for entries that were left working while Atlas could not cancel them.

        A strategy that only the last shutdown paused goes on, and so do its entries.
        """
        if self._state_persistence is None:
            return
        records = self._state_persistence.strategy_records()
        for name in sorted({order.strategy_name for order in self.working_orders() if not order.parent_id}):
            record = records.get(name)
            if record is None or record.state == "active" or record.goes_on_at_start:
                continue
            if left := await self.withdraw_entries(name):
                logger.critical(
                    "'%s' is %s, but IBKR did not confirm that its entries in %s are cancelled. Check them in TWS",
                    name,
                    record.state,
                    ", ".join(left),
                    extra=_DOMAIN,
                )

    # ── What a position change is made of ────────────────────────────────

    @property
    def is_killed(self) -> bool:
        """Whether the kill switch has fired. Its liquidation then owns every position."""
        return self._kill_switch_event.is_set() or self._liquidation_in_progress

    @property
    def is_shutting_down(self) -> bool:
        """Whether shutdown has started."""
        return self._shutdown_event is not None and self._shutdown_event.is_set()

    @property
    def is_dry_run(self) -> bool:
        """Whether fills are simulated and no order reaches the broker."""
        return self._is_dry_run

    def next_open(self, symbol: str) -> datetime | None:
        """When today's opening auction will be, if it is still to come."""
        if self._trading_hours is None:
            return None
        return self._trading_hours.next_open_today(symbol, datetime.now(UTC))

    async def wait_until_symbol_unlocked(self, strategy_name: str, symbol: str) -> bool:
        """Wait while the position monitor adjusts this symbol. ``False`` if that takes over 5 s."""
        lock_event = self._symbol_adjustment_locks.get(symbol)
        if lock_event is None or lock_event.is_set():
            return True
        logger.info(
            "Symbol locked for external close adjustment — waiting: strategy=%s symbol=%s",
            strategy_name,
            symbol,
            extra=_DOMAIN,
        )
        try:
            await asyncio.wait_for(lock_event.wait(), timeout=5.0)
        except TimeoutError:
            logger.warning("Symbol lock timeout: strategy=%s symbol=%s", strategy_name, symbol, extra=_DOMAIN)
            return False
        return True

    def check_risk(
        self,
        change: PositionChange,
        *,
        action: str,
        quantity: Decimal,
        limit_price: Decimal | None,
        is_exit: bool,
        allow_outside_rth: bool | None = None,
    ) -> GateResult:
        """Put one order through the risk gate, and record a rejection."""
        gate_result = self._risk_gate.evaluate(
            strategy_name=change.strategy_name,
            symbol=change.symbol,
            action=action,
            quantity=quantity,
            limit_price=limit_price,
            last_price=change.last_price,
            bar_close_time=change.bar_close_time,
            timeframe=change.timeframe,
            bracket_policy=change.bracket_policy,
            stop_loss_price=change.stop_price,
            take_profit_price=change.target_price,
            is_exit_order=is_exit,
            allow_outside_rth=change.allow_outside_rth if allow_outside_rth is None else allow_outside_rth,
            virtual_ledger=self._ledger,
            now_utc=None,
            strategy_type=change.strategy_type,
            working_orders=self.working_orders(),
            for_todays_open=change.before_open,
            entry_stop=None if is_exit else change.entry_stop,
        )
        if gate_result.outcome == "rejected":
            logger.warning(
                "Risk gate rejected: strategy=%s symbol=%s gate=%d reason=%s",
                change.strategy_name,
                change.symbol,
                gate_result.gate_number,
                gate_result.rejection_reason,
                extra=_DOMAIN,
            )
            self._write_risk_event(
                strategy_name=change.strategy_name,
                symbol=change.symbol,
                event_type="risk_gate_rejection",
                reason=gate_result.rejection_reason or "unknown",
                gate_number=gate_result.gate_number,
            )
        return gate_result

    @staticmethod
    def refusal(gate_result: GateResult) -> OrderResult | None:
        """The result to return if the risk gate rejected the order, else ``None``."""
        if gate_result.outcome != "rejected":
            return None
        return OrderResult(status="rejected", rejection_reason=gate_result.rejection_reason, gate_result=gate_result)

    def market_of(self, symbol: str) -> Market:
        return self._config.execution.market_of(symbol)

    def round_price(self, symbol: str, price: Decimal) -> Decimal:
        """The nearest price that IBKR accepts for *symbol*."""
        return to_tick(price, steps=self._steps(symbol, price))

    def _steps(self, symbol: str, price: Decimal) -> PriceSteps:
        return self._price_rules.steps(symbol, price) if self._price_rules is not None else US_STEPS

    def entry_price(self, change: PositionChange, action: str) -> Decimal | None:
        """Limit of an entry: the strategy's own price, else one derived from the latest price.

        An entry decided before the open may pay up to ``entry_collar_pct``
        more than the last close (docs/design-notes.md #30). One that waits
        for a level has its limit measured from there, or none.
        """
        if change.entry_stop is not None:
            steps = self._steps(change.symbol, change.entry_stop)
            return self._stop_entries.limit(action, change.entry_stop, change.limit_price, steps)
        if change.limit_price is not None:
            return self.round_price(change.symbol, change.limit_price)
        if not change.before_open:
            return self.round_price(change.symbol, change.last_price)
        collar_pct = to_execution_decimal(self._config.risk.entry_collar_pct)
        return derived_entry_price(action, change.last_price, collar_pct, self._steps(change.symbol, change.last_price))

    def entry_cost(self, symbol: str, action: str, level: float, limit: float | None) -> Decimal:
        """The most that a share can count for if the entry waits for *level*."""
        stop = self.round_price(symbol, to_execution_decimal(level))
        own = to_execution_decimal(limit) if limit is not None else None
        rule = self._stop_entries
        return rule.cost(action, stop, rule.limit(action, stop, own, self._steps(symbol, stop)))

    def _entry_tif(self, change: PositionChange) -> str:
        """How long an entry stays good. Without a strategy price it is only for the opening auction, where that exists."""
        if change.entry_stop is not None:
            return "DAY"
        in_auction = change.limit_price is None and self.next_open(change.symbol) is not None
        if in_auction and self.market_of(change.symbol).has_opening_limits:
            return "OPG"
        return "DAY" if change.timeframe == "1 day" else self._get_tif_for_parent()

    async def submit_entry(
        self,
        change: PositionChange,
        action: str,
        quantity: Decimal,
        limit_price: Decimal | None,
        gate_result: GateResult,
    ) -> OrderResult:
        """Send an opening order, with its stop and target unless the strategy is exempt."""
        if self.is_killed:
            return self._aborted_by_kill_switch(change, gate_result)
        if change.needs_protection:
            orders, construction_error = self._construct_bracket_order(
                symbol=change.symbol,
                action=action,
                quantity=quantity,
                limit_price=limit_price,
                stop_loss_price=float(change.stop_price or 0),
                take_profit_price=float(change.target_price or 0),
                entry_stop=change.entry_stop,
            )
        else:
            orders, construction_error = self._construct_single_order(
                action=action, quantity=quantity, limit_price=limit_price, entry_stop=change.entry_stop
            )
        if construction_error is not None:
            return construction_error
        orders[0][2].tif = self._entry_tif(change)
        result = await self._submit(change, orders, gate_result)
        if (
            self._config.execution.lifecycle_policy == "time_bound"
            and change.timeframe != "1 day"
            and change.entry_stop is None
            and result.status == "submitted"
            and result.order_id is not None
            and not self._is_dry_run
        ):
            self._start_expiry_monitor(result.order_id, self._config.execution.time_bound_default_seconds)
        return result

    async def submit_exit(
        self,
        change: PositionChange,
        action: str,
        quantity: Decimal,
        limit_price: Decimal | None,
        gate_result: GateResult,
    ) -> OrderResult:
        """Send an order that reduces or closes a position. Without a price it trades in the opening auction."""
        if self.is_killed:
            return self._aborted_by_kill_switch(change, gate_result)
        orders, _ = self._construct_single_order(action=action, quantity=quantity, limit_price=limit_price)
        order = orders[0][2]
        if limit_price is None:
            order.orderType, order.tif = self.market_of(change.symbol).opening_exit
        else:
            order.tif = "DAY"
        opens_other_side = change.target > _ZERO if action == "BUY" else change.target < _ZERO
        reason = "reversal" if opens_other_side else change.exit_reason
        return await self._submit(change, orders, gate_result, exit_reason=reason)

    async def submit_protection(
        self,
        change: PositionChange,
        action: str,
        quantity: Decimal,
        protection: Protection,
        gate_result: GateResult,
    ) -> OrderResult:
        """Send a stop and target for a position that is already open.

        A fill of one reduces the other. They are recorded under the entry
        they protect, so that they count as stops and targets.
        """
        from ibapi.order import Order

        if self.is_killed:
            return self._aborted_by_kill_switch(change, gate_result)
        if self._order_id_dispenser is None:
            msg = "OrderIdDispenser not configured — cannot allocate order IDs"
            raise RuntimeError(msg)
        ids = self._order_id_dispenser.allocate(count=2)
        orders: list[tuple[int, Any, Any]] = []
        for order_id, order_type in zip(ids, ("LMT", "STP"), strict=True):
            order = Order()
            order.action = action
            order.totalQuantity = float(quantity)
            order.orderType = order_type
            if order_type == "LMT":
                order.lmtPrice = float(self.round_price(change.symbol, protection.target))
            else:
                order.auxPrice = float(self.round_price(change.symbol, protection.stop))
            order.tif = "GTC"
            order.ocaGroup = f"atlas-{self._config.ibkr.trading_mode}-{ids[0]}"
            order.ocaType = _OCA_REDUCE_WITH_BLOCK
            order.transmit = True
            orders.append((order_id, None, order))
        return await self._submit(change, orders, gate_result, entry_order_id=protection.entry_order_id)

    async def cancel_orders(self, order_ids: list[int]) -> bool:
        """Ask the broker to cancel orders. ``False`` if a request could not be sent."""
        if self._is_dry_run:
            for order_id in order_ids:
                self._set_audit_status(order_id, "DRY_RUN_CANCELLED", from_statuses=(_DRY_RUN_WAITING,))
            return True
        for order_id in order_ids:
            try:
                await self._gateway.cancel_order(order_id)
            except Exception:
                logger.critical("Could not send the cancel of order %d", order_id, exc_info=True, extra=_DOMAIN)
                return False
        return True

    def is_settled(self, order_id: int) -> bool:
        """Whether an order can no longer fill and all its fills are in the ledger."""
        order = self.find_order(order_id=order_id)
        if order is None:
            return True
        if order.status in WORKING_ORDER_STATUSES:
            return False
        filled = order.quantity if order.status == "FILLED" else order.filled_qty
        if filled <= 0 or self._state_persistence is None or not order.perm_id:
            return True
        return bool(self._state_persistence.executed_quantity(order.perm_id) >= filled)

    async def wait_for_orders(self, done: Callable[[], bool], timeout: float) -> bool:
        """Wait until *done*, checking after every order event. Returns whether it became true."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        changed = asyncio.Event()
        self._order_waiters.add(changed)
        try:
            while not done():
                left = deadline - loop.time()
                if left <= 0:
                    return False
                # Also look once a second, for stop events that are not order events.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), min(left, 1.0))
                changed.clear()
            return True
        finally:
            self._order_waiters.discard(changed)

    def _wake_order_waiters(self) -> None:
        for waiter in self._order_waiters:
            waiter.set()

    def _aborted_by_kill_switch(self, change: PositionChange, gate_result: GateResult) -> OrderResult:
        logger.warning(
            "Aborted: kill switch or liquidation in progress — strategy=%s symbol=%s",
            change.strategy_name,
            change.symbol,
            extra=_DOMAIN,
        )
        return OrderResult(status="aborted_kill_switch", gate_result=gate_result)

    async def _submit(
        self,
        change: PositionChange,
        orders: list[tuple[int, Any, Any]],
        gate_result: GateResult,
        *,
        entry_order_id: int | None = None,
        exit_reason: str | None = None,
    ) -> OrderResult:
        """Record orders in the audit database, then send them.

        *entry_order_id* marks a stop and target for a position that is
        already open. *exit_reason* belongs to the first order.
        """
        strategy_name, symbol, timeframe = change.strategy_name, change.symbol, change.timeframe
        first = orders[0][2]
        action, final_qty = first.action, to_execution_decimal(first.totalQuantity)
        ibapi_contract = change.contract.to_ibapi_contract()
        orders = [(oid, ibapi_contract, order) for oid, _, order in orders]
        parent_id = orders[0][0]

        # Record sec_type for each order ID so on_order_status() can
        # propagate it to VirtualLedger.on_fill() (Feature 5.4).
        resolved_sec_type = getattr(change.contract, "sec_type", "STK")
        for oid, _, _ in orders:
            self._order_sec_types[oid] = resolved_sec_type

        # ── Step 12: Write-ahead audit ───────────────────────────────
        now_iso = datetime.now(UTC).isoformat()
        try:
            conn = self._get_audit_conn()
            for oid, _, order_obj in orders:
                protects = entry_order_id is not None or oid != parent_id
                conn.execute(
                    "INSERT INTO order_audit "
                    "(order_id, strategy_name, symbol, action, order_type, "
                    "quantity, limit_price, aux_price, status, remaining_qty, "
                    "parent_id, timeframe, rebalance_id, exit_reason, release_id, created_at, last_updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        oid,
                        strategy_name,
                        symbol,
                        order_obj.action,
                        order_obj.orderType,
                        order_obj.totalQuantity,
                        order_obj.lmtPrice if order_obj.orderType in ("LMT", "STP LMT") else None,
                        order_obj.auxPrice if order_obj.orderType in STOP_ENTRY_TYPES else None,
                        "PENDING_SUBMIT",
                        order_obj.totalQuantity,
                        entry_order_id if entry_order_id is not None else getattr(order_obj, "parentId", None),
                        timeframe,
                        change.rebalance_id,
                        _PROTECTION_REASONS[order_obj.orderType] if protects else exit_reason,
                        self._release_ids.get(strategy_name),
                        now_iso,
                        now_iso,
                    ),
                )
            conn.commit()
        except sqlite3.Error as exc:
            logger.critical(
                "Audit write failed — order NOT submitted: strategy=%s symbol=%s error=%s",
                strategy_name,
                symbol,
                exc,
                extra=_DOMAIN | alert("records_failed", strategy_name),
            )
            return OrderResult(status="audit_write_failed", gate_result=gate_result)

        # ── DRY RUN GATE: simulate fill instead of gateway submission ─
        if self._is_dry_run and entry_order_id is None and first.orderType in STOP_ENTRY_TYPES:
            self._mark_orders([parent_id], _DRY_RUN_WAITING)
            self._mark_orders([oid for oid, _, _ in orders[1:]], "DRY_RUN_CANCELLED")
            logger.info(
                "DRY RUN: stop entry waits for %s — strategy=%s symbol=%s",
                first.auxPrice,
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            return OrderResult(status="submitted", order_id=parent_id, gate_result=gate_result)

        if self._is_dry_run:
            return await self._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name=strategy_name,
                symbol=symbol,
                action=action,
                final_qty=final_qty,
                limit_price=change.last_price
                if first.orderType != "LMT" or (change.before_open and change.limit_price is None)
                else to_execution_decimal(first.lmtPrice),
                last_price=change.last_price,
                gate_result=gate_result,
                timeframe=timeframe,
                sec_type=resolved_sec_type,
                exit_reason=exit_reason,
            )

        # ── Step 13: Re-check kill switch ────────────────────────────
        if self._kill_switch_event.is_set():
            logger.warning(
                "Kill switch activated between audit write and gateway call — strategy=%s symbol=%s",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            self._mark_orders([oid for oid, _, _ in orders], "ABORTED_KILL_SWITCH")
            return OrderResult(status="aborted_kill_switch", order_id=parent_id, gate_result=gate_result)

        # ── Step 14: Submit to gateway ───────────────────────────────
        from src.core.errors import IBKRConnectionError

        try:
            for oid, ibapi_c, order_obj in orders:
                await self._gateway.place_order(oid, ibapi_c, order_obj)
        except IBKRConnectionError as exc:
            logger.error(
                "Gateway submission failed: strategy=%s symbol=%s error=%s",
                strategy_name,
                symbol,
                exc,
                extra=_DOMAIN,
            )
            self._mark_orders([oid for oid, _, _ in orders], "SUBMIT_FAILED")
            return OrderResult(
                status="submit_failed",
                order_id=parent_id,
                gate_result=gate_result,
            )

        # ── Step 15: Update audit to SUBMITTED ───────────────────────
        self._mark_orders([oid for oid, _, _ in orders], "SUBMITTED")

        # ── Step 16: Return result ───────────────────────────────────
        logger.info(
            "Order submitted: strategy=%s symbol=%s parent_id=%d action=%s qty=%s",
            strategy_name,
            symbol,
            parent_id,
            action,
            final_qty,
            extra=_DOMAIN,
        )
        return OrderResult(
            status="submitted",
            order_id=parent_id,
            gate_result=gate_result,
        )

    def _mark_orders(self, order_ids: list[int], status: str) -> None:
        """Set the audit status of orders that were just sent or not sent.

        The broker may have reported on an order already. That report stands.
        """
        now_iso = datetime.now(UTC).isoformat()
        submitted_at = now_iso if status == "SUBMITTED" else None
        try:
            conn = self._get_audit_conn()
            conn.executemany(
                "UPDATE order_audit SET status = CASE WHEN status = 'PENDING_SUBMIT' THEN ? ELSE status END, "
                "submitted_at = COALESCE(?, submitted_at), last_updated_at = ? WHERE order_id = ?",
                [(status, submitted_at, now_iso, order_id) for order_id in order_ids],
            )
            conn.commit()
        except sqlite3.Error:
            logger.exception("Failed to update audit to %s", status, extra=_DOMAIN)

    # ── Operator commands (Feature 9.2) ─────────────────────────────────

    async def submit_operator_command(
        self,
        *,
        strategy_name: str,
        symbol: str,
        target_quantity: Decimal,
        current_side: str,
        source: str = "cli",  # noqa: ARG002 — consumed by PositionCommandHandler for audit
    ) -> OrderResult:
        """Submit a flatten or reduce command through the normal execution pipeline.

        Constructs a ``SignalOutput`` from the operator's intent and delegates
        to :meth:`submit_signal` with bracket exemption and exit-order flags
        so that risk gates 3 (no-fly), 8 (price cap), and 9 (bracket) do not
        block the operation.

        Parameters
        ----------
        strategy_name
            Name of the target strategy.
        symbol
            Instrument ticker to flatten/reduce.
        target_quantity
            Absolute target position size (``Decimal("0")`` for flatten).
        current_side
            Current position direction: ``"LONG"`` or ``"SHORT"``.
        source
            Origin of the command (``"cli"`` or ``"api"``), for audit.

        Returns
        -------
        OrderResult
            Result from ``submit_signal()``.
        """
        from src.execution.orders.risk import BracketPolicy
        from src.strategy.models import SignalMetadata, SignalOutput

        # Look up current position for avg_entry_price
        position = self._ledger.get_position(strategy_name, symbol)
        avg_entry = position.avg_entry_price if position.avg_entry_price > _ZERO else Decimal("1")

        # Determine signal direction
        if target_quantity == _ZERO:
            # Flatten: signal opposite to current side
            signal_value = -1 if current_side == "LONG" else 1
        else:
            # Reduce: signal same as current side
            signal_value = 1 if current_side == "LONG" else -1

        # Placeholder SL/TP that satisfy Field(gt=0) validation
        sl_price = float(avg_entry * Decimal("0.5"))
        tp_price = float(avg_entry * Decimal("1.5"))

        # Guard: if avg_entry is very small, ensure SL/TP > 0
        if sl_price <= 0.0:
            sl_price = 0.01
        if tp_price <= 0.0:
            tp_price = 0.01

        signal = SignalOutput(
            signal=signal_value,
            confidence=1.0,
            target_position_size=float(target_quantity),
            metadata=SignalMetadata(
                stop_loss_price=sl_price,
                take_profit_price=tp_price,
            ),
        )

        contract = self.contract(symbol)

        return await self.submit_signal(
            strategy_name=strategy_name,
            signal=signal,
            contract=contract,
            last_price=float(avg_entry),
            bar_close_time=datetime.now(UTC),
            timeframe="1 day",
            bracket_policy=BracketPolicy.EXEMPT,  # keep the stop and target prices the position has
            is_exit_order=True,
            exit_reason="operator",
        )

    # ── Order construction ───────────────────────────────────────────────

    def _get_tif_for_parent(self) -> str:
        """Return the ibapi TIF string based on the configured lifecycle policy."""
        policy = self._config.execution.lifecycle_policy
        if policy == "indefinite":
            return "GTC"
        # Both "market_close" and "time_bound" use DAY
        return "DAY"

    def _start_expiry_monitor(self, order_id: int, timeout_seconds: int) -> None:
        """Start an asyncio task that cancels the order after *timeout_seconds*.

        The task sleeps for the configured duration, then calls
        ``gateway.cancel_order()`` and updates the audit row to
        ``CANCELLED_EXPIRED``.

        The task is stored in ``_expiry_tasks[order_id]`` for cleanup
        by ``on_order_status()`` on full fill or exchange-side cancellation.

        Per Req 5 AC-7, the timer is NEVER extended or reset on partial fills.
        """
        import asyncio as _aio

        async def _expiry_task() -> None:
            try:
                await _aio.sleep(timeout_seconds)
            except _aio.CancelledError:
                return
            # Timer expired — cancel the order
            logger.warning(
                "Expiry monitor fired: cancelling order_id=%d after %ds",
                order_id,
                timeout_seconds,
                extra=_DOMAIN,
            )
            try:
                await self._gateway.cancel_order(order_id)
            except Exception:
                logger.exception(
                    "Failed to cancel expired order_id=%d",
                    order_id,
                    extra=_DOMAIN,
                )
            # Update audit row
            if self._audit_db_path is not None:
                try:
                    conn = self._get_audit_conn()
                    conn.execute(
                        "UPDATE order_audit SET status = ?, last_updated_at = ? WHERE order_id = ?",
                        ("CANCELLED_EXPIRED", datetime.now(UTC).isoformat(), order_id),
                    )
                    conn.commit()
                except sqlite3.Error:
                    logger.exception(
                        "Failed to update audit for expired order_id=%d",
                        order_id,
                        extra=_DOMAIN,
                    )
            # Clean up self-reference
            self._expiry_tasks.pop(order_id, None)

        task = _aio.ensure_future(_expiry_task())
        self._expiry_tasks[order_id] = task

    def _construct_bracket_order(
        self,
        *,
        symbol: str,
        action: str,
        quantity: Decimal,
        limit_price: Decimal | None,
        stop_loss_price: float,
        take_profit_price: float,
        entry_stop: Decimal | None = None,
    ) -> tuple[list[tuple[int, Any, Any]], OrderResult | None]:
        """Construct a bracket order group (parent + TP + SL).

        Returns ``(orders, None)`` on success where ``orders`` is a list
        of ``(order_id, contract_placeholder, ibapi_order)`` tuples.
        Returns ``([], OrderResult)`` on validation failure (e.g.
        invalid bracket prices, PrecisionError).

        The caller is responsible for:
          1. Assigning the real ibapi contract to each tuple.
          2. Writing audit rows before submitting.
        """
        from ibapi.order import Order

        # Convert bracket prices from float to Decimal
        try:
            sl_decimal = self.round_price(symbol, to_execution_decimal(stop_loss_price))
            tp_decimal = self.round_price(symbol, to_execution_decimal(take_profit_price))
        except PrecisionError as exc:
            reason = f"Invalid bracket prices: {exc}"
            logger.error("Bracket construction failed: %s", reason, extra=_DOMAIN)
            return [], OrderResult(status="validation_error", rejection_reason=reason)

        # Validate bracket price relationships
        if not brackets_fit_entry(action, limit_price, entry_stop, sl_decimal, tp_decimal):
            logger.warning(
                "Bracket validation failed: %s from %s to %s needs both between stop %s and target %s",
                action,
                entry_stop if entry_stop is not None else limit_price,
                limit_price if limit_price is not None else "any price",
                sl_decimal,
                tp_decimal,
                extra=_DOMAIN,
            )
            return [], OrderResult(status="rejected", rejection_reason="invalid_bracket_prices")

        # Allocate 3 consecutive order IDs atomically
        if self._order_id_dispenser is None:
            msg = "OrderIdDispenser not configured — cannot allocate order IDs"
            raise RuntimeError(msg)
        parent_id, tp_id, sl_id = self._order_id_dispenser.allocate(count=3)

        tif = self._get_tif_for_parent()

        # Parent order: the entry
        parent = Order()
        parent.action = action
        parent.totalQuantity = float(quantity)
        self._price_entry(parent, limit_price, entry_stop)
        parent.tif = tif
        parent.transmit = False

        # Take-profit child: limit
        tp_order = Order()
        tp_order.action = "SELL" if action == "BUY" else "BUY"
        tp_order.totalQuantity = float(quantity)
        tp_order.orderType = "LMT"
        tp_order.lmtPrice = float(tp_decimal)
        tp_order.parentId = parent_id
        tp_order.tif = "GTC"
        tp_order.transmit = False

        # Stop-loss child: stop
        sl_order = Order()
        sl_order.action = "SELL" if action == "BUY" else "BUY"
        sl_order.totalQuantity = float(quantity)
        sl_order.orderType = "STP"
        sl_order.auxPrice = float(sl_decimal)
        sl_order.parentId = parent_id
        sl_order.tif = "GTC"
        sl_order.transmit = True

        orders = [
            (parent_id, None, parent),
            (tp_id, None, tp_order),
            (sl_id, None, sl_order),
        ]
        return orders, None

    def _construct_single_order(
        self,
        *,
        action: str,
        quantity: Decimal,
        limit_price: Decimal | None,
        entry_stop: Decimal | None = None,
    ) -> tuple[list[tuple[int, Any, Any]], OrderResult | None]:
        """Construct a single order (no bracket children).

        Used when ``bracket_policy == EXEMPT`` (e.g. universe strategies).

        Returns ``(orders, None)`` on success where ``orders`` is a
        single-element list of ``(order_id, contract_placeholder, ibapi_order)``.
        """
        from ibapi.order import Order

        if self._order_id_dispenser is None:
            msg = "OrderIdDispenser not configured — cannot allocate order IDs"
            raise RuntimeError(msg)
        (order_id,) = self._order_id_dispenser.allocate(count=1)

        tif = self._get_tif_for_parent()

        order = Order()
        order.action = action
        order.totalQuantity = float(quantity)
        self._price_entry(order, limit_price, entry_stop)
        order.tif = tif
        order.transmit = True

        return [(order_id, None, order)], None

    @staticmethod
    def _price_entry(order: Any, limit_price: Decimal | None, entry_stop: Decimal | None) -> None:
        """Set the type and prices of an order that is not a stop-loss or target."""
        if limit_price is not None:
            order.lmtPrice = float(limit_price)
        if entry_stop is not None:
            order.orderType = "STP LMT" if limit_price is not None else "STP"
            order.auxPrice = float(entry_stop)
        else:
            order.orderType = "LMT" if limit_price is not None else "MKT PRT"

    # ── Order status callback processing ─────────────────────────────────

    async def on_order_status(self, event: dict[str, object]) -> None:
        """Process an order_status callback from the gateway dispatcher.

        This is the sole entry point for broker-side order lifecycle
        updates.  It handles:
          1. Idempotent fill detection (EC-5).
          2. Audit row updates (dual-channel: SQLite + JSON log).
          3. Ledger update, only for events that name a strategy. Events from
             the broker do not: their fills come from ``apply_execution()``.
          4. Strategy on_fill callback (informational, exception-safe).
          5. Expiry monitor cleanup on full fill.

        The ``event`` dict matches the gateway's ``orderStatus`` callback
        output (verified in the design Integration Matrix).
        """
        # Validate event at trust boundary (contracts.md §5 checkpoint 2)
        try:
            validated = OrderStatusEvent.model_validate(event)
        except _PydanticValidationError:
            logger.warning(
                "Invalid order_status event — discarding: %s",
                {k: type(v).__name__ for k, v in event.items()},
                extra=_DOMAIN,
            )
            return

        order_id = validated.order_id
        status = validated.status
        filled = validated.filled
        remaining = validated.remaining
        avg_fill_price = validated.avg_fill_price
        last_fill_price = validated.last_fill_price
        perm_id = validated.perm_id
        strategy_name = validated.strategy_name
        symbol = validated.symbol

        # ── Step 1: Idempotent fill detection (EC-5) ─────────────────
        fill_key = (perm_id, filled, remaining)
        if perm_id != 0 and fill_key in self._last_seen_fills:
            logger.debug(
                "Duplicate order_status callback skipped: perm_id=%d filled=%s remaining=%s",
                perm_id,
                filled,
                remaining,
                extra=_DOMAIN,
            )
            return
        previous_filled = self._last_seen_fills.get(perm_id, (0.0, 0.0))[0] if perm_id != 0 else 0.0
        if perm_id != 0:
            self._last_seen_fills[perm_id] = (filled, remaining)

        # ── Step 2: Update audit row ─────────────────────────────────
        now_iso = datetime.now(UTC).isoformat()
        # Map ibapi status strings to our internal status
        audit_status = _map_ibapi_status(status)
        if self._audit_db_path is not None:
            try:
                conn = self._get_audit_conn()
                conn.execute(
                    "UPDATE order_audit SET "
                    # A late or repeated status never undoes a fill, and a
                    # cancel that follows a rejection stays a rejection.
                    "status = CASE WHEN status = 'FILLED' THEN status "
                    "WHEN status = 'REJECTED' AND :status = 'CANCELLED' THEN status ELSE :status END, "
                    "perm_id = COALESCE(perm_id, :perm_id), "
                    "remaining_qty = CASE WHEN :filled >= filled_qty THEN :remaining ELSE remaining_qty END, "
                    "filled_qty = MAX(filled_qty, :filled), "
                    "avg_fill_price = COALESCE(:average, avg_fill_price), last_fill_price = COALESCE(:last, last_fill_price), "
                    "last_updated_at = :now "
                    "WHERE order_id = :order_id",
                    {
                        "status": audit_status,
                        "perm_id": perm_id if perm_id != 0 else None,
                        "filled": filled,
                        "remaining": remaining,
                        "average": avg_fill_price if avg_fill_price != 0.0 else None,
                        "last": last_fill_price if last_fill_price != 0.0 else None,
                        "now": now_iso,
                        "order_id": order_id,
                    },
                )
                conn.commit()
            except sqlite3.Error:
                logger.exception(
                    "Failed to update audit for order_id=%d",
                    order_id,
                    extra=_DOMAIN,
                )

        logger.info(
            "Order status: order_id=%d perm_id=%d status=%s filled=%s remaining=%s",
            order_id,
            perm_id,
            status,
            filled,
            remaining,
            extra=_DOMAIN,
        )

        # ── Step 3: Fill processing ──────────────────────────────────
        fill_delta = filled - previous_filled
        if fill_delta > 0 and symbol and strategy_name:
            fill_qty_decimal = to_execution_decimal(fill_delta)
            fill_price_decimal = to_execution_decimal(last_fill_price if last_fill_price != 0.0 else avg_fill_price)

            # Determine sign: BUY fills are positive, SELL fills are negative.
            # We infer from the order action stored in audit, but the event
            # may carry it directly. For now, use positive (BUY) as default
            # and let the caller (dispatcher) set the sign in the event dict.
            action = validated.action
            if action == "SELL":
                fill_qty_decimal = -fill_qty_decimal

            self._record_fill(
                strategy_name=strategy_name,
                symbol=symbol,
                action=action,
                fill_qty=fill_qty_decimal,
                fill_price=fill_price_decimal,
                perm_id=perm_id,
                sec_type=self._order_sec_types.get(order_id, "STK"),
                release_id=self._release_ids.get(strategy_name),
                callback={
                    "order_id": order_id,
                    "filled": filled,
                    "remaining": remaining,
                    "avg_fill_price": avg_fill_price,
                    "last_fill_price": last_fill_price,
                    "status": status,
                },
            )

        if audit_status == "CANCELLED":
            self._note_if_untriggered(order_id)
        self._wake_order_waiters()

        # ── Step 5: Expiry monitor cleanup on full fill or cancellation ─
        if order_id in self._expiry_tasks and (remaining == 0.0 or status in ("Cancelled", "ApiCancelled")):
            task = self._expiry_tasks.pop(order_id)
            task.cancel()
            logger.debug(
                "Expiry monitor cancelled for order_id=%d (status=%s remaining=%s)",
                order_id,
                status,
                remaining,
                extra=_DOMAIN,
            )

    def _record_fill(  # noqa: PLR0913
        self,
        *,
        strategy_name: str,
        symbol: str,
        action: str,
        fill_qty: Decimal,
        fill_price: Decimal,
        perm_id: int,
        sec_type: str,
        callback: dict[str, object],
        trade_time: datetime | None = None,
        exec_id: str | None = None,
        commission: tuple[Decimal, str] | None = None,
        exit_reason: str | None = None,
        release_id: str | None = None,
    ) -> None:
        """Apply one fill to the ledger, store it, and tell the strategy.

        *fill_qty* is signed, and *commission* an amount and its currency. *callback* holds the order fields that the
        strategy's ``on_fill`` receives beside those of the fill.
        """
        when = trade_time if trade_time is not None else datetime.now(UTC)
        previous_realized = self._ledger.get_position(strategy_name, symbol).realized_pnl
        before = self._ledger.realized(strategy_name, symbol)
        position = self._ledger.on_fill(
            strategy_name=strategy_name,
            symbol=symbol,
            fill_qty=fill_qty,
            fill_price=fill_price,
            perm_id=perm_id,
            timestamp=when,
            sec_type=sec_type,
        )

        if self._state_persistence is not None:
            amount, currency = commission or (_ZERO, position.currency)
            after = self._ledger.realized(strategy_name, symbol)
            try:
                self._state_persistence.persist_fill(
                    position,
                    trade_time=when,
                    side=action,
                    fill_qty=abs(fill_qty),
                    fill_price=fill_price,
                    perm_id=perm_id,
                    commission=amount,
                    realized_pnl_delta=position.realized_pnl - previous_realized,
                    exec_id=exec_id,
                    exit_reason=exit_reason,
                    in_views=FillInViews(
                        rates=self._ledger.in_views(position.currency),
                        profit={view: after[view] - taken for view, taken in before.items()},
                        commission_currency=currency,
                        commission=self._commission_in_views(amount, currency),
                    ),
                    release_id=release_id,
                )
            except sqlite3.Error:
                logger.critical(
                    "persist_fill failed for strategy=%s symbol=%s — in-memory ledger remains authoritative",
                    strategy_name,
                    symbol,
                    exc_info=True,
                    extra=_DOMAIN | alert("records_failed", strategy_name, text=f"A fill in {symbol} was not saved."),
                )

        strategy = self._strategy_registry.get(strategy_name)
        if strategy is None:
            return
        try:
            strategy.on_fill(
                {
                    "perm_id": perm_id,
                    "strategy_name": strategy_name,
                    "symbol": symbol,
                    "action": action,
                    "fill_delta": float(fill_qty),
                    **callback,
                }
            )
        except Exception:
            logger.warning(
                "Strategy %s.on_fill() raised an exception — continuing",
                strategy_name,
                exc_info=True,
                extra=_DOMAIN,
            )

    # ── Broker executions ────────────────────────────────────────────────

    def find_order(self, *, order_id: int = 0, perm_id: int = 0, client_id: int | None = None) -> AuditedOrder | None:
        """Look up one of our orders by permanent ID, or by order ID.

        Order IDs are only unique per API client, so an order ID counts
        only if *client_id* is ours or not given.
        """
        conn = self._get_audit_conn()
        row = None
        if perm_id:
            row = conn.execute(
                _AUDITED_ORDER_QUERY + "WHERE perm_id = ? ORDER BY id DESC LIMIT 1", (perm_id,)
            ).fetchone()
        if row is None and order_id and client_id in (None, self._config.ibkr.active_client_id):
            row = conn.execute(_AUDITED_ORDER_QUERY + "WHERE order_id = ?", (order_id,)).fetchone()
            if row is not None and perm_id and row[1] and row[1] != perm_id:
                return None
        return AuditedOrder(*row) if row is not None else None

    def working_orders(self, strategy_name: str | None = None, symbol: str | None = None) -> list[AuditedOrder]:
        """Our orders that the broker may still fill, optionally of one strategy or symbol."""
        if self._audit_db_path is None:
            return []
        # Nothing reaches the broker in a dry run. Only stop entries wait there.
        statuses = (_DRY_RUN_WAITING,) if self._is_dry_run else WORKING_ORDER_STATUSES
        marks = ", ".join("?" * len(statuses))
        rows = self._get_audit_conn().execute(f"{_AUDITED_ORDER_QUERY} WHERE status IN ({marks}) ORDER BY id", statuses)
        return [
            order
            for order in (AuditedOrder(*row) for row in rows)
            if strategy_name in (None, order.strategy_name) and symbol in (None, order.symbol)
        ]

    def past_protection(self, strategy_name: str, symbol: str) -> list[AuditedOrder]:
        """Every stop and target recorded for a position, newest first, whatever became of them."""
        rows = self._get_audit_conn().execute(
            _AUDITED_ORDER_QUERY + " WHERE strategy_name = ? AND symbol = ? AND COALESCE(parent_id, 0) != 0 "
            "ORDER BY id DESC LIMIT 20",
            (strategy_name, symbol),
        )
        return [AuditedOrder(*row) for row in rows]

    def apply_execution(self, event: dict[str, object]) -> bool:
        """Apply one ``exec_details`` event to the ledger, at most once.

        This is the only way that live fills reach the ledger. Returns
        ``False`` if the execution is already applied, is not from one of
        our orders, or corrects an earlier one.
        """
        try:
            execution = ExecDetailsEvent.model_validate(event)
            shares = abs(to_execution_decimal(execution.shares))
            price = to_execution_decimal(execution.price)
        except (_PydanticValidationError, PrecisionError):
            logger.critical("Invalid exec_details event — not applied: %s", event, extra=_DOMAIN)
            return False
        exec_id = execution.exec_id
        if not exec_id or shares <= _ZERO:
            logger.critical("Execution without an ID or size — not applied: %s", event, extra=_DOMAIN)
            return False

        order = self.find_order(order_id=execution.order_id, perm_id=execution.perm_id, client_id=execution.client_id)
        if order is None or not self._is_new_execution(exec_id, order, f"{shares} at {price}"):
            return False

        self._applied_exec_ids.add(exec_id)
        filled, remaining = self._update_audit_from_execution(order, execution)
        self._record_fill(
            strategy_name=order.strategy_name,
            symbol=order.symbol,
            action=order.action,
            fill_qty=shares if order.action == "BUY" else -shares,
            fill_price=price,
            perm_id=execution.perm_id,
            sec_type=str(execution.contract.get("secType") or self._order_sec_types.get(order.order_id, "STK")),
            trade_time=_parse_execution_time(execution.time),
            exec_id=exec_id,
            commission=self._early_commissions.pop(exec_id, None),
            exit_reason=order.exit_reason,
            release_id=order.release_id,
            callback={
                "order_id": order.order_id,
                "filled": filled,
                "remaining": remaining,
                "avg_fill_price": execution.avg_price or execution.price,
                "last_fill_price": execution.price,
                "status": "Filled" if remaining == 0 else "Submitted",
            },
        )
        logger.info(
            "Execution applied: strategy=%s symbol=%s %s %s at %s (order_id=%d exec_id=%s)",
            order.strategy_name,
            order.symbol,
            order.action,
            shares,
            price,
            order.order_id,
            exec_id,
            extra=_DOMAIN,
        )
        self._warn_above_reserve(order, price)
        if remaining == 0 and order.order_id in self._expiry_tasks:
            self._expiry_tasks.pop(order.order_id).cancel()
        self._wake_order_waiters()
        return True

    def _is_new_execution(self, exec_id: str, order: AuditedOrder, description: str) -> bool:
        """Whether to apply this execution. A correction of a recorded one is reported instead."""
        if exec_id in self._applied_exec_ids:
            return False
        state = self._state_persistence
        if state is not None and state.has_execution(exec_id):
            self._applied_exec_ids.add(exec_id)
            return False

        stem = exec_id.rpartition(".")[0]
        corrects = bool(stem) and any(known.rpartition(".")[0] == stem for known in self._applied_exec_ids)
        if not corrects and (state is None or not state.has_other_version_of_execution(exec_id)):
            return True

        self._applied_exec_ids.add(exec_id)
        logger.critical(
            "IBKR corrected an execution that is already recorded: %s, %s %s. "
            "The correction is not applied. Compare the position in TWS with Atlas.",
            exec_id,
            order.symbol,
            description,
            extra=_DOMAIN,
        )
        self._write_risk_event(
            strategy_name=order.strategy_name,
            symbol=order.symbol,
            event_type="execution_correction",
            reason=f"Corrected execution {exec_id} not applied: {description}",
        )
        return False

    def _commission_in_views(self, amount: Decimal, currency: str) -> dict[str, Decimal]:
        """A commission in each view currency. One without a known rate counts one to one, with an error in the log."""
        try:
            return {view: amount * rate for view, rate in self._ledger.in_views(currency).items()}
        except MissingRateError:
            logger.critical(
                "A commission of %s is in %s, for which there is no exchange rate. It counts as if it were pounds or dollars.",
                amount,
                currency,
                extra=_DOMAIN,
            )
            return dict.fromkeys(VIEW_CURRENCIES, amount)

    def apply_commission(self, exec_id: str, commission: float, currency: str) -> None:
        """Store the commission of an execution. It may arrive before the execution."""
        # IBKR uses the largest float for "not set".
        if not math.isfinite(commission) or abs(commission) >= _UNSET_AMOUNT:
            return
        amount = to_execution_decimal(commission)
        state = self._state_persistence
        in_views = self._commission_in_views(amount, currency)
        stored = state is not None and state.persist_commission(exec_id, amount, currency, in_views)
        if not stored and exec_id not in self._applied_exec_ids:
            self._early_commissions[exec_id] = (amount, currency)

    def _update_audit_from_execution(self, order: AuditedOrder, execution: ExecDetailsEvent) -> tuple[float, float]:
        """Record the filled size on the order, and return filled and remaining.

        Order status events also carry these, but IBKR does not promise
        one for every fill.
        """
        filled = max(order.filled_qty, execution.cum_qty, execution.shares)
        remaining = max(order.quantity - filled, 0.0)
        status = order.status
        if remaining == 0:
            status = "FILLED"
        elif status in ("PENDING_SUBMIT", "SUBMITTED"):
            status = "PARTIAL_FILL"
        try:
            conn = self._get_audit_conn()
            conn.execute(
                "UPDATE order_audit SET status = ?, perm_id = COALESCE(perm_id, ?), filled_qty = ?, "
                "remaining_qty = ?, avg_fill_price = ?, last_fill_price = ?, last_updated_at = ? WHERE order_id = ?",
                (
                    status,
                    execution.perm_id or None,
                    filled,
                    remaining,
                    execution.avg_price or execution.price,
                    execution.price,
                    datetime.now(UTC).isoformat(),
                    order.order_id,
                ),
            )
            conn.commit()
        except sqlite3.Error:
            logger.exception("Failed to update audit for order_id=%d", order.order_id, extra=_DOMAIN)
        return filled, remaining

    def on_cancel_refused(self, order_id: int, error_code: int, error_string: str) -> None:
        """The broker could not cancel this order, because it is no longer working.

        A fill arrives separately as an execution, so this only stops the
        order from counting as working.
        """
        state = error_string.rpartition("state:")[2].strip().rstrip(".").lower()
        logger.info("Cancel refused for order %d: %s", order_id, error_string, extra=_DOMAIN)
        if error_code == _ERROR_CANCEL_NOT_FOUND or "cancelled" in state:
            status = "CANCELLED"
        elif "filled" in state:
            status = "FILLED"
        else:
            return
        self._set_audit_status(order_id, status, from_statuses=WORKING_ORDER_STATUSES)

    def reject_if_never_accepted(self, order_id: int, error_string: str) -> None:
        """Mark an order as rejected if an error arrived before any sign of the order.

        TWS refuses some orders with an error alone, without an order
        status. Such an order would otherwise count as working for ever. If
        a status does arrive later, it replaces this one.
        """
        order = self.find_order(order_id=order_id)
        if order is None or order.perm_id or order.status not in WORKING_ORDER_STATUSES:
            return
        self._set_audit_status(order_id, "REJECTED", from_statuses=WORKING_ORDER_STATUSES)
        logger.critical(
            "IBKR refused order %d (%s %s %s for %s): %s",
            order_id,
            order.action,
            order.quantity,
            order.symbol,
            order.strategy_name,
            error_string,
            extra=_DOMAIN
            | alert(
                "order_refused",
                order.strategy_name,
                text=f"{order.action} {order.quantity} {order.symbol}: {error_string}",
            ),
        )

    def _set_audit_status(self, order_id: int, status: str, *, from_statuses: tuple[str, ...]) -> None:
        """Change an order's status if it is still in one of *from_statuses*."""
        marks = ", ".join("?" for _ in from_statuses)
        try:
            conn = self._get_audit_conn()
            conn.execute(
                f"UPDATE order_audit SET status = ?, last_updated_at = ? "  # noqa: S608 — marks are placeholders
                f"WHERE order_id = ? AND status IN ({marks})",
                (status, datetime.now(UTC).isoformat(), order_id, *from_statuses),
            )
            conn.commit()
        except sqlite3.Error:
            logger.exception("Failed to update audit for order_id=%d", order_id, extra=_DOMAIN)
        self._wake_order_waiters()

    # ── Simulated fill computation (Feature 9.1 — Dry Run) ─────────────

    @staticmethod
    def _compute_simulated_fill_price(
        base_price: Decimal,
        action: str,
        slippage_bps: int,
    ) -> Decimal:
        """Compute a simulated fill price with slippage applied.

        All arithmetic uses ``Decimal`` — no ``float`` in the chain
        (``tech_constraints.md`` §1, Money Path).

        Parameters
        ----------
        base_price : Decimal
            Reference price (limit price for LMT, last_price for MKT/STP).
        action : str
            ``"BUY"`` or ``"SELL"``.
        slippage_bps : int
            Slippage in basis points (e.g. 2 → 0.0002).

        Returns
        -------
        Decimal
            The simulated fill price after applying slippage.

        Raises
        ------
        ValueError
            If the computed fill price is zero or negative.
        """
        slippage_factor = to_execution_decimal(float(slippage_bps)) / Decimal("10000")
        if action == "BUY":
            fill_price = base_price * (Decimal("1") + slippage_factor)
        else:
            fill_price = base_price * (Decimal("1") - slippage_factor)
        if fill_price <= Decimal("0"):
            msg = (
                f"Simulated fill price is non-positive: base_price={base_price}, "
                f"action={action}, slippage_bps={slippage_bps}, computed={fill_price}"
            )
            raise ValueError(msg)
        return fill_price

    # ── Simulated fill execution (Feature 9.1 — Dry Run) ────────────────

    async def _simulate_dry_run_fill(  # noqa: PLR0913
        self,
        *,
        orders: list[tuple[int, Any, Any]],
        parent_id: int,
        strategy_name: str,
        symbol: str,
        action: str,
        final_qty: Decimal,
        limit_price: Decimal,
        last_price: Decimal,
        gate_result: GateResult,
        timeframe: str,
        sec_type: str,
        exit_reason: str | None = None,
    ) -> OrderResult:
        """Simulate a fill for dry run mode without transmitting to TWS.

        Updates audit rows (parent → ``DRY_RUN_FILLED``, children →
        ``DRY_RUN_CANCELLED``), updates the virtual ledger, fires the
        strategy ``on_fill()`` callback, and returns
        ``OrderResult(status='submitted')``.

        Parameters
        ----------
        orders
            The order tuples ``(order_id, contract, ibapi_order)`` from
            ``_construct_bracket_order`` / ``_construct_single_order``.
        parent_id
            The parent order ID (first element of *orders*).
        strategy_name
            Strategy that generated the signal.
        symbol
            Instrument ticker.
        action
            ``"BUY"`` or ``"SELL"``.
        final_qty
            Unsigned quantity after risk gate truncation.
        limit_price
            Limit price from signal (used for LMT orders).
        last_price
            Last market price (used for MKT/STP orders).
        gate_result
            The ``GateResult`` from the risk gate evaluation.
        timeframe
            Bar timeframe (e.g. ``"5 mins"``).
        sec_type
            IBKR contract security type (e.g. ``"STK"``).
        exit_reason
            Why the position is reduced or closed, if it is.

        Returns
        -------
        OrderResult
            Always ``status='submitted'`` on success, or
            ``status='rejected'`` if the simulated price is invalid.
        """
        # ── Determine base price ─────────────────────────────────────
        # LMT orders use limit_price; MKT/STP use last_price
        base_price = last_price
        for _, _, order_obj in orders:
            if getattr(order_obj, "orderType", None) == "LMT":
                base_price = limit_price
                break

        # ── Compute fill price ───────────────────────────────────────
        try:
            fill_price = self._compute_simulated_fill_price(base_price, action, self._dry_run_slippage_bps)
        except ValueError as exc:
            # Non-positive fill price — reject
            now_iso = datetime.now(UTC).isoformat()
            try:
                conn = self._get_audit_conn()
                conn.execute(
                    "UPDATE order_audit SET status = ?, rejection_reason = ?, last_updated_at = ? WHERE order_id = ?",
                    ("REJECTED", "simulated_fill_price_invalid", now_iso, parent_id),
                )
                conn.commit()
            except sqlite3.Error:
                logger.critical(
                    "DRY RUN: audit update failed for rejected fill: order_id=%d",
                    parent_id,
                    extra=_DOMAIN,
                )
            logger.error(
                "DRY RUN: simulated fill price invalid — %s",
                exc,
                extra=_DOMAIN,
            )
            return OrderResult(
                status="rejected",
                order_id=parent_id,
                rejection_reason="simulated_fill_price_invalid",
                gate_result=gate_result,
            )

        self._book_dry_run_fill(
            order_ids=[order_id for order_id, _, _ in orders],
            strategy_name=strategy_name,
            symbol=symbol,
            action=action,
            quantity=final_qty,
            fill_price=fill_price,
            trade_time=datetime.now(UTC),
            timeframe=timeframe,
            sec_type=sec_type,
            exit_reason=exit_reason,
        )
        return OrderResult(status="submitted", order_id=parent_id, gate_result=gate_result)

    def _book_dry_run_fill(  # noqa: PLR0913
        self,
        *,
        order_ids: list[int],
        strategy_name: str,
        symbol: str,
        action: str,
        quantity: Decimal,
        fill_price: Decimal,
        trade_time: datetime,
        timeframe: str,
        sec_type: str,
        exit_reason: str | None = None,
    ) -> None:
        """Record a simulated fill of the first of *order_ids*. The others, its stop-loss and target, are cancelled."""
        parent_id = order_ids[0]

        # ── Allocate synthetic perm_id ───────────────────────────────
        self._dry_run_perm_id_counter -= 1
        synthetic_perm_id = self._dry_run_perm_id_counter

        # ── Update audit rows ────────────────────────────────────────
        now_iso = datetime.now(UTC).isoformat()
        try:
            conn = self._get_audit_conn()
            conn.execute("BEGIN")
            conn.execute(
                "UPDATE order_audit SET status = ?, filled_qty = ?, "
                "remaining_qty = 0, avg_fill_price = ?, last_fill_price = ?, "
                "perm_id = ?, last_updated_at = ? WHERE order_id = ?",
                (
                    "DRY_RUN_FILLED",
                    float(quantity),
                    float(fill_price),
                    float(fill_price),
                    synthetic_perm_id,
                    now_iso,
                    parent_id,
                ),
            )
            # Cancel bracket children
            for child_oid in order_ids[1:]:
                conn.execute(
                    "UPDATE order_audit SET status = ?, last_updated_at = ? WHERE order_id = ?",
                    ("DRY_RUN_CANCELLED", now_iso, child_oid),
                )
            conn.execute("COMMIT")
        except sqlite3.Error:
            logger.critical(
                "DRY RUN: audit update failed for simulated fill: order_id=%d",
                parent_id,
                exc_info=True,
                extra=_DOMAIN,
            )

        self._record_fill(
            strategy_name=strategy_name,
            symbol=symbol,
            action=action,
            fill_qty=quantity if action == "BUY" else -quantity,
            fill_price=fill_price,
            perm_id=synthetic_perm_id,
            sec_type=sec_type,
            exit_reason=exit_reason,
            release_id=self._release_ids.get(strategy_name),
            trade_time=trade_time,
            callback={
                "order_id": parent_id,
                "filled": float(quantity),
                "remaining": 0,
                "avg_fill_price": float(fill_price),
                "last_fill_price": float(fill_price),
                "status": "Filled",
                "source": "dry_run_simulated",
                "sec_type": sec_type,
                "timestamp": trade_time.isoformat(),
            },
        )

        # ── Log dry run fill ─────────────────────────────────────────
        logger.info(
            "DRY RUN fill: strategy=%s symbol=%s action=%s qty=%s fill_price=%s (slippage=%dbps) timeframe=%s",
            strategy_name,
            symbol,
            action,
            quantity,
            fill_price,
            self._dry_run_slippage_bps,
            timeframe,
            extra=_DOMAIN,
        )
        logger.info(
            "DRY RUN: order_id=%d simulated (not transmitted) — strategy=%s symbol=%s",
            parent_id,
            strategy_name,
            symbol,
            extra=_DOMAIN,
        )

    # ── Entries that wait for a level ────────────────────────────────────

    def waiting_dry_run_entries(self) -> list[tuple[AuditedOrder, datetime]]:
        """Stop entries of a dry run that no bar has decided yet, with the time at which they were made."""
        if not self._is_dry_run:
            return []
        rows = self._get_audit_conn().execute(
            "SELECT order_id, created_at FROM order_audit WHERE status = ?", (_DRY_RUN_WAITING,)
        )
        made_at = dict(rows)
        return [(order, datetime.fromisoformat(made_at[order.order_id])) for order in self.working_orders()]

    def settle_dry_run_entry(
        self, order: AuditedOrder, made_at: datetime, prices: tuple[Decimal, Decimal, Decimal] | None
    ) -> None:
        """Fill or end a stop entry of a dry run by the open, high and low of its day, ``None`` if there was no trading."""
        if order.order_id not in {waiting.order_id for waiting in self.working_orders(order.strategy_name)}:
            return  # settled while its bar was on the way
        fill = None
        if prices is not None:
            opens, high, low = prices
            fill = stop_entry_fill(
                order.action,
                to_execution_decimal(order.aux_price or 0.0),
                to_execution_decimal(order.limit_price) if order.limit_price else None,
                opens=opens,
                high=high,
                low=low,
                slippage=Decimal(self._dry_run_slippage_bps) / 10_000,
            )
        if fill is None:
            self._set_audit_status(order.order_id, "DRY_RUN_EXPIRED", from_statuses=(_DRY_RUN_WAITING,))
            self._report_untriggered(order)
            return
        self._book_dry_run_fill(
            order_ids=[order.order_id],
            strategy_name=order.strategy_name,
            symbol=order.symbol,
            action=order.action,
            quantity=to_execution_decimal(order.quantity),
            fill_price=fill.price,
            trade_time=made_at,
            timeframe=order.timeframe,
            sec_type="STK",
        )
        self._warn_above_reserve(order, fill.price)

    def is_unfilled_stop_entry(self, strategy_name: str, symbol: str, since: datetime) -> bool:
        """Whether a strategy has sent a stop entry *since* then, and nothing of any has filled."""
        rows = (
            self._get_audit_conn()
            .execute(
                "SELECT filled_qty FROM order_audit WHERE strategy_name = ? AND symbol = ? AND created_at >= ? "
                "AND COALESCE(parent_id, 0) = 0 AND order_type IN (?, ?)",
                (strategy_name, symbol, since.astimezone(UTC).isoformat(), *STOP_ENTRY_TYPES),
            )
            .fetchall()
        )
        return bool(rows) and not any(filled for (filled,) in rows)

    def _note_if_untriggered(self, order_id: int) -> None:
        """Say so if a cancelled order is a stop entry whose day has ended. That is no failure."""
        order = self.find_order(order_id=order_id)
        if (
            order is None
            or order.parent_id
            or order.order_type not in STOP_ENTRY_TYPES
            or order.status != "CANCELLED"
            or order.filled_qty > 0
            or self._trading_hours is None
            or self._trading_hours.next_open_today(order.symbol, now := datetime.now(UTC)) is not None
            or self._trading_hours.is_within_rth(order.symbol, now)
        ):
            return
        self._report_untriggered(order)

    def _report_untriggered(self, order: AuditedOrder) -> None:
        try:
            conn = self._get_audit_conn()
            changed = conn.execute(
                "UPDATE order_audit SET rejection_reason = ? WHERE order_id = ? AND COALESCE(rejection_reason, '') != ?",
                (NOT_TRIGGERED, order.order_id, NOT_TRIGGERED),
            )
            conn.commit()
        except sqlite3.Error:
            logger.exception("Failed to update audit for order_id=%d", order.order_id, extra=_DOMAIN)
            return
        if changed.rowcount:
            logger.info(
                "Not triggered: the entry of %s in %s at %s has expired (order_id=%d)",
                order.strategy_name,
                order.symbol,
                order.aux_price,
                order.order_id,
                extra=_DOMAIN,
            )

    def _warn_above_reserve(self, order: AuditedOrder, price: Decimal) -> None:
        """Say so if a stop entry without a limit cost more than the risk gate had set aside for it."""
        if order.parent_id or order.order_type != "STP" or order.action != "BUY" or not order.aux_price:
            return
        level = to_execution_decimal(order.aux_price)
        reserved = self._stop_entries.cost("BUY", level, None)
        if price > reserved:
            logger.warning(
                "Entry of %s in %s at %s cost more than was set aside: level %s, set aside %s, %s more a share",
                order.strategy_name,
                order.symbol,
                price,
                level,
                reserved,
                price - reserved,
                extra=_DOMAIN,
            )

    # ── IBKR error handling ─────────────────────────────────────────────

    async def on_error(self, event: dict[str, object]) -> None:  # noqa: PLR0912, PLR0915
        """Process an IBKR error event related to order execution.

        Handles specific error codes per ``execution_live.md`` §11.
        NEVER auto-retries rejected orders (Req 9 AC-7).
        """
        # Validate event at trust boundary (contracts.md §5 checkpoint 2)
        try:
            validated = ErrorEvent.model_validate(event)
        except _PydanticValidationError:
            logger.warning(
                "Invalid error event — discarding: %s",
                {k: type(v).__name__ for k, v in event.items()},
                extra=_DOMAIN,
            )
            return

        error_code = validated.error_code
        order_id = validated.order_id
        error_string = validated.error_string
        strategy_name = validated.strategy_name
        symbol = validated.symbol

        if error_code == 0:
            return

        from src.core.errors import IBKR_ERROR_POLICIES

        policy = IBKR_ERROR_POLICIES.get(error_code)
        now_iso = datetime.now(UTC).isoformat()
        refused = alert("order_refused", strategy_name, text=f"{symbol}: {error_string} (IBKR error {error_code})")

        if error_code == 110:  # noqa: PLR2004
            # Price exceeds cap — informational, order handled by IBKR
            logger.warning(
                "IBKR error 110 (price exceeds cap): order_id=%d %s",
                order_id,
                error_string,
                extra=_DOMAIN,
            )
            self._update_audit_error(order_id, error_code, error_string, now_iso)

        elif error_code == 201:  # noqa: PLR2004
            # Order rejected — fatal, mark REJECTED, notify
            logger.critical(
                "IBKR error 201 (order rejected): order_id=%d strategy=%s symbol=%s %s",
                order_id,
                strategy_name,
                symbol,
                error_string,
                extra=_DOMAIN | refused,
            )
            self._update_audit_status_and_error(order_id, "REJECTED", error_code, error_string, now_iso)
            self._write_risk_event(
                strategy_name=strategy_name,
                symbol=symbol,
                event_type="ibkr_rejection",
                reason=error_string,
                error_code=error_code,
            )
            # Deliver rejection to strategy
            strategy = self._strategy_registry.get(strategy_name)
            if strategy is not None:
                try:
                    strategy.on_fill(
                        {
                            "order_id": order_id,
                            "strategy_name": strategy_name,
                            "symbol": symbol,
                            "status": "Rejected",
                            "error_code": error_code,
                            "error_string": error_string,
                        }
                    )
                except Exception:
                    logger.warning(
                        "Strategy %s.on_fill() raised on rejection",
                        strategy_name,
                        exc_info=True,
                        extra=_DOMAIN,
                    )

        elif error_code == 202:  # noqa: PLR2004
            # Cancelled by broker — update audit
            logger.warning(
                "IBKR error 202 (cancelled by broker): order_id=%d %s",
                order_id,
                error_string,
                extra=_DOMAIN,
            )
            self._update_audit_status_and_error(order_id, "CANCELLED", error_code, error_string, now_iso)
            self._note_if_untriggered(order_id)
            # Cancel expiry monitor if active
            if order_id in self._expiry_tasks:
                self._expiry_tasks.pop(order_id).cancel()

        elif error_code == 203:  # noqa: PLR2004
            # Security unavailable — mark REJECTED, flag untradeable
            logger.critical(
                "IBKR error 203 (security unavailable): order_id=%d symbol=%s %s",
                order_id,
                symbol,
                error_string,
                extra=_DOMAIN | refused,
            )
            self._update_audit_status_and_error(order_id, "REJECTED", error_code, error_string, now_iso)
            self._write_risk_event(
                strategy_name=strategy_name,
                symbol=symbol,
                event_type="ibkr_rejection",
                reason=error_string,
                error_code=error_code,
            )

        elif error_code == 399 and "warning" in error_string.lower():  # noqa: PLR2004
            # Not a refusal. TWS sends this for every order placed before the open.
            logger.info("IBKR note on order_id=%d: %s", order_id, error_string, extra=_DOMAIN)

        elif error_code == 399:  # noqa: PLR2004
            # Order message error — mark REJECTED, no retry
            logger.warning(
                "IBKR error 399 (order message error): order_id=%d %s",
                order_id,
                error_string,
                extra=_DOMAIN | refused,
            )
            self._update_audit_status_and_error(order_id, "REJECTED", error_code, error_string, now_iso)
            self._write_risk_event(
                strategy_name=strategy_name,
                symbol=symbol,
                event_type="ibkr_rejection",
                reason=error_string,
                error_code=error_code,
            )

        elif error_code == 404:  # noqa: PLR2004
            # Shares not available for short — mark REJECTED, skip
            logger.warning(
                "IBKR error 404 (shares not available): order_id=%d %s",
                order_id,
                error_string,
                extra=_DOMAIN | refused,
            )
            self._update_audit_status_and_error(order_id, "REJECTED", error_code, error_string, now_iso)
            self._write_risk_event(
                strategy_name=strategy_name,
                symbol=symbol,
                event_type="ibkr_rejection",
                reason=error_string,
                error_code=error_code,
            )

        elif error_code == 434:  # noqa: PLR2004
            # Size exceeds max — log WARNING with comparison
            logger.warning(
                "IBKR error 434 (size exceeds max): order_id=%d %s. "
                "Config caps: per_strategy_notional=%s, per_strategy_contracts=%s, global=%s",
                order_id,
                error_string,
                self._config.risk.per_strategy_max_notional,
                self._config.risk.per_strategy_max_contracts,
                self._config.risk.max_position_size,
                extra=_DOMAIN,
            )
            self._update_audit_error(order_id, error_code, error_string, now_iso)

        elif error_code in (103, 10147):
            # OrderId in use — FATAL dispenser failure
            logger.critical(
                "IBKR error %d (OrderId in use): order_id=%d — "
                "HALTING ALL SUBMISSIONS. Dispenser failure suspected. %s",
                error_code,
                order_id,
                error_string,
                extra=_DOMAIN
                | alert(
                    "order_refused",
                    strategy_name,
                    text=f"The number of an order for {symbol} was used before. No order is sent until the next start.",
                ),
            )
            self._update_audit_error(order_id, error_code, error_string, now_iso)
            # Halt all submissions by setting liquidation flag
            self._liquidation_in_progress = True

        else:
            # Unknown execution error — log at WARNING
            severity = policy.severity if policy else "unknown"
            logger.warning(
                "IBKR error %d (%s): order_id=%d %s",
                error_code,
                severity,
                order_id,
                error_string,
                extra=_DOMAIN,
            )

    def _update_audit_error(
        self,
        order_id: int,
        error_code: int,
        error_string: str,
        now_iso: str,
    ) -> None:
        """Update audit row with error_code and rejection_reason without changing status."""
        if self._audit_db_path is None:
            return
        try:
            conn = self._get_audit_conn()
            conn.execute(
                "UPDATE order_audit SET error_code = ?, rejection_reason = ?, last_updated_at = ? WHERE order_id = ?",
                (error_code, error_string, now_iso, order_id),
            )
            conn.commit()
        except sqlite3.Error:
            logger.exception("Failed to update audit error for order_id=%d", order_id, extra=_DOMAIN)

    def _update_audit_status_and_error(
        self,
        order_id: int,
        status: str,
        error_code: int,
        error_string: str,
        now_iso: str,
    ) -> None:
        """Update audit row with new status, error_code, and rejection_reason."""
        if self._audit_db_path is None:
            return
        try:
            conn = self._get_audit_conn()
            conn.execute(
                "UPDATE order_audit SET status = ?, error_code = ?, "
                "rejection_reason = ?, last_updated_at = ? WHERE order_id = ?",
                (status, error_code, error_string, now_iso, order_id),
            )
            conn.commit()
        except sqlite3.Error:
            logger.exception("Failed to update audit for order_id=%d", order_id, extra=_DOMAIN)

    # ── Emergency liquidation ────────────────────────────────────────────

    def contract(self, symbol: str) -> EquityContract:
        """The one contract that Atlas trades under *symbol*."""
        return self._config.execution.contract(symbol)

    def is_market_open(self, symbol: str) -> bool:
        """Whether *symbol* trades now. ``True`` if its hours are not known."""
        return self._trading_hours is None or self._trading_hours.is_within_rth(symbol, datetime.now(UTC))

    def allocate_emergency_order_id(self) -> int:
        """An ID for a liquidation order. Raises ``RuntimeError`` without a dispenser."""
        if self._order_id_dispenser is None:
            raise RuntimeError("no order ID dispenser")
        (order_id,) = self._order_id_dispenser.allocate(count=1)
        return order_id

    def build_emergency_order(
        self, pos: VirtualPosition, action: str, qty: Decimal, through: Decimal = Decimal("0.01")
    ) -> tuple[Any, Any]:
        """Build the ibapi contract and order that close *pos*.

        A limit order *through* the latest price, given as a fraction. The
        average entry price stands in for an unknown latest price. Options
        use at least 2%. Forex uses ``MKT PRT``, which has no limit price.
        """
        from ibapi.order import Order

        contract: Any = self.contract(pos.symbol).to_ibapi_contract()
        contract.secType = pos.sec_type

        if pos.sec_type not in {"STK", "FUT", "OPT", "CASH"}:
            logger.warning("Emergency order: unrecognized sec_type=%r for %s", pos.sec_type, pos.symbol, extra=_DOMAIN)

        order = Order()
        order.action = action
        order.totalQuantity = float(qty)
        order.tif = "GTC"
        order.transmit = True
        limit_price: Decimal | None = None
        if pos.sec_type == "CASH":
            order.orderType = "MKT PRT"
        else:
            if pos.sec_type == "OPT":
                through = max(through, Decimal("0.02"))
            latest = self._price_provider.get_last_price(pos.symbol) if self._price_provider is not None else None
            reference = latest or pos.avg_entry_price
            limit_price = self.round_price(pos.symbol, reference * (1 - through if action == "SELL" else 1 + through))
            order.orderType = "LMT"
            order.lmtPrice = float(limit_price)

        logger.critical(
            "Emergency order built: symbol=%s sec_type=%s action=%s qty=%s order_type=%s collar_price=%s",
            pos.symbol,
            pos.sec_type,
            action,
            qty,
            order.orderType,
            limit_price if limit_price is not None else "N/A",
            extra=_DOMAIN,
        )
        return contract, order

    def record_emergency_order(self, order_id: int, strategy_name: str, pos: VirtualPosition, order: Any) -> None:
        """Write a liquidation order to the audit database. A failure must not stop the liquidation."""
        self._order_sec_types[order_id] = pos.sec_type
        if self._audit_db_path is None:
            return
        now_iso = datetime.now(UTC).isoformat()
        try:
            conn = self._get_audit_conn()
            conn.execute(
                "INSERT INTO order_audit "
                "(order_id, strategy_name, symbol, action, order_type, quantity, limit_price, status, "
                "remaining_qty, timeframe, rebalance_id, exit_reason, release_id, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING_SUBMIT', ?, 'emergency', NULL, 'kill_switch', ?, ?, ?)",
                (
                    order_id,
                    strategy_name,
                    pos.symbol,
                    order.action,
                    order.orderType,
                    order.totalQuantity,
                    order.lmtPrice if order.orderType == "LMT" else None,
                    order.totalQuantity,
                    self._release_ids.get(strategy_name),
                    now_iso,
                    now_iso,
                ),
            )
            conn.commit()
        except sqlite3.Error:
            logger.critical("Emergency: audit write failed for order_id=%d", order_id, exc_info=True, extra=_DOMAIN)

    def record_emergency_limit(self, order_id: int, order: Any) -> None:
        """Write the new limit price of a liquidation order to the audit database."""
        try:
            conn = self._get_audit_conn()
            conn.execute(
                "UPDATE order_audit SET limit_price = ?, last_updated_at = ? WHERE order_id = ?",
                (order.lmtPrice, datetime.now(UTC).isoformat(), order_id),
            )
            conn.commit()
        except sqlite3.Error:
            logger.critical("Emergency: audit write failed for order_id=%d", order_id, exc_info=True, extra=_DOMAIN)

    async def liquidate_all(self) -> None:
        """Cancel every order and close every position. Only for the kill switch, and never raises.

        Nothing else can send an order afterwards, for the rest of the process.
        """
        from src.execution.orders.liquidation import Liquidation

        self._liquidation_in_progress = True
        if self._is_dry_run:
            with contextlib.suppress(sqlite3.Error):  # the log says so already, and the positions matter more
                await self.cancel_orders([order.order_id for order in self.working_orders()])
        await Liquidation(self, self._gateway, self._config.risk.liquidation_limit_steps_pct).run()


def _map_ibapi_status(status: str) -> str:
    """Map ibapi order status strings to internal audit status values."""
    mapping: dict[str, str] = {
        "Submitted": "SUBMITTED",
        "PreSubmitted": "SUBMITTED",
        "Filled": "FILLED",
        "Cancelled": "CANCELLED",
        "Inactive": "REJECTED",
        "ApiCancelled": "CANCELLED",
        "ApiPending": "SUBMITTED",
        "PendingSubmit": "PENDING_SUBMIT",
        "PendingCancel": "PENDING_CANCEL",
    }
    return mapping.get(status, status.upper() if status else "UNKNOWN")


# ── Module __all__ ───────────────────────────────────────────────────────────

__all__: list[str] = [
    "AuditedOrder",
    "ExecutionManager",
    "OrderResult",
    "VirtualLedger",
    "VirtualPosition",
]
