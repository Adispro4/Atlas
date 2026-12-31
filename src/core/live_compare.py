"""Compares what a release did in an account with a replay of the same days (R50).

Pure: it gets rows and returns findings. ``compare_rows.py`` reads them. All
days and symbols are those of the rows, so this module knows no time zone.

The rules are the table in the dashboard spec, "Design of the comparison with
the backtest".
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import date


__all__: list[str] = [
    "OUTSIDE_REASONS",
    "Comparison",
    "FillRow",
    "Finding",
    "Kind",
    "OrderRow",
    "Records",
    "SignalRow",
    "Trade",
    "TradeResult",
    "compare",
]

OUTSIDE_REASONS = frozenset({"operator", "kill_switch", "outside"})
"""Exit reasons of closings that the strategy did not decide."""

_SHARED_LIMITS = frozenset(
    {
        "concentration_limit",
        "currency_exposure_limit",
        "other_fund_of_the_group",
        "daily_halt_active",
        "kill_switch_active",
        "kill switch",
        "the strategy is paused",
    }
)
"""Reasons of a refusal by a limit that several strategies share, which a replay of one cannot see."""
_USED_BY = ", already used by "
_NO_CHANGE = frozenset({"no_signal", "no_delta", "no_action"})
_NOT_ANSWERED = frozenset({"missed", "failed", "skipped"})
_NOT_RUN_LIVE = "not run live: "
_NO_RECORD = "Atlas has no record of a run"
_BETTER_BY = Decimal("0.01")
_ZERO = Decimal(0)


@dataclass(frozen=True)
class SignalRow:
    """What a strategy wanted for one symbol on one morning, and what became of it."""

    day: date
    symbol: str | None
    """``None`` for a row about the whole list of a strategy."""
    wanted: Decimal | None
    """Signed position. ``None`` means no change."""
    outcome: str
    reason: str | None = None


@dataclass(frozen=True)
class OrderRow:
    """An order that opens or closes. Stops and targets are not among them."""

    day: date
    symbol: str
    action: str
    quantity: Decimal


@dataclass(frozen=True)
class FillRow:
    """Shares that were bought or sold."""

    day: date
    symbol: str
    side: str
    """``BUY`` or ``SELL``."""
    quantity: Decimal
    price: Decimal
    reason: str | None = None
    """Why the position got smaller, for a fill that did that."""


@dataclass(frozen=True)
class Records:
    """One of the two sides. Signals are in the order in which they were recorded."""

    signals: Sequence[SignalRow] = ()
    orders: Sequence[OrderRow] = ()
    fills: Sequence[FillRow] = ()


class Kind(StrEnum):
    SIGNAL = "signal"
    REFUSAL = "refusal"
    ORDER = "order"
    FILL = "fill"
    CLOSING = "closing"


@dataclass(frozen=True)
class Finding:
    """One thing that was not the same."""

    day: date
    symbol: str
    kind: Kind
    title: str
    """Such as "another signal"."""
    text: str
    """What Atlas did and what the backtest did, in sentences."""
    explained: bool = False
    cause: str | None = None
    """The stored reason, as a code or in words."""
    follows: date | None = None
    """The day of the finding that this one follows from, because the positions were still apart."""


class TradeResult(StrEnum):
    MATCHED = "matched"
    DIFFERENT = "different"
    LEFT_OUT = "left_out"
    """A reason is known, or the position was there before the first day."""


@dataclass(frozen=True)
class Trade:
    """A complete trade of a symbol, or a rebalance of a list on one day (``symbol`` empty)."""

    symbol: str
    first: date
    last: date
    result: TradeResult


@dataclass(frozen=True)
class Comparison:
    first_day: date
    last_day: date
    findings: Sequence[Finding]
    trades: Sequence[Trade]
    """Complete ones. A trade that is still open is not among them."""
    rebalances: Sequence[Trade]
    compared: int
    """Days of a symbol that had something to compare."""
    same: int

    @property
    def differences(self) -> list[Finding]:
        """What has no known reason and follows from nothing earlier."""
        return [found for found in self.findings if not found.explained and found.follows is None]


@dataclass
class _Side:
    """The rows of one side, by day and symbol."""

    signal: dict[tuple[date, str], SignalRow] = field(default_factory=dict)
    """The last row that is an answer."""
    unanswered: dict[tuple[date, str | None], str] = field(default_factory=dict)
    """The reason of a row that is not."""
    orders: dict[tuple[date, str], list[tuple[str, Decimal]]] = field(default_factory=lambda: defaultdict(list))
    fills: dict[tuple[date, str], list[FillRow]] = field(default_factory=lambda: defaultdict(list))


def compare(
    live: Records,
    backtest: Records,
    *,
    first_day: date,
    last_day: date,
    held: Mapping[str, Decimal],
    slippage: Decimal,
) -> Comparison:
    """Compare *live* with *backtest* over the days from *first_day* to *last_day*.

    *held* is the signed position of each symbol before the first day, which
    both began with. *slippage* is the setting of the backtest as a part of a
    price, such as ``0.0002``.
    """
    sides = _index(live, first_day, last_day), _index(backtest, first_day, last_day)
    keys = sorted({key for side in sides for key in (*side.signal, *side.orders, *side.fills)})
    findings: dict[tuple[date, str], list[Finding]] = {}
    for key in keys:
        if found := _findings(key, *sides, slippage):
            findings[key] = found

    trades: list[Trade] = []
    for symbol in sorted({symbol for _, symbol in keys}):
        days = sorted(day for day, other in keys if other == symbol)
        trades += _follow(symbol, days, sides, findings, held.get(symbol, _ZERO))

    every = [found for key in sorted(findings) for found in findings[key]]
    rebalances = []
    for day in sorted({day for side in sides for day, _ in side.orders}):
        of_day = [found for found in every if found.day == day]
        rebalances.append(Trade("", day, day, _result(of_day)))
    return Comparison(
        first_day=first_day,
        last_day=last_day,
        findings=tuple(every),
        trades=tuple(sorted(trades, key=lambda trade: (trade.last, trade.symbol))),
        rebalances=tuple(rebalances),
        compared=len(keys),
        same=len(keys) - len(findings),
    )


def _index(records: Records, first_day: date, last_day: date) -> _Side:
    side = _Side()
    for row in records.signals:
        if not first_day <= row.day <= last_day:
            continue
        ran = row.wanted is not None or row.outcome not in _NOT_ANSWERED
        if ran and row.symbol is not None:
            side.signal[row.day, row.symbol] = row
        elif not ran:
            side.unanswered[row.day, row.symbol] = row.reason or row.outcome
    for order in records.orders:
        if first_day <= order.day <= last_day:
            side.orders[order.day, order.symbol].append((order.action, order.quantity))
    for fill in records.fills:
        if first_day <= fill.day <= last_day:
            side.fills[fill.day, fill.symbol].append(fill)
    return side


# ── One day of one symbol ────────────────────────────────────────────────


def _findings(key: tuple[date, str], live: _Side, backtest: _Side, slippage: Decimal) -> list[Finding]:
    found: list[Finding] = []
    signal = _signal_finding(key, live, backtest)
    orders_known = fills_known = signal is not None
    if signal is not None:
        found.append(signal)
        # After a morning without a run, stops and targets still fill, and are compared. Where the
        # backtest sent an order that morning, its fills come from the run that Atlas did not have.
        fills_known = signal.title != "not run by Atlas" or bool(backtest.orders.get(key))
    if not orders_known and sorted(live.orders.get(key, [])) != sorted(backtest.orders.get(key, [])):
        found.append(
            _finding(
                key,
                Kind.ORDER,
                "another size",
                f"Atlas {_orders_words(live.orders.get(key, []))}. "
                f"The backtest {_orders_words(backtest.orders.get(key, []))}.",
            )
        )
        fills_known = True
    if not fills_known:
        found += _fill_findings(key, live, backtest, slippage)
    closed_outside = sorted({fill.reason for fill in live.fills.get(key, []) if fill.reason in OUTSIDE_REASONS})
    for reason in closed_outside:
        found.append(
            _finding(
                key,
                Kind.CLOSING,
                "closed outside the strategy",
                "Atlas has a closing that the strategy did not decide.",
                explained=True,
                cause=reason,
            )
        )
    if not found:
        ours, theirs = _reasons(live, key), _reasons(backtest, key)
        if ours != theirs:
            found.append(
                _finding(
                    key,
                    Kind.CLOSING,
                    "another closing",
                    f"Atlas {_closing_words(ours)}. The backtest {_closing_words(theirs)}.",
                )
            )
    return found


def _signal_finding(key: tuple[date, str], live: _Side, backtest: _Side) -> Finding | None:
    """A different wish or refusal. It explains what follows from it on the same day."""
    day, _symbol = key
    ours, theirs = live.signal.get(key), backtest.signal.get(key)
    if ours is None:
        if theirs is None or theirs.wanted is None:
            return None
        reason = live.unanswered.get(key) or live.unanswered.get((day, None))
        if reason is None:
            noted = theirs.reason or ""
            reason = noted.removeprefix(_NOT_RUN_LIVE) if noted.startswith(_NOT_RUN_LIVE) else _NO_RECORD
        return _finding(
            key,
            Kind.SIGNAL,
            "not run by Atlas",
            f"Atlas did not run it. The backtest wanted {_wanted_words(theirs.wanted)}.",
            explained=True,
            cause=reason,
        )
    wanted = None if theirs is None else theirs.wanted
    if ours.wanted != wanted:
        cause = None if theirs is not None else backtest.unanswered.get((day, None))
        return _finding(
            key,
            Kind.SIGNAL,
            "another signal",
            f"Atlas wanted {_wanted_words(ours.wanted)}. The backtest wanted {_wanted_words(wanted)}.",
            cause=cause,
        )
    return None if theirs is None else _refusal_finding(key, ours, theirs)


def _refusal_finding(key: tuple[date, str], ours: SignalRow, theirs: SignalRow) -> Finding | None:
    """One side sent an order for the same wish, and the other did not."""
    refused, other = _refused(ours), _refused(theirs)
    if refused and theirs.outcome == "submitted":
        return _finding(
            key,
            Kind.REFUSAL,
            "refused only by Atlas",
            "Atlas sent no order. The backtest sent one.",
            explained=(ours.reason or "").split(_USED_BY)[0] in _SHARED_LIMITS or ours.outcome == "aborted_kill_switch",
            cause=ours.reason or ours.outcome,
        )
    if other and ours.outcome == "submitted":
        return _finding(
            key,
            Kind.REFUSAL,
            "refused only by the backtest",
            "Atlas sent an order. The backtest sent none.",
            cause=theirs.reason or theirs.outcome,
        )
    return None


def _refused(row: SignalRow) -> bool:
    """Whether a wanted change led to no order."""
    return row.outcome not in _NO_CHANGE and row.outcome not in ("submitted", "queued")


def _fill_findings(key: tuple[date, str], live: _Side, backtest: _Side, slippage: Decimal) -> list[Finding]:
    found = []
    for side, verb in (("BUY", "bought"), ("SELL", "sold")):
        ours, theirs = _average(live, key, side), _average(backtest, key, side)
        if ours is None and theirs is None:
            continue
        if ours is None:
            assert theirs is not None
            text = f"Atlas {verb} nothing. The backtest {verb} {_number(theirs[0])} at {_price(theirs[1])}."
            found.append(_finding(key, Kind.FILL, "filled only in the backtest", text))
        elif theirs is None:
            text = f"Atlas {verb} {_number(ours[0])} at {_price(ours[1])}. The backtest {verb} nothing."
            found.append(_finding(key, Kind.FILL, "filled only by Atlas", text))
        elif ours[0] != theirs[0]:
            text = f"Atlas {verb} {_number(ours[0])} shares. The backtest {verb} {_number(theirs[0])}."
            found.append(_finding(key, Kind.FILL, "another size", text))
        else:
            worse = (ours[1] - theirs[1]) / theirs[1]
            if side == "SELL":
                worse = -worse
            if not -_BETTER_BY <= worse <= slippage:
                text = (
                    f"Atlas {verb} at {_price(ours[1])}. The backtest {verb} at {_price(theirs[1])}. "
                    f"The price of Atlas is {abs(worse) * 100:.2f}% {'worse' if worse > 0 else 'better'}."
                )
                found.append(_finding(key, Kind.FILL, "another price", text))
    return found


def _average(side: _Side, key: tuple[date, str], action: str) -> tuple[Decimal, Decimal] | None:
    """Shares and average price of the fills that the strategy decided: several fills of one order are one."""
    fills = [fill for fill in side.fills.get(key, []) if fill.side == action and fill.reason not in OUTSIDE_REASONS]
    shares = sum((fill.quantity for fill in fills), _ZERO)
    if not shares:
        return None
    return shares, sum((fill.quantity * fill.price for fill in fills), _ZERO) / shares


def _reasons(side: _Side, key: tuple[date, str]) -> list[str]:
    fills = side.fills.get(key, [])
    return sorted({fill.reason for fill in fills if fill.reason is not None and fill.reason not in OUTSIDE_REASONS})


def _finding(
    key: tuple[date, str],
    kind: Kind,
    title: str,
    text: str,
    *,
    explained: bool = False,
    cause: str | None = None,
) -> Finding:
    return Finding(key[0], key[1], kind, title, text, explained, cause)


def _number(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _price(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.0001')).normalize():f}"


def _wanted_words(wanted: Decimal | None) -> str:
    if wanted is None:
        return "no change"
    if not wanted:
        return "no position"
    side = "to be short" if wanted < 0 else "to hold"
    return f"{side} {_number(abs(wanted))} shares"


def _orders_words(orders: Sequence[tuple[str, Decimal]]) -> str:
    if not orders:
        return "sent no order"
    words = " and ".join(f"{action.lower()} {_number(quantity)}" for action, quantity in sorted(orders))
    return f"sent an order to {words}"


def _closing_words(reasons: Sequence[str]) -> str:
    if not reasons:
        return "did not close"
    return f"closed because of {' and '.join(reason.replace('_', ' ') for reason in reasons)}"


# ── Over the days of a symbol ────────────────────────────────────────────


@dataclass
class _Span:
    """A trade that is under way."""

    first: date
    taken_over: bool
    filled: bool = False
    findings: list[Finding] = field(default_factory=list)


def _follow(
    symbol: str,
    days: Sequence[date],
    sides: tuple[_Side, _Side],
    findings: dict[tuple[date, str], list[Finding]],
    held: Decimal,
) -> list[Trade]:
    """Mark the findings that follow from an earlier one, and return the complete trades."""
    ours = theirs = held
    root: Finding | None = None
    span: _Span | None = None
    trades: list[Trade] = []
    for day in days:
        key = (day, symbol)
        found = findings.get(key, [])
        if root is not None:
            found = [replace(item, follows=root.day, explained=root.explained or item.explained) for item in found]
            findings[key] = found
        elif found:
            root = next((item for item in found if not item.explained), found[0])

        before = ours, theirs
        ours += _moved(sides[0], key)
        theirs += _moved(sides[1], key)
        traded = any(side.fills.get(key) for side in sides)
        if span is None and (any(before) or traded):
            span = _Span(day, taken_over=any(before))
        if span is not None:
            span.filled = span.filled or traded
            span.findings += found
            turned = before[0] * ours < 0 or before[1] * theirs < 0
            if turned or not (ours or theirs):
                if span.filled:
                    result = TradeResult.LEFT_OUT if span.taken_over else _result(span.findings)
                    trades.append(Trade(symbol, span.first, day, result))
                # A reversal ends one trade and begins the next on the same day.
                span = _Span(day, taken_over=False, filled=True, findings=list(found)) if turned else None
        if ours == theirs:
            root = None
    return trades


def _moved(side: _Side, key: tuple[date, str]) -> Decimal:
    return sum((fill.quantity if fill.side == "BUY" else -fill.quantity for fill in side.fills.get(key, [])), _ZERO)


def _result(findings: Sequence[Finding]) -> TradeResult:
    if any(not found.explained for found in findings):
        return TradeResult.DIFFERENT
    return TradeResult.LEFT_OUT if findings else TradeResult.MATCHED
