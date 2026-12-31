"""Positions, cash results and equity of a strategy backtest, in one or more currencies.

Every amount is worked out for each view currency as if it were the base
currency of the account, so each view has returns and a split into price and
currency of its own (``docs/specs/london-etfs/spec.md``, R26).
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.currency import Profit, split_profit


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import date

    from src.core.currency import ExchangeRates
    from src.core.entry_fills import EntryMoment


__all__: list[str] = ["Bracket", "ClosedTrade", "Position", "SimulatedAccount", "StrategyDay"]

_ZERO = Decimal(0)


@dataclass
class Bracket:
    """A stop-loss and a target that work for part of a position."""

    quantity: Decimal
    stop: Decimal
    target: Decimal
    entered: EntryMoment = "open"
    """When the entry filled, on the day of the entry. ``open`` on every later day."""


@dataclass
class _Lot:
    quantity: Decimal
    price: Decimal
    day: date
    commission: Decimal


@dataclass
class Position:
    """One strategy's position in one symbol. Shares bought first are sold first."""

    strategy: str
    symbol: str
    currency: str
    sign: int = 0
    lots: deque[_Lot] = field(default_factory=deque)
    brackets: list[Bracket] = field(default_factory=list)
    opened: date | None = None
    """Day on which the position was opened. Adding to it or reducing it does not change that."""

    @property
    def quantity(self) -> Decimal:
        """Signed number of shares."""
        return self.sign * sum((lot.quantity for lot in self.lots), _ZERO)

    @property
    def avg_entry_price(self) -> Decimal:
        """Average price paid for the shares that are held."""
        return sum((lot.quantity * lot.price for lot in self.lots), _ZERO) / abs(self.quantity)


@dataclass(frozen=True)
class ClosedTrade:
    """Shares that were bought and sold, or sold short and bought back."""

    strategy: str
    symbol: str
    side: str
    quantity: Decimal
    currency: str
    entry_day: date
    entry_price: Decimal
    exit_day: date
    exit_price: Decimal
    exit_reason: str
    commission: Decimal
    """Of the entry and the exit, in the currency of the price."""
    profits: Mapping[str, Profit]
    """Before commission, for each view currency."""
    commissions: Mapping[str, Decimal]
    """For each view currency, at the rates of the days they were paid."""


@dataclass(frozen=True)
class StrategyDay:
    """Results of one strategy since the start, at the close of a day and in one view currency."""

    day: date
    strategy: str
    currency: str
    realized: Profit
    unrealized: Profit
    commission: Decimal
    exposure: Decimal
    """Value of the positions, long and short added up."""
    cost: Decimal
    """What was paid for the open positions."""

    @property
    def profit(self) -> Decimal:
        """Everything gained or lost so far."""
        return self.realized.total + self.unrealized.total - self.commission


class SimulatedAccount:
    """Books fills. *currencies* are the view currencies, the base currency first."""

    def __init__(self, strategies: Sequence[str], currencies: Sequence[str], rates: ExchangeRates) -> None:
        self._currencies = tuple(currencies)
        self._rates = rates
        self._positions: dict[tuple[str, str], Position] = {}
        self._realized = {(name, view): Profit(_ZERO, _ZERO) for name in strategies for view in currencies}
        self._commission = {(name, view): _ZERO for name in strategies for view in currencies}
        self._cash: defaultdict[str, Decimal] = defaultdict(Decimal)
        self.trades: list[ClosedTrade] = []

    @property
    def positions(self) -> list[Position]:
        """All open positions."""
        return [position for position in self._positions.values() if position.lots]

    def position(self, strategy: str, symbol: str, currency: str) -> Position:
        """The position of a strategy in a symbol, open or not."""
        return self._positions.setdefault((strategy, symbol), Position(strategy, symbol, currency))

    def open(self, position: Position, quantity: Decimal, price: Decimal, day: date, commission: Decimal) -> None:
        """Book an opening fill. *quantity* is signed and on the side of the position."""
        sign = 1 if quantity > _ZERO else -1
        if position.lots and position.sign != sign:
            msg = f"{position.symbol} of {position.strategy}: an entry cannot be against the position"
            raise ValueError(msg)
        if not position.lots:
            position.opened = day
        position.sign = sign
        position.lots.append(_Lot(abs(quantity), price, day, commission))
        self._cash[position.currency] -= quantity * price
        self._pay(position, commission, day)

    def close(
        self, position: Position, quantity: Decimal, price: Decimal, day: date, commission: Decimal, reason: str
    ) -> None:
        """Book a closing fill. *quantity* is positive and at most what is held."""
        if not _ZERO < quantity <= abs(position.quantity):
            msg = f"{position.symbol} of {position.strategy}: cannot close {quantity} of {position.quantity}"
            raise ValueError(msg)
        self._cash[position.currency] += position.sign * quantity * price
        self._pay(position, commission, day)
        left = quantity
        while left:
            lot = position.lots[0]
            part = min(lot.quantity, left)
            exit_commission = commission * part / quantity
            entry_commission = lot.commission * part / lot.quantity
            self._record(position, lot, part, price, day, (entry_commission, exit_commission), reason)
            lot.commission -= entry_commission
            lot.quantity -= part
            left -= part
            if not lot.quantity:
                position.lots.popleft()
        if not position.lots:
            position.brackets.clear()

    def value(self, marks: Mapping[str, Decimal]) -> dict[str, Decimal]:
        """What all trades so far have brought, by the currency of the prices: cash flows plus open positions."""
        total = defaultdict(Decimal, self._cash)
        for position in self.positions:
            total[position.currency] += position.quantity * marks[position.symbol]
        return total

    def results(self, strategy: str, day: date, marks: Mapping[str, Decimal]) -> list[StrategyDay]:
        """Results of one strategy with these prices and the rates of *day*, for each view currency."""
        held = [position for (name, _symbol), position in self._positions.items() if name == strategy and position.lots]
        results = []
        for view in self._currencies:
            price_part = currency_part = exposure = cost = _ZERO
            for position in held:
                rate = self._rates.rate(position.currency, view, day).value
                mark = marks[position.symbol]
                for lot in position.lots:
                    entry_rate = self._rates.rate(position.currency, view, lot.day).value
                    profit = split_profit(position.sign * lot.quantity, lot.price, mark, entry_rate, rate)
                    price_part += profit.price
                    currency_part += profit.currency
                    exposure += lot.quantity * mark * rate
                    cost += lot.quantity * lot.price * entry_rate
            results.append(
                StrategyDay(
                    day=day,
                    strategy=strategy,
                    currency=view,
                    realized=self._realized[strategy, view],
                    unrealized=Profit(price_part, currency_part),
                    commission=self._commission[strategy, view],
                    exposure=exposure,
                    cost=cost,
                )
            )
        return results

    def _pay(self, position: Position, commission: Decimal, day: date) -> None:
        self._cash[position.currency] -= commission
        for view in self._currencies:
            self._commission[position.strategy, view] += self._rates.convert(commission, position.currency, view, day)

    def _record(
        self,
        position: Position,
        lot: _Lot,
        quantity: Decimal,
        price: Decimal,
        day: date,
        commissions: tuple[Decimal, Decimal],
        reason: str,
    ) -> None:
        profits: dict[str, Profit] = {}
        paid: dict[str, Decimal] = {}
        for view in self._currencies:
            entry_rate = self._rates.rate(position.currency, view, lot.day).value
            rate = self._rates.rate(position.currency, view, day).value
            profit = split_profit(position.sign * quantity, lot.price, price, entry_rate, rate)
            before = self._realized[position.strategy, view]
            self._realized[position.strategy, view] = Profit(
                before.price + profit.price, before.currency + profit.currency
            )
            profits[view] = profit
            paid[view] = commissions[0] * entry_rate + commissions[1] * rate
        self.trades.append(
            ClosedTrade(
                strategy=position.strategy,
                symbol=position.symbol,
                side="long" if position.sign > 0 else "short",
                quantity=quantity,
                currency=position.currency,
                entry_day=lot.day,
                entry_price=lot.price,
                exit_day=day,
                exit_price=price,
                exit_reason=reason,
                commission=sum(commissions, _ZERO),
                profits=profits,
                commissions=paid,
            )
        )
