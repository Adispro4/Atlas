"""Reads the rows that ``live_compare.py`` compares: those of an account, and those of its replay.

Read-only. A database from before a column was added gives no value for it.
Every function can raise ``sqlite3.Error``, ``ValueError`` and ``OSError``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from src.core.live_compare import OUTSIDE_REASONS, FillRow, OrderRow, Records, SignalRow
from src.core.precision import to_execution_decimal
from src.core.releases import open_read_only


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


__all__: list[str] = ["Replay", "read_live", "read_profit", "read_replay"]

_NEW_YORK = ZoneInfo("America/New_York")
_ZERO = Decimal(0)
_PROTECTIONS = frozenset({"stop_loss", "take_profit"})
_NEVER_SENT = ("BURNED", "SUBMIT_FAILED", "ABORTED_KILL_SWITCH", "DRY_RUN_CANCELLED")


@dataclass(frozen=True)
class Replay:
    """What ``research.py replay`` saved."""

    records: Records
    release_id: str
    last_day: date
    days: int
    """Days on which a market was open, from the first to the last."""
    slippage: Decimal
    """The setting it ran with, as a part of a price."""


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _day(moment: str, zone: ZoneInfo = _NEW_YORK) -> date:
    stamp = datetime.fromisoformat(moment)
    if stamp.tzinfo is None:
        msg = f"time without a time zone: {moment}"
        raise ValueError(msg)
    return stamp.astimezone(zone).date()


def _amount(value: Any) -> Decimal | None:
    return None if value is None else to_execution_decimal(float(value))


def read_live(
    name: str,
    release_id: str,
    state_db: Path,
    audit_db: Path,
    *,
    zone_of: Callable[[str], ZoneInfo],
) -> Records:
    """What the account did under *name*.

    Signals are those of the release. Orders and fills are those of the name,
    because a stop of an earlier release fills under that one. The day of a
    signal or order is that in New York, the day of a fill that of its market,
    which *zone_of* gives for a symbol.
    """
    with closing(open_read_only(audit_db)) as connection:
        have = _columns(connection, "strategy_signals")
        where, values = "strategy_name = ?", [name]
        if "release_id" in have:
            where, values = f"{where} AND release_id = ?", [name, release_id]
        target = "target_quantity" if "target_quantity" in have else "NULL"
        signals = [
            SignalRow(_day(at), symbol, _amount(wanted), str(outcome), reason)
            for at, symbol, wanted, outcome, reason in connection.execute(
                f"SELECT recorded_at, symbol, {target}, outcome, reason FROM strategy_signals "  # noqa: S608
                f"WHERE {where} ORDER BY id",
                values,
            )
        ]
        have = _columns(connection, "order_audit")
        orders = []
        if have:
            parent = "COALESCE(parent_id, 0) = 0" if "parent_id" in have else "1"
            reason_of = "exit_reason" if "exit_reason" in have else "NULL"
            marks = ", ".join("?" * len(_NEVER_SENT))
            found = connection.execute(
                f"SELECT created_at, symbol, action, quantity, {reason_of} FROM order_audit "  # noqa: S608
                f"WHERE strategy_name = ? AND {parent} AND status NOT IN ({marks}) ORDER BY id",
                (name, *_NEVER_SENT),
            )
            orders = [
                OrderRow(_day(at), str(symbol), str(action), to_execution_decimal(float(quantity)))
                for at, symbol, action, quantity, reason in found
                if reason not in OUTSIDE_REASONS
            ]
    with closing(open_read_only(state_db)) as connection:
        have = _columns(connection, "strategy_trades")
        fills = []
        if have:
            reason_of = "exit_reason" if "exit_reason" in have else "NULL"
            found = connection.execute(
                f"SELECT trade_time, symbol, side, quantity, fill_price, {reason_of} FROM strategy_trades "  # noqa: S608
                "WHERE strategy_name = ? ORDER BY id",
                (name,),
            )
            fills = [
                FillRow(
                    _day(at, zone_of(str(symbol))),
                    str(symbol),
                    str(side).upper(),
                    to_execution_decimal(float(quantity)),
                    to_execution_decimal(float(price)),
                    reason,
                )
                for at, symbol, side, quantity, price, reason in found
            ]
    return Records(signals, orders, fills)


def read_replay(database: Path, run_id: str, name: str) -> Replay:
    """The saved replay *run_id* of the release *name*. Raises ``ValueError`` if it is not a finished replay."""
    with closing(open_read_only(database)) as connection:
        connection.row_factory = sqlite3.Row
        run = connection.execute(
            "SELECT release_id, last_day, settings FROM backtest_runs "
            "WHERE run_id = ? AND status = 'finished' AND release_id IS NOT NULL",
            (run_id,),
        ).fetchone()
        if run is None:
            msg = f"there is no finished replay {run_id}"
            raise ValueError(msg)
        rows = connection.execute(
            "SELECT * FROM backtest_signals WHERE run_id = ? AND strategy = ? ORDER BY number", (run_id, name)
        ).fetchall()
        of_signal = {row["number"]: row for row in rows}
        signals = [
            SignalRow(
                date.fromisoformat(row["day"]),
                row["symbol"],
                _amount(row["wanted"]),
                str(row["outcome"]),
                row["reason"],
            )
            for row in rows
        ]
        orders, fills = [], []
        for row in connection.execute(
            "SELECT * FROM backtest_orders WHERE run_id = ? ORDER BY signal_number, number", (run_id,)
        ):
            signal = of_signal.get(row["signal_number"])
            if signal is None or row["refused"] is not None:
                continue
            day, symbol = date.fromisoformat(signal["day"]), str(signal["symbol"])
            orders.append(OrderRow(day, symbol, str(row["action"]), to_execution_decimal(float(row["quantity"]))))
            if row["filled_quantity"] and row["fill_price"] is not None:
                fills.append(
                    FillRow(
                        day,
                        symbol,
                        str(row["action"]),
                        to_execution_decimal(float(row["filled_quantity"])),
                        to_execution_decimal(float(row["fill_price"])),
                        row["exit_reason"],
                    )
                )
        # Stops, targets and closings from outside have no order among the signals.
        trades = connection.execute(
            "SELECT * FROM backtest_trades WHERE run_id = ? AND strategy = ? ORDER BY number", (run_id, name)
        )
        fills.extend(
            FillRow(
                date.fromisoformat(row["exit_day"]),
                str(row["symbol"]),
                "SELL" if row["side"] == "long" else "BUY",
                to_execution_decimal(float(row["quantity"])),
                to_execution_decimal(float(row["exit_price"])),
                str(row["exit_reason"]),
            )
            for row in trades
            if row["exit_reason"] in _PROTECTIONS | OUTSIDE_REASONS
        )
        [days] = connection.execute(
            "SELECT COUNT(DISTINCT day) FROM backtest_equity WHERE run_id = ? AND strategy = ?", (run_id, name)
        ).fetchone()
    bps = json.loads(run["settings"])["backtest"]["default_slippage_bps"]
    return Replay(
        records=Records(signals, orders, fills),
        release_id=str(run["release_id"]),
        last_day=date.fromisoformat(run["last_day"]),
        days=int(days),
        slippage=Decimal(int(bps)) / 10_000,
    )


def read_profit(
    database: Path, run_id: str, audit_db: Path, name: str, *, first_day: date, last_day: date
) -> dict[str, dict[str, float]]:
    """What the strategy made over the days, in each view currency: in the account and in the replay.

    A currency for which one of the two has no value of these days is left out.
    """
    with closing(open_read_only(database)) as connection:
        replayed = {
            str(currency): to_execution_decimal(price) + to_execution_decimal(rate) - to_execution_decimal(paid)
            for currency, price, rate, paid in connection.execute(
                "SELECT currency, price_pnl, currency_pnl, commission FROM backtest_equity "
                "WHERE run_id = ? AND strategy = ? AND day = ?",
                (run_id, name, last_day.isoformat()),
            )
        }
    found: dict[str, dict[str, float]] = {}
    with closing(open_read_only(audit_db)) as connection:
        if not _columns(connection, "strategy_equity"):
            return {}
        sql = (
            "SELECT realized_pnl, unrealized_pnl, commission FROM strategy_equity "
            "WHERE strategy_name = ? AND currency = ? AND session_date {} ? ORDER BY session_date DESC LIMIT 1"
        )
        for currency, theirs in replayed.items():
            end = connection.execute(sql.format("<="), (name, currency, last_day.isoformat())).fetchone()
            # Without a row of these days nothing is known, and an older one would show a profit of zero.
            recorded = connection.execute(
                "SELECT 1 FROM strategy_equity WHERE strategy_name = ? AND currency = ? "
                "AND session_date BETWEEN ? AND ?",
                (name, currency, first_day.isoformat(), last_day.isoformat()),
            ).fetchone()
            if end is None or recorded is None:
                continue
            before = connection.execute(sql.format("<"), (name, currency, first_day.isoformat())).fetchone()
            start = _made(before) if before else _ZERO
            # What was open before the first day is in the replay at its cost, so it is taken off.
            open_before = to_execution_decimal(before[1]) if before else _ZERO
            found[currency] = {"live": float(_made(end) - start), "backtest": float(theirs - open_before)}
    return found


def _made(row: tuple[float, float, float]) -> Decimal:
    realized, unrealized, commission = (to_execution_decimal(value) for value in row)
    return realized + unrealized - commission
