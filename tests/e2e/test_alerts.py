"""Alerts and summaries of a whole day, from the real start of ``live.py`` on (R44, R45)."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from src.execution.state import connection
from src.notifications import AlertLogHandler
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness


class _Told:
    """A notifier that keeps what it was told."""

    def __init__(self) -> None:
        self.all: list[tuple[str, str]] = []

    async def send_alert(self, severity: str, event_type: str, message: str, strategy_name: str | None = None) -> None:
        self.notify(severity, event_type, message, strategy_name)

    def notify(self, _severity: str, event_type: str, message: str, _strategy_name: str | None = None) -> None:
        self.all.append((event_type, message))

    def of(self, event: str) -> list[str]:
        return [message for kind, message in self.all if kind == event]


@pytest.fixture
def told(harness: Harness) -> _Told:
    harness.notifier = told = _Told()
    harness.add_strategy("trend", lambda _data: signal(10, stop=90, goal=120))
    harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 28))
    harness.set_time("2026-12-29T08:55:00")
    return told


def test_a_day_in_summaries(harness: Harness, told: _Told) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.set_time("2026-12-29T09:00:00")
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the orders")
        harness.set_time("2026-12-29T09:29:59")
        await atlas.until(lambda: told.of("run_summary"), "the summary of the run")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=101.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        harness.set_time("2026-12-29T16:14:00")
        await atlas.settle()
        assert told.of("day_summary") == []
        harness.set_time("2026-12-29T16:16:00")
        await atlas.until(lambda: told.of("day_summary"), "the summary of the day")
        await atlas.stop()

    harness.run(script)

    [run] = told.of("run_summary")
    assert run.splitlines() == ["New York, Tuesday 2026-12-29", "trend: buy 10 AAPL, order sent"]
    [day] = told.of("day_summary")
    assert day.startswith("Tuesday 2026-12-29\nFills:\nBUY 10 AAPL at USD 101.00 (trend)\nProfit or loss of the day:")
    assert [event for event, _ in told.all] == ["run_summary", "day_summary", "shutdown"]


def test_a_refused_order_and_a_lost_connection(
    harness: Harness, told: _Told, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setattr(connection, "_REPORT_AFTER", timedelta(seconds=0.2))
    handler = AlertLogHandler(told)  # type: ignore[arg-type]
    logging.getLogger().addHandler(handler)  # as live.main() does
    request.addfinalizer(lambda: logging.getLogger().removeHandler(handler))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.faults.reject_orders = (201, "No KID")
        harness.set_time("2026-12-29T09:00:00")
        await atlas.until(lambda: told.of("order_refused"), "the alert of the refused order")
        harness.broker._broadcast("error", -1, 0, 1100, "Connectivity lost")
        await atlas.until(lambda: told.of("connection_lost"), "the alert of the lost connection")
        harness.broker._broadcast("error", -1, 0, 1102, "Connectivity restored")
        await atlas.until(lambda: told.of("connection_back"), "the alert of the return")
        await atlas.stop()

    harness.run(script)

    assert "No KID" in told.of("order_refused")[0]


def test_a_day_with_a_notifier_that_fails(harness: Harness) -> None:
    class Broken(_Told):
        def notify(self, *_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("no internet")

    harness.notifier = Broken()
    harness.add_strategy("trend", lambda _data: signal(10, stop=90, goal=120))
    harness.broker.add_history("AAPL", [100.0] * 60, date(2026, 12, 28))
    harness.set_time("2026-12-29T08:55:00")

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.set_time("2026-12-29T09:00:00")
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the orders")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=101.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        await atlas.stop()

    harness.run(script)
