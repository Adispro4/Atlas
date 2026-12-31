"""What was wanted and what became of it, in plain words.

The codes are those of the risk gate, of ``PositionChanger`` and of the order
states of ``order_audit``. A code that is not in a table is shown with spaces,
so that a new one is readable without a change here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from src.core.const import WORKING_ORDER_STATUSES
from src.dashboard.formatting import money
from src.dashboard.signals import day_of


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from src.core.markets import Market
    from src.dashboard.signals import Entry, Order


__all__: list[str] = ["OUTCOMES", "Described", "describe", "kind_words", "order_state", "reason_words", "shares"]

OUTCOMES: dict[str, str] = {
    "filled": "Filled",
    "partly": "Partly filled",
    "waiting": "Waiting",
    "refused": "Refused",
    "unfilled": "Cancelled or expired",
    "notrun": "Not run or not sent",
    "nochange": "No change",
}
"""What the filter offers, by the value in the address."""

_REASONS: dict[str, str] = {
    # The risk gate.
    "kill_switch_active": "the kill switch is on",
    "daily_halt_active": "the daily loss limit was reached, so nothing new is opened today",
    "exchange_rate_too_old": "the exchange rate is too old to check the limits",
    "price_steps_unknown": "IBKR did not say in which steps this symbol is priced",
    "outside_rth": "the market is closed",
    "no_fly_zone": "no new orders in the last 5 minutes before the close",
    "signal_stale": "the signal was too old",
    "truncated_to_zero": "the size limit leaves less than one share",
    "other_fund_of_the_group": "the account already holds another fund of the same kind",
    "concentration_limit": "it would be more of one symbol than the limit allows",
    "equity_unknown": "the value of the account is not known",
    "currency_exposure_limit": "it would be more in one foreign currency than the limit allows",
    "insufficient_capital": "not enough free capital",
    "price_cap_exceeded": "the price is too far from the last price",
    "missing_brackets": "it has no stop loss and target",
    # Changing a position.
    "too_close_to_the_open": "it came too close to the open",
    "position_change_in_progress": "another change of this position was still under way",
    "symbol_locked_during_external_close_adjustment": "the position was being corrected after a change outside Atlas",
    "half_size_is_less_than_one_share": "half size is less than one share",
    "less_than_one_share": "it is less than one share",
    "would_increase_position": "it would have made the position larger, and only closing was allowed",
    "entry_cancel_not_confirmed": "IBKR did not confirm that the older entry is cancelled",
    "cancel_not_confirmed": "IBKR did not confirm that the older orders are cancelled",
    "exit_not_sent": "the order to close could not be sent",
    "invalid_bracket_prices": "the stop loss or target is on the wrong side of the price",
    "simulated_fill_price_invalid": "the dry run found no valid price",
    "shutdown_in_progress": "Atlas was stopping",
    # Notes on orders.
    "cancelled_during_downtime": "it was cancelled while Atlas was not running",
    "graceful_pause": "cancelled because trading was paused",
}
_USED_BY = ", already used by "
_CODE = re.compile(r"^[a-z0-9]+(_[a-z0-9]+)+$")

_CAUSES: dict[str, str] = {
    "operator": "The operator",
    "kill_switch": "The kill switch",
    "stop_loss": "Stop loss",
    "take_profit": "Target",
    "reversal": "The strategy, turning the position around",
    "signal": "The strategy",
    "target_weight": "The strategy, rebalancing",
    "outside": "A change outside Atlas",
}
_KINDS: dict[str, str] = {
    "LMT": "limit",
    "STP": "stop",
    "STP LMT": "stop limit",
    "MKT": "market",
    "MTL": "market to limit",
    "MKT PRT": "market",
}
_UNSENT: dict[str, str] = {
    "submit_failed": "IBKR could not be reached",
    "audit_write_failed": "the order could not be written down first, so it was not sent",
    "aborted_kill_switch": "the kill switch went on just before",
}
_ORDER_UNSENT: dict[str, str] = {
    "SUBMIT_FAILED": "Not sent: IBKR could not be reached",
    "ABORTED_KILL_SWITCH": "Not sent: the kill switch went on just before",
    "BURNED": "Never sent: Atlas ended before it could send it",
    "DRY_RUN_CANCELLED": "Not sent: a dry run sends no orders",
}


@dataclass(frozen=True)
class Described:
    """A row in words."""

    wanted: str
    result: str
    why: str | None
    cause: str | None
    """Who caused an order that no signal of the strategy led to."""
    outcomes: frozenset[str]
    """Keys of ``OUTCOMES``."""


def shares(quantity: float) -> str:
    """A number of shares without needless zeros."""
    return f"{quantity:,.4f}".rstrip("0").rstrip(".")


def reason_words(reason: str) -> str:
    """A code in words. Text that already is words stays as it is."""
    code, used, names = reason.partition(_USED_BY)
    words = _REASONS.get(code, code.replace("_", " ") if _CODE.match(code) else code)
    return f"{words}{used}{names}"


def cause_words(exit_reason: str | None) -> str:
    """Who or what caused an order."""
    if exit_reason is None:
        return "Not recorded"
    return _CAUSES.get(exit_reason, f"Closing rule: {exit_reason}")


def kind_words(order: Order) -> str:
    """The type of an order, such as ``limit`` or ``stop``."""
    return _KINDS.get(order.kind, order.kind.lower())


def _note(order: Order) -> str | None:
    """The text on an order, without IBKR's empty "Order Canceled - reason:"."""
    text = order.text
    if text is None or (text.startswith("Order Canceled") and text.rstrip().endswith("reason:")):
        return None
    return reason_words(text)


def _filled_words(order: Order, currency: str) -> str:
    """At what price it filled: the average of its fills, else what IBKR reported for the order."""
    quantity = sum(fill.quantity for fill in order.fills)
    value = order.average_price
    if quantity > 0:
        value = sum(fill.quantity * fill.price for fill in order.fills) / quantity
        currency = order.fills[0].currency
    if value is None:
        return ""
    estimated = " (price estimated)" if any(fill.price_unknown for fill in order.fills) else ""
    return f" at {money(value, currency)}{estimated}"


def order_state(order: Order, currency: str, market: Market, now: datetime) -> tuple[str, str]:
    """What became of one order, and its key in ``OUTCOMES``."""
    status, filled = order.status, order.filled
    if status in ("FILLED", "DRY_RUN_FILLED"):
        invented = " (dry run, not real)" if status == "DRY_RUN_FILLED" else ""
        return f"Filled {shares(filled or order.quantity)}{_filled_words(order, currency)}{invented}", "filled"
    if filled > 0:
        rest = "waits" if status in WORKING_ORDER_STATUSES else "will not fill"
        part = f"Partly filled, {shares(filled)} of {shares(order.quantity)}{_filled_words(order, currency)}"
        return f"{part}. The rest {rest}", "partly"
    if status == "SUBMITTED":
        return _sent_words(order, market, now), "waiting"
    return _unfilled_state(order)


def _sent_words(order: Order, market: Market, now: datetime) -> str:
    if order.waits_for_level:
        return "Waits for its price level"
    opening = market.at(order.created.astimezone(market.zone).date(), market.opens)
    waits = order.created < opening and now < opening and not order.protects
    return "Waits for the open" if waits else "Sent to IBKR, not filled"


def _unfilled_state(order: Order) -> tuple[str, str]:
    """An order with nothing filled that is not plainly working."""
    status, note = order.status, _note(order)
    states = {
        "REJECTED": (f"Refused by IBKR: {note or 'no reason given'}", "refused"),
        "CANCELLED": ("Cancelled, nothing filled" + (f": {note}" if note else ""), "unfilled"),
        "CANCELLED_EXPIRED": ("Expired unfilled", "unfilled"),
        "PENDING_CANCEL": ("Being cancelled, nothing filled", "waiting"),
        "PENDING_SUBMIT": ("Written down, not yet confirmed as sent", "waiting"),
        **{name: (words, "notrun") for name, words in _ORDER_UNSENT.items()},
    }
    return states.get(status, (f"State {status.replace('_', ' ').lower()}", "waiting"))


def describe(entry: Entry, currency: str, market: Market, now: datetime) -> Described:
    """The words of one row. *currency* is that of the price of the symbol."""
    state = partial(order_state, currency=currency, market=market, now=now)
    mains = [order for order in entry.orders if not order.protects]
    protections = [order for order in entry.orders if order.protects]
    if entry.later_fill:
        order = entry.orders[0]
        result, outcome = state(order)
        wanted = f"{order.action.capitalize()} {shares(order.quantity)} {order.symbol}"
        return Described(wanted, result, None, cause_words(order.exit_reason), frozenset({outcome}))
    if entry.signal is None and not mains:
        return _protection_alone(entry, state)
    if mains:
        return _with_orders(entry, mains, protections, state)
    return _without_order(entry, now)


def _protection_alone(entry: Entry, state: Callable[[Order], tuple[str, str]]) -> Described:
    """A stop and target that were placed again, without the entry that they belong to."""
    results, outcomes = [], set()
    for order in entry.orders:
        result, outcome = state(order)
        results.append(f"{cause_words(order.exit_reason)}: {result}")
        outcomes.add(outcome)
    size = shares(max(order.quantity for order in entry.orders))
    return Described(
        f"Stop loss and target for {size} {entry.symbol}",
        ". ".join(results),
        None,
        "Atlas, to protect the position",
        frozenset(outcomes),
    )


def _with_orders(
    entry: Entry, mains: list[Order], protections: list[Order], state: Callable[[Order], tuple[str, str]]
) -> Described:
    signal = entry.signal
    # An exit that was cancelled and sent again says nothing that the newer order does not.
    shown = [
        order
        for number, order in enumerate(mains)
        if not (order.status == "CANCELLED" and not order.filled)
        or not any(later.action == order.action for later in mains[number + 1 :])
    ]
    closes = signal is not None and signal.target_quantity == 0
    verb = "Close" if closes else shown[0].action.capitalize()
    wanted = f"{verb} {shares(shown[0].quantity)} {shown[0].symbol}"
    wanted += "".join(f", then {o.action.lower()} {shares(o.quantity)}" for o in shown[1:])
    results, outcomes = [], set()
    for order in shown:
        result, outcome = state(order)
        outcomes.add(outcome)
        prefix = f"{order.action.capitalize()}: " if len(shown) > 1 else ""
        results.append(f"{prefix}{result}")
    for order in protections:
        if order.filled > 0:
            done = state(order)[0]
            results.append(f"Later its {cause_words(order.exit_reason).lower()}: {done[0].lower()}{done[1:]}")
    if signal is None:
        cause = cause_words(mains[0].exit_reason)
        return Described(wanted, ". ".join(results), None, cause, frozenset(outcomes))
    why = reason_words(signal.reason) if signal.reason else None
    # A refusal of IBKR is in the result already, and the signal repeats what the order says.
    if why is not None and any(why in result for result in results):
        why = None
    return Described(wanted, ". ".join(results), why, None, frozenset(outcomes))


def _wanted(entry: Entry) -> str:
    """What a signal wanted, when no order says it."""
    signal = entry.signal
    assert signal is not None
    symbol = signal.symbol
    if signal.outcome in ("no_signal", "no_action"):
        return f"No change in {symbol}" if symbol else "No change"
    target = signal.target_quantity
    if symbol is None or target is None:
        return f"Nothing decided for {symbol}" if symbol else "Nothing decided"
    if target == 0:
        return f"Close {symbol}"
    return f"{'Own' if target > 0 else 'Be short'} {shares(abs(target))} {symbol}"


def _without_order(entry: Entry, now: datetime) -> Described:
    signal = entry.signal
    assert signal is not None
    outcome, reason = signal.outcome, signal.reason
    words = reason_words(reason) if reason else None
    with_reason = f": {words}" if words else ""
    decided = signal.target_quantity is not None and signal.symbol is not None
    why = None
    if outcome in ("no_signal", "no_action"):
        result, key, why = "No change", "nochange", words
    elif outcome == "no_delta":
        result, key = "Nothing to change: the position is as wanted", "nochange"
    elif outcome in ("rejected", "validation_error"):
        result, key = f"Refused{with_reason}", "refused"
    elif outcome == "waiting":
        over = day_of(now) != day_of(entry.at)
        rest = ". Nothing more is recorded" if over else ""
        verb = "Waited" if over else "Waits"
        result, key = f"{verb} for the money from the sells{rest}", "waiting"
    elif outcome == "queued":
        result, key = "Handed to the ranking. No order is recorded", "waiting"
    elif outcome == "submitted":
        result, key, why = "Sent, but the order is not in the records", "waiting", words
    elif outcome == "failed" and not decided:
        result, key = f"Not run: the strategy failed{with_reason}", "notrun"
    elif outcome in ("skipped", "failed", "missed", *_UNSENT):
        word = "Not sent" if decided else "Not run"
        said = f": {words}" if words else f": {_UNSENT[outcome]}" if outcome in _UNSENT else ""
        result, key = f"{word}{said}", "notrun"
    else:
        result, key = f"{outcome.replace('_', ' ').capitalize()}{with_reason}", "notrun"
    return Described(_wanted(entry), result, why, None, frozenset({key}))
