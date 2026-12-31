"""The portfolio file through the real start of Atlas: what trades, who goes first, and changes by hand."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import live
import pytest
import yaml

from src.core.config import load_and_validate_config
from src.execution.orchestration import broker_requests
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.e2e.harness import Atlas, Harness

MONDAY = date(2026, 12, 28)


def _buy(shares: float) -> Callable[[Any], dict[str, Any]]:
    return lambda _data: signal(shares, stop=90, goal=120)


def _basket(**weights: float) -> Callable[[Any], dict[str, Any]]:
    return lambda _data: {"positions": weights, "confidence": 1.0, "metadata": {}, "limit_prices": {}}


async def _one_morning(atlas: Atlas) -> None:
    await atlas.started()
    await atlas.settle(0.8)
    await atlas.stop()


def test_a_change_by_hand_pauses_the_strategy_until_it_is_resumed(harness: Harness) -> None:
    harness.portfolio_apart = True
    wants = iter([10, 20, 30])  # more every morning, so that each one asks for an entry
    harness.add_strategy("trend", lambda _data: signal(next(wants), stop=90, goal=120), weight=0.4)
    days = [date(2026, 12, day) for day in (28, 29, 30, 31)]

    def morning(number: int) -> list[tuple[Any, ...]]:
        harness.broker.add_history("AAPL", [100.0] * 60, days[number - 1])
        harness.set_time(f"{days[number]}T09:05:00")
        assert harness.run(_one_morning) == 0
        return harness.rows("audit", "SELECT outcome, reason FROM strategy_signals ORDER BY id")

    assert morning(1) == [("submitted", None)]
    orders = len(harness.broker.sent)

    harness.config["capital"]["strategy_weights"]["trend"] = 0.6
    assert morning(2)[1:] == [("rejected", "the strategy is paused")]
    assert len(harness.broker.sent) == orders

    assert live._resume_strategy(load_and_validate_config(harness.folder / "config.yaml"), "trend") == 0
    assert morning(3)[2:] == [("submitted", None)]


@pytest.mark.parametrize("basket_first", [True, False])
def test_the_order_of_the_file_decides_who_gets_the_rest_of_a_limit(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, basket_first: bool
) -> None:
    """Each wants 20,000 of AAPL and 30,000 are allowed. The bars of the first one are slower."""
    harness.portfolio_apart = True
    harness.config["risk"]["per_strategy_max_contracts"] = 1_000

    def add_basket() -> None:
        harness.add_universe_strategy("basket", ["AAPL", "MSFT"], _basket(AAPL=0.4), weight=0.5)

    if basket_first:
        add_basket()
    harness.add_strategy("trend", _buy(200), weight=0.5)
    if not basket_first:
        add_basket()
    for symbol in ("AAPL", "MSFT"):
        harness.broker.add_history(symbol, [100.0] * 60, MONDAY)
    first, second = ("basket", "trend") if basket_first else ("trend", "basket")
    harness.releases()
    slow = harness.plans[first]
    if basket_first:

        def slowly(data: Any) -> Any:
            import time

            time.sleep(0.5)  # in a thread of its own, so the other strategy could overtake it
            return slow(data)

        harness.plans[first] = slowly
    else:
        original = broker_requests.BrokerRequests.daily_bars
        asked: list[str] = []

        async def late(self: Any, contract: Any, *args: Any) -> Any:
            """IBKR does not have the bar of AAPL yet when the single strategy asks first."""
            asked.append(contract.symbol)
            if asked.count("AAPL") == 1:
                raise TimeoutError
            return await original(self, contract, *args)

        monkeypatch.setattr(broker_requests.BrokerRequests, "daily_bars", late)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(
            lambda: harness.rows("audit", "SELECT COUNT(*) FROM strategy_signals") == [(2,)], "both decisions"
        )
        await atlas.stop()

    assert harness.run(script) == 0
    rows = harness.rows("audit", "SELECT strategy_name, outcome, reason FROM strategy_signals ORDER BY id")
    assert rows == [
        (first, "submitted", None),
        (second, "rejected", f"concentration_limit, already used by {first}"),
    ]


def test_a_setting_in_both_files_stops_the_start(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    harness.portfolio_apart = True
    harness.add_strategy("trend", _buy(10))
    _config, path = harness.write_config()
    both = yaml.safe_load(path.read_text(encoding="utf-8"))
    both["risk"]["daily_loss_limit"] = 1_000_000
    path.write_text(yaml.safe_dump(both), encoding="utf-8")
    with pytest.raises(SystemExit):
        load_and_validate_config(path)
    assert "risk.daily_loss_limit" in caplog.text


@pytest.mark.parametrize("extra", [{"parameters": {"unused": 2}}, {"symbol": "MSFT"}])
def test_what_a_strategy_does_cannot_be_written_into_the_file(harness: Harness, extra: dict[str, Any]) -> None:
    harness.portfolio_apart = True
    harness.add_strategy("trend", _buy(10))
    _config, path = harness.write_config()
    portfolio = harness.folder / "portfolio.yaml"
    content = yaml.safe_load(portfolio.read_text(encoding="utf-8"))
    content["strategies"]["trend"] |= extra
    portfolio.write_text(yaml.safe_dump(content), encoding="utf-8")
    with pytest.raises(SystemExit):
        load_and_validate_config(path)
