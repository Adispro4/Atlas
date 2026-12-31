"""The checks of the incident reports: what should have happened, and what did (R52 to R54).

Pure: each function gets rows and returns findings. ``src/dashboard/incidents.py``
collects the rows. Every reason comes from a stored fact. Where none explains a
finding, it says ``NO_CAUSE``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from src.core.const import PAUSED_BY_OPERATOR


if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence
    from datetime import date, datetime
    from zoneinfo import ZoneInfo


__all__: list[str] = [
    "NO_CAUSE",
    "Check",
    "DayBar",
    "Due",
    "Finding",
    "LogRow",
    "OrderFact",
    "PositionFact",
    "ProtectionFact",
    "Report",
    "RiskEvent",
    "Run",
    "RunEnd",
    "SignalFact",
    "StateFact",
    "backtest_findings",
    "books_findings",
    "key_of",
    "log_findings",
    "log_text",
    "order_findings",
    "process_findings",
    "protection_findings",
    "records_findings",
    "run_findings",
    "runs_from_log",
    "signal_findings",
    "start_findings",
]

NO_CAUSE = "no cause found"

STARTING_MESSAGE = "Starting live system"
STOPPED_MESSAGE = "Live system stopped"
FAILED_MESSAGE = "Live system ended after a failure"
ENDS_MESSAGE = "The trading process ends"
RUN_MARKERS: tuple[str, ...] = (STARTING_MESSAGE, STOPPED_MESSAGE, FAILED_MESSAGE, ENDS_MESSAGE)
"""What ``live.py`` writes at its start and at its end."""

_SERIOUS_LEVELS = frozenset({"ERROR", "CRITICAL"})
_WARNING_LEVELS = frozenset({"WARNING", "ERROR", "CRITICAL"})
_CONNECTION_LINES = (
    "Unexpected connectionClosed",
    "Heartbeat: connection dead",
    "Reconnection budget exhausted",
    "Reconnect attempt",
    "no connection to TWS",
)
_HARMLESS = (
    "Gate 5 TRUNCATED",  # a size limit made an order smaller, which is its purpose
    "Auto-creating FLAT position",  # the first fill that a strategy has in a symbol
)
"""Warnings that are part of a normal day."""
# IBKR confirms every cancel as error 202. With a reason it is worth reading.
_CANCEL_CONFIRMED = re.compile(r"IBKR error 202 \(cancelled by broker\):.*reason:\s*-?\s*")
_CRASH_LINE = "Previous session crashed"
_DIFFERED = "its position differed from IBKR"
_BY_OPERATOR = frozenset({PAUSED_BY_OPERATOR, "graceful_pause"})
"""Reasons of a pause that the operator wanted, so nothing went wrong."""
_HALTS: dict[str, tuple[str, str]] = {
    "daily_circuit_breaker_activation": ("daily-loss", "The daily loss limit was reached"),
    "daily_loss_limit": ("daily-loss", "The daily loss limit was reached"),
    "kill_switch_activation": ("kill-switch", "The kill switch halted the account"),
    "kill_switch": ("kill-switch", "The kill switch halted the account"),
}
_HALT_WORDS = {"daily-loss": "daily loss", "kill-switch": "kill switch"}
_SENT = "submitted"
_NOT_A_REFUSAL = frozenset({"submitted", "queued", "waiting", "missed", "failed"})
_NOT_ASKED = frozenset({"missed", "failed", "skipped"})
_NO_CHANGE = frozenset({"no_signal", "no_delta", "no_action"})
_UNSENT_STATES = frozenset({"SUBMIT_FAILED", "ABORTED_KILL_SWITCH", "BURNED"})
_GONE_STATES = frozenset({"REJECTED", "CANCELLED", "CANCELLED_EXPIRED"}) | _UNSENT_STATES
_DRY_RUN = ("DRY_RUN_FILLED", "DRY_RUN_CANCELLED")
_MOST_EVIDENCE = 20
_MOST_LOG_FINDINGS = 30
_MESSAGE_CHARS = 300
_ZERO = Decimal(0)


class Check(StrEnum):
    RUN = "run"
    START = "start"
    SIGNAL_TO_ORDER = "signal_to_order"
    ORDER_TO_FILL = "order_to_fill"
    PROTECTION = "protection"
    BOOKS = "books"
    BACKTEST = "backtest"
    PROCESS = "process"
    LOG = "log"
    RECORDS = "records"


# ── Rows ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LogRow:
    at: datetime
    level: str
    message: str


@dataclass(frozen=True)
class Finding:
    """One thing that was not as expected."""

    check: Check
    kind: str
    """Tells two findings of one check, strategy and symbol apart. It does not change between two looks."""
    strategy: str
    symbol: str
    serious: bool
    expected: str
    happened: str
    why: str
    action: str
    evidence: tuple[str, ...] = ()
    at: datetime | None = None
    """When it happened, for the lines of the log around it."""


def key_of(found: Finding, day: date) -> str:
    """The same for the same finding on a later look at *day*."""
    return "|".join((found.check.value, day.isoformat(), found.strategy, found.symbol, found.kind))


@dataclass(frozen=True)
class Run:
    """One run of ``live.py``, as its log tells it."""

    started: datetime
    ended: datetime | None
    """``None`` while it runs, or if it never said when."""
    end: RunEnd
    found_at: datetime | None = None
    """For a run that vanished: when the next run began."""


class RunEnd(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"
    ERROR = "error"
    VANISHED = "vanished"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Due:
    """A strategy that was to run on the day."""

    name: str
    city: str
    run_at: datetime
    deadline: datetime


@dataclass(frozen=True)
class SignalFact:
    """A row of ``strategy_signals`` of the day."""

    at: datetime
    strategy: str
    symbol: str | None
    signal: int | None
    target: float | None
    outcome: str
    reason: str | None
    """In words."""
    has_order: bool = False
    entry_block: str | None = None

    @property
    def answered(self) -> bool:
        return self.signal is not None or self.target is not None or self.outcome not in _NOT_ASKED

    @property
    def wants_change(self) -> bool:
        return self.outcome not in _NO_CHANGE and (self.target is not None or bool(self.signal))


@dataclass(frozen=True)
class StateFact:
    """The state of a strategy at the end of the day."""

    state: str
    reason: str | None
    since: datetime


@dataclass(frozen=True)
class OrderFact:
    """An order that opens or closes a position. Stops and targets are not among them."""

    at: datetime
    order_id: int
    strategy: str
    symbol: str
    action: str
    quantity: float
    filled: float
    status: str
    limit_price: float | None
    text: str | None = None
    """What IBKR or Atlas noted about it."""
    error_code: int | None = None
    entry_stop: float | None = None
    """The price that it waits for, if it is an entry that does."""


@dataclass(frozen=True)
class DayBar:
    open: float
    low: float
    high: float


@dataclass(frozen=True)
class RiskEvent:
    number: int
    at: datetime
    strategy: str
    symbol: str
    event_type: str
    reason: str


@dataclass(frozen=True)
class PositionFact:
    strategy: str
    symbol: str
    quantity: float
    """Negative for a short position."""


@dataclass(frozen=True)
class ProtectionFact:
    """A working order of a strategy in a symbol."""

    strategy: str
    symbol: str
    action: str
    order_type: str
    remaining: float
    protects: bool


# ── Words ────────────────────────────────────────────────────────────────


def _clock(moment: datetime, zone: ZoneInfo) -> str:
    return f"{moment.astimezone(zone):%H:%M}"


def _moment_words(moment: datetime, zone: ZoneInfo) -> str:
    there = moment.astimezone(zone)
    return f"{there:%H:%M} on {there.day} {there:%B}"


def _number(value: float) -> str:
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def log_text(row: LogRow, zone: ZoneInfo) -> str:
    """A line of the log as evidence."""
    there = row.at.astimezone(zone)
    return f"{there:%Y-%m-%d %H:%M:%S} {row.level}: {row.message}"


def _names(text: str, word: str) -> bool:
    return bool(word) and re.search(rf"(?<![\w.-]){re.escape(word)}(?![\w-]|\.\w)", text) is not None


def _lines_naming(log: Sequence[LogRow], zone: ZoneInfo, *words: str) -> tuple[str, ...]:
    found = [row for row in log if row.level in _WARNING_LEVELS and any(_names(row.message, word) for word in words)]
    return tuple(log_text(row, zone) for row in found[:_MOST_EVIDENCE])


# ── How Atlas ran ────────────────────────────────────────────────────────


def runs_from_log(markers: Sequence[LogRow], *, running: bool | None) -> list[Run]:
    """The runs of ``live.py`` that the lines of its start and end tell, the oldest first.

    *running* says whether the process runs now. ``None`` means that nobody knows.
    """
    runs: list[Run] = []
    started: datetime | None = None
    ended: datetime | None = None
    end = RunEnd.UNKNOWN
    for row in sorted(markers, key=lambda row: row.at):
        if row.message.startswith(STARTING_MESSAGE):
            if started is not None:
                if ended is None:
                    runs.append(Run(started, None, RunEnd.VANISHED, found_at=row.at))
                else:
                    runs.append(Run(started, ended, end))
            started, ended, end = row.at, None, RunEnd.UNKNOWN
        elif started is None:
            continue
        elif row.message == STOPPED_MESSAGE:
            ended, end = row.at, RunEnd.STOPPED
        elif ended is None and (row.message.startswith(FAILED_MESSAGE) or row.message == ENDS_MESSAGE):
            ended, end = row.at, RunEnd.ERROR
    if started is not None:
        if ended is None:
            end = {True: RunEnd.RUNNING, False: RunEnd.VANISHED, None: RunEnd.UNKNOWN}[running]
        runs.append(Run(started, ended, end))
    return runs


def _why_not_running(runs: Sequence[Run], due: Due, zone: ZoneInfo) -> str | None:
    """Why Atlas did not run at the time of the morning run, if the log tells that."""
    before = [run for run in runs if run.started <= due.deadline]
    later = next((run for run in runs if run.started > due.deadline), None)
    if before:
        last = before[-1]
        if last.end is RunEnd.VANISHED:
            return (
                f"The run of Atlas that started at {_moment_words(last.started, zone)} ended without saying so, "
                "for example because it crashed or the PC stopped."
            )
        if last.ended is None or last.ended >= due.run_at:
            return None
        said = "was stopped on purpose" if last.end is RunEnd.STOPPED else "had ended because of an error"
        return f"Atlas {said} at {_moment_words(last.ended, zone)}."
    if later is not None:
        return f"Atlas started at {_moment_words(later.started, zone)}, after the last time for orders."
    return None


# ── Run and start ────────────────────────────────────────────────────────


def run_findings(
    day: date,
    due: Sequence[Due],
    signals: Sequence[SignalFact],
    runs: Sequence[Run],
    states: Mapping[str, StateFact],
    events: Sequence[RiskEvent],
    log: Sequence[LogRow],
    zone: ZoneInfo,
) -> list[Finding]:
    """Every due strategy has a signal row for the day."""
    found = []
    for strategy in due:
        rows = [row for row in signals if row.strategy == strategy.name]
        if any(row.answered for row in rows):
            continue
        expected = f"{strategy.name} runs on {day.day} {day:%B %Y}, a trading day in {strategy.city}."
        if rows:
            row = rows[-1]
            happened = f"It did not run: {'it failed' if row.outcome == 'failed' else 'Atlas gave up or held it back'}."
            why = row.reason or NO_CAUSE
        else:
            happened = "No run of it is recorded."
            why = _why_no_row(day, strategy, runs, states, events, log, zone)
        found.append(
            Finding(
                Check.RUN,
                "not-run",
                strategy.name,
                "",
                serious=False,
                expected=expected,
                happened=happened,
                why=why,
                action="Look at the Signals and orders page of this account, and at the Logs page.",
                evidence=_lines_naming(log, zone, strategy.name),
                at=strategy.run_at,
            )
        )
    return found


def _why_no_row(
    day: date,
    strategy: Due,
    runs: Sequence[Run],
    states: Mapping[str, StateFact],
    events: Sequence[RiskEvent],
    log: Sequence[LogRow],
    zone: ZoneInfo,
) -> str:
    halt = next(
        (e for e in events if _HALTS.get(e.event_type, ("",))[0] == "kill-switch" and e.at <= strategy.deadline), None
    )
    if halt is not None:
        return f"The kill switch halted the account at {_moment_words(halt.at, zone)}."
    state = states.get(strategy.name)
    if state is not None and state.state in ("isolated", "disabled") and state.since <= strategy.deadline:
        return f"It was stopped after errors at {_moment_words(state.since, zone)}: {state.reason or NO_CAUSE}."
    if (stopped := _why_not_running(runs, strategy, zone)) is not None:
        return stopped
    said = (f"strategy run of {day.isoformat()} was missed", f"No trading calendar of {strategy.city}")
    line = next((row for row in log if any(words in row.message for words in said)), None)
    return line.message if line is not None else NO_CAUSE


def start_findings(
    names: Sequence[str],
    states: Mapping[str, StateFact],
    not_started: Collection[str],
    log: Sequence[LogRow],
    books: Sequence[Finding],
    zone: ZoneInfo,
    *,
    start: datetime,
) -> list[Finding]:
    """Every strategy of the portfolio is active, unless the operator paused it.

    A pause by Atlas is a finding of the day on which it began, from *start* on. One that
    was stopped after errors is a finding of each day, because its closing rule does not run.

    *not_started* are those that have no state although Atlas was started with them in the portfolio.
    A pause that a difference of the books caused is part of that finding.
    """
    found = []
    for name in names:
        state = states.get(name)
        if state is None:
            if name not in not_started:
                continue
            happened, why, serious, at = "Atlas started, but this strategy did not.", NO_CAUSE, True, None
            line = next((row for row in log if row.level in _SERIOUS_LEVELS and _names(row.message, name)), None)
            if line is not None:
                why, at = line.message[:_MESSAGE_CHARS], line.at
        elif state.state == "active" or (
            state.state == "paused"
            and (
                state.reason in _BY_OPERATOR
                or state.since < start
                or (books and (state.reason or "").startswith(_DIFFERED))
            )
        ):
            continue
        else:
            paused = state.state == "paused"
            serious = not paused
            at = state.since
            happened = (
                f"It is paused since {_moment_words(state.since, zone)}, so it opens nothing."
                if paused
                else f"It does not run since {_moment_words(state.since, zone)}: it is {state.state}."
            )
            why = state.reason or NO_CAUSE
        found.append(
            Finding(
                Check.START,
                "not-active",
                name,
                "",
                serious=serious,
                expected=f"{name} is active, as every strategy of the portfolio.",
                happened=happened,
                why=why,
                action="Open the trading page of this account. It shows the state and has the button to resume.",
                evidence=_lines_naming(log, zone, name),
                at=at,
            )
        )
    return found


# ── Orders ───────────────────────────────────────────────────────────────


def signal_findings(
    signals: Sequence[SignalFact],
    states: Mapping[str, StateFact],
    events: Sequence[RiskEvent],
    log: Sequence[LogRow],
    zone: ZoneInfo,
    *,
    closed: bool,
) -> list[Finding]:
    """A wanted change leads to an order. *closed* says whether the day's session is over."""
    found: dict[tuple[str, str], Finding] = {}
    for row in signals:
        state = states.get(row.strategy)
        if not row.wants_change or (
            state is not None and state.state == "paused" and state.reason in _BY_OPERATOR and state.since <= row.at
        ):
            continue
        symbol = row.symbol or ""
        if row.outcome == _SENT and row.has_order:
            found.pop((row.strategy, symbol), None)
            continue
        if row.outcome == _SENT:
            happened, why = "The signal says that an order was sent, but no order is recorded.", row.reason or NO_CAUSE
        elif row.outcome == "waiting":
            if not closed:
                continue
            happened, why = "The buy waited for sales to fill, and was never sent.", row.reason or NO_CAUSE
        elif row.outcome in _NOT_A_REFUSAL:
            continue
        else:
            happened, why = "No order was sent.", _why_refused(row, states, events)
        wanted = (
            f"hold {_number(abs(row.target))} shares"
            if row.target
            else "close"
            if row.target == 0
            else ("buy" if (row.signal or 0) > 0 else "sell")
        )
        found[row.strategy, symbol] = Finding(
            Check.SIGNAL_TO_ORDER,
            "no-order",
            row.strategy,
            symbol,
            serious=False,
            expected=f"An order for the wish of {row.strategy} to {wanted} {symbol}.".replace("  ", " "),
            happened=happened,
            why=why,
            action="Open the Signals and orders page of this account and read the row of this strategy.",
            evidence=(
                f"Signal at {_moment_words(row.at, zone)}: outcome {row.outcome}"
                + (f", {row.reason}" if row.reason else ""),
                *_lines_naming(log, zone, row.strategy, symbol),
            ),
            at=row.at,
        )
    return list(found.values())


def _why_refused(row: SignalFact, states: Mapping[str, StateFact], events: Sequence[RiskEvent]) -> str:
    if row.reason:
        return row.reason
    if row.entry_block:
        return row.entry_block
    state = states.get(row.strategy)
    if state is not None and state.state == "paused" and state.since <= row.at:
        return f"The strategy was paused: {state.reason or NO_CAUSE}"
    event = next(
        (e for e in events if e.strategy == row.strategy and e.symbol == row.symbol and e.event_type != ""), None
    )
    return event.reason if event is not None else NO_CAUSE


def order_findings(
    orders: Sequence[OrderFact],
    bars: Mapping[str, DayBar],
    log: Sequence[LogRow],
    zone: ZoneInfo,
    *,
    closed: bool,
) -> list[Finding]:
    """An order fills completely. A working one is judged once the session of the day is over.

    An entry that waits for a level may stay unfilled. It is judged only if the day's prices reached the level.
    """
    found = []
    for order in orders:
        if order.status in _DRY_RUN or order.filled >= order.quantity or order.status == "FILLED":
            continue
        refused = order.status in _GONE_STATES
        if not closed and not (order.status == "REJECTED" or order.status in _UNSENT_STATES):
            continue
        bar = bars.get(order.symbol)
        if order.entry_stop is not None and not order.filled and order.status not in ("REJECTED", *_UNSENT_STATES):
            buy = order.action.upper() == "BUY"
            if bar is None or (bar.high < order.entry_stop if buy else bar.low > order.entry_stop):
                continue
        part = f"Only {_number(order.filled)} of {_number(order.quantity)} shares filled." if order.filled else None
        words = {
            "REJECTED": "IBKR refused the order.",
            "CANCELLED": "The order was cancelled.",
            "CANCELLED_EXPIRED": "The order expired.",
            "SUBMIT_FAILED": "The order was not sent.",
            "ABORTED_KILL_SWITCH": "The order was not sent.",
            "BURNED": "The order was never sent.",
        }
        happened = words.get(order.status, "The order still waits at IBKR.")
        happened = f"{happened} {part or 'Nothing filled.'}"
        limit = f" from {_number(order.entry_stop)}" if order.entry_stop else ""
        limit += f" at a limit of {_number(order.limit_price)}" if order.limit_price else ""
        action = order.action.lower()
        evidence = [
            f"Order {order.order_id} of {_moment_words(order.at, zone)}: {action} {_number(order.quantity)} "
            f"{order.symbol}{limit}, state {order.status}, {_number(order.filled)} filled"
        ]
        why = _why_unfilled(order, bar, refused=refused)
        lines = [row for row in log if row.level in _WARNING_LEVELS and _of_order(row.message, order)]
        evidence += [log_text(row, zone) for row in lines[:_MOST_EVIDENCE]]
        found.append(
            Finding(
                Check.ORDER_TO_FILL,
                f"order-{order.order_id}",
                order.strategy,
                order.symbol,
                serious=False,
                expected=f"The order to {action} {_number(order.quantity)} {order.symbol} fills completely.",
                happened=happened,
                why=why,
                action="Open Signals and orders. In TWS, look at the trades and the open orders.",
                evidence=tuple(evidence),
                at=order.at,
            )
        )
    return found


def _of_order(message: str, order: OrderFact) -> bool:
    return (
        re.search(rf"\border(?:_id=| ){order.order_id}\b", message, re.IGNORECASE) is not None
        or _names(message, order.symbol)
        or _names(message, order.strategy)
    )


def _why_unfilled(order: OrderFact, bar: DayBar | None, *, refused: bool) -> str:
    if order.text:
        code = f" (IBKR code {order.error_code})" if order.error_code else ""
        return f"{order.text}{code}"
    if order.status == "ABORTED_KILL_SWITCH":
        return "The kill switch went on just before it was sent."
    if order.limit_price is None or bar is None or (refused and order.status != "CANCELLED_EXPIRED"):
        return NO_CAUSE
    limit, buy = order.limit_price, order.action.upper() == "BUY"
    best = bar.low if buy else bar.high
    missed = best > limit if buy else best < limit
    opened_past = bar.open > limit if buy else bar.open < limit
    if missed:
        distance = abs(best - limit) / limit * 100
        side = "lowest price of the day was" if buy else "highest price of the day was"
        return (
            f"The {side} {_number(best)}, {distance:.2f}% {'above' if buy else 'below'} the limit of {_number(limit)}."
        )
    if opened_past:
        return (
            f"It opened at {_number(bar.open)}, {'above' if buy else 'below'} the limit of {_number(limit)}. "
            f"The price of the day reached {_number(best)}."
        )
    return NO_CAUSE


# ── Positions ────────────────────────────────────────────────────────────


def protection_findings(
    positions: Sequence[PositionFact],
    orders: Sequence[ProtectionFact],
    exempt: Collection[str],
    log: Sequence[LogRow],
    zone: ZoneInfo,
) -> list[Finding]:
    """Every position has a stop and a target that wait at IBKR.

    *exempt* are the strategies without them, as universe strategies without brackets are.
    A position that an order is closing is left out.
    """
    found = []
    for position in positions:
        if not position.quantity or position.strategy in exempt:
            continue
        mine = [o for o in orders if (o.strategy, o.symbol) == (position.strategy, position.symbol)]
        closing = "SELL" if position.quantity > 0 else "BUY"
        if any(not o.protects and o.action.upper() == closing for o in mine):
            continue
        stopped = sum(o.remaining for o in mine if o.protects and o.order_type.startswith("STP"))
        has_target = any(o.protects and o.order_type == "LMT" for o in mine)
        size = abs(position.quantity)
        if stopped >= size and has_target:
            continue
        if stopped <= 0:
            kind, happened, serious = "no-stop", "It has no stop at IBKR.", True
        elif stopped < size:
            kind, serious = "stop-too-small", True
            happened = f"Its stop covers only {_number(stopped)} of {_number(size)} shares."
        else:
            kind, happened, serious = "no-target", "It has no target at IBKR.", False
        lines = _lines_naming(log, zone, position.strategy, position.symbol)
        found.append(
            Finding(
                Check.PROTECTION,
                kind,
                position.strategy,
                position.symbol,
                serious=serious,
                expected=f"The position of {_number(size)} {position.symbol} has a stop and a target.",
                happened=happened,
                why=NO_CAUSE,
                action="In TWS, look at the open orders of this symbol. Place the missing order, or close the position.",
                evidence=(f"Position: {_number(position.quantity)} {position.symbol}", *lines),
            )
        )
    return found


def books_findings(
    events: Sequence[RiskEvent], booked_outside: Sequence[datetime], log: Sequence[LogRow], zone: ZoneInfo
) -> list[Finding]:
    """Atlas and IBKR hold the same, as the check of the positions records it.

    *booked_outside* are the times at which Atlas booked a trade that it did not make.
    """
    found = []
    for event in events:
        if event.event_type != "position_difference":
            continue
        explained = any(abs((at - event.at).total_seconds()) <= 120 for at in booked_outside)  # noqa: PLR2004
        why = (
            f"IBKR reported a trade in {event.symbol} that no order of Atlas made, such as one by hand in TWS."
            if explained
            else NO_CAUSE
        )
        found.append(
            Finding(
                Check.BOOKS,
                f"difference-{event.number}",
                event.strategy,
                event.symbol,
                serious=True,
                expected=f"Atlas and IBKR hold the same number of {event.symbol}.",
                happened=event.reason,
                why=why,
                action="In TWS, look at the trades and positions. Then resume the strategy on the trading page.",
                evidence=(
                    f"Risk event at {_moment_words(event.at, zone)}: {event.reason}",
                    *_lines_naming(log, zone, event.symbol),
                ),
                at=event.at,
            )
        )
    return found


def backtest_findings(day: date, strategy: str, differences: Sequence[Mapping[str, Any]]) -> list[Finding]:
    """Same signals and similar fills as the backtest (R50). *differences* are those of the stored comparison."""
    found = []
    for item in differences:
        if item.get("day") != day.isoformat() or item.get("explained") or item.get("follows"):
            continue
        signal = item.get("kind") == "signal"
        found.append(
            Finding(
                Check.BACKTEST,
                f"{item.get('kind')}-{item.get('title')}",
                strategy,
                str(item.get("symbol") or ""),
                serious=signal,
                expected="Atlas does on this day what the backtest of the same days does.",
                happened=f"{str(item.get('title', '')).capitalize()}. {item.get('text', '')}",
                why=str(item.get("cause") or NO_CAUSE),
                action="Open the page of this strategy. The card Against its backtest shows the differences.",
                evidence=(f"Difference of {day.isoformat()}: {item.get('title')}. {item.get('text')}",),
            )
        )
    return found


# ── The process ──────────────────────────────────────────────────────────


def process_findings(
    start: datetime,
    end: datetime,
    runs: Sequence[Run],
    events: Sequence[RiskEvent],
    log: Sequence[LogRow],
    zone: ZoneInfo,
    *,
    silent_since: datetime | None = None,
) -> list[Finding]:
    """No crash, lost connection, halt or gap in the heartbeat between *start* and *end*.

    *silent_since* is the last heartbeat of a process that runs and has written none for too long.
    """
    found: list[Finding] = []
    halts = [e for e in events if e.event_type in _HALTS and start <= e.at < end]
    for run in runs:
        found += _crash(run, start, end, events, log, zone)
    seen: set[str] = set()
    for event in halts:
        kind, words = _HALTS[event.event_type]
        if kind in seen:
            continue
        seen.add(kind)
        found.append(
            Finding(
                Check.PROCESS,
                kind,
                "",
                "",
                serious=False,
                expected="Trading is not halted.",
                happened=f"{words} at {_moment_words(event.at, zone)}.",
                why=event.reason,
                action="Open Risk and capital of this account, and check the positions and orders in TWS.",
                evidence=tuple(f"Risk event at {_moment_words(e.at, zone)}: {e.reason}" for e in halts),
                at=event.at,
            )
        )
    lost = [row for row in log if any(words in row.message for words in _CONNECTION_LINES)]
    if lost:
        found.append(
            Finding(
                Check.PROCESS,
                "connection",
                "",
                "",
                serious=False,
                expected="The connection to IBKR stays.",
                happened=f"The connection was lost, the first time at {_moment_words(lost[0].at, zone)}.",
                why=NO_CAUSE,
                action="Check that TWS runs and is logged in, and the internet connection of the PC.",
                evidence=tuple(log_text(row, zone) for row in lost[:_MOST_EVIDENCE]),
                at=lost[0].at,
            )
        )
    if silent_since is not None:
        found.append(
            Finding(
                Check.PROCESS,
                "heartbeat",
                "",
                "",
                serious=False,
                expected="Atlas writes its sign of life every half minute.",
                happened=f"Atlas runs, but its last sign of life was at {_moment_words(silent_since, zone)}.",
                why=NO_CAUSE,
                action="Open the trading page. If Atlas does not respond there, look at the Logs page.",
                at=silent_since,
            )
        )
    return found


def _crash(
    run: Run, start: datetime, end: datetime, events: Sequence[RiskEvent], log: Sequence[LogRow], zone: ZoneInfo
) -> list[Finding]:
    if run.end not in (RunEnd.VANISHED, RunEnd.ERROR):
        return []
    at = run.ended or run.found_at
    if at is None:  # it is gone, and nothing has started since
        at = max((row.at for row in log if row.at >= run.started), default=run.started)
    if not start <= at < end:
        return []
    killed = any(
        _HALTS.get(e.event_type, ("",))[0] == "kill-switch" and abs(at - e.at) <= timedelta(minutes=5) for e in events
    )
    if run.end is RunEnd.ERROR and killed:
        return []  # the kill switch ends the process, and is a finding of its own
    critical = [row for row in log if row.level == "CRITICAL" and run.started <= row.at <= at]
    lines = [row for row in critical if _CRASH_LINE not in row.message]
    lines += [row for row in log if _CRASH_LINE in row.message and row.at >= run.started][:1]
    reason = next((row.message for row in reversed(critical) if _CRASH_LINE not in row.message), None)
    happened = (
        f"Atlas, started at {_moment_words(run.started, zone)}, is gone without saying why."
        if run.end is RunEnd.VANISHED
        else f"Atlas ended because of an error at {_moment_words(at, zone)}."
    )
    return [
        Finding(
            Check.PROCESS,
            f"crash-{run.started.isoformat()}",
            "",
            "",
            serious=True,
            expected="Atlas runs until it is stopped.",
            happened=happened,
            why=reason[:_MESSAGE_CHARS] if reason else NO_CAUSE,
            action="Check that the PC and TWS run, look at the positions in TWS, and start trading again.",
            evidence=tuple(log_text(row, zone) for row in lines[-_MOST_EVIDENCE:]),
            at=at,
        )
    ]


# ── Records and the log ──────────────────────────────────────────────────


def records_findings(problems: Sequence[str]) -> list[Finding]:
    """A file that cannot be read is a finding, so that the checks that need it are not silently missing."""
    return [
        Finding(
            Check.RECORDS,
            f"unreadable-{hashlib.sha256(problem.partition(':')[0].encode()).hexdigest()[:12]}",
            "",
            "",
            serious=False,
            expected="Atlas can read its records.",
            happened=problem,
            why=NO_CAUSE,
            action="Open the System page. It shows the databases of the account and their state.",
        )
        for problem in dict.fromkeys(problems)
    ]


def log_findings(log: Sequence[LogRow], others: Sequence[Finding], zone: ZoneInfo) -> tuple[list[Finding], int]:
    """The warnings and errors that no other finding explains, equal lines once with their number.

    A line that names the strategy or symbol of a finding joins its evidence. Returns the
    findings (those of *others*, then those of the log) and the number of kinds that are left out.
    """
    explained = list(others)
    groups: dict[str, list[LogRow]] = {}
    for row in log:
        if row.level not in _WARNING_LEVELS or row.message.startswith(_HARMLESS):
            continue
        if _CANCEL_CONFIRMED.fullmatch(row.message):
            continue
        text = log_text(row, zone)
        number = next((i for i, found in enumerate(explained) if _explains(found, row, text)), None)
        if number is None:
            groups.setdefault(re.sub(r"\d+(?:[.:\-T+]\d+)*", "#", row.message), []).append(row)
        elif text not in explained[number].evidence and len(explained[number].evidence) < _MOST_EVIDENCE:
            explained[number] = replace(explained[number], evidence=(*explained[number].evidence, text))
    found = []
    for pattern, rows in list(groups.items())[:_MOST_LOG_FINDINGS]:
        first = rows[0]
        times = "once" if len(rows) == 1 else f"{len(rows)} times"
        level = "warning" if first.level == "WARNING" else "error"
        found.append(
            Finding(
                Check.LOG,
                f"log-{hashlib.sha256(pattern.encode()).hexdigest()[:12]}",
                "",
                "",
                serious=False,
                expected="No warning or error in the log that nothing explains.",
                happened=f"A {level} {times}: {first.message[:_MESSAGE_CHARS]}",
                why=NO_CAUSE,
                action="Open the Logs page. If you cannot explain it, save this report as text and ask Claude.",
                evidence=tuple(log_text(row, zone) for row in rows[:5]),
                at=first.at,
            )
        )
    return explained + found, max(len(groups) - _MOST_LOG_FINDINGS, 0)


def _explains(found: Finding, row: LogRow, text: str) -> bool:
    if text in found.evidence:
        return True
    message = row.message
    if found.check is Check.PROCESS:
        if found.kind.startswith("crash-"):
            return _CRASH_LINE in message or message.startswith(FAILED_MESSAGE)
        if found.kind == "connection":
            return any(words in message for words in _CONNECTION_LINES)
        return found.kind in _HALT_WORDS and _HALT_WORDS[found.kind] in message.lower()
    return any(_names(message, word) for word in (found.symbol, *found.strategy.split(", ")))


@dataclass(frozen=True)
class Report:
    """The findings of one account and day."""

    findings: Sequence[Finding]
    judged: frozenset[Check]
    """The checks that had all they need. An earlier finding of another check stays as it is."""
    notes: Sequence[str] = field(default_factory=tuple)
