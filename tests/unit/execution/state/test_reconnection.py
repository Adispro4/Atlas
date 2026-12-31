"""What is checked after the connection was lost and came back, and in which order."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.errors import IBKRError
from src.execution.state.reconnection import watch_reconnections


_STEPS = ["recheck_orders", "check", "cancel_entries_if_halted", "withdraw_entries_of_paused", "restore_protection"]


class _Parts:
    def __init__(self, *, connected: bool = True) -> None:
        self.steps: list[str] = []
        self.failures: list[Exception] = []
        """Raised by the position check, one at a time."""
        self.queue: asyncio.Queue[dict[str, Any]]
        self.gateway = MagicMock()
        self.gateway.is_connected = connected
        self.gateway.register_consumer.side_effect = lambda _name, queue, _types: setattr(self, "queue", queue)
        self.gateway.request_account_updates = AsyncMock()
        self.reconciler = MagicMock()
        self.reconciler.recheck_orders = self._step("recheck_orders")
        self.monitor = MagicMock()
        self.monitor.check = self._step("check")
        self.breaker = MagicMock()
        self.breaker.cancel_entries_if_halted = self._step("cancel_entries_if_halted")
        self.execution = MagicMock()
        self.execution.withdraw_entries_of_paused = self._step("withdraw_entries_of_paused")
        self.execution.restore_protection = self._step("restore_protection")

    def _step(self, name: str) -> AsyncMock:
        async def step(*arguments: object) -> None:
            self.steps.append(name)
            if name == "check":
                assert arguments == ("reconnection",)
                if self.failures:
                    raise self.failures.pop(0)

        return AsyncMock(side_effect=step)

    def reconnect(self, *events: dict[str, Any], with_monitor: bool = True) -> None:
        async def body() -> None:
            task = asyncio.create_task(
                watch_reconnections(
                    gateway=self.gateway,
                    reconciler=self.reconciler,
                    position_monitor=self.monitor if with_monitor else None,
                    execution_manager=self.execution,
                    daily_breaker=self.breaker,
                )
            )
            await asyncio.sleep(0)
            for event in events or ({"type": "reconnection_complete"},):
                self.queue.put_nowait(event)
            for _ in range(20):
                await asyncio.sleep(0)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(body())


def test_positions_are_compared_between_orders_and_stops() -> None:
    parts = _Parts()
    parts.reconnect()
    assert parts.steps == _STEPS
    parts.gateway.deregister_consumer.assert_called_once_with("reconnection_watch")


def test_a_dry_run_compares_no_positions() -> None:
    parts = _Parts()
    parts.reconnect(with_monitor=False)
    assert parts.steps == [step for step in _STEPS if step != "check"]


@pytest.mark.parametrize(
    "failure", [IBKRError(1100, "transient", "lost"), TimeoutError(), sqlite3.OperationalError("locked")]
)
def test_a_failed_comparison_is_tried_again(failure: Exception) -> None:
    parts = _Parts()
    parts.failures = [failure]
    parts.reconnect()
    assert parts.steps == ["recheck_orders", "check", *_STEPS]


def test_it_gives_up_after_three_attempts(caplog: pytest.LogCaptureFixture) -> None:
    parts = _Parts()
    parts.failures = [TimeoutError() for _ in range(4)]
    with caplog.at_level(logging.CRITICAL):
        parts.reconnect()
    assert parts.steps == ["recheck_orders", "check"] * 3
    assert len([record for record in caplog.records if record.levelno == logging.CRITICAL]) == 3


def test_a_lost_connection_ends_the_attempts() -> None:
    parts = _Parts(connected=False)
    parts.failures = [IBKRError(1100, "transient", "lost")]
    parts.reconnect()
    assert parts.steps == ["recheck_orders", "check"]


@pytest.mark.parametrize("code", [1101, 1102])
def test_the_link_of_tws_to_ibkr_coming_back_counts_too(code: int) -> None:
    parts = _Parts()
    parts.reconnect({"type": "error", "error_code": 2104}, {"type": "error", "error_code": code})
    assert parts.steps == _STEPS
    parts.gateway.request_account_updates.assert_awaited_once()
