"""E8: the kill switch closes every position, whoever activates it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import live
import pytest

from src.core.config import load_and_validate_config
from src.execution.orders import liquidation
from src.execution.orders.risk import KillSwitchMonitor


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from tests.e2e.harness import Atlas, Harness


@pytest.fixture(autouse=True)
def _settings(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(liquidation, "STEP_SECONDS", 0.4)
    monkeypatch.setitem(KillSwitchMonitor.__init__.__kwdefaults__, "evaluation_interval_seconds", 1.0)
    harness.config["risk"].update(kill_switch_max_drawdown_pct=2.0, per_strategy_max_contracts=1000)
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}
    harness.set_time("2026-12-29T10:00:00")


def _run_with_250_shares(harness: Harness, then: Callable[[Atlas], Awaitable[Any]]) -> int:
    """Buy 250 AAPL at 100 with a stop at 90, carry on with *then*, and wait for the process to end."""

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=100.0)
        assert (await atlas.want(250)).status == "submitted"
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 250, "the entry")
        await atlas.settle()
        harness.broker.sent.clear()
        await then(atlas)

    return harness.run(script, timeout=30)


def _pull(harness: Harness) -> None:
    (harness.folder / "data/KILLSWITCH_PAPER").touch()


def _sent(harness: Harness) -> list[tuple[str, float, str, float]]:
    return [(sim.order.action, sim.quantity, sim.order.orderType, sim.order.lmtPrice) for sim in harness.broker.sent]


def test_loss_reaches_the_limit(harness: Harness) -> None:
    async def lose(_atlas: Atlas) -> None:
        harness.broker.trade("AAPL", 91.0)

    assert _run_with_250_shares(harness, lose) == 1
    assert _sent(harness) == [("SELL", 250, "LMT", 90.09)]
    assert harness.broker.position("AAPL") == 0
    assert harness.broker.working_orders() == [], "the stop and target are cancelled"
    assert (harness.folder / "data/KILLSWITCH_PAPER").exists()
    harness.assert_consistent()

    with pytest.raises(SystemExit):
        live._check_kill_switch(load_and_validate_config(harness.folder / "config.yaml"))


def test_event_set_by_other_code_liquidates_too(harness: Harness) -> None:
    async def set_event(atlas: Atlas) -> None:
        atlas.kill_switch_event.set()

    assert _run_with_250_shares(harness, set_event) == 1
    assert harness.broker.position("AAPL") == 0
    assert (harness.folder / "data/KILLSWITCH_PAPER").exists()


def test_stale_price_is_chased(harness: Harness) -> None:
    """Atlas knows a price of 100. The market is at 96, below the first two limits."""

    async def crash(_atlas: Atlas) -> None:
        harness.broker.prices["AAPL"] = 96.0
        _pull(harness)

    assert _run_with_250_shares(harness, crash) == 1
    assert _sent(harness)[0][:3] == ("SELL", 250, "LMT")
    assert harness.broker.moved_limits == [("AAPL", 97.0), ("AAPL", 95.0)]
    assert harness.broker.position("AAPL") == 0
    assert [fill.price for fill in harness.broker.fills][-1] == 96.0, "a wide limit does not cost more"
    harness.assert_consistent()


def test_unfilled_order_keeps_working_and_is_reported(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    async def crash(_atlas: Atlas) -> None:
        harness.broker.prices["AAPL"] = 80.0
        _pull(harness)

    assert _run_with_250_shares(harness, crash) == 1
    assert "positions still open: ['trend/AAPL 250" in caplog.text
    (order,) = harness.broker.working_orders()
    assert (order.order.lmtPrice, order.order.tif) == (95.0, "GTC")


def test_stop_that_fills_during_the_cancel_is_not_sold_again(harness: Harness) -> None:
    async def crash(_atlas: Atlas) -> None:
        harness.broker.faults.fill_when_cancelled = True
        _pull(harness)

    assert _run_with_250_shares(harness, crash) == 1
    assert harness.broker.position("AAPL") == 0
    assert harness.broker.sent == []


def test_while_the_market_is_closed(harness: Harness) -> None:
    """Nobody moves the limit until the open, so the order starts at the widest step."""

    async def close(_atlas: Atlas) -> None:
        harness.broker.close_market()
        harness.set_time("2026-12-29T18:00:00")
        _pull(harness)

    assert _run_with_250_shares(harness, close) == 1
    assert _sent(harness) == [("SELL", 250, "LMT", 95.0)]
    assert harness.broker.moved_limits == []
    harness.broker.open_market(AAPL=96.0)
    assert harness.broker.position("AAPL") == 0


def test_without_a_connection_the_stops_stay(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    async def disconnect(atlas: Atlas) -> None:
        harness.broker.faults.refuse_connections = True
        harness.broker.drop_connection()
        await atlas.until(lambda: not atlas.gateway.is_connected, "the disconnect")
        _pull(harness)

    assert _run_with_250_shares(harness, disconnect) == 1
    assert "operator must manage positions via TWS" in caplog.text
    assert len(harness.broker.working_orders()) == 2
