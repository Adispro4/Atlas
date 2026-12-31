"""What strategies wanted and what the account was worth is kept for later."""

from __future__ import annotations

import sqlite3
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from src.execution.orders import position_changes
from src.execution.state import history
from src.execution.state.history import EquityRecorder, HistoryStore
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from decimal import Decimal

    from tests.e2e.harness import Atlas, Harness

MONDAY = date(2026, 12, 28)


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(history, "EQUITY_INTERVAL_SECONDS", 0.1)


def _signals(harness: Harness, columns: str = "strategy_name, symbol, target_quantity, outcome, reason") -> list[Any]:
    return harness.rows("audit", f"SELECT {columns} FROM strategy_signals ORDER BY id")  # noqa: S608 — column names from this file


def _raises(_data: Any) -> dict[str, Any]:
    raise RuntimeError("no idea")


def test_a_signal_can_be_followed_to_its_fill(harness: Harness) -> None:
    harness.add_strategy("trend", lambda _data: signal(10, stop=90, goal=120, price=101))
    harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the orders")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=101.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    columns = "symbol, signal, target_quantity, limit_price, stop_price, target_price, last_price, outcome, reason"
    assert _signals(harness, columns) == [("AAPL", 1, 10.0, 101.0, 90.0, 120.0, 100.0, "submitted", None)]
    entry = harness.rows(
        "audit",
        "SELECT s.order_id = o.order_id, o.filled_qty, o.avg_fill_price FROM strategy_signals s "
        "JOIN order_audit o ON o.rebalance_id = s.rebalance_id WHERE o.order_type = 'LMT' AND o.action = 'BUY'",
    )
    assert entry == [(1, 10.0, 101.0)]


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (lambda _data: signal(0, stop=90, goal=120, side=0), (0.0, "no_signal", None)),
        (lambda _data: signal(10, stop=90, goal=120, price=103), (10.0, "rejected", "price_cap_exceeded")),
        (lambda _data: {"signal": 7}, (None, "failed", "invalid signal")),
        (_raises, (None, "failed", "RuntimeError: no idea")),
    ],
    ids=["no signal", "risk gate", "invalid", "error"],
)
def test_why_nothing_was_sent(harness: Harness, plan: Any, expected: tuple[Any, ...]) -> None:
    harness.add_strategy("trend", plan)
    harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: _signals(harness), "the record")
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.broker.sent == []
    ((quantity, outcome, reason),) = _signals(harness, "target_quantity, outcome, reason")
    assert (quantity or None, outcome) == (expected[0] or None, expected[1])
    if expected[2] is None:
        assert reason is None
    elif expected[1] == "rejected":
        gate = harness.rows("live_state", "SELECT gate_number, reason FROM risk_events WHERE gate_number > 0")
        assert gate == [(8, reason)]
    else:
        assert reason.startswith(expected[2])


def test_a_run_without_data_is_recorded_as_missed(harness: Harness) -> None:
    harness.add_strategy("trend", lambda _data: signal(10, stop=90, goal=120))
    harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 24))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle()
        harness.set_time("2026-12-29T09:16:00")
        await atlas.until(lambda: _signals(harness), "the record")
        await atlas.stop()

    assert harness.run(script) == 0
    assert _signals(harness) == [("trend", "AAPL", None, "missed", "IBKR has no daily bar for 2026-12-28")]


def test_a_rebalance_records_every_order(harness: Harness) -> None:
    """The second rebalance sells first, and its buy waits for the money."""
    weights = {"AAA": 0.5, "BBB": 0.5}
    harness.config["risk"] |= {
        "per_strategy_max_contracts": 5_000,
        "per_strategy_max_notional": 100_000,
        "max_position_size": 100_000,
        "concentration_limit_pct": 100.0,
    }
    symbols = ["AAA", "BBB", "CCC"]
    harness.add_universe_strategy(
        "momentum", symbols, lambda _data: {"positions": dict(weights), "confidence": 1.0, "metadata": {}}
    )
    for symbol in symbols:
        harness.broker.add_history(symbol, [100.0] * 60, MONDAY)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 2, "the first orders")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAA=100.0, BBB=100.0, CCC=100.0)
        await atlas.until(lambda: atlas.held("momentum", "BBB") == 500, "the first portfolio")
        harness.broker.close_market()
        for symbol in symbols:
            harness.broker.add_history(symbol, [100.0] * 60, date(2026, 12, 29))
        weights.clear()
        weights.update(AAA=0.5, CCC=0.4)
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: len(harness.broker.sent) >= 3, "the sells")
        await atlas.settle()
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(AAA=100.0, BBB=100.0, CCC=100.0)
        await atlas.until(lambda: atlas.held("momentum", "CCC") > 0, "the buy")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    rows = _signals(harness, "symbol, outcome, strategy_type")
    assert rows[:2] == [("AAA", "submitted", "universe"), ("BBB", "submitted", "universe")]
    later = [(symbol, outcome) for symbol, outcome, _type in rows[2:]]
    assert ("BBB", "submitted") in later
    assert [outcome for symbol, outcome in later if symbol == "CCC"] == ["waiting", "submitted"]
    assert len(_signals(harness, "DISTINCT rebalance_id")) == 2


def test_equity_of_each_day_and_strategy(harness: Harness) -> None:
    harness.config["capital"]["strategy_weights"] = {"trend": 0.5, "idle": 0.25}

    async def first_day(atlas: Atlas) -> None:
        await atlas.started()
        broker = harness.broker
        broker.open_market(AAPL=100.0)
        await atlas.place(broker, "BUY", 100, "AAPL", 100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the buy")
        broker.trade("AAPL", 105.0)
        await atlas.settle()
        await atlas.stop()

    async def second_day(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle()
        await atlas.stop()

    assert harness.run(first_day) == 0
    harness.set_time("2026-12-30T10:00:00")
    assert harness.run(second_day) == 0

    portfolio = harness.rows(
        "audit", "SELECT session_date, equity, initial_equity, exposure FROM portfolio_equity WHERE currency = 'GBP'"
    )
    assert portfolio[0] == ("2026-12-29", 100_499.0, 100_000.0, 10_500.0)
    assert [row[0] for row in portfolio] == ["2026-12-29", "2026-12-30"]
    strategies = harness.rows(
        "audit",
        "SELECT strategy_name, realized_pnl, unrealized_pnl, commission, market_value, open_positions, allocated "
        "FROM strategy_equity WHERE session_date = '2026-12-29' AND currency = 'GBP' ORDER BY strategy_name",
    )
    assert strategies[0][:-1] == ("idle", 0.0, 0.0, 0.0, 0.0, 0)
    assert strategies[1][:-1] == ("trend", 0.0, 500.0, 1.0, 10_500.0, 1)
    assert strategies[1][-1] == pytest.approx(50_249.5)
    parts = harness.rows(
        "audit",
        "SELECT p.initial_equity + SUM(s.realized_pnl + s.unrealized_pnl - s.commission) - p.equity "
        "FROM portfolio_equity p JOIN strategy_equity s USING (session_date, currency) GROUP BY session_date, currency",
    )
    assert [row[0] for row in parts] == pytest.approx([0.0] * 4)


def test_nothing_is_recorded_at_the_weekend(harness: Harness) -> None:
    harness.set_time("2027-01-02T12:00:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("audit", "SELECT * FROM portfolio_equity") == []


def test_trading_goes_on_when_nothing_can_be_recorded(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    """The history tables are gone, and the equity recorder breaks."""
    harness.add_strategy("trend", lambda _data: signal(10, stop=90, goal=120))
    harness.broker.add_history("AAPL", [100.0] * 60, MONDAY)
    harness.set_time("2026-12-29T08:55:00")

    def broken(_self: EquityRecorder, _equity: Decimal) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr(EquityRecorder, "_strategies", broken)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        with sqlite3.connect(harness.folder / "data/audit.sqlite") as conn:
            conn.execute("DROP TABLE strategy_signals")
        harness.set_time("2026-12-29T09:00:00")
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the orders")
        await atlas.stop()

    assert harness.run(script) == 0


def test_no_audit_database_means_no_history() -> None:
    HistoryStore(None).record_signal("trend", "no_signal")
