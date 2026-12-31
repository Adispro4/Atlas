"""Takes over what IBKR holds when it differs from what Atlas thinks it holds.

The check at a start, after a reconnection and while running all end here, so
that a difference is treated the same way whenever it is found. The change is
booked as a trade, pauses every strategy with that symbol, and is reported with
both figures.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from src.core.const import ORPHAN_STRATEGY_NAME
from src.core.currency import VIEW_CURRENCIES, FillInViews
from src.core.errors import PrecisionError, StateTransitionError
from src.core.events import ExecDetailsEvent
from src.core.live_api import PositionCheck, PositionDifference
from src.core.precision import to_execution_decimal
from src.execution.state.state import OutsideTrade


if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

    from src.core.types import NotifierProtocol
    from src.execution.orders.execution import ExecutionManager, VirtualLedger
    from src.execution.state.state import StatePersistence


__all__: list[str] = ["Difference", "OutsideChanges", "shared_out"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_ZERO = Decimal(0)
_SMALLEST_PART = Decimal("0.0001")
"""Unit in which a difference is shared if the quantities are not whole."""

EXIT_REASON = "outside"
"""``exit_reason`` of a trade that no order of Atlas made."""

type Occasion = Literal["start", "reconnection", "running"]


@dataclass(frozen=True)
class Difference:
    """One symbol of which Atlas and IBKR hold a different quantity."""

    symbol: str
    currency: str
    atlas: Decimal
    broker: Decimal
    broker_cost: Decimal | None = None
    """What IBKR says one share of its whole position cost on average."""

    @property
    def delta(self) -> Decimal:
        """What has to be added to Atlas."""
        return self.broker - self.atlas

    def __str__(self) -> str:
        return f"Atlas had {_plain(self.atlas)} {self.symbol}, IBKR has {_plain(self.broker)}"


def _plain(quantity: Decimal) -> str:
    return f"{quantity.normalize():f}"


def shared_out(difference: Difference, held: Mapping[str, Decimal]) -> dict[str, Decimal]:
    """How much each holder's quantity changes. *held* has the signed quantity of each.

    First come positions that the change makes smaller, and among them the one
    without a strategy. What is left goes to strategies on the same side. Each
    time strategies share by the size of their positions. What nobody can take
    belongs to no strategy.
    """
    if difference.broker == _ZERO:
        return {name: -quantity for name, quantity in held.items() if quantity}
    left = difference.delta
    changes: dict[str, Decimal] = {}
    unowned = held.get(ORPHAN_STRATEGY_NAME, _ZERO)
    owned = {name: quantity for name, quantity in held.items() if quantity and name != ORPHAN_STRATEGY_NAME}
    if unowned * left < _ZERO:
        taken = min(abs(unowned), abs(left)).copy_sign(left)
        changes[ORPHAN_STRATEGY_NAME] = taken
        left -= taken
    smaller = {name: abs(quantity) for name, quantity in owned.items() if quantity * left < _ZERO}
    if smaller:
        taken = min(sum(smaller.values(), _ZERO), abs(left)).copy_sign(left)
        changes |= _by_size(taken, smaller)
        left -= taken
    if left:
        larger = {name: abs(quantity) for name, quantity in owned.items() if quantity * left > _ZERO}
        for name, share in (_by_size(left, larger) if larger else {ORPHAN_STRATEGY_NAME: left}).items():
            changes[name] = changes.get(name, _ZERO) + share
    return {name: change for name, change in changes.items() if change}


def _by_size(amount: Decimal, sizes: Mapping[str, Decimal]) -> dict[str, Decimal]:
    """Share *amount* in whole units, the last ones to those whose share was cut most."""
    whole = all(value == value.to_integral_value() for value in (amount, *sizes.values()))
    unit = Decimal(1) if whole else _SMALLEST_PART
    size, total = abs(amount), sum(sizes.values(), _ZERO)
    exact = {name: size * own / total for name, own in sizes.items()}
    shares = {name: share // unit * unit for name, share in exact.items()}
    rest = size - sum(shares.values(), _ZERO)
    for name in sorted(shares, key=lambda name: (shares[name] - exact[name], name)):
        part = min(unit, rest)
        shares[name] += part
        rest -= part
    return {name: share.copy_sign(amount) for name, share in shares.items()}


@dataclass(frozen=True)
class _Price:
    value: Decimal
    when: datetime
    known: bool


@dataclass(frozen=True)
class _Plan:
    """How one difference is booked."""

    difference: Difference
    shares: Mapping[str, Decimal]
    price: _Price
    exec_ids: list[str]


class OutsideChanges:
    """Books differences, pauses strategies, and remembers the last check for the API."""

    def __init__(
        self,
        *,
        ledger: VirtualLedger,
        state: StatePersistence,
        execution_manager: ExecutionManager,
        notifier: NotifierProtocol | None = None,
        last_price: Callable[[str], Decimal | None] = lambda _symbol: None,
        symbols: Mapping[str, Collection[str]] | None = None,
    ) -> None:
        """*symbols* names what each strategy of the portfolio trades."""
        self._ledger = ledger
        self._state = state
        self._execution = execution_manager
        self._notifier = notifier
        self._last_price = last_price
        self._symbols = symbols or {}
        self.last_check: PositionCheck | None = None
        self.last_with_differences: PositionCheck | None = None

    # ── Corrections ──────────────────────────────────────────────────────

    def take_over(
        self, differences: Sequence[Difference], executions: Iterable[dict[str, Any]], occasion: Occasion
    ) -> list[str]:
        """Book every difference in the ledger. Returns the strategies that are paused because of it.

        Does not wait for anything, so nothing can change in between. Raises
        ``sqlite3.Error`` with the ledger as it was if the change cannot be
        saved. *executions* are the reports of IBKR that may explain it.
        """
        executions = list(executions)
        plans = [self._plan(difference, executions) for difference in differences]
        before = {
            (name, plan.difference.symbol): self._ledger.entry(name, plan.difference.symbol)
            for plan in plans
            for name in plan.shares
        }
        try:
            trades = [
                self._trade(name, plan.difference, share, plan.price)
                for plan in plans
                for name, share in plan.shares.items()
            ]
            self._state.persist_outside_trades(trades, [exec_id for plan in plans for exec_id in plan.exec_ids])
        except sqlite3.Error:
            for (name, symbol), entry in before.items():
                self._ledger.put_entry(name, symbol, entry)
            raise

        booked, paused = [], dict[str, None]()
        for plan in plans:
            stopped = self.pause_strategies(plan.difference)
            paused |= dict.fromkeys(stopped)
            booked.append(
                PositionDifference(
                    symbol=plan.difference.symbol,
                    atlas=_plain(plan.difference.atlas),
                    broker=_plain(plan.difference.broker),
                    shares={name: _plain(share) for name, share in plan.shares.items()},
                    paused=stopped,
                    price=_plain(plan.price.value),
                    price_known=plan.price.known,
                )
            )
        self.record(occasion, "taken over", booked)
        return list(paused)

    def _plan(self, difference: Difference, executions: list[dict[str, Any]]) -> _Plan:
        symbol = difference.symbol
        held = {
            name: positions[symbol].quantity
            for name, positions in self._ledger.get_all_positions().items()
            if symbol in positions
        }
        reports = self._outside_executions(difference, executions)
        return _Plan(
            difference=difference,
            shares=shared_out(difference, held),
            price=self._price(difference, held, reports),
            exec_ids=[report.exec_id for report in reports],
        )

    def _trade(self, name: str, difference: Difference, share: Decimal, price: _Price) -> OutsideTrade:
        symbol = difference.symbol
        old = self._ledger.get_position(name, symbol)
        before = self._ledger.realized(name, symbol)
        position = self._ledger.on_fill(
            strategy_name=name,
            symbol=symbol,
            fill_qty=share,
            fill_price=price.value,
            perm_id=0,
            timestamp=price.when,
            close_reason="reconciliation_adopt",
            sec_type=old.sec_type,
        )
        after = self._ledger.realized(name, symbol)
        rates = self._ledger.in_views(position.currency)
        return OutsideTrade(
            position=position,
            when=price.when,
            quantity=share,
            price=price.value,
            price_known=price.known,
            realized_pnl_delta=position.realized_pnl - old.realized_pnl,
            exit_reason=EXIT_REASON,
            in_views=FillInViews(
                rates=rates,
                profit={view: after[view] - taken for view, taken in before.items()},
                commission_currency=position.currency,
                commission=dict.fromkeys(VIEW_CURRENCIES, _ZERO),
            ),
        )

    # ── The price ────────────────────────────────────────────────────────

    def _outside_executions(self, difference: Difference, events: list[dict[str, Any]]) -> list[ExecDetailsEvent]:
        """Executions in this symbol that no order of Atlas made and that no earlier difference has used."""
        found = {}
        for event in events:
            if event.get("type") != "exec_details":
                continue
            try:
                report = ExecDetailsEvent.model_validate(event)
            except ValidationError:
                logger.warning("Invalid exec_details event: %s", event, extra=_DOMAIN)
                continue
            contract = report.contract
            if (contract.get("symbol"), contract.get("currency")) != (difference.symbol, difference.currency):
                continue
            ours = self._execution.find_order(
                order_id=report.order_id, perm_id=report.perm_id, client_id=report.client_id
            )
            if ours is None and report.exec_id and not self._state.is_outside_execution_known(report.exec_id):
                found[report.exec_id] = report
        return list(found.values())

    def _price(self, difference: Difference, held: Mapping[str, Decimal], reports: list[ExecDetailsEvent]) -> _Price:
        """From the executions if they explain the difference, else the best estimate."""
        now, symbol = datetime.now(UTC), difference.symbol
        if (exact := _of_executions(difference.delta, reports)) is not None:
            return exact
        if not any(held.values()) and difference.broker_cost:
            return _Price(difference.broker_cost, now, known=True)
        latest = self._last_price(symbol)
        if latest is not None:
            return _Price(latest, now, known=False)
        entries = [
            self._ledger.get_position(name, symbol).avg_entry_price for name, quantity in held.items() if quantity
        ]
        return _Price(next((entry for entry in entries if entry), difference.broker_cost or _ZERO), now, known=False)

    # ── Pausing and telling ──────────────────────────────────────────────

    def pause_strategies(self, difference: Difference) -> list[str]:
        """Pause every strategy that trades the symbol, holds it, or has an order in it. Returns those it paused."""
        symbol = difference.symbol
        names = dict.fromkeys(name for name, symbols in self._symbols.items() if symbol in symbols)
        names |= dict.fromkeys(name for name, held in self._ledger.get_all_positions().items() if symbol in held)
        names |= dict.fromkeys(order.strategy_name for order in self._execution.working_orders(symbol=symbol))
        paused = []
        for name in names:
            if name == ORPHAN_STRATEGY_NAME:
                continue
            try:
                if name in self._symbols and name not in self._state.strategy_records():
                    self._state.activate_strategy(name)  # a new one, which would otherwise start as usual
                if self._state.pause_at_start(name, f"its position differed from IBKR: {difference}"):
                    paused.append(name)
            except (StateTransitionError, KeyError, sqlite3.Error):
                logger.exception("Could not pause %s", name, extra=_DOMAIN)
        return paused

    def record(
        self,
        occasion: Occasion,
        result: Literal["agreed", "taken over", "not settled"],
        differences: Sequence[PositionDifference] = (),
        problem: str | None = None,
        *,
        is_new: bool = True,
    ) -> PositionCheck:
        """Remember the result of a check, and save what it found if that is new."""
        check = PositionCheck(
            at=datetime.now(UTC), occasion=occasion, result=result, differences=list(differences), problem=problem
        )
        self.last_check = check
        if not differences or not is_new:
            return check
        self.last_with_differences = check
        for found in differences:
            with contextlib.suppress(sqlite3.Error):  # logged, and the trade itself is saved
                self._state.write_risk_event(
                    strategy_name=", ".join(found.shares) or ORPHAN_STRATEGY_NAME,
                    symbol=found.symbol,
                    event_type="position_difference",
                    reason=in_words(found, taken_over=result == "taken over"),
                    severity="CRITICAL",
                )
        try:
            self._state.write_incident(event_type="position_difference", details=check.model_dump(mode="json"))
        except (sqlite3.Error, OSError):
            logger.warning("Could not write the incident of a position difference", exc_info=True, extra=_DOMAIN)
        return check

    async def tell(self, check: PositionCheck) -> None:
        """Send one alert for each difference of a check."""
        for found in check.differences:
            message = in_words(found, taken_over=check.result == "taken over")
            if check.problem:
                message += f" {check.problem}."
            logger.critical(message, extra=_DOMAIN)
            await self.alert(message)

    async def alert(self, message: str) -> None:
        """Send an alert, if a notifier is there."""
        if self._notifier is None:
            return
        try:
            await self._notifier.send_alert("CRITICAL", "position_difference", message)
        except (OSError, RuntimeError, TimeoutError):
            logger.warning("Notification delivery failed: %s", message, exc_info=True, extra=_DOMAIN)


def in_words(found: PositionDifference, *, taken_over: bool) -> str:
    """A difference for the operator."""
    text = f"The position in {found.symbol} differs: Atlas had {found.atlas}, IBKR has {found.broker}."
    if taken_over:
        changes = ", ".join(
            f"{'no strategy' if name == ORPHAN_STRATEGY_NAME else name} {'+' if share[0] != '-' else ''}{share}"
            for name, share in found.shares.items()
        )
        text += f" Atlas took over the figure of IBKR ({changes})."
    if found.paused:
        text += f" Paused: {', '.join(found.paused)}. Resume after you have found the cause."
    if taken_over and not found.price_known:
        text += (
            f" IBKR did not report the price, so Atlas counts with {found.price} for now. "
            "Enter the one from the IBKR statement with: python live.py price"
        )
    return text


def _of_executions(delta: Decimal, reports: list[ExecDetailsEvent]) -> _Price | None:
    """The average price of the newest executions that add up to *delta*, if any do."""
    from src.execution.orders.execution import _parse_execution_time

    now = datetime.now(UTC)
    by_time = sorted(
        ((_parse_execution_time(report.time) or now, report) for report in reports), key=lambda item: item[0]
    )
    quantity = amount = _ZERO
    newest: datetime | None = None
    for when, report in reversed(by_time):
        try:
            shares, price = abs(to_execution_decimal(report.shares)), to_execution_decimal(report.price)
        except PrecisionError:
            return None
        signed = shares if report.side.upper() in {"BOT", "BUY"} else -shares
        if signed * delta <= _ZERO:
            return None
        quantity, amount, newest = quantity + signed, amount + shares * price, newest or when
        if quantity == delta:
            return _Price(amount / abs(delta), newest, known=True)
    return None
