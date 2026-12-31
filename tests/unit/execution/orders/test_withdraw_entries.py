"""Cancelling the entries of a strategy that may open nothing any more (dashboard plan R28, R65)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from src.execution.orders.execution import AuditedOrder, VirtualLedger
from src.execution.orders.position_changes import PositionChanger
from src.execution.state.state import SHUTDOWN_PAUSE_REASON
from tests.unit.execution.state.test_currency_state import _manager, _open, _run


if TYPE_CHECKING:
    from collections.abc import Callable


def _order(
    order_id: int,
    *,
    strategy: str = "s",
    symbol: str = "AAPL",
    action: str = "BUY",
    parent: int | None = None,
    order_type: str = "LMT",
    status: str = "SUBMITTED",
    quantity: float = 10.0,
) -> AuditedOrder:
    return AuditedOrder(
        order_id=order_id,
        perm_id=None,
        strategy_name=strategy,
        symbol=symbol,
        action=action,
        quantity=quantity,
        filled_qty=0.0,
        status=status,
        parent_id=parent,
        limit_price=100.0,
        aux_price=90.0 if order_type == "STP" else None,
        order_type=order_type,
        timeframe="1 day",
    )


class _Manager:
    """The part of ``ExecutionManager`` that cancelling entries uses. A cancel takes effect at once."""

    is_killed = False
    is_dry_run = False

    def __init__(self, *orders: AuditedOrder) -> None:
        self.ledger = VirtualLedger()
        self.orders = list(orders)
        self.cancelled: list[int] = []
        self.confirms = True
        self.sends = True
        self.on_wait: Callable[[], None] | None = None

    def contract(self, symbol: str) -> Any:
        return SimpleNamespace(symbol=symbol)

    def working_orders(self, strategy_name: str | None = None, symbol: str | None = None) -> list[AuditedOrder]:
        return [
            order
            for order in self.orders
            if strategy_name in (None, order.strategy_name) and symbol in (None, order.symbol)
        ]

    async def wait_for_orders(self, done: Callable[[], bool], timeout: float) -> bool:
        if done():
            return True
        if self.on_wait is not None:
            self.on_wait()
        return done()

    async def cancel_orders(self, order_ids: list[int]) -> bool:
        assert all(order.status != "PENDING_SUBMIT" for order in self.orders if order.order_id in order_ids)
        self.cancelled.extend(order_ids)
        if self.confirms:
            self.orders = [order for order in self.orders if order.order_id not in order_ids]
        return self.sends

    def is_settled(self, order_id: int) -> bool:
        return all(order.order_id != order_id for order in self.orders)

    def hold(self, quantity: str, symbol: str = "AAPL") -> None:
        self.ledger.on_fill(
            strategy_name="s",
            symbol=symbol,
            fill_qty=Decimal(quantity),
            fill_price=Decimal(100),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )


def _withdraw(manager: _Manager, *, needs_protection: bool = True) -> list[str]:
    changer = PositionChanger(manager, None)  # type: ignore[arg-type]
    return asyncio.run(changer.withdraw_entries("s", needs_protection=needs_protection))


def test_an_entry_is_cancelled_with_its_stop_and_target() -> None:
    manager = _Manager(
        _order(1),
        _order(2, action="SELL", parent=1),
        _order(3, action="SELL", parent=1, order_type="STP"),
        _order(4, strategy="other"),
    )
    assert _withdraw(manager) == []
    assert sorted(manager.cancelled) == [1, 2, 3]
    assert [order.order_id for order in manager.orders] == [4]


def test_the_stop_and_target_of_a_held_position_and_its_exit_stay() -> None:
    manager = _Manager(
        _order(1, action="SELL", quantity=100.0),  # an exit that is under way
        _order(2, action="SELL", parent=9, quantity=100.0),
        _order(3, action="SELL", parent=9, order_type="STP", quantity=100.0),
    )
    manager.hold("100")
    assert _withdraw(manager) == []
    assert manager.cancelled == []


def test_only_what_adds_to_a_short_position_is_cancelled() -> None:
    manager = _Manager(_order(1, action="SELL"), _order(2, action="BUY", symbol="MSFT"))
    manager.hold("-100")
    manager.hold("100", "MSFT")
    assert _withdraw(manager, needs_protection=False) == []
    assert sorted(manager.cancelled) == [1, 2]


def test_every_symbol_is_dealt_with() -> None:
    manager = _Manager(_order(1, symbol="MSFT"), _order(2))
    assert _withdraw(manager, needs_protection=False) == []
    assert manager.cancelled == [2, 1]


def test_an_entry_that_is_only_being_sent_is_cancelled_after_it_was_sent() -> None:
    manager = _Manager(_order(1, status="PENDING_SUBMIT"))

    def arrives() -> None:
        manager.orders = [replace(order, status="SUBMITTED") for order in manager.orders]
        manager.on_wait = None

    manager.on_wait = arrives
    assert _withdraw(manager) == []
    assert manager.cancelled == [1]


def test_an_entry_that_is_never_sent_is_reported_and_not_cancelled() -> None:
    manager = _Manager(_order(1, status="PENDING_SUBMIT"), _order(2, symbol="MSFT"))
    assert _withdraw(manager) == ["AAPL"]
    assert manager.cancelled == [2], "the others are still dealt with"


@pytest.mark.parametrize("failure", ["not confirmed", "not sent"])
def test_a_cancel_that_fails_is_reported(failure: str) -> None:
    manager = _Manager(_order(1), _order(2, symbol="MSFT"))
    manager.confirms = failure != "not confirmed"
    manager.sends = failure != "not sent"
    assert _withdraw(manager) == ["AAPL", "MSFT"]


def test_the_manager_says_whether_stops_are_needed(tmp_path: Path) -> None:
    async def body() -> None:
        async with _open(tmp_path) as (state, ledger):
            manager = _manager(tmp_path, state, ledger)
            manager._changer.withdraw_entries = AsyncMock(return_value=["AAPL"])  # type: ignore[method-assign]
            execution = manager._config.execution.model_copy(update={"universe_strategies": ["basket"]})
            manager._config = manager._config.model_copy(update={"execution": execution})
            assert await manager.withdraw_entries("trend") == ["AAPL"]
            assert await manager.withdraw_entries("basket") == ["AAPL"]
            assert [(call.args, call.kwargs) for call in manager._changer.withdraw_entries.await_args_list] == [
                (("trend",), {"needs_protection": True}),
                (("basket",), {"needs_protection": False}),
            ]
            manager._kill_switch_event.set()
            assert await manager.withdraw_entries("trend") == []
            assert manager._changer.withdraw_entries.await_count == 2

    _run(body)


def test_entries_of_paused_strategies_are_withdrawn_again(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Not those of active ones, of ones that only the shutdown paused, or of ones without a state."""
    states = {
        "active": ("active", ""),
        "shutdown": ("paused", SHUTDOWN_PAUSE_REASON),
        "operator": ("paused", "paused by the operator"),
        "failed": ("isolated", "boom"),
        "protected": ("paused", "paused by the operator"),
    }

    async def body() -> None:
        async with _open(tmp_path) as (state, ledger):
            for name, (to_state, reason) in states.items():
                state.activate_strategy(name)
                if to_state != "active":
                    state.transition_state(name, to_state, reason=reason)
            manager = _manager(tmp_path, state, ledger)
            orders = [_order(number, strategy=name) for number, name in enumerate([*states, "unknown"])]
            orders = [replace(o, parent_id=99) if o.strategy_name == "protected" else o for o in orders]
            manager.working_orders = lambda *_: orders  # type: ignore[method-assign]
            withdraw = AsyncMock(side_effect=lambda name: ["AAPL"] if name == "failed" else [])
            manager.withdraw_entries = withdraw  # type: ignore[method-assign]
            with caplog.at_level(logging.CRITICAL):
                await manager.withdraw_entries_of_paused()
            assert [call.args for call in withdraw.await_args_list] == [("failed",), ("operator",)]

    _run(body)
    (record,) = [r for r in caplog.records if "did not confirm" in r.message]
    assert "'failed' is isolated" in record.message
    assert "AAPL" in record.message
