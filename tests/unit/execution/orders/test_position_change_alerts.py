"""``PositionChanger`` tells the operator about a position without a stop and about an exit that failed."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.alerts import alert_of
from src.execution.orders.execution import OrderResult
from src.execution.orders.position_changes import PositionChange, PositionChanger, Protection


_PROTECTION = Protection(stop=Decimal(90), target=Decimal(120), entry_order_id=1)


def _change(*, policy: str = "mandatory") -> PositionChange:
    contract = MagicMock(symbol="AAPL")
    return PositionChange(
        strategy_name="trend",
        contract=contract,
        target=Decimal(0),
        last_price=Decimal(100),
        bar_close_time=datetime.now(UTC),
        timeframe="1 day",
        bracket_policy=policy,  # type: ignore[arg-type]
    )


def _manager(*, held: int = 10) -> Any:
    """A manager that holds *held* shares, with no order working."""
    manager = MagicMock(is_killed=False, is_dry_run=False, is_shutting_down=False)
    manager.ledger.get_position.return_value = MagicMock(quantity=Decimal(held))
    manager.working_orders.return_value = []
    manager.refusal.return_value = None
    manager.next_open.return_value = None
    manager.round_price.side_effect = lambda _symbol, price: price
    manager.submit_protection = AsyncMock(return_value=OrderResult(status="submitted"))
    manager.submit_exit = AsyncMock(return_value=OrderResult(status="rejected", rejection_reason="no"))
    return manager


def _alerts(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str | None]]:
    return [(found[0], found[1]) for record in caplog.records if (found := alert_of(record)) is not None]


# ── Without a stop ───────────────────────────────────────────────────────


@pytest.mark.parametrize(("policy", "told"), [("mandatory", True), ("exempt", False)])
def test_no_known_price_for_a_stop(caplog: pytest.LogCaptureFixture, policy: str, told: bool) -> None:
    changer = PositionChanger(_manager(), None)

    asyncio.run(changer.protect(_change(policy=policy), None))

    assert _alerts(caplog) == ([("position_without_stop", "trend")] if told else [])


def test_a_stop_that_is_not_accepted(caplog: pytest.LogCaptureFixture) -> None:
    manager = _manager()
    manager.submit_protection.return_value = OrderResult(status="rejected", rejection_reason="refused")

    assert asyncio.run(PositionChanger(manager, None).protect(_change(), _PROTECTION)) is False

    assert _alerts(caplog) == [("position_without_stop", "trend")]


def test_a_placed_stop_is_not_reported(caplog: pytest.LogCaptureFixture) -> None:
    assert asyncio.run(PositionChanger(_manager(), None).protect(_change(), _PROTECTION)) is True

    assert _alerts(caplog) == []


# ── Exits that fail ──────────────────────────────────────────────────────


def _exit(changer: PositionChanger) -> None:
    async def body() -> None:
        first: asyncio.Future[OrderResult] = asyncio.get_running_loop().create_future()
        await changer._exit_then_open(_change(policy="exempt"), Decimal(0), first)
        assert first.done()

    asyncio.run(body())


def _changer(manager: Any, *, cancelled: bool = True) -> PositionChanger:
    changer = PositionChanger(manager, None)
    changer._cancel = AsyncMock(return_value=cancelled)  # type: ignore[method-assign]
    return changer


@pytest.mark.parametrize("case", ["cancel_not_confirmed", "error", "error_in_the_exit", "still_held"])
def test_a_failed_exit_is_reported(caplog: pytest.LogCaptureFixture, case: str) -> None:
    changer = _changer(_manager(), cancelled=case != "cancel_not_confirmed")
    if case == "error":
        changer._exit = AsyncMock(side_effect=RuntimeError("a fault"))  # type: ignore[method-assign]
    elif case == "error_in_the_exit":
        changer._send_exit = AsyncMock(side_effect=RuntimeError("a fault"))  # type: ignore[method-assign]

    _exit(changer)

    found = _alerts(caplog)
    assert found
    assert set(found) == {("exit_failed", "trend")}


def test_an_exit_order_whose_cancel_is_not_confirmed(caplog: pytest.LogCaptureFixture) -> None:
    manager = _manager()
    manager.wait_for_orders = AsyncMock()
    manager.find_order.return_value = MagicMock(status="SUBMITTED", strategy_name="trend", symbol="AAPL")
    manager.is_settled.return_value = False

    assert asyncio.run(_changer(manager, cancelled=False)._filled_or_cancelled(5, None)) is False

    assert _alerts(caplog) == [("exit_failed", "trend")]


def test_an_exit_of_a_killed_atlas_is_not_reported(caplog: pytest.LogCaptureFixture) -> None:
    manager = _manager()
    manager.is_killed = True

    _exit(_changer(manager, cancelled=False))

    assert _alerts(caplog) == []
