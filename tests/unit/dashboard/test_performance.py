"""Reading the daily equity: old databases, missing tables, broken files, both currencies (R48, R68)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from src.dashboard import activity
from src.dashboard.performance import measures, read_equity, read_session
from src.dashboard.settings import load_settings
from tests.unit.dashboard.performance_helpers import (
    add_order,
    add_portfolio_day,
    add_signal,
    add_strategy_day,
    add_trade,
)
from tests.unit.dashboard.trading_helpers import sql
from tests.unit.dashboard.workspace import make_databases


if TYPE_CHECKING:
    from pathlib import Path

    from src.dashboard.settings import Account


DAYS = (date(2026, 3, 18), date(2026, 3, 19))


@pytest.fixture
def account(workspace: Path) -> Account:
    return load_settings(workspace / "config" / "dashboard.yaml").accounts[0]


def _empty(account: Account) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)
    sql(account.audit_db, "DELETE FROM portfolio_equity")


def test_each_currency_reads_its_own_rows(account: Account) -> None:
    _empty(account)
    for day, pounds, dollars in zip(DAYS, (100.0, 300.0), (500.0, 200.0), strict=True):
        add_portfolio_day(account.audit_db, day, pounds)
        add_portfolio_day(account.audit_db, day, dollars, currency="USD")
        add_strategy_day(account.audit_db, "trend", day, pounds, allocated=10000.0)

    pounds_book = read_equity(account, "GBP")
    dollar_book = read_equity(account, "USD")

    assert pounds_book.portfolio is not None
    assert dollar_book.portfolio is not None
    assert measures(pounds_book.portfolio).profit_day == Decimal(200)
    assert measures(dollar_book.portfolio).profit_day == Decimal(-300)
    assert measures(pounds_book.strategies["trend"]).return_total == pytest.approx(1.01 * 1.02 - 1)
    assert dollar_book.strategies == {}
    assert not pounds_book.problems


def test_a_changed_starting_equity_is_no_profit(account: Account) -> None:
    _empty(account)
    add_portfolio_day(account.audit_db, DAYS[0], 50.0, initial=100000.0)
    add_portfolio_day(account.audit_db, DAYS[1], 50.0, initial=200000.0)

    series = read_equity(account, "GBP").portfolio

    assert series is not None
    assert measures(series).profit_day == 0
    assert measures(series).drawdown == 0


def test_a_database_from_before_the_currencies_holds_dollars(account: Account) -> None:
    with closing(sqlite3.connect(account.audit_db)) as connection, connection:
        connection.execute(
            "CREATE TABLE portfolio_equity (session_date TEXT PRIMARY KEY, as_of TEXT, equity REAL, "
            "initial_equity REAL, exposure REAL, broker_net_liquidation REAL)"
        )
        connection.execute("INSERT INTO portfolio_equity VALUES ('2026-03-19', 'x', 101000, 100000, 0, NULL)")

    dollars = read_equity(account, "USD")

    assert dollars.portfolio is not None
    assert measures(dollars.portfolio).profit_total == Decimal(1000)
    assert read_equity(account, "GBP").portfolio is None


def test_missing_files_and_tables_give_nothing(account: Account) -> None:
    assert read_equity(account, "GBP").portfolio is None
    assert read_session(account).high_water_mark is None
    assert activity.read_signals_day(account) is None
    assert activity.read_drift_check(account, "trend") is None
    assert activity.read_fills(account, "trend", "GBP", lambda _s, at: at.date()) == []
    assert activity.known_names(account) == set()

    sqlite3.connect(account.audit_db).close()
    sqlite3.connect(account.state_db).close()

    assert read_equity(account, "GBP").problems == ()
    assert read_session(account).problem is None
    assert activity.read_signals_day(account) is None


def test_a_broken_file_gives_a_sentence(account: Account) -> None:
    account.audit_db.write_bytes(b"not a database " * 500)
    account.state_db.write_bytes(b"not a database " * 500)

    assert read_equity(account, "GBP").problems == ("audit.sqlite cannot be read: file is not a database",)
    assert read_session(account).problem == "live_state.sqlite cannot be read: file is not a database"
    assert activity.known_names(account) == set()
    with pytest.raises(activity.UNREADABLE):
        activity.read_signals_day(account)


def test_a_bad_amount_is_said_and_not_raised(account: Account) -> None:
    _empty(account)
    add_portfolio_day(account.audit_db, DAYS[0], 1.0)
    sql(account.audit_db, "UPDATE portfolio_equity SET price_pnl = 'much'")

    assert "audit.sqlite cannot be read" in read_equity(account, "GBP").problems[0]


def test_a_session_state_without_the_new_columns(account: Account) -> None:
    sql(account.state_db, "CREATE TABLE session_state (id INTEGER PRIMARY KEY, high_water_mark_equity TEXT)")
    sql(account.state_db, "INSERT INTO session_state VALUES (1, '123.45')")

    found = read_session(account)

    assert found.high_water_mark == Decimal("123.45")
    assert found.start_equity is None
    assert found.problem is None


def test_signals_of_the_newest_day_and_where_orders_got_lost(account: Account) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)
    old = datetime(2026, 3, 1, 15, tzinfo=UTC)
    add_signal(account.audit_db, "old", "submitted", signal=1, at=old)
    add_signal(account.audit_db, "quiet", "no_signal", signal=0)
    add_signal(account.audit_db, "down", "missed", reason="Atlas was off")
    add_signal(account.audit_db, "filled", "submitted", signal=1, order_id=1)
    add_signal(account.audit_db, "waits", "submitted", signal=1, order_id=2)
    add_signal(account.audit_db, "refused", "rejected", signal=1, reason="daily loss")
    add_signal(account.audit_db, "ranked", "waiting", target=5, rebalance_id="r1")
    add_signal(account.audit_db, "ranked", "submitted", target=5, rebalance_id="r1", order_id=3)
    add_order(account.audit_db, "filled", 1)
    add_order(account.audit_db, "waits", 2, status="SUBMITTED")
    add_order(account.audit_db, "ranked", 3)
    # A stop with the same parent is no entry.
    add_order(account.audit_db, "filled", 4, parent=1, order_type="STP", status="SUBMITTED")

    found = activity.read_signals_day(account)

    assert found is not None
    assert (found.strategies, found.ran, found.wanted, found.sent, found.filled) == (6, 5, 4, 3, 2)
    assert found.not_run == ("down: Not run. Atlas was off",)
    assert found.not_sent == ("refused, AAPL: Refused. daily loss",)
    assert found.not_filled == ("waits, AAPL: order submitted",)


def test_trades_from_before_the_currencies_are_in_dollars(account: Account) -> None:
    sql(
        account.state_db,
        "CREATE TABLE strategy_trades (id INTEGER PRIMARY KEY, strategy_name TEXT, symbol TEXT, trade_time TEXT, "
        "side TEXT, quantity REAL, fill_price REAL, perm_id INTEGER, commission REAL, realized_pnl_delta REAL)",
    )
    sql(
        account.state_db,
        "INSERT INTO strategy_trades VALUES (1, 's', 'KO', ?, 'BUY', 1, 2, 3, 0.5, 0)",
        "2026-03-02T15:00:00+00:00",
    )

    [dollars] = activity.read_fills(account, "s", "USD", lambda _s, at: at.date())
    [pounds] = activity.read_fills(account, "s", "GBP", lambda _s, at: at.date())

    assert dollars.price_pnl == 0
    assert dollars.commission == Decimal("0.5")
    assert pounds.price_pnl is None
    assert pounds.currency == "USD"


def test_trades_in_both_currencies(account: Account) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)
    add_trade(account.state_db, "trend", datetime(2026, 3, 2, 15, tzinfo=UTC), "SELL", 1, 2, pnl=5.0, fee=1.0)

    [pounds] = activity.read_fills(account, "trend", "GBP", lambda _s, at: at.date())
    [dollars] = activity.read_fills(account, "trend", "USD", lambda _s, at: at.date())

    assert (pounds.price_pnl, pounds.commission) == (5, 1)
    assert (dollars.price_pnl, dollars.commission) == (10, 2)
    assert activity.known_names(account) == {"trend", "s"}  # "s" holds nothing but is known
