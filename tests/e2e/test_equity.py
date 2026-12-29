"""Equity: realised and unrealised profit, commissions, and restarts."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest


if TYPE_CHECKING:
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
