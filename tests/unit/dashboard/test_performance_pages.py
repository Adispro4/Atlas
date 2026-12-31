"""The figures, curves and the page of a strategy (R21, R48, R49, R68)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.core.run_window import trading_lock
from src.dashboard.app import create_app
from src.dashboard.performance import today
from src.dashboard.settings import load_settings
from src.data.historical.parquet_store import ParquetStore
from src.execution.state.drift_records import DDLS
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.performance_helpers import (
    add_order,
    add_portfolio_day,
    add_position,
    add_signal,
    add_strategy_day,
    add_trade,
    weekdays,
)
from tests.unit.dashboard.trading_helpers import live_state, sql, strategy, write_accounts
from tests.unit.dashboard.workspace import make_databases


if TYPE_CHECKING:
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path)
    return tmp_path


@pytest.fixture
def web(workspace: Path) -> TestClient:
    return TestClient(create_app(load_settings(workspace / "config" / "dashboard.yaml")), base_url=BASE_URL)


@pytest.fixture
def board(web: TestClient) -> Dashboard:
    result: Dashboard = web.app.state.dashboard  # type: ignore[attr-defined]
    return result


@pytest.fixture
def account(board: Dashboard) -> Account:
    return board.trading["paper"].account


@pytest.fixture
def stored(account: Account) -> Account:
    """25 days of the account and two strategies, of which "trend" holds AAPL."""
    make_databases(account.state_db, account.audit_db, positions=0)
    sql(account.audit_db, "DELETE FROM portfolio_equity")
    for number, day in enumerate(weekdays(25, today())):
        profit = 100.0 * number + (50.0 if number % 2 else 0.0)
        for currency, factor in (("GBP", 1.0), ("USD", 2.0)):
            add_portfolio_day(account.audit_db, day, profit * factor, currency=currency, exposure=5000.0 * factor)
            add_strategy_day(
                account.audit_db,
                "trend",
                day,
                profit * factor,
                currency=currency,
                exposure=5000.0 * factor,
                open_profit=40.0 * factor,
                positions=1,
            )
            add_strategy_day(account.audit_db, "other", day, 0.0, currency=currency)
    add_position(account.state_db, "trend")
    add_order(account.audit_db, "trend", 11, parent=10, order_type="STP", status="SUBMITTED", price=95.0)
    add_order(account.audit_db, "trend", 12, parent=10, order_type="LMT", status="SUBMITTED", price=130.0)
    sql(
        account.state_db,
        "UPDATE session_state SET base_currency = 'GBP', daily_session_date = ?, daily_session_start_equity = ?, "
        "high_water_mark_equity = ?",
        today().isoformat(),
        "103000",
        "105000",
    )
    return account


def _get(web: TestClient, path: str) -> str:
    response = web.get(path)
    assert response.status_code == 200, response.text
    return response.text


def _switch(web: TestClient, board: Dashboard, currency: str) -> None:
    web.post("/settings/currency", data={"value": currency}, headers={"X-Atlas-Token": board.token})


# ── The Overview ─────────────────────────────────────────────────────────


def test_the_figures_and_positions(web: TestClient, stored: Account) -> None:
    text = _get(web, "/")

    assert "Profit today" in text
    assert "Sharpe ratio" in text
    assert "Capital in use" in text
    # 103,000 at the start of the day and 102,400 now: 600 of the 10,000 are lost.
    assert "GBP\u00a09,400.00" in text
    # 102,400 now, the switch acts at 99,750.
    assert "GBP\u00a02,650.00" in text
    assert "USD\u00a095.00" in text
    assert "USD\u00a0130.00" in text
    assert "GBP\u00a0+40.00" in text
    assert "/trading/paper/strategy/trend" in text
    assert "/trading/paper/signals" in text
    assert 'data-from="/trading/paper/curves"' in text
    assert "/static/vendor/plotly.min.js" in text


def test_the_distances_stay_in_the_base_currency(web: TestClient, board: Dashboard, stored: Account) -> None:
    _switch(web, board, "USD")

    text = _get(web, "/parts/overview?mode=paper")

    assert "GBP\u00a09,400.00" in text
    assert "Counted in GBP, the currency of the account." in text
    assert "USD\u00a0104,800.00" in text


def test_no_distance_without_the_start_of_today(web: TestClient, stored: Account) -> None:
    sql(stored.state_db, "UPDATE session_state SET daily_session_date = '2020-01-02'")

    text = _get(web, "/parts/overview?mode=paper")

    assert "recorded when the first market opens" in text
    assert "GBP\u00a09,400.00" not in text


def test_not_enough_days(web: TestClient, account: Account) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)

    assert "Not enough days" in _get(web, "/parts/overview?mode=paper")


def test_todays_signals_and_their_reasons_are_text(web: TestClient, stored: Account) -> None:
    add_signal(stored.audit_db, "trend", "submitted", signal=1, order_id=20)
    add_signal(stored.audit_db, "other", "rejected", signal=1, reason="<b>limit</b>")
    add_order(stored.audit_db, "trend", 20)

    text = _get(web, "/parts/overview?mode=paper")

    assert "Signals today" in text
    assert "2 of 2" in text
    assert "Changes without an order: 1" in text
    assert "&lt;b&gt;limit&lt;/b&gt;" in text
    assert "<b>limit" not in text


def test_a_part_of_an_unknown_account_is_not_found(web: TestClient) -> None:
    for path in ("/parts/overview?mode=none", "/parts/overview/money?mode=none", "/trading/none/curves"):
        assert web.get(path).status_code == 404


def test_the_curves(web: TestClient, board: Dashboard, stored: Account) -> None:
    found = web.get("/trading/paper/curves").json()

    assert found["currency"] == "GBP"
    assert len(found["days"]) == 25
    assert found["portfolio"]["profit"][-1] == 2400.0
    assert [line["name"] for line in found["strategies"]] == ["other", "trend"]
    assert found["held"] == ["trend"]
    assert found["limit"] == -5.0
    assert found["strategies"][1]["return"][0] == 0.0
    _switch(web, board, "USD")
    dollars = web.get("/trading/paper/curves").json()
    assert dollars["portfolio"]["profit"][-1] == 4800.0
    assert dollars["limit"] is None


def test_curves_without_anything_recorded(web: TestClient) -> None:
    found = web.get("/trading/paper/curves").json()

    assert found["days"] == []
    assert found["portfolio"] is None


def test_the_values_as_a_table(web: TestClient, stored: Account) -> None:
    text = _get(web, "/parts/trading/paper/equity")

    assert "Return of trend" in text
    assert "Page 1 of 1" not in text  # one page needs no pager


def test_an_unreadable_database_is_said_once(web: TestClient, account: Account) -> None:
    account.audit_db.parent.mkdir(exist_ok=True)
    account.audit_db.write_bytes(b"not a database " * 500)

    text = _get(web, "/parts/overview?mode=paper")

    assert text.count("audit.sqlite cannot be read") == 1


# ── The page of the account ──────────────────────────────────────────────


def test_the_account_page_has_the_figures_of_each_strategy(
    web: TestClient, board: Dashboard, stored: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board.trading["paper"].client, "state", lambda: live_state(strategy("trend")))

    with trading_lock("paper"):
        text = _get(web, "/trading/paper")

    assert 'href="/trading/paper/strategy/trend"' in text
    assert "Profit since the start" in text
    assert "GBP\u00a0+2,400.00 (" in text


# ── The page of a strategy ───────────────────────────────────────────────


@pytest.fixture
def traded(stored: Account) -> Account:
    start = datetime.combine(weekdays(5, today())[1], datetime.min.time(), UTC) + timedelta(hours=15)
    add_trade(stored.state_db, "trend", start, "BUY", 10, 100)
    add_trade(stored.state_db, "trend", start + timedelta(days=1), "SELL", 4, 110, pnl=40, reason="take_profit")
    with closing(sqlite3.connect(stored.state_db)) as connection, connection:
        for statement in DDLS:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO drift_sessions (strategy_name, release_id, session_date, measured_at, begins, capital, "
            "totals, fall, highest_on, look_limit, act_limit, level) "
            "VALUES ('trend', 'trend-1', '2026-03-02', 'x', 0, 1, '{}', 0.031, '2026-02-27', 0.05, 0.08, 0)"
        )
    add_signal(stored.audit_db, "trend", "no_signal", signal=0, reason="nothing to do")
    return stored


def test_the_page_of_a_strategy(web: TestClient, traded: Account) -> None:
    text = _get(web, "/trading/paper/strategy/trend")

    assert "State and rules" in text
    assert "Target" in text
    assert "GBP\u00a0+38.60" in text  # 40 - 1 of the sale - 4/10 of the 1 of the purchase, in pounds
    assert "3.10% below its highest point of 27 Feb 2026" in text
    assert "a look soon" in text
    assert "nothing to do" in text
    assert "/trading/paper/signals?strategy=trend" in text
    assert "no stored daily prices of AAPL" in text
    assert 'data-from="/trading/paper/strategy/trend/curves"' in text
    assert "Its backtest" in text
    assert "USD\u00a095.00" in text


def test_its_parts(web: TestClient, traded: Account) -> None:
    base = "/trading/paper/strategy/trend"

    assert "Drift check" in _get(web, f"/parts{base}")
    assert "Why it closed" in _get(web, f"/parts{base}/trades?page=9")
    assert "Profit since the start" in _get(web, f"/parts{base}/equity")
    curves = web.get(f"{base}/curves").json()
    assert curves["strategies"] == []
    assert curves["portfolio"]["name"] == "trend"
    assert web.get(f"{base}/bars?symbol=AAPL").status_code == 422
    assert web.get(f"{base}/bars?symbol=MSFT").status_code == 404
    assert web.get(f"/parts{base}/chart?symbol=MSFT").status_code == 404


def test_the_price_chart_with_the_trades(web: TestClient, board: Dashboard, traded: Account) -> None:
    days = pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day in weekdays(10, today())])
    bars = pd.DataFrame({"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 100.0}, index=days)
    ParquetStore(Path(board.settings.research.storage.historical_data_path).resolve()).write(
        bars, "AAPL", "STK", "1 day"
    )

    found = web.get("/trading/paper/strategy/trend/bars?symbol=AAPL").json()

    assert len(found["bars"]) == 10
    assert [mark["kind"] for mark in found["trades"]] == ["entry", "gain"]
    assert "data-src" in _get(web, "/trading/paper/strategy/trend")


def test_a_strategy_that_only_the_databases_know(web: TestClient, stored: Account) -> None:
    add_signal(stored.audit_db, "gone", "no_signal", signal=0)

    text = _get(web, "/trading/paper/strategy/gone")

    assert "It is not in the portfolio" in text
    assert "No closed trades yet." in text
    assert "Not measured yet." in text


@pytest.mark.parametrize("name", ["nothing", "bad%20name", "x" * 200])
def test_an_unknown_strategy_is_not_found(web: TestClient, stored: Account, name: str) -> None:
    assert web.get(f"/trading/paper/strategy/{name}").status_code == 404
    assert web.get(f"/trading/paper/strategy/{name}/curves").status_code == 404


def test_a_day_that_is_not_today_is_named(web: TestClient, account: Account) -> None:
    make_databases(account.state_db, account.audit_db, positions=0)
    sql(account.audit_db, "DELETE FROM portfolio_equity")
    add_portfolio_day(account.audit_db, date(2026, 3, 2), 10.0)

    assert "Profit on 2 Mar 2026" in _get(web, "/parts/overview?mode=paper")
