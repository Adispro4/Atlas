"""What the operator is told after each morning run and after each day (R45).

Everything here only reads: the calendars of the schedules, and the two
databases through read-only connections of its own, in a worker thread. Nothing
here can stop or change trading. A fault is logged, and the next day is tried.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.errors import IBKRError
from src.core.waiting import sleep_or_stop, sleep_until
from src.execution.operator_control import REMOVED_BY_OPERATOR


if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Coroutine, Mapping, Sequence
    from pathlib import Path
    from typing import Any

    from src.core.markets import Market
    from src.core.types import NotifierProtocol
    from src.execution.orchestration.release_loader import TradingRelease
    from src.execution.orchestration.schedule import MorningSchedule


__all__: list[str] = ["Summaries"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

RUN_SUMMARY_AFTER = timedelta(minutes=2)
"""After the deadline for orders of a market."""
DAY_SUMMARY_AFTER = timedelta(minutes=15)
"""After the last close of the day."""
RETRY_SECONDS = 60.0
"""Between two tries to get a calendar."""
_BUSY_TIMEOUT_SECONDS = 2.0
_SATURDAY = 5
_MAX_FILLS = 15
_MAX_CHANGES = 10
"""Of one strategy in the summary of a run."""
_STALE = timedelta(minutes=5)
"""An equity that was recorded this long before the summary is shown with its time."""

_NOT_SENT = frozenset({"submit_failed", "audit_write_failed", "aborted_kill_switch"})
_REFUSED = frozenset({"rejected", "validation_error"})


@dataclass(frozen=True)
class _Order:
    action: str
    quantity: float
    status: str
    rejection_reason: str | None


@dataclass(frozen=True)
class _Signal:
    strategy_name: str
    symbol: str | None
    target_quantity: float | None
    outcome: str
    reason: str | None
    order: _Order | None


@dataclass(frozen=True)
class _Fill:
    strategy_name: str
    symbol: str
    side: str
    quantity: float
    price: float
    currency: str
    price_unknown: bool


@dataclass(frozen=True)
class _Equity:
    today: Decimal | None
    as_of: datetime | None
    earlier: Decimal | None
    """Of the last earlier day that has one."""


class Summaries:
    """Sends the summary of each morning run and of each day."""

    def __init__(
        self,
        *,
        schedules: Mapping[str, MorningSchedule],
        releases: Mapping[str, TradingRelease],
        market_of: Callable[[str], Market],
        audit_db: Path,
        state_db: Path,
        base_currency: str,
        high_water_mark: Callable[[], Decimal | None],
        notifier: NotifierProtocol,
    ) -> None:
        self._schedules = schedules
        """By name of the market, for each market that trades."""
        self._releases = releases
        self._market_of = market_of
        self._audit_db = audit_db
        self._state_db = state_db
        self._base = base_currency
        self._high_water_mark = high_water_mark
        self._notifier = notifier

    async def run(self, *stop: asyncio.Event) -> None:
        """Send the summaries until a *stop* event is set. A time that passed before this call is left out."""
        if not self._schedules:
            return
        started = datetime.now(UTC)
        async with asyncio.TaskGroup() as tasks:
            for schedule in self._schedules.values():
                tasks.create_task(self._runs(schedule, started, *stop))
            tasks.create_task(self._days(started, *stop))

    # ── After each morning run ───────────────────────────────────────────

    async def _runs(self, schedule: MorningSchedule, started: datetime, *stop: asyncio.Event) -> None:
        day = schedule.market.today()
        while not any(event.is_set() for event in stop):
            day = max(day, schedule.market.today())
            if day.weekday() < _SATURDAY:
                try:
                    at = schedule.deadline(day) + RUN_SUMMARY_AFTER
                    if at > started:
                        if not await sleep_until(at, *stop):
                            return
                        await self._run_summary(schedule, day, *stop)
                except Exception:  # whatever it is, it must not reach the tasks that trade
                    logger.warning(
                        "No summary of the run of %s in %s", day, schedule.market.city, exc_info=True, extra=_DOMAIN
                    )
                    if not await sleep_or_stop(RETRY_SECONDS, *stop):
                        return
            day += timedelta(days=1)

    async def _run_summary(self, schedule: MorningSchedule, day: date, *stop: asyncio.Event) -> None:
        market = schedule.market
        give_up = market.at(day + timedelta(days=1), time())
        while market.today() == day:
            try:
                if not await _unless_stopped(schedule.refresh(), *stop):
                    return
                break
            except (IBKRError, TimeoutError) as exc:
                logger.warning("No calendar of %s for the summary yet: %s", market.city, exc, extra=_DOMAIN)
                if datetime.now(UTC) >= give_up or not await sleep_or_stop(RETRY_SECONDS, *stop):
                    return
        if market.today() != day or not schedule.is_trading_day(day):
            return
        frequencies = {
            name: item.release.form.schedule
            for name, item in self._releases.items()
            if self._market_of(item.release.form.symbols[0]).name == market.name
        }
        signals, states = await asyncio.to_thread(
            self._read_run, frozenset(frequencies), market.at(day, time()), give_up
        )
        recorded = {signal.strategy_name for signal in signals}
        due = {
            name
            for name, frequency in frequencies.items()
            if schedule.is_due(frequency, day) and states.get(name, ("", None))[1] != REMOVED_BY_OPERATOR
        }
        if not due and not recorded:
            return
        lines = [f"{market.city}, {day:%A} {day.isoformat()}"]
        for name in sorted(due | recorded):
            said = _what_happened([signal for signal in signals if signal.strategy_name == name])
            if not said:
                state = states.get(name, ("active", None))[0]
                said = "no record of a run" if state == "active" else f"no run: strategy is {state}"
            lines.append(f"{name}: {said}")
        self._notifier.notify("INFO", "run_summary", "\n".join(lines))

    def _read_run(
        self, names: Collection[str], since: datetime, until: datetime
    ) -> tuple[list[_Signal], dict[str, tuple[str, str | None]]]:
        """The last record of each strategy and symbol between two moments, and the state of each strategy."""
        with closing(_read_only(self._audit_db)) as audit:
            rows = audit.execute(
                "SELECT strategy_name, symbol, target_quantity, outcome, reason, order_id, rebalance_id "
                "FROM strategy_signals WHERE recorded_at >= ? AND recorded_at < ? ORDER BY id",
                (since.isoformat(), until.isoformat()),
            ).fetchall()
            newest = {(row[0], row[1]): row for row in rows if row[0] in names}
            signals = [
                _Signal(name, symbol, target, outcome, reason, _order(audit, symbol, order_id, rebalance_id))
                for name, symbol, target, outcome, reason, order_id, rebalance_id in newest.values()
            ]
        with closing(_read_only(self._state_db)) as state:
            states = {
                name: (current, reason)
                for name, current, reason in state.execute(
                    "SELECT strategy_name, current_state, transition_reason FROM strategy_state"
                )
            }
        return signals, states

    # ── After each day ───────────────────────────────────────────────────

    async def _days(self, started: datetime, *stop: asyncio.Event) -> None:
        def today() -> date:
            return min(schedule.market.today() for schedule in self._schedules.values())

        day = today()
        while not any(event.is_set() for event in stop):
            day = max(day, today())
            if day.weekday() < _SATURDAY:
                try:
                    await self._day(day, started, *stop)
                except Exception:  # whatever it is, it must not reach the tasks that trade
                    logger.warning("No summary of %s", day, exc_info=True, extra=_DOMAIN)
                    if not await sleep_or_stop(RETRY_SECONDS, *stop):
                        return
            day += timedelta(days=1)

    async def _day(self, day: date, started: datetime, *stop: asyncio.Event) -> None:
        schedules = list(self._schedules.values())
        # The calendar is not read before the morning runs have read it, because it is kept for the day.
        ready = max(schedule.deadline(day) for schedule in schedules) + RUN_SUMMARY_AFTER
        if not await sleep_until(ready, *stop):
            return
        give_up = min(schedule.market.at(day + timedelta(days=1), time()) for schedule in schedules)
        while True:
            unknown: list[str] = []
            for schedule in schedules:
                try:
                    if not await _unless_stopped(schedule.refresh(), *stop):
                        return
                except (IBKRError, TimeoutError) as exc:
                    unknown.append(f"{schedule.market.city} ({exc})")
            if not unknown:
                break
            logger.warning("No calendar for the summary of %s yet: %s", day, ", ".join(unknown), extra=_DOMAIN)
            if datetime.now(UTC) >= give_up:
                break
            if not await sleep_or_stop(RETRY_SECONDS, *stop):
                return
        closes = [(closes_at, schedule) for schedule in schedules if (closes_at := schedule.close(day)) is not None]
        if not closes:
            return  # a holiday, or no calendar at all, which is logged above
        last_close, last_schedule = max(closes, key=lambda item: item[0])
        at = last_close + DAY_SUMMARY_AFTER
        if at <= started or not await sleep_until(at, *stop):
            return
        fills, equity = await asyncio.to_thread(self._read_day, day)
        self._notifier.notify("INFO", "day_summary", self._day_text(day, last_schedule.market, fills, equity))

    def _read_day(self, day: date) -> tuple[list[_Fill], _Equity]:
        with closing(_read_only(self._state_db)) as state:
            rows = state.execute(
                "SELECT strategy_name, symbol, trade_time, side, quantity, fill_price, currency, price_unknown "
                "FROM strategy_trades WHERE trade_time >= ? AND trade_time < ? ORDER BY trade_time, id",
                ((day - timedelta(days=1)).isoformat(), (day + timedelta(days=2)).isoformat()),
            ).fetchall()
        fills = [
            _Fill(name, symbol, side, quantity, price, currency, bool(unknown))
            for name, symbol, when, side, quantity, price, currency, unknown in rows
            if datetime.fromisoformat(when).astimezone(UTC).date() == day
        ]
        with closing(_read_only(self._audit_db)) as audit:
            newest = audit.execute(
                "SELECT session_date, as_of, equity FROM portfolio_equity "
                "WHERE currency = ? AND session_date <= ? ORDER BY session_date DESC LIMIT 2",
                (self._base, day.isoformat()),
            ).fetchall()
        today, as_of = None, None
        if newest and newest[0][0] == day.isoformat():
            _session, recorded, value = newest.pop(0)
            today, as_of = Decimal(str(value)), datetime.fromisoformat(recorded)
        earlier = Decimal(str(newest[0][2])) if newest else None
        return fills, _Equity(today, as_of, earlier)

    def _day_text(self, day: date, market: Market, fills: Sequence[_Fill], equity: _Equity) -> str:
        lines = [f"{day:%A} {day.isoformat()}", "Fills:" if fills else "No fills"]
        for fill in fills[:_MAX_FILLS]:
            estimated = ", price estimated" if fill.price_unknown else ""
            lines.append(
                f"{fill.side} {_shares(fill.quantity)} {fill.symbol} at {fill.currency} {fill.price:,.2f} "
                f"({fill.strategy_name}{estimated})"
            )
        if len(fills) > _MAX_FILLS:
            lines.append(f"and {len(fills) - _MAX_FILLS} more")

        if equity.today is None:
            return "\n".join([*lines, "Equity: not recorded today, so there is no profit or loss either"])
        change = "no earlier day" if equity.earlier is None else f"{self._base} {equity.today - equity.earlier:+,.2f}"
        lines.append(f"Profit or loss of the day: {change}")
        recorded = ""
        if equity.as_of is not None and datetime.now(UTC) - equity.as_of > _STALE:
            recorded = f" (recorded at {equity.as_of.astimezone(market.zone):%H:%M} {market.city} time)"
        lines.append(f"Equity: {self._base} {equity.today:,.2f}{recorded}")
        peak = self._high_water_mark()
        if peak is None or peak <= 0:
            lines.append("Highest value: not known")
        else:
            below = max(peak - equity.today, Decimal(0)) / peak * 100
            lines.append(f"Below the highest value: {below:.2f}%")
        return "\n".join(lines)


async def _unless_stopped(work: Coroutine[Any, Any, None], *stop: asyncio.Event) -> bool:
    """Wait for *work*. Returns ``False``, and cancels it, if a *stop* event is set first."""
    task = asyncio.ensure_future(work)
    waits = [asyncio.ensure_future(event.wait()) for event in stop]
    try:
        await asyncio.wait([task, *waits], return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    if task.cancelled():
        return False
    task.result()  # raises what the work raised
    return True


def _read_only(database: Path) -> sqlite3.Connection:
    """A connection that cannot change the database, or create it."""
    return sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=_BUSY_TIMEOUT_SECONDS)


def _order(
    audit: sqlite3.Connection, symbol: str | None, order_id: int | None, rebalance_id: str | None
) -> _Order | None:
    """The order that a signal led to. A queued one is found by its rebalance ID."""
    columns = "SELECT action, quantity, status, rejection_reason FROM order_audit"
    if order_id is not None:
        row = audit.execute(f"{columns} WHERE order_id = ?", (order_id,)).fetchone()
    elif rebalance_id is not None:
        row = audit.execute(
            f"{columns} WHERE rebalance_id = ? AND symbol = ? AND (parent_id IS NULL OR parent_id = 0) "
            "ORDER BY id DESC LIMIT 1",
            (rebalance_id, symbol),
        ).fetchone()
    else:
        return None
    return _Order(*row) if row is not None else None


def _what_happened(signals: Sequence[_Signal]) -> str:
    said = [_change(signal) for signal in signals]
    if len(said) > _MAX_CHANGES:
        said[_MAX_CHANGES:] = [f"and {len(said) - _MAX_CHANGES} more"]
    return "; ".join(said)


def _change(signal: _Signal) -> str:
    """What was wanted and what became of it, for one symbol."""
    outcome, reason, order = signal.outcome, signal.reason, signal.order
    wanted = ""
    if order is not None:
        wanted = f"{order.action.lower()} {_shares(order.quantity)} {signal.symbol}"
    elif signal.symbol is not None and signal.target_quantity is not None:
        target = signal.target_quantity
        short = " short" if target < 0 else ""
        wanted = f"wanted {_shares(abs(target))} {signal.symbol}{short}" if target else f"close {signal.symbol}"

    if outcome in ("no_signal", "no_action"):
        return f"no signal: {reason}" if reason else "no signal"
    if outcome == "no_delta":
        result = "nothing to change"
    elif order is not None and order.status == "REJECTED":
        result = f"refused by IBKR: {order.rejection_reason or 'no reason given'}"
    elif outcome == "submitted":
        result = "order sent"
    elif outcome == "queued":
        result = "order sent" if order is not None else "handed to the ranking"
    elif outcome == "waiting":
        result = f"waits: {reason}"
    else:
        word = "refused" if outcome in _REFUSED else "not sent" if outcome in _NOT_SENT else outcome
        result = f"{word}: {reason or outcome}"
    return f"{wanted}, {result}" if wanted else result


def _shares(quantity: float) -> str:
    return f"{quantity:.4f}".rstrip("0").rstrip(".")
