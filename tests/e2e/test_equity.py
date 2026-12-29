"""Equity: realised and unrealised profit, commissions, and restarts."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from src.core.contracts import EquityContract
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from src.execution.orders.execution import OrderResult
    from tests.e2e.harness import Atlas, Harness


def test_equity_is_the_same_before_and_after_a_restart(harness: Harness) -> None:
    seen: list[float] = []

    async def trade(atlas: Atlas) -> None:
        await atlas.started()
        broker = harness.broker
        broker.open_market(AAPL=100.0, MSFT=200.0)
        await atlas.place(broker, "BUY", 100, "AAPL", 100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the first buy")
        assert await atlas.equity() == 100_000 - 1, "buying does not change equity, apart from the commission"

        broker.trade("AAPL", 160.0)
        await atlas.place(broker, "SELL", 100, "AAPL", 160.0)
        await atlas.place(broker, "BUY", 50, "MSFT", 200.0)
        await atlas.until(lambda: atlas.held("trend", "MSFT") == 50, "the second buy")
        broker.trade("MSFT", 210.0)
        await atlas.settle()
        seen.append(await atlas.equity())
        await atlas.stop()

    async def restart(atlas: Atlas) -> None:
        await atlas.started()
        seen.append(await atlas.equity())
        assert atlas.shutdown_manager is not None
        allocator = atlas.shutdown_manager._capital_allocator
        assert float(allocator._account_equity or 0) == seen[-1], "strategies know the equity before they activate"
        await atlas.settle(1)
        await atlas.stop()

    assert harness.run(trade) == 0
    assert harness.run(restart) == 0
    assert seen == [pytest.approx(100_000 + 6_000 + 500 - 3)] * 2
    harness.assert_consistent()


def test_changing_the_starting_equity_is_not_a_loss(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle(0.5)
        await atlas.stop()

    assert harness.run(script) == 0
    harness.config["risk"]["initial_equity_usd"] = 50_000.0
    assert harness.run(script) == 0
    assert harness.rows("live_state", "SELECT high_water_mark_equity FROM session_state") == [("50000.0",)]


def test_daily_halt_cancels_entries_and_survives_a_restart(harness: Harness) -> None:
    """E7: stops and targets stay, exits stay possible, and a restart does not lift the halt."""
    harness.config["risk"].update(daily_loss_limit_usd=500, per_strategy_max_notional_usd=50_000)
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}
    harness.set_time("2026-12-29T10:00:00")

    async def submit(atlas: Atlas, target: float, symbol: str = "AAPL", **kwargs: Any) -> OrderResult:
        assert atlas.execution_manager is not None
        return await atlas.execution_manager.submit_signal(
            strategy_name="trend",
            signal=signal(target, stop=80, goal=130, **kwargs),
            contract=EquityContract(symbol=symbol),
            last_price=100.0,
            bar_close_time=datetime.now(UTC),
            timeframe="1 day",
        )

    async def lose(atlas: Atlas) -> None:
        await atlas.started()
        broker = harness.broker
        broker.open_market(AAPL=100.0, MSFT=100.0)
        assert (await submit(atlas, 100)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 100, "the entry")
        broker.trade("MSFT", 100.4)
        assert (await submit(atlas, 100, "MSFT", price=100.0)).status == "submitted"
        await atlas.settle()
        assert len(broker.working_orders("MSFT")) == 3

        assert atlas.shutdown_manager is not None
        monitor = atlas.shutdown_manager._kill_switch_monitor
        broker.trade("AAPL", 94.0)
        await atlas.settle()
        await monitor._evaluate_drawdown(Decimal(str(await atlas.equity())))
        await atlas.until(lambda: not broker.working_orders("MSFT"), "the working entry to be cancelled")
        assert len(broker.working_orders("AAPL")) == 2, "stop and target stay"
        assert (await submit(atlas, 100, "MSFT")).rejection_reason == "daily_halt_active"
        await atlas.stop()

    async def restart(atlas: Atlas) -> None:
        await atlas.started()
        assert (await submit(atlas, 100, "MSFT")).rejection_reason == "daily_halt_active"
        await atlas.stop()

    async def next_day(atlas: Atlas) -> None:
        await atlas.started()
        assert (await submit(atlas, 50, "MSFT")).status == "submitted"
        await atlas.stop()

    assert harness.run(lose) == 0
    assert harness.run(restart) == 0
    harness.set_time("2026-12-30T10:30:00")
    assert harness.run(next_day) == 0
    harness.assert_consistent()
