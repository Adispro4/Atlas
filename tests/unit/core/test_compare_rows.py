"""Reading the rows of an account and of a replay, also from databases without the newest columns."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest

from src.core.compare_rows import read_live, read_profit, read_replay


if TYPE_CHECKING:
    from pathlib import Path


LONDON = ZoneInfo("Europe/London")


def script(database: Path, sql: str) -> None:
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.executescript(sql)


def live(state: Path, audit: Path, release_id: str = "r1") -> object:
    return read_live("trend", release_id, state, audit, zone_of=lambda _symbol: LONDON)


def test_the_days_and_what_is_left_out(tmp_path: Path) -> None:
    state, audit = tmp_path / "state.sqlite", tmp_path / "audit.sqlite"
    script(
        audit,
        """
        CREATE TABLE strategy_signals (id INTEGER PRIMARY KEY, recorded_at TEXT, strategy_name TEXT,
            release_id TEXT, symbol TEXT, target_quantity REAL, outcome TEXT, reason TEXT);
        INSERT INTO strategy_signals VALUES
            (1, '2026-03-03T02:00:00+00:00', 'trend', 'r1', 'KO', 10, 'submitted', NULL),
            (2, '2026-03-03T14:00:00+00:00', 'trend', 'r0', 'KO', 5, 'submitted', NULL);
        CREATE TABLE order_audit (id INTEGER PRIMARY KEY, strategy_name TEXT, symbol TEXT, action TEXT,
            quantity REAL, status TEXT, parent_id INTEGER, created_at TEXT, exit_reason TEXT);
        INSERT INTO order_audit VALUES
            (1, 'trend', 'KO', 'BUY', 10, 'FILLED', 0, '2026-03-03T14:00:00+00:00', NULL),
            (2, 'trend', 'KO', 'SELL', 10, 'SUBMITTED', 1, '2026-03-03T14:00:00+00:00', NULL),
            (3, 'trend', 'KO', 'BUY', 10, 'BURNED', 0, '2026-03-03T14:00:00+00:00', NULL),
            (4, 'trend', 'KO', 'SELL', 10, 'FILLED', 0, '2026-03-03T14:00:00+00:00', 'operator');
        """,
    )
    script(
        state,
        """
        CREATE TABLE strategy_trades (id INTEGER PRIMARY KEY, strategy_name TEXT, symbol TEXT, side TEXT,
            quantity REAL, fill_price REAL, trade_time TEXT, exit_reason TEXT);
        INSERT INTO strategy_trades VALUES (1, 'trend', 'VUAG', 'buy', 0.1, 80.5, '2026-03-02T23:30:00+00:00', NULL);
        """,
    )

    found = live(state, audit)

    # 02:00 UTC is still the evening before in New York. The fill has the day of its market.
    assert [(row.day, row.wanted) for row in found.signals] == [(date(2026, 3, 2), Decimal("10.0"))]
    assert [(row.action, row.quantity) for row in found.orders] == [("BUY", Decimal("10.0"))]
    assert [(row.day, row.side, row.quantity) for row in found.fills] == [(date(2026, 3, 2), "BUY", Decimal("0.1"))]


def test_databases_without_the_newest_columns(tmp_path: Path) -> None:
    state, audit = tmp_path / "state.sqlite", tmp_path / "audit.sqlite"
    script(
        audit,
        """
        CREATE TABLE strategy_signals (id INTEGER PRIMARY KEY, recorded_at TEXT, strategy_name TEXT,
            symbol TEXT, outcome TEXT, reason TEXT);
        INSERT INTO strategy_signals VALUES (1, '2026-03-03T14:00:00+00:00', 'trend', 'KO', 'submitted', NULL);
        CREATE TABLE order_audit (id INTEGER PRIMARY KEY, strategy_name TEXT, symbol TEXT, action TEXT,
            quantity REAL, status TEXT, created_at TEXT);
        INSERT INTO order_audit VALUES (1, 'trend', 'KO', 'BUY', 10, 'FILLED', '2026-03-03T14:00:00+00:00');
        """,
    )
    script(state, "CREATE TABLE strategy_positions (x)")

    found = live(state, audit)

    assert [row.wanted for row in found.signals] == [None]
    assert len(found.orders) == 1
    assert found.fills == []


def test_a_database_that_is_not_there_is_an_error(tmp_path: Path) -> None:
    with pytest.raises((sqlite3.Error, OSError)):
        live(tmp_path / "state.sqlite", tmp_path / "audit.sqlite")


REGISTRY = """
CREATE TABLE backtest_runs (run_id TEXT, release_id TEXT, last_day TEXT, settings TEXT, status TEXT);
CREATE TABLE backtest_signals (run_id TEXT, number INTEGER, day TEXT, strategy TEXT, symbol TEXT, wanted REAL,
    outcome TEXT, reason TEXT);
CREATE TABLE backtest_orders (run_id TEXT, signal_number INTEGER, number INTEGER, action TEXT, quantity REAL,
    refused TEXT, filled_quantity REAL, fill_price REAL, exit_reason TEXT);
CREATE TABLE backtest_trades (run_id TEXT, number INTEGER, strategy TEXT, symbol TEXT, side TEXT, quantity REAL,
    exit_day TEXT, exit_price REAL, exit_reason TEXT);
CREATE TABLE backtest_equity (run_id TEXT, day TEXT, strategy TEXT, currency TEXT, price_pnl REAL,
    currency_pnl REAL, commission REAL);
INSERT INTO backtest_runs VALUES
    ('replay', 'r1', '2026-03-04', '{"backtest": {"default_slippage_bps": 2}}', 'finished'),
    ('other', NULL, '2026-03-04', '{}', 'finished');
INSERT INTO backtest_signals VALUES ('replay', 1, '2026-03-02', 'trend', 'KO', 10, 'submitted', NULL);
INSERT INTO backtest_orders VALUES
    ('replay', 1, 1, 'BUY', 10, NULL, 10, 100.5, NULL),
    ('replay', 1, 2, 'BUY', 10, 'too large', NULL, NULL, NULL);
INSERT INTO backtest_trades VALUES ('replay', 1, 'trend', 'KO', 'long', 10, '2026-03-04', 95, 'stop_loss');
INSERT INTO backtest_equity VALUES
    ('replay', '2026-03-02', 'trend', 'GBP', 0, 0, 1),
    ('replay', '2026-03-04', 'trend', 'GBP', -55, 2, 3);
"""


def test_a_replay_has_its_orders_fills_and_stops(tmp_path: Path) -> None:
    registry = tmp_path / "registry.sqlite"
    script(registry, REGISTRY)

    found = read_replay(registry, "replay", "trend")

    assert (found.release_id, found.last_day, found.days, found.slippage) == (
        "r1",
        date(2026, 3, 4),
        2,
        Decimal("0.0002"),
    )
    assert len(found.records.orders) == 1
    assert [(row.side, row.price, row.reason) for row in found.records.fills] == [
        ("BUY", Decimal("100.5"), None),
        ("SELL", Decimal("95.0"), "stop_loss"),
    ]


@pytest.mark.parametrize("run_id", ["other", "nothing"])
def test_only_a_finished_replay_is_read(tmp_path: Path, run_id: str) -> None:
    registry = tmp_path / "registry.sqlite"
    script(registry, REGISTRY)

    with pytest.raises(ValueError, match="no finished replay"):
        read_replay(registry, run_id, "trend")


def test_the_profit_of_both(tmp_path: Path) -> None:
    registry, audit = tmp_path / "registry.sqlite", tmp_path / "audit.sqlite"
    script(registry, REGISTRY)
    script(
        audit,
        """
        CREATE TABLE strategy_equity (session_date TEXT, currency TEXT, strategy_name TEXT, realized_pnl REAL,
            unrealized_pnl REAL, commission REAL);
        INSERT INTO strategy_equity VALUES
            ('2026-03-01', 'GBP', 'trend', 100, 5, 1),
            ('2026-03-04', 'GBP', 'trend', 130, 0, 2);
        """,
    )

    found = read_profit(registry, "replay", audit, "trend", first_day=date(2026, 3, 2), last_day=date(2026, 3, 4))

    assert found == {"GBP": {"live": 24.0, "backtest": -61.0}}
    # Nothing recorded on the days of the comparison says nothing about them.
    assert read_profit(registry, "replay", audit, "trend", first_day=date(2026, 3, 5), last_day=date(2026, 3, 6)) == {}
    empty = tmp_path / "empty.sqlite"
    script(empty, "CREATE TABLE x (y)")
    assert read_profit(registry, "replay", empty, "trend", first_day=date(2026, 3, 2), last_day=date(2026, 3, 4)) == {}
