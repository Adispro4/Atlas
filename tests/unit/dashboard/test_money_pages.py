"""The Risk and capital page and the Currency page, with figures worked out by hand (tasks 24 and 24a).

One pound is 1.25 dollars. The paper account is in pounds with an equity of 100,000. "trend" holds 10 AAPL
bought at 101.50 dollars, "uk" 100 VUAG bought at 80 pounds, which is paid in pounds and depends on the dollar.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from src.core.live_api import AccountValues, HeldPosition
from src.core.releases import ReleaseStore
from src.core.run_window import trading_lock
from src.dashboard.app import create_app
from src.dashboard.currency_view import currency_page
from src.dashboard.performance import today
from src.dashboard.settings import load_settings
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.performance_helpers import add_portfolio_day, add_position, add_trade, weekdays
from tests.unit.dashboard.trading_helpers import (
    live_state,
    release,
    sql,
    strategy,
    write_accounts,
    write_live,
)
from tests.unit.dashboard.workspace import account_config, make_databases, write_yaml


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from src.core.live_api import LiveState
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


LISTINGS = {
    "VUAG": {"currency": "GBP", "market": "LONDON", "primary_exchange": "LSEETF", "exposure": "USD"},
    "CSPX": {"currency": "USD", "market": "LONDON", "primary_exchange": "LSEETF"},
}
PORTFOLIO = """\
strategies:
  trend: {weight: 0.25}
  uk: {weight: 0.2}
  mix: {weight: 0.1}

risk:
  initial_equity: 100000
  daily_loss_limit: 10000
"""


def _write_config(root: Path, **risk: Any) -> None:
    config = account_config(
        "paper",
        8421,
        portfolio_file="config/portfolio_paper.yaml",
        strategy_registry_db="research/strategy_registry.sqlite",
    )
    config["execution"] = {"listings": LISTINGS}
    if risk:
        config["risk"] = risk
    write_yaml(root / "config" / "config.yaml", config)


def _add_release(root: Path, name: str, symbols: list[str]) -> None:
    made = release(name)
    store = ReleaseStore(root / "research" / "strategy_registry.sqlite")
    store.add(replace(made, form=replace(made.form, symbols=symbols)))


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path, releases=("trend",))
    _write_config(tmp_path)
    (tmp_path / "config" / "portfolio_paper.yaml").write_text(PORTFOLIO, encoding="utf-8")
    _add_release(tmp_path, "uk", ["VUAG"])
    _add_release(tmp_path, "mix", ["AAPL", "VUAG"])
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


def _cash(audit: Path, day: date, currency: str, amount: float) -> None:
    sql(
        audit,
        "INSERT OR REPLACE INTO currency_exposure (session_date, strategy_name, currency, as_of, exposure_gbp, "
        "exposure_usd, cash) VALUES (?, '', ?, ?, 0, 0, ?)",
        day.isoformat(),
        currency,
        datetime.now(UTC).isoformat(),
        amount,
    )


def _rate(state: Path, rate: str = "1.25") -> None:
    sql(
        state,
        "INSERT OR REPLACE INTO exchange_rates (pair, rate, as_of) VALUES ('GBP.USD', ?, ?)",
        rate,
        datetime.now(UTC).isoformat(),
    )


@pytest.fixture
def stored(account: Account) -> Account:
    make_databases(account.state_db, account.audit_db, positions=0)
    sql(account.audit_db, "DELETE FROM portfolio_equity")
    sql(account.state_db, "DELETE FROM strategy_positions")
    yesterday, now = weekdays(2, today() - timedelta(days=1))[-1], today()
    for day in (yesterday, now):
        add_portfolio_day(account.audit_db, day, 0.0, exposure=8812.0)
        add_portfolio_day(account.audit_db, day, 0.0, currency="USD", exposure=11015.0, initial=125000.0)
        _cash(account.audit_db, day, "GBP", 90000.0)
        _cash(account.audit_db, day, "USD", -2000.0)
    sql(account.audit_db, "UPDATE portfolio_equity SET broker_net_liquidation = 105000 WHERE currency = 'GBP'")
    add_position(account.state_db, "trend", "AAPL", 10)
    add_position(account.state_db, "uk", "VUAG", 100)
    sql(account.state_db, "UPDATE strategy_positions SET avg_entry_price = 80, currency = 'GBP' WHERE symbol = 'VUAG'")
    bought = datetime.now(UTC) - timedelta(days=7)
    add_trade(account.state_db, "trend", bought, "BUY", 10, 101.5)
    add_trade(account.state_db, "uk", bought, "BUY", 100, 80, symbol="VUAG")
    sql(account.state_db, "UPDATE strategy_trades SET currency = 'GBP' WHERE symbol = 'VUAG'")
    _rate(account.state_db)
    sql(
        account.state_db,
        "UPDATE session_state SET base_currency = 'GBP', daily_session_date = ?, daily_session_start_equity = ?, "
        "high_water_mark_equity = ?",
        now.isoformat(),
        "101000",
        "102000",
    )
    return account


class _Client:
    def __init__(self, answer: LiveState) -> None:
        self.answer = answer

    def state(self) -> LiveState:
        return self.answer


def _position(symbol: str, quantity: str, paid: str, last: str | None, currency: str = "USD") -> HeldPosition:
    return HeldPosition(symbol=symbol, quantity=quantity, avg_entry_price=paid, currency=currency, last_price=last)


@pytest.fixture
def running(board: Dashboard, stored: Account) -> Iterator[_Client]:
    """The process answers: AAPL is at 110 dollars now, and IBKR lends 2,000 dollars."""
    client = _Client(
        live_state(
            strategy("trend", positions=[_position("AAPL", "10", "101.5", "110")]),
            strategy("uk", positions=[_position("VUAG", "100", "80", None, "GBP")]),
            account=AccountValues(
                at=datetime.now(UTC),
                currency="GBP",
                net_liquidation="103500",
                cash={"BASE": "1", "GBP": "90000", "USD": "-2000"},
                available_funds="80000",
                excess_liquidity="85000",
                initial_margin="3000",
                maintenance_margin="2500",
            ),
        )
    )
    board.trading["paper"].client = client  # type: ignore[assignment]
    with trading_lock("paper"):
        yield client


def _get(web: TestClient, path: str) -> str:
    """The page as one line, with plain spaces between a currency and its amount."""
    board: Dashboard = web.app.state.dashboard  # type: ignore[attr-defined]
    board.trading["paper"]._last = None
    response = web.get(path)
    assert response.status_code == 200, response.text
    return " ".join(response.text.replace("\u00a0", " ").split())


def _between(text: str, start: str, end: str) -> str:
    found = text[text.index(start) :]
    return found[: found.index(end)]


def _limit(text: str, title: str) -> str:
    return _between(text, f"<h3>{title}</h3>", "</li>")


def _numbers(used: str, limit: str, left: str) -> str:
    return f"<dt>Used</dt><dd>{used}</dd></div> <div><dt>Limit</dt><dd>{limit}</dd></div> <div><dt>Left</dt><dd>{left}<"


def _need(text: str, words: str) -> str:
    return _between(text, f'aria-label="{words} needed"', "</section>")


def _figure(label: str, value: str) -> str:
    return f'<dt>{label}</dt> <dd> <span class="figure-value">{value}</span>'


# ── Risk and capital ─────────────────────────────────────────────────────


def test_the_limits_of_a_stopped_process_at_the_price_paid(web: TestClient, stored: Account) -> None:
    text = _get(web, "/trading/paper/risk")

    # 101,000 at the start of the day and 100,000 now.
    assert _numbers("GBP 1,000.00", "GBP 10,000.00", "GBP 9,000.00") in _limit(text, "Daily loss")
    # 5% below 102,000 is 96,900. 2,000 of 5,100 are used.
    kill = _limit(text, "Kill switch: fall from the highest value")
    assert _numbers("GBP 2,000.00", "GBP 5,100.00", "GBP 3,100.00") in kill
    # 10 x 101.50 dollars are 812 pounds. The limit is 30% of 100,000.
    aapl = _limit(text, "Share of AAPL")
    assert _numbers("GBP 812.00", "GBP 30,000.00", "GBP 29,188.00") in aapl
    assert "so the price paid counts" in aapl
    assert _numbers("GBP 8,000.00", "GBP 30,000.00", "GBP 22,000.00") in _limit(text, "Share of VUAG")
    # AAPL and the fund that holds dollar shares: 812 + 8,000.
    dollars = _limit(text, "Share that depends on dollars")
    assert _numbers("GBP 8,812.00", "No limit", "No limit") in dollars
    assert "8.81% of the equity" in dollars
    assert "GBP 25,000.00" in text
    assert "GBP 50,000.00" in text


def test_the_account_at_ibkr_while_nothing_runs(web: TestClient, stored: Account) -> None:
    text = _get(web, "/trading/paper/risk")

    assert _figure("Value at IBKR", "GBP 105,000.00") in text
    assert _figure("IBKR less Atlas", "GBP +5,000.00") in text
    assert _figure("Cash in pounds", "GBP 90,000.00") in text
    assert _figure("Cash in dollars", "USD \u22122,000.00") in text
    assert "A loan costs interest." in text
    assert "The margin is known only while Atlas runs." in text
    assert "Initial margin" not in text


def test_a_running_process_gives_newest_prices_and_margin(web: TestClient, running: _Client) -> None:
    text = _get(web, "/parts/trading/paper/risk")

    assert _numbers("GBP 880.00", "GBP 30,000.00", "GBP 29,120.00") in _limit(text, "Share of AAPL")
    assert "so the price paid counts" in _limit(text, "Share of VUAG")
    assert _figure("Value at IBKR", "GBP 103,500.00") in text
    assert _figure("IBKR less Atlas", "GBP +3,500.00") in text
    assert _figure("Initial margin", "GBP 3,000.00") in text
    assert _figure("Maintenance margin", "GBP 2,500.00") in text
    assert "IBKR said so at" in text
    assert "Cash in BASE" not in text


def test_where_the_money_is_follows_the_switch(web: TestClient, board: Dashboard, stored: Account) -> None:
    web.post("/settings/currency", data={"value": "USD"}, headers={"X-Atlas-Token": board.token})

    text = _get(web, "/parts/trading/paper/risk")

    where = text[text.index("Where the money is") :]
    # 8,000 pounds are 10,000 dollars, of an equity of 125,000.
    assert "USD 10,000.00, 8.00% of the equity" in where
    assert "USD 1,015.00, 0.81% of the equity" in where
    assert "USD 11,015.00, 8.81% of the equity" in where
    # The limits stay in pounds.
    assert _numbers("GBP 812.00", "GBP 30,000.00", "GBP 29,188.00") in _limit(text, "Share of AAPL")


def test_a_limit_that_is_passed_and_a_currency_limit(web: TestClient, workspace: Path, stored: Account) -> None:
    _write_config(workspace, concentration_limit_pct=5.0, max_currency_exposure_pct=10.0)

    text = _get(web, "/parts/trading/paper/risk")

    assert "Nothing. It is GBP 3,000.00 above the limit." in _limit(text, "Share of VUAG")
    dollars = _limit(text, "Share that depends on dollars")
    assert _numbers("GBP 8,812.00", "GBP 10,000.00", "GBP 1,188.00") in dollars


def test_a_short_position(web: TestClient, stored: Account) -> None:
    sql(stored.state_db, "UPDATE strategy_positions SET quantity = -10, side = 'short' WHERE symbol = 'AAPL'")
    sql(stored.state_db, "DELETE FROM strategy_positions WHERE symbol = 'VUAG'")

    text = _get(web, "/parts/trading/paper/risk")

    assert _numbers("GBP 812.00", "GBP 30,000.00", "GBP 29,188.00") in _limit(text, "Share of AAPL")
    assert "It is a short position." in _limit(text, "Share that depends on dollars")
    assert "GBP \u2212812.00" in text


def test_without_a_rate_the_amounts_in_pounds_are_not_known(web: TestClient, stored: Account) -> None:
    sql(stored.state_db, "DELETE FROM exchange_rates")

    text = _get(web, "/parts/trading/paper/risk")

    aapl = _limit(text, "Share of AAPL")
    assert _numbers("Not known", "GBP 30,000.00", "Not known") in aapl
    assert "No exchange rate is recorded" in aapl
    assert _numbers("GBP 8,000.00", "GBP 30,000.00", "GBP 22,000.00") in _limit(text, "Share of VUAG")
    assert "GBP 812.00" not in text


@pytest.mark.parametrize("page", ["risk", "currency"])
def test_nothing_recorded_is_said_and_not_shown_as_zero(web: TestClient, page: str) -> None:
    text = _get(web, f"/trading/paper/{page}")

    assert "Not known" in text
    assert "GBP 0.00" not in text
    assert "USD 0.00" not in text


@pytest.mark.parametrize("page", ["risk", "currency"])
def test_an_unreadable_database_is_said(web: TestClient, account: Account, page: str) -> None:
    account.state_db.parent.mkdir(parents=True, exist_ok=True)
    account.state_db.write_bytes(b"this is no database" * 100)
    account.audit_db.write_bytes(b"this is no database" * 100)

    text = _get(web, f"/trading/paper/{page}")

    assert "live_state.sqlite cannot be read" in text
    assert "audit.sqlite cannot be read" in text
    assert "GBP 0.00" not in text


@pytest.mark.parametrize("page", ["risk", "currency"])
def test_databases_without_the_newer_tables(web: TestClient, stored: Account, page: str) -> None:
    sql(stored.audit_db, "DROP TABLE currency_exposure")
    sql(stored.state_db, "DROP TABLE exchange_rates")
    sql(stored.state_db, "DROP TABLE strategy_trades")

    text = _get(web, f"/trading/paper/{page}")

    assert "cannot be read" not in text
    assert "Not known" in text


@pytest.mark.parametrize("page", ["risk", "currency"])
def test_settings_that_cannot_be_read(web: TestClient, workspace: Path, stored: Account, page: str) -> None:
    (workspace / "config" / "config.yaml").write_text("risk: [", encoding="utf-8")

    text = _get(web, f"/trading/paper/{page}")

    assert "The settings of this account cannot be read." in text


# ── Currency ─────────────────────────────────────────────────────────────


def test_what_is_used_now_in_each_currency(web: TestClient, board: Dashboard, stored: Account) -> None:
    web.post("/settings/currency", data={"value": "USD"}, headers={"X-Atlas-Token": board.token})

    text = _get(web, "/parts/trading/paper/currency")

    pounds = _between(text, 'aria-label="Pounds"', "</section>")
    assert _figure("Cash at IBKR", "GBP 90,000.00") in pounds
    assert _figure("In positions", "GBP 8,000.00") in pounds
    dollars = _between(text, 'aria-label="Dollars"', "</section>")
    assert _figure("IBKR lends you", "USD 2,000.00") in dollars
    assert "A loan from IBKR costs interest." in dollars
    assert _figure("In positions", "USD 1,015.00") in dollars
    assert "so the price paid counts" in text


def test_the_strategies_and_their_currencies(web: TestClient, stored: Account) -> None:
    text = _get(web, "/parts/trading/paper/currency")

    rows = _between(text, "By strategy", "If every strategy used its whole share")
    trend = _between(rows, ">trend</a>", "</li>")
    # 25% of 100,000 pounds are 31,250 dollars.
    assert "<dd>dollars</dd></div> <div><dt>Its share</dt><dd>USD 31,250.00</dd>" in trend
    assert "<dd>USD 1,015.00</dd>" in trend
    uk = _between(rows, ">uk</a>", "</li>")
    assert "<dd>pounds</dd></div> <div><dt>Its share</dt><dd>GBP 20,000.00</dd>" in uk
    mix = rows[rows.index(">mix</a>") :]
    assert mix.count("<dt>Its share</dt><dd>either</dd>") == 2
    assert rows.count(">mix</a>") == 2


def test_if_every_strategy_used_its_whole_share(web: TestClient, stored: Account) -> None:
    text = _get(web, "/parts/trading/paper/currency")

    dollars = _need(text, "Dollars")
    # Needed: 31,250. There: a loan of 2,000 and 1,015 in positions.
    assert _figure("Needed", "USD 31,250.00") in dollars
    assert _figure("There: cash and positions", "USD \u2212985.00") in dollars
    assert _figure("Missing", "USD 32,235.00") in dollars
    assert "Dollars are short by USD 32,235.00. That is GBP 25,788.00 at the newest rate." in dollars
    assert _figure("Most in use on one day", "USD 1,015.00") in dollars
    pounds = _need(text, "Pounds")
    assert _figure("Needed", "GBP 20,000.00") in pounds
    assert _figure("Left over", "GBP 78,000.00") in pounds
    assert _figure("Most in use on one day", "GBP 8,000.00") in pounds
    assert "mix can use either currency." in text
    assert "1 pound is 1.2500 dollars" in text
    assert "not advice" in text


def test_a_shortage_without_a_rate(web: TestClient, stored: Account) -> None:
    sql(stored.state_db, "DELETE FROM exchange_rates")

    text = _get(web, "/parts/trading/paper/currency")

    # The share in dollars cannot be worked out from pounds.
    assert _figure("Needed", "Not known") in _need(text, "Dollars")
    assert _figure("Needed", "GBP 20,000.00") in _need(text, "Pounds")
    assert "No exchange rate is recorded yet." in text


def test_a_running_process_and_a_short_position(web: TestClient, running: _Client) -> None:
    running.answer = running.answer.model_copy(
        update={"strategies": [strategy("trend", positions=[_position("AAPL", "-10", "101.5", "110")])]}
    )

    text = _get(web, "/parts/trading/paper/currency")

    dollars = _between(text, 'aria-label="Dollars"', "</section>")
    assert _figure("In positions", "USD 1,100.00") in dollars
    assert "A short position counts with its full value here." in text
    # What is there: the loan, less what buying the shares back would cost.
    assert _figure("There: cash and positions", "USD \u22123,100.00") in _need(text, "Dollars")
    assert "As IBKR reports it now." in text


@pytest.mark.parametrize("content", ["strategies: {}\nrisk:\n  initial_equity: 100000\n", "strategies: ["])
def test_no_portfolio(web: TestClient, workspace: Path, stored: Account, content: str) -> None:
    (workspace / "config" / "portfolio_paper.yaml").write_text(content, encoding="utf-8")

    text = _get(web, "/parts/trading/paper/currency")

    assert "No strategy has a share" in text or "cannot be read" in text
    assert "Needed" not in text


def test_the_lines_by_day(web: TestClient, stored: Account) -> None:
    add_trade(stored.state_db, "trend", datetime.now(UTC), "SELL", 4, 120)

    dollars = web.get("/trading/paper/currency/USD/series").json()
    pounds = web.get("/trading/paper/currency/GBP/series").json()

    yesterday, now = weekdays(2, today() - timedelta(days=1))[-1], today()
    assert dollars["days"] == [yesterday.isoformat(), now.isoformat()]
    assert dollars["unit"] == "USD"
    assert [line["values"] for line in dollars["lines"]] == [[1015.0, 609.0], [-2000.0, -2000.0]]
    assert [line["values"] for line in pounds["lines"]] == [[8000.0, 8000.0], [90000.0, 90000.0]]
    table = _get(web, "/parts/trading/paper/currency/USD/table")
    assert "USD 609.00" in table
    assert "USD \u22122,000.00" in table


def test_the_share_in_positions_by_day(web: TestClient, stored: Account) -> None:
    found = web.get("/trading/paper/risk/shares").json()

    assert found["unit"] == "%"
    assert found["lines"][0]["values"] == [8.812, 8.812]
    table = _get(web, "/parts/trading/paper/risk/table")
    assert "8.81%" in table
    assert "GBP 8,812.00" in table


def test_the_lines_without_anything_recorded(web: TestClient) -> None:
    assert web.get("/trading/paper/risk/shares").json()["days"] == []
    assert web.get("/trading/paper/currency/GBP/series").json()["days"] == []
    assert "No values." in _get(web, "/parts/trading/paper/currency/USD/table")


@pytest.mark.parametrize("page", ["risk", "currency"])
def test_the_charts_stay_outside_of_the_refresh_and_every_page_has_the_links(
    web: TestClient, stored: Account, page: str
) -> None:
    text = _get(web, f"/trading/paper/{page}")

    assert "data-lines-plot" in text
    assert "data-lines-plot" not in _get(web, f"/parts/trading/paper/{page}")
    for path in ("/trading/paper", "/trading/paper/signals", "/trading/paper/strategy/trend", f"/trading/paper/{page}"):
        found = _get(web, path)
        for address in ("", "/signals", "/risk", "/currency"):
            assert f'<a href="/trading/paper{address}"' in found
    assert f'<a href="/trading/paper/{page}" aria-current="page">' in text


def test_the_overview_links_both_pages(web: TestClient, stored: Account) -> None:
    text = _get(web, "/parts/overview?mode=paper")

    assert 'href="/trading/paper/risk"' in text
    assert 'href="/trading/paper/currency"' in text


def test_names_are_text(web: TestClient, stored: Account) -> None:
    add_position(stored.state_db, "<b>x", "<i>y")
    sql(stored.state_db, "UPDATE strategy_positions SET currency = 'USD' WHERE symbol = '<i>y'")

    for page in ("risk", "currency"):
        text = _get(web, f"/trading/paper/{page}")
        assert "&lt;b&gt;x" in text
        assert "<b>x" not in text
        assert "<i>y" not in text


@pytest.mark.parametrize(
    "path",
    [
        "/trading/none/risk",
        "/trading/none/currency",
        "/parts/trading/none/risk",
        "/parts/trading/none/currency",
        "/trading/none/risk/shares",
        "/parts/trading/none/risk/table",
        "/trading/none/currency/GBP/series",
        "/trading/paper/currency/XXX/series",
        "/parts/trading/paper/currency/XXX/table",
    ],
)
def test_unknown_addresses_are_not_found(web: TestClient, path: str) -> None:
    assert web.get(path).status_code == 404


@pytest.mark.parametrize(
    ("entry", "release_readable", "share"),
    [
        ("{weight: 0.1}", True, "2.50%"),
        ("{weight: 0.1, full_weight_release: real-1}", True, "10.00%"),
        ("{weight: 0.1}", False, "10.00%"),
    ],
)
def test_the_live_currency_page_counts_the_weight_that_is_traded(
    workspace: Path, entry: str, release_readable: bool, share: str
) -> None:
    write_live(workspace, entry)
    if not release_readable:
        ReleaseStore(workspace / "research" / "strategy_registry.sqlite", "live").retire("real", "test")
    web = TestClient(create_app(load_settings(workspace / "config" / "dashboard.yaml")), base_url=BASE_URL)

    page = currency_page(web.app.state.dashboard, "live")  # type: ignore[attr-defined]

    assert [row.share for row in page.strategies if row.name == "real"] == [share]
