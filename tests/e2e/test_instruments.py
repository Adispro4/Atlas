"""E11 and part of E12: which strategies activate, their data, and trading hours."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import live
import pytest

from src.core.config import load_and_validate_config


if TYPE_CHECKING:
    import pandas as pd

    from tests.e2e.harness import Atlas, Harness

FLAT = {
    "signal": 0,
    "confidence": 0.5,
    "target_position_size": 0.0,
    "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
}


def _logged(caplog: pytest.LogCaptureFixture, *parts: str) -> bool:
    return any(all(part in record.getMessage() for part in parts) for record in caplog.records)


def test_each_strategy_gets_the_bars_of_its_own_symbol(harness: Harness) -> None:
    seen: dict[str, pd.DataFrame] = {}

    def keep(name: str) -> Any:
        return lambda data: seen.setdefault(name, data) is None or FLAT

    harness.add_strategy("one", keep("one"), symbol="AAPL", weight=0.5)
    harness.add_strategy("two", keep("two"), symbol="MSFT", weight=0.5)
    harness.broker.add_history("AAPL", [100.0 + n for n in range(100)], date(2026, 12, 28))
    harness.broker.add_history("MSFT", [500.0 + n for n in range(100)], date(2026, 12, 28))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(seen) == 2, "both strategies to run")
        await atlas.stop()

    assert harness.run(script) == 0
    assert (seen["one"]["close"].iloc[-1], seen["two"]["close"].iloc[-1]) == (199.0, 599.0)
    assert seen["one"].index[-1].date() == date(2026, 12, 28)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"timeframe": "5 mins"}, "intraday trading"),
        ({"symbol": "NOSUCH"}, "No security definition"),
        ({"instrument": None}, "no entry"),
    ],
)
def test_strategy_that_cannot_trade_is_not_activated(
    harness: Harness, caplog: pytest.LogCaptureFixture, change: dict[str, Any], reason: str
) -> None:
    harness.broker.unknown_symbols.add("NOSUCH")
    missing = "instrument" in change and change.pop("instrument") is None
    harness.add_strategy("trend", lambda _data: pytest.fail("it ran"), **change)
    if missing:
        harness.config["execution"]["instruments"] = {}

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: _logged(caplog, "'trend' is not activated", reason), "the reason")
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("live_state", "SELECT COUNT(*) FROM strategy_state") == [(0,)]


@pytest.mark.parametrize("when", ["2026-12-29T17:00:00", "2026-12-25T11:00:00", "2026-12-26T11:00:00"])
def test_no_order_outside_trading_hours(harness: Harness, when: str) -> None:
    harness.broker.holidays.add(date(2026, 12, 25))
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        assert (await atlas.want(10)).rejection_reason == "outside_rth"
        await atlas.stop()

    harness.set_time(when)
    assert harness.run(script) == 0
    assert harness.broker.sent == []


def test_exit_outside_trading_hours_leaves_the_stop_alone(harness: Harness) -> None:
    harness.config["capital"]["strategy_weights"] = {"trend": 1.0}
    harness.set_time("2026-12-29T15:00:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.open_market(AAPL=100.0)
        await atlas.want(10)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        harness.broker.close_market()
        harness.set_time("2026-12-29T18:00:00")
        assert (await atlas.want(0)).rejection_reason == "outside_rth"
        assert len(harness.broker.working_orders()) == 2
        await atlas.stop()

    assert harness.run(script) == 0
    harness.assert_consistent()


@pytest.mark.parametrize("reason", ["graceful_shutdown", "external_close_detected"])
def test_restart_only_resumes_what_shutdown_paused(harness: Harness, reason: str) -> None:
    runs: list[int] = []

    def plan(data: Any) -> dict[str, Any]:
        runs.append(len(data))
        return FLAT

    harness.add_strategy("trend", plan)
    harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 28))

    async def first(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: runs, "the run")
        await atlas.settle()
        if reason != "graceful_shutdown":
            assert atlas.shutdown_manager is not None
            atlas.shutdown_manager._state_persistence.transition_state("trend", "paused", reason=reason)
        await atlas.stop()

    async def second(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.settle(0.5)
        await atlas.stop()

    assert harness.run(first) == 0
    assert harness.run(second) == 0
    assert len(runs) == (2 if reason == "graceful_shutdown" else 1)

    if reason != "graceful_shutdown":
        assert live._resume_strategy(load_and_validate_config(harness.folder / "config.yaml"), "trend") == 0
        assert harness.run(second) == 0
        assert len(runs) == 2
