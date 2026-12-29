"""E6: universe strategies rebalance before the open, selling before they buy."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from src.data.historical.parquet_store import ParquetStore
from src.execution.orders import position_changes


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness

MONDAY, TUESDAY = date(2026, 12, 28), date(2026, 12, 29)
SYMBOLS = ["AAA", "BBB", "CCC", "DDD"]


class _Plan:
    """A universe strategy that wants *weights*, and remembers the data it saw."""

    def __init__(self, **weights: float) -> None:
        self.weights = weights
        self.limit_prices: dict[str, float] = {}
        self.seen: list[dict[str, date]] = []

    def __call__(self, data: dict[str, Any]) -> dict[str, Any]:
        self.seen.append({symbol: bars.index[-1].date() for symbol, bars in data.items()})
        return {
            "positions": self.weights,
            "confidence": 1.0,
            "metadata": {},
            "limit_prices": self.limit_prices,
        }


def _start(harness: Harness, plan: _Plan, *, symbols: list[str] = SYMBOLS, frequency: str = "daily") -> None:
    harness.config["risk"] |= {
        "per_strategy_max_contracts": 5_000,
        "per_strategy_max_notional_usd": 100_000,
        "max_position_size_usd": 100_000,
        "concentration_limit_pct": 100.0,
    }
    harness.add_universe_strategy("momentum", symbols, plan, frequency=frequency)
    for symbol in symbols:
        harness.broker.add_history(symbol, [100.0] * 60, MONDAY)


def _sent(harness: Harness) -> list[tuple[str, str, float, str, str]]:
    result = []
    for sim in harness.broker.sent:
        order = sim.order
        price = order.lmtPrice if order.orderType == "LMT" else 0.0
        result.append((order.action, sim.symbol, sim.quantity, f"{order.orderType} {price:g}", order.tif))
    return result


def _holdings(atlas: Atlas) -> dict[str, float]:
    return {symbol: held for symbol in SYMBOLS if (held := atlas.held("momentum", symbol))}


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(position_changes, "CANCEL_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(position_changes, "EXIT_FILL_TIMEOUT_SECONDS", 0.3)


async def _buy_first_portfolio(harness: Harness, atlas: Atlas) -> None:
    """Fill the first rebalance at the open, end the day, and stand before the next run."""
    await atlas.started()
    await atlas.until(lambda: len(harness.broker.sent) >= 2, "the first orders")
    await atlas.settle()
    harness.set_time("2026-12-29T09:30:00")
    harness.broker.open_market(**dict.fromkeys(SYMBOLS, 100.0))
    await atlas.settle()
    harness.broker.close_market()
    harness.broker.sent.clear()
    for symbol in SYMBOLS:
        harness.broker.add_history(symbol, [100.0] * 60, TUESDAY)
    harness.set_time("2026-12-30T08:59:00")


def test_rebalance_of_a_fully_invested_portfolio(harness: Harness) -> None:
    """The sells go into the auction. The buys need their money, so they follow at once after the fills."""
    plan = _Plan(AAA=0.5, BBB=0.5)
    _start(harness, plan)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 2, "the first orders")
        assert _sent(harness) == [
            ("BUY", "AAA", 500, "LMT 102", "OPG"),
            ("BUY", "BBB", 500, "LMT 102", "OPG"),
        ]
        await _buy_first_portfolio(harness, atlas)
        assert _holdings(atlas) == {"AAA": 500, "BBB": 500}

        plan.weights = {"AAA": 0.2, "CCC": 0.5}
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: len(harness.broker.sent) == 2, "the sells")
        await atlas.settle()
        # Commissions took a few dollars, so a fifth of the equity is just under 200 shares.
        assert _sent(harness) == [("SELL", "AAA", 301, "MKT 0", "OPG"), ("SELL", "BBB", 500, "MKT 0", "OPG")]
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(AAA=99.0, BBB=101.0, CCC=101.0, DDD=100.0)
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the buy")
        assert _sent(harness)[2] == ("BUY", "CCC", 499, "LMT 102", "DAY")
        await atlas.until(lambda: _holdings(atlas) == {"AAA": 199, "CCC": 499}, "the new portfolio")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script, timeout=30) == 0
    assert harness.broker.working_orders() == []
    harness.assert_consistent()
    assert harness.rows("audit", "SELECT COUNT(DISTINCT rebalance_id) FROM order_audit") == [(2,)]


def test_buys_that_fit_go_into_the_same_auction(harness: Harness) -> None:
    plan = _Plan(AAA=0.5)
    _start(harness, plan)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: harness.broker.sent, "the first order")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(**dict.fromkeys(SYMBOLS, 100.0))
        await atlas.until(lambda: _holdings(atlas) == {"AAA": 500}, "the first portfolio")
        harness.broker.close_market()
        harness.broker.sent.clear()
        for symbol in SYMBOLS:
            harness.broker.add_history(symbol, [100.0] * 60, TUESDAY)

        plan.weights = {"BBB": 0.4, "CCC": 0.4}
        plan.limit_prices = {"BBB": 97.0}
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: len(harness.broker.sent) == 2, "the orders before the open")
        await atlas.settle()
        assert _sent(harness) == [("SELL", "AAA", 500, "MKT 0", "OPG"), ("BUY", "BBB", 399, "LMT 97", "DAY")]
        harness.set_time("2026-12-30T09:30:00")
        harness.broker.open_market(**dict.fromkeys(SYMBOLS, 100.0))
        await atlas.until(lambda: atlas.held("momentum", "CCC") == 399, "the last buy")
        assert atlas.held("momentum", "BBB") == 0  # still waits for its own price
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script, timeout=30) == 0
    harness.assert_consistent()


@pytest.mark.parametrize("how", ["shutdown", "pause"])
def test_no_buys_after_the_operator_stopped_atlas(harness: Harness, caplog: pytest.LogCaptureFixture, how: str) -> None:
    plan = _Plan(AAA=0.5, BBB=0.5)
    _start(harness, plan)

    async def script(atlas: Atlas) -> None:
        await _buy_first_portfolio(harness, atlas)
        plan.weights = {"AAA": 0.5, "CCC": 0.5}
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: any(sim.symbol == "BBB" for sim in harness.broker.sent), "the sell")
        await atlas.settle()
        if how == "pause":
            atlas.execution_manager._state_persistence.transition_state("momentum", "paused", reason="operator")
            harness.set_time("2026-12-30T09:30:00")
            harness.broker.open_market(**dict.fromkeys(SYMBOLS, 100.0))
            await atlas.until(lambda: atlas.held("momentum", "BBB") == 0, "the sell's fill")
            await atlas.settle()
        await atlas.stop()

    assert harness.run(script, timeout=30) == 0
    assert "CCC" not in {sim.symbol for sim in harness.broker.sent}
    assert "before these buys of the rebalance: ['CCC']" in caplog.text
    harness.assert_consistent()


def test_symbols_without_the_last_close_are_left_alone(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    """Too few complete symbols mean no rebalance. A missing one is neither sold nor bought."""
    plan = _Plan(AAA=0.5, BBB=0.5)
    _start(harness, plan)
    harness.config["execution"]["min_fresh_data_pct"] = 75.0

    async def script(atlas: Atlas) -> None:
        await _buy_first_portfolio(harness, atlas)
        harness.broker.add_history("BBB", [100.0] * 60, MONDAY)
        plan.weights = {"AAA": 0.5}
        harness.set_time("2026-12-30T09:00:00")
        await atlas.until(lambda: len(plan.seen) == 2, "the second run")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script, timeout=30) == 0
    assert "BBB" not in {sim.symbol for sim in harness.broker.sent}
    assert plan.seen == [dict.fromkeys(SYMBOLS, MONDAY), dict.fromkeys(["AAA", "CCC", "DDD"], TUESDAY)]
    assert "not traded today: ['BBB']" in caplog.text


def test_no_rebalance_with_too_little_data(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    plan = _Plan(AAA=0.5)
    _start(harness, plan)
    for symbol in SYMBOLS[1:]:
        harness.broker.add_history(symbol, [100.0] * 60, date(2026, 12, 24))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle(0.5)
        assert plan.seen == []
        harness.set_time("2026-12-29T09:15:00")
        await atlas.until(lambda: "does not rebalance on 2026-12-29: only 1 of 4" in caplog.text, "the report")
        await atlas.stop()

    assert harness.run(script) == 0
    assert plan.seen == []
    assert harness.broker.sent == []


def test_gap_in_stored_bars_is_filled(harness: Harness) -> None:
    """Atlas was off for two weeks: every missing day is downloaded, not only the last."""
    plan = _Plan()
    _start(harness, plan, symbols=["AAA"])
    store = ParquetStore(harness.folder / "historical")
    old = _frame(date(2026, 12, 11))
    store.write(old, "AAA", "STK", "1 day")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: plan.seen, "the run")
        await atlas.stop()

    assert harness.run(script) == 0
    days = [stamp.date() for stamp in store.read("AAA", "STK", "1 day").index]
    assert days[-12:] == [date(2026, 12, day) for day in (11, 14, 15, 16, 17, 18, 21, 22, 23, 24, 25, 28)]


def _frame(last: date) -> Any:
    import pandas as pd

    index = pd.bdate_range(end=last, periods=5, tz="UTC", name="timestamp")
    return pd.DataFrame(dict.fromkeys(("open", "high", "low", "close", "volume"), 100.0), index=index)


def test_second_start_changes_nothing(harness: Harness) -> None:
    plan = _Plan(AAA=0.5, BBB=0.5)
    _start(harness, plan)
    harness.config["shutdown"]["leave_orders_on_exchange"] = True

    async def script(atlas: Atlas) -> None:
        before = len(plan.seen)
        await atlas.started()
        await atlas.until(lambda: len(plan.seen) > before, "the run")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.run(script) == 0
    assert len(harness.broker.sent) == 2
    assert len(harness.broker.working_orders()) == 2
