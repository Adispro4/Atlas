"""E7 to E12: an account in pounds that holds US stocks, through the real ``live.py``.

A pound costs 1.25 dollars unless a test moves the rate, so one dollar counts as 0.80 pounds.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
from datetime import date
from typing import TYPE_CHECKING

import live
import pytest
import yaml

from src.execution.orders import liquidation, position_changes, rates
from src.execution.orders.risk import KillSwitchMonitor
from src.execution.state import history
from src.gateway.gateway import IBKRGateway
from tests.e2e.harness import signal
from tests.e2e.sim_broker import SimPosition
from tests.unit.execution.state.test_currency_state import _VERSION_3


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness

MONDAY = date(2026, 12, 28)
RATE = 1.25
IN_POUNDS = 0.8
"""One dollar at ``RATE``."""
RISEN_RATE = 1.5625
RISEN_IN_POUNDS = 0.64
"""One dollar once the pound has risen to ``RISEN_RATE``."""


@pytest.fixture(autouse=True)
def _settings(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.broker.pound_in_dollars = RATE
    harness.config["risk"]["per_strategy_max_contracts"] = 5_000
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(liquidation, "STEP_SECONDS", 0.4)
    monkeypatch.setattr(rates, "_START_RETRY_SECONDS", 0.05)


def _in_session(harness: Harness, text: str = "2026-12-29T10:00:00") -> None:
    harness.allow_orders()
    harness.set_time(text)


def _wants_a_fifth_of_its_capital(harness: Harness) -> None:
    plan = signal(1, stop=90, goal=120) | {"capital_share": 0.2}
    harness.add_strategy("trend", lambda _data: plan)
    harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)


async def _buy(harness: Harness, atlas: Atlas, shares: int) -> None:
    """Buy AAPL at 100 dollars in the open market, once the day of the loss limit has begun."""
    await atlas.started()
    await atlas.until(lambda: atlas.daily_breaker.state, "the first equity check")  # type: ignore[union-attr]
    harness.broker.open_market(AAPL=100.0, MSFT=100.0)
    assert (await atlas.want(shares)).status == "submitted"
    await atlas.until(lambda: atlas.held("trend", "AAPL") == shares, "the entry")
    await atlas.settle()


async def _stop_at_once(atlas: Atlas) -> None:
    await atlas.started()
    await atlas.stop()


# ── E7: sizes, limits and equity are in pounds ───────────────────────────────


def test_a_share_of_capital_in_pounds_buys_more_dollar_stock(harness: Harness) -> None:
    """A fifth of 100,000 pounds is 250 shares at 80 pounds. Read as dollars it would be 200."""
    _wants_a_fifth_of_its_capital(harness)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the bracket")
        await atlas.stop()

    assert harness.run(script) == 0
    assert [(sim.order.action, sim.quantity) for sim in harness.broker.sent] == [
        ("BUY", 250),
        ("SELL", 250),
        ("SELL", 250),
    ]


def test_universe_weights_of_capital_in_pounds_buy_more_dollar_stock(harness: Harness) -> None:
    harness.config["risk"] |= {"per_strategy_max_notional": 100_000, "max_position_size": 100_000}
    symbols = ["AAA", "BBB", "CCC", "DDD"]
    plan = {"positions": {"AAA": 0.2, "BBB": 0.2}, "confidence": 1.0, "metadata": {}, "limit_prices": {}}
    harness.add_universe_strategy("momentum", symbols, lambda _data: plan)
    for symbol in symbols:
        harness.broker.add_history(symbol, [100.0] * 60, MONDAY)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 2, "the orders")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert sorted((sim.symbol, sim.quantity) for sim in harness.broker.sent) == [("AAA", 250), ("BBB", 250)]


def test_concentration_limit_is_a_share_of_equity_in_pounds(harness: Harness) -> None:
    """30% of 100,000 pounds is 375 shares at 80 pounds. In dollars it would be 300."""
    harness.config["risk"] |= {"per_strategy_max_notional": 100_000, "max_position_size": 100_000}
    _in_session(harness)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=100.0, MSFT=100.0)
        assert (await atlas.want(376, "MSFT")).rejection_reason == "concentration_limit"
        assert (await atlas.want(375)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 375, "the entry")
        await atlas.stop()

    assert harness.run(script) == 0


@pytest.mark.parametrize("setting", ["per_strategy_max_notional", "max_position_size"])
def test_largest_order_is_an_amount_in_pounds(harness: Harness, setting: str) -> None:
    """20,000 pounds is 250 shares at 80 pounds. In dollars it would be 200."""
    harness.config["risk"][setting] = 20_000
    _in_session(harness)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=100.0)
        await atlas.want(400)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 250, "the entry")
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.broker.position("AAPL") == 250


def test_capital_of_a_strategy_is_counted_in_pounds(harness: Harness) -> None:
    """A fifth of 100,000 pounds pays for 250 shares, not for 251."""
    harness.allow_orders(weight=0.2)
    harness.set_time("2026-12-29T10:00:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=100.0, MSFT=100.0)
        assert (await atlas.want(251, "MSFT")).rejection_reason == "insufficient_capital"
        assert (await atlas.want(250)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 250, "the entry")
        await atlas.stop()

    assert harness.run(script) == 0


def test_equity_counts_dollar_profit_and_commissions_in_pounds(harness: Harness) -> None:
    _in_session(harness)

    async def script(atlas: Atlas) -> None:
        await _buy(harness, atlas, 100)
        assert await atlas.equity() == pytest.approx(100_000 - 1 * IN_POUNDS)
        harness.broker.trade("AAPL", 110.0)
        await atlas.settle()
        assert await atlas.equity() == pytest.approx(100_000 + 100 * 10 * IN_POUNDS - 1 * IN_POUNDS)
        await atlas.stop()

    assert harness.run(script) == 0


# ── E8: no rate, and an old one ──────────────────────────────────────────────


def test_no_start_without_any_rate(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    _wants_a_fifth_of_its_capital(harness)
    harness.broker.pound_in_dollars = None

    assert harness.run(_stop_at_once) == 1
    assert harness.broker.sent == []
    assert "Refusing to start: IBKR sent no exchange rate between GBP and USD" in caplog.text


def test_saved_rate_values_positions_when_ibkr_sends_none(harness: Harness) -> None:
    _in_session(harness)

    async def buy(atlas: Atlas) -> None:
        await _buy(harness, atlas, 100)
        await atlas.stop()

    async def restart(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.trade("AAPL", 110.0)
        await atlas.settle()
        assert await atlas.equity() == pytest.approx(100_000 + 100 * 10 * IN_POUNDS - 1 * IN_POUNDS)
        await atlas.stop()

    assert harness.run(buy) == 0
    harness.broker.pound_in_dollars = None
    assert harness.run(restart) == 0


@pytest.mark.parametrize(
    ("later", "refused"),
    [("2026-12-31T10:00:00", False), ("2027-01-04T10:00:00", True)],
    ids=["two-days", "six-days"],
)
def test_an_old_rate_stops_entries_and_not_exits(
    harness: Harness, caplog: pytest.LogCaptureFixture, later: str, refused: bool
) -> None:
    _in_session(harness)

    async def buy(atlas: Atlas) -> None:
        await _buy(harness, atlas, 100)
        await atlas.stop()

    async def restart(atlas: Atlas) -> None:
        await atlas.started()
        entry = await atlas.want(10, "MSFT")
        if refused:
            assert entry.rejection_reason == "exchange_rate_too_old"
            assert (await atlas.want(200)).rejection_reason == "exchange_rate_too_old", "adding is an entry"
        else:
            assert entry.status == "submitted"
        assert (await atlas.want(0)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the exit")
        await atlas.stop()

    assert harness.run(buy) == 0
    harness.broker.pound_in_dollars = None
    harness.set_time(later)
    assert harness.run(restart) == 0
    assert harness.broker.position("AAPL") == 0
    assert any(sim.symbol == "MSFT" for sim in harness.broker.sent) is not refused
    assert ("the exchange rate is too old" in caplog.text) is refused


# ── E9: the rate moves while a position in dollars is held ───────────────────


@pytest.fixture
def moving_rate(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> Harness:
    """Holds nothing yet. The hourly refresh and the loss checks look at the test clock often."""
    monkeypatch.setattr(rates, "_REFRESH_SECONDS", 0.1)
    monkeypatch.setitem(KillSwitchMonitor.__init__.__kwdefaults__, "evaluation_interval_seconds", 1.0)
    _in_session(harness)
    return harness


async def _rate_moves(harness: Harness, atlas: Atlas, rate: float, when: str) -> None:
    """An hour passes and the pound now costs *rate* dollars. Atlas asks again by itself."""
    harness.broker.pound_in_dollars = rate
    harness.set_time(when)
    await atlas.until(
        lambda: float(harness.rows("live_state", "SELECT rate FROM exchange_rates")[0][0]) == rate,
        "the new rate",
    )


def test_a_move_of_the_rate_changes_equity_until_the_position_is_closed(moving_rate: Harness) -> None:
    harness = moving_rate
    # 250 shares bought for 25,000 dollars lose their value in pounds, at an unchanged price.
    open_result = 250 * 100 * (RISEN_IN_POUNDS - IN_POUNDS) - 1 * IN_POUNDS
    closed_result = open_result - 1 * RISEN_IN_POUNDS

    async def move(atlas: Atlas) -> None:
        await _buy(harness, atlas, 250)
        assert await atlas.equity() == pytest.approx(100_000 - 1 * IN_POUNDS)
        await _rate_moves(harness, atlas, RISEN_RATE, "2026-12-29T11:00:00")
        assert await atlas.equity() == pytest.approx(100_000 + open_result)
        await atlas.stop()

    async def close(atlas: Atlas) -> None:
        await atlas.started()
        assert await atlas.equity() == pytest.approx(100_000 + open_result), "the restart changes nothing"
        assert (await atlas.want(0)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the exit")
        await atlas.settle()
        assert await atlas.equity() == pytest.approx(100_000 + closed_result)
        await _rate_moves(harness, atlas, 2.0, "2026-12-30T12:00:00")
        assert await atlas.equity() == pytest.approx(100_000 + closed_result)
        await atlas.stop()

    async def after(atlas: Atlas) -> None:
        await atlas.started()
        assert await atlas.equity() == pytest.approx(100_000 + closed_result)
        await atlas.stop()

    # Restarts on a later day, so that TWS reports no execution again. See the next test for the same day.
    assert harness.run(move) == 0
    harness.set_time("2026-12-30T10:00:00")
    assert harness.run(close) == 0
    harness.set_time("2026-12-31T10:00:00")
    assert harness.run(after) == 0
    harness.assert_consistent()


@pytest.mark.parametrize("how", ["restart", "reconnect"])
def test_a_commission_keeps_the_rate_of_its_fill_when_tws_reports_it_again(
    moving_rate: Harness, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """TWS sends the executions of today, with their commissions, after a restart and after a reconnection."""
    harness = moving_rate
    monkeypatch.setattr(IBKRGateway, "_RTH_BACKOFF_DELAYS", (0.3,))
    stored = "SELECT commission_gbp FROM strategy_trades"

    async def buy(atlas: Atlas) -> None:
        await _buy(harness, atlas, 250)
        assert harness.rows("live_state", stored) == [(IN_POUNDS,)]
        await _rate_moves(harness, atlas, RISEN_RATE, "2026-12-29T11:00:00")
        if how == "reconnect":
            asked = harness.broker.calls.count("reqExecutions")
            harness.broker.drop_connection()
            await atlas.until(lambda: harness.broker.calls.count("reqExecutions") > asked, "the reconciliation")
            await atlas.settle(1)
            assert harness.rows("live_state", stored) == [(IN_POUNDS,)]
        await atlas.stop()

    async def restart(atlas: Atlas) -> None:
        await atlas.started()
        assert harness.rows("live_state", stored) == [(IN_POUNDS,)]
        await atlas.stop()

    assert harness.run(buy) == 0
    if how == "restart":
        assert harness.run(restart) == 0


@pytest.mark.parametrize(("rate", "halted"), [(1.2625, False), (RISEN_RATE, True)], ids=["small", "large"])
def test_a_move_of_the_rate_can_reach_the_daily_loss_limit(moving_rate: Harness, rate: float, halted: bool) -> None:
    """The limit is 3,000 pounds. The small move loses about 200, the large one 4,000."""
    harness = moving_rate
    harness.config["risk"]["daily_loss_limit"] = 3_000

    async def script(atlas: Atlas) -> None:
        await _buy(harness, atlas, 250)
        await _rate_moves(harness, atlas, rate, "2026-12-29T11:00:00")
        await atlas.settle(1.5)  # longer than one loss check
        assert atlas.daily_breaker is not None
        assert atlas.daily_breaker.is_halted is halted
        entry = await atlas.want(10, "MSFT")
        assert entry.rejection_reason == ("daily_halt_active" if halted else None)
        assert len(harness.broker.working_orders("AAPL")) == 2, "stop and target stay"
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.broker.position("AAPL") == 250
    assert not (harness.folder / "data/KILLSWITCH_PAPER").exists()


def test_a_move_of_the_rate_can_pull_the_kill_switch(moving_rate: Harness) -> None:
    harness = moving_rate
    harness.config["risk"]["kill_switch_max_drawdown_pct"] = 2.0

    async def script(atlas: Atlas) -> None:
        await _buy(harness, atlas, 250)
        harness.broker.pound_in_dollars = RISEN_RATE
        harness.set_time("2026-12-29T11:00:00")
        await atlas.until(lambda: atlas.kill_switch_event.is_set(), "the kill switch")

    assert harness.run(script, timeout=30) == 1
    assert harness.broker.position("AAPL") == 0
    assert harness.broker.working_orders() == []
    assert (harness.folder / "data/KILLSWITCH_PAPER").exists()
    harness.assert_consistent()


# ── E11: the same days in pounds and in dollars ──────────────────────────────


@pytest.fixture
def recording(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> Harness:
    """Equity and exposure are recorded often."""
    monkeypatch.setattr(history, "EQUITY_INTERVAL_SECONDS", 0.1)
    _in_session(harness)
    return harness


def test_each_day_has_its_equity_in_pounds_and_in_dollars(recording: Harness) -> None:
    """250 shares bought at 100 and 1.25. The next day, at 115 and 1.5625, 100 of them are sold."""
    harness = recording
    # The second day loses more than 5% of the peak in pounds.
    harness.config["risk"]["kill_switch_max_drawdown_pct"] = 50.0

    async def first_day(atlas: Atlas) -> None:
        await _buy(harness, atlas, 250)
        harness.broker.trade("AAPL", 110.0)
        await atlas.settle(0.6)
        await atlas.stop()

    async def second_day(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.trade("AAPL", 115.0)
        await atlas.settle()
        assert (await atlas.want(150, goal=130)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 150, "the sale")
        await atlas.settle(0.6)
        await atlas.stop()

    assert harness.run(first_day) == 0
    harness.broker.pound_in_dollars = RISEN_RATE
    harness.set_time("2026-12-30T10:00:00")
    assert harness.run(second_day) == 0

    columns = "session_date, currency, initial_equity, price_pnl, currency_pnl, commission, equity"
    rows = harness.rows("audit", f"SELECT {columns} FROM portfolio_equity ORDER BY session_date, currency")  # noqa: S608
    dollars = 100_000 * RATE
    price_pounds = 250 * 15 * IN_POUNDS  # the price gain at the rate of the entry
    currency_pounds = 250 * 115 * (RISEN_IN_POUNDS - IN_POUNDS)  # the value at the change of the rate
    paid_pounds = 1 * IN_POUNDS + 1 * RISEN_IN_POUNDS
    expected = [
        ("2026-12-29", "GBP", 100_000, 250 * 10 * IN_POUNDS, 0, IN_POUNDS),
        ("2026-12-29", "USD", dollars, 250 * 10, 0, 1),
        ("2026-12-30", "GBP", 100_000, price_pounds, currency_pounds, paid_pounds),
        ("2026-12-30", "USD", dollars, 250 * 15, 0, 2),
    ]
    assert [row[:2] for row in rows] == [row[:2] for row in expected]
    for row, (*_, initial, price, currency, commission) in zip(rows, expected, strict=True):
        equity = initial + price + currency - commission
        assert row[2:] == pytest.approx((initial, price, currency, commission, equity), abs=1e-6), row[:2]

    columns = "session_date, currency, realized_pnl, unrealized_pnl, price_pnl, currency_pnl, commission"
    strategy = harness.rows("audit", f"SELECT {columns} FROM strategy_equity ORDER BY session_date, currency")  # noqa: S608
    sold, kept = 100, 150
    per_share = {"GBP": 15 * IN_POUNDS + 115 * (RISEN_IN_POUNDS - IN_POUNDS), "USD": 15}
    for day, view, realized, unrealized, price, currency, commission in strategy:
        [(total_price, total_currency, paid)] = [
            (p, c, fee) for when, other, _, p, c, fee, _equity in rows if (when, other) == (day, view)
        ]
        assert (price, currency, commission) == pytest.approx((total_price, total_currency, paid), abs=1e-6)
        assert price + currency == pytest.approx(realized + unrealized, abs=1e-6)
        if day == "2026-12-30":
            assert (realized, unrealized) == pytest.approx((sold * per_share[view], kept * per_share[view]))
    assert len(strategy) == 4


def _exposures(harness: Harness) -> list[tuple[str, str, float, float, float | None]]:
    query = "SELECT strategy_name, currency, exposure_gbp, exposure_usd, cash FROM currency_exposure "
    return harness.rows("audit", query + "ORDER BY strategy_name, currency")  # type: ignore[return-value]


def test_a_us_stock_shows_as_dollar_exposure_until_it_is_sold(recording: Harness) -> None:
    """250 shares at 100 dollars are 20,000 pounds. The dollars they cost are borrowed."""
    harness = recording
    harness.broker.cash = {"GBP": 100_000.0, "USD": -25_000.0}

    async def script(atlas: Atlas) -> None:
        await _buy(harness, atlas, 250)
        await atlas.settle(0.6)
        assert _exposures(harness) == [
            ("", "GBP", 0.0, 0.0, 100_000.0),
            ("", "USD", 20_000.0, 25_000.0, -25_000.0),
            ("trend", "USD", 20_000.0, 25_000.0, None),
        ]
        assert (await atlas.want(0)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the exit")
        await atlas.settle(0.6)
        assert _exposures(harness) == [
            ("", "GBP", 0.0, 0.0, 100_000.0),
            ("", "USD", 0.0, 0.0, -25_000.0),
        ]
        await atlas.stop()

    assert harness.run(script) == 0


def test_a_loan_in_dollars_is_warned_about_when_it_begins(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    harness.broker.cash = {"GBP": 100_000.0, "USD": -25_000.0}

    def warnings() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.getMessage().startswith("The account owes")]

    async def report(atlas: Atlas, dollars: float) -> None:
        harness.broker.cash["USD"] = dollars
        harness.broker.send_marks()
        await atlas.settle()

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        for dollars in (-25_000.0, -25_000.0, -30_000.0):
            await report(atlas, dollars)
        assert len(warnings()) == 1
        assert warnings()[0].startswith("The account owes 25000.0 USD")
        await report(atlas, 0.0)
        assert len(warnings()) == 1
        await report(atlas, -5.0)
        assert len(warnings()) == 2
        assert warnings()[1].startswith("The account owes 5.0 USD")
        await atlas.stop()

    assert harness.run(script) == 0


def test_currency_risk_is_logged_once_a_day(recording: Harness, caplog: pytest.LogCaptureFixture) -> None:
    """20,000 pounds of 99,999.20 are 20.0%. 1% of them are 200 pounds, 5% are 1,000."""
    harness = recording
    caplog.set_level(logging.INFO)
    line = (
        "Currency risk: 20000 GBP, 20.0% of equity, depends on USD. If USD moves by 1% that is 200 GBP, by 5% 1000 GBP."
        " Cash of 0 USD is not counted."
    )

    def lines() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Currency risk:")]

    async def buy(atlas: Atlas) -> None:
        await _buy(harness, atlas, 250)
        await atlas.stop()

    async def later(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle(0.8)  # several records
        assert lines() == [line]
        harness.set_time("2026-12-31T10:00:00")
        await atlas.until(lambda: len(lines()) > 1, "the line of the next day")
        await atlas.settle(0.8)
        assert lines() == [line, line]
        await atlas.stop()

    assert harness.run(buy) == 0
    harness.set_time("2026-12-30T10:00:00")
    caplog.clear()
    assert harness.run(later) == 0


# ── E10: the limit on one foreign currency ───────────────────────────────────


@pytest.mark.parametrize("limit", [None, 25.0], ids=["off", "set"])
def test_the_currency_limit_counts_working_entries(harness: Harness, limit: float | None) -> None:
    """25% of 100,000 pounds: 200 waiting shares are 16,000, so 112 more fit and 113 do not."""
    harness.config["risk"]["max_currency_exposure_pct"] = limit
    _in_session(harness)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        assert (await atlas.want(200, price=100)).status == "submitted"  # the market is not open: it waits
        assert atlas.held("trend", "AAPL") == 0
        second = await atlas.want(113, "MSFT", price=100)
        if limit is None:
            assert second.status == "submitted"
        else:
            assert second.rejection_reason == "currency_exposure_limit"
            assert (await atlas.want(112, "MSFT", price=100)).status == "submitted"
        await atlas.stop()

    assert harness.run(script) == 0


def test_above_the_currency_limit_entries_are_refused_and_exits_pass(harness: Harness) -> None:
    """250 shares are 20% of equity, bought before a limit of 5% was set."""
    _in_session(harness)

    def to(atlas: Atlas, state: str) -> None:
        """Pause or resume, as the operator does around a change of limits."""
        assert atlas.shutdown_manager is not None
        atlas.shutdown_manager._state_persistence.transition_state("trend", state, reason="operator")

    async def buy(atlas: Atlas) -> None:
        await _buy(harness, atlas, 250)
        to(atlas, "paused")
        await atlas.stop()

    async def limited(atlas: Atlas) -> None:
        await atlas.started()
        assert (await atlas.want(10, "MSFT")).rejection_reason == "the strategy is paused"
        to(atlas, "active")
        assert (await atlas.want(10, "MSFT")).rejection_reason == "currency_exposure_limit"
        assert (await atlas.want(260)).rejection_reason == "currency_exposure_limit", "adding is an entry"
        assert (await atlas.want(100)).status == "submitted", "a reduction passes"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the reduction")
        await atlas.settle()
        assert (await atlas.want(0)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the exit")
        await atlas.stop()

    assert harness.run(buy) == 0
    harness.config["risk"]["max_currency_exposure_pct"] = 5.0
    harness.set_time("2026-12-30T10:00:00")
    assert harness.run(limited) == 0
    assert harness.broker.position("AAPL") == 0
    assert not any(sim.symbol == "MSFT" for sim in harness.broker.sent)


# ── A database from when everything was in dollars ───────────────────────────


def test_a_database_in_dollars_starts_again_in_pounds(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    """Its peak of 123,456 and its day start of 120,000 dollars would look like a large loss in pounds."""
    then = 1.6  # dollars per pound when the 100 shares were bought at 100
    (harness.folder / "data").mkdir()
    database = sqlite3.connect(harness.folder / "data/live_state.sqlite")
    database.executescript(_VERSION_3)
    database.execute(
        "INSERT INTO strategy_trades (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, "
        "commission, exec_id) VALUES ('trend', 'AAPL', '2026-12-01T15:00:00+00:00', 'BUY', 100, 100, 1, 1, 'old.01')"
    )
    database.execute(
        "INSERT INTO strategy_positions (strategy_name, symbol, side, quantity, avg_entry_price, entry_time, "
        "last_update_time, perm_id) VALUES ('trend', 'AAPL', 'LONG', 100, 100, '2026-12-01T15:00:00+00:00', "
        "'2026-12-01T15:00:00+00:00', 1)"
    )
    database.commit()
    database.close()
    harness.broker.positions["AAPL"] = SimPosition(100, 100.0)
    harness.broker.prices["AAPL"] = 100.0
    harness.broker.past_pound_in_dollars[date(2026, 12, 1)] = then
    _in_session(harness)
    equity = 100_000 + 100 * 100 / RATE - 100 * 100 / then - 1 / then

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=100.0, MSFT=100.0)
        await atlas.settle(1.5)
        assert await atlas.equity() == pytest.approx(equity)
        assert (await atlas.want(10, "MSFT")).status == "submitted"
        await atlas.stop()

    assert harness.run(script) == 0
    [(trade_rate, commission)] = harness.rows(
        "live_state", "SELECT gbp_rate, commission_gbp FROM strategy_trades WHERE symbol = 'AAPL'"
    )
    assert (trade_rate, commission) == pytest.approx((1 / then, 1 / then))
    [(currency, peak)] = harness.rows("live_state", "SELECT base_currency, high_water_mark_equity FROM session_state")
    assert currency == "GBP"
    assert float(peak) == pytest.approx(equity, abs=10)  # the MSFT entry may have filled, with its commission
    assert not (harness.folder / "data/KILLSWITCH_PAPER").exists()
    assert "The base currency is now GBP and was USD" in caplog.text


# ── E12: what stops a start ──────────────────────────────────────────────────


def test_no_start_on_an_account_in_another_currency(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    _wants_a_fifth_of_its_capital(harness)
    harness.broker.base_currency = "USD"

    assert harness.run(_stop_at_once) == 1
    assert harness.broker.sent == []
    assert "risk.base_currency is GBP, and the base currency of the IBKR account is USD" in caplog.text


def test_no_start_when_ibkr_does_not_say_the_account_currency(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(live, "_ACCOUNT_CURRENCY_TIMEOUT_SECONDS", 0.3)
    _wants_a_fifth_of_its_capital(harness)
    harness.broker.faults.no_account_values = True

    assert harness.run(_stop_at_once) == 1
    assert harness.broker.sent == []
    assert "IBKR did not say what the base currency of the account is" in caplog.text


@pytest.mark.parametrize("setting", ["initial_equity", "daily_loss_limit"])
def test_no_connection_without_every_amount_in_the_config(
    harness: Harness, caplog: pytest.LogCaptureFixture, setting: str
) -> None:
    del harness.config["risk"][setting]

    assert harness.run(_stop_at_once) == 1
    assert harness.broker.calls == []
    assert f"Refusing to start: the config does not say risk.{setting}. Amounts are in GBP." in caplog.text


def test_settings_in_dollars_are_refused_by_name(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    names = [
        "initial_equity",
        "daily_loss_limit",
        "max_position_size",
        "per_strategy_max_notional",
        "margin_excess_liquidity_floor",
    ]
    for name in names:
        harness.config["risk"][f"{name}_usd"] = harness.config["risk"].pop(name)
    path = harness.folder / "config.yaml"
    path.write_text(yaml.safe_dump(harness.config), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["live.py", "--config", str(path)])

    with pytest.raises(SystemExit) as ended:
        live.main()

    assert ended.value.code == 1
    for name in names:
        assert f"{name}_usd" in caplog.text
    assert harness.broker.calls == []


# ── A position on a listing in another currency ──────────────────────────────


@pytest.mark.parametrize("currency", ["USD", "EUR"])
def test_a_position_in_another_currency_is_not_adopted(
    harness: Harness, caplog: pytest.LogCaptureFixture, currency: str
) -> None:
    """Atlas trades AAPL in USD. The same ticker held in EUR is something else."""
    harness.config["risk"]["reconciliation_policy"] = "auto_adopt"
    harness.allow_orders()
    harness.broker.positions["AAPL"] = SimPosition(100, 90.0)
    harness.broker.prices["AAPL"] = 90.0
    harness.broker.position_currencies["AAPL"] = currency

    code = harness.run(_stop_at_once)

    adopted = harness.rows("live_state", "SELECT symbol, quantity, currency FROM strategy_positions")
    assert harness.broker.sent == []
    if currency == "USD":
        assert (code, adopted) == (0, [("AAPL", 100.0, "USD")])
    else:
        assert (code, adopted) == (1, [])
        assert "Cannot adopt the position in AAPL in EUR: Atlas trades it in USD" in caplog.text


@pytest.mark.parametrize("policy", ["auto_adopt", "halt_and_alert"])
def test_a_conversion_made_in_tws_is_no_position(harness: Harness, policy: str) -> None:
    """TWS lists converted money among the positions, as so many "shares" of GBP in USD."""
    harness.config["risk"]["reconciliation_policy"] = policy
    harness.broker.converted["GBP"] = -10_000.0

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.converted["GBP"] = -20_000.0  # another one while Atlas runs
        await atlas.settle(1.0)
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.broker.sent == []
    assert harness.rows("live_state", "SELECT symbol, quantity FROM strategy_positions") == []
