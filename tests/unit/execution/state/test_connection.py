"""Knows whether Atlas can reach IBKR, and since when."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import time_machine

from src.execution.state import connection
from src.execution.state.connection import ConnectionWatch


_START = datetime(2026, 12, 29, 14, 0, tzinfo=UTC)
_MINUTE = timedelta(minutes=1)


class _Gateway:
    def __init__(self, *, connected: bool = True) -> None:
        self.is_connected = connected
        self.consumers: dict[str, tuple[asyncio.Queue[dict[str, Any]], frozenset[str]]] = {}

    def register_consumer(self, name: str, queue: asyncio.Queue[dict[str, Any]], kinds: frozenset[str]) -> None:
        self.consumers[name] = (queue, kinds)

    def deregister_consumer(self, name: str) -> None:
        del self.consumers[name]


def _error(code: int) -> dict[str, Any]:
    return {"type": "error", "error_code": code}


def test_starts_connected() -> None:
    with time_machine.travel(_START, tick=False):
        status = ConnectionWatch(_Gateway()).status()
    assert (status.connected, status.problem, status.since) == (True, None, _START)


def test_starts_without_tws() -> None:
    with time_machine.travel(_START, tick=False):
        status = ConnectionWatch(_Gateway(connected=False)).status()
    assert (status.connected, status.problem, status.since) == (False, "no connection to TWS", _START)


@pytest.mark.parametrize("code", [1100, 2110])
def test_tws_loses_its_own_connection(code: int) -> None:
    with time_machine.travel(_START, tick=False) as clock:
        watch = ConnectionWatch(_Gateway())
        clock.move_to(_START + _MINUTE)
        watch.handle(_error(code))
        status = watch.status()
    assert (status.connected, status.since) == (False, _START + _MINUTE)
    assert status.problem == "TWS has lost its own connection to IBKR"


@pytest.mark.parametrize("event", [_error(1101), _error(1102), {"type": "reconnection_complete"}])
def test_the_connection_comes_back(event: dict[str, Any]) -> None:
    with time_machine.travel(_START, tick=False) as clock:
        watch = ConnectionWatch(_Gateway())
        watch.handle(_error(1100))
        clock.move_to(_START + _MINUTE)
        watch.handle(event)
        status = watch.status()
    assert (status.connected, status.problem, status.since) == (True, None, _START + _MINUTE)


@pytest.mark.parametrize("code", [0, 200, 1099, 1103, 2104, 2106])
def test_other_errors_change_nothing(code: int) -> None:
    with time_machine.travel(_START, tick=False) as clock:
        watch = ConnectionWatch(_Gateway())
        clock.move_to(_START + _MINUTE)
        watch.handle(_error(code))
        assert watch.status().connected
        watch.handle(_error(1100))
        watch.handle(_error(code))
        assert not watch.status().connected


def test_since_is_when_it_last_changed() -> None:
    gateway = _Gateway()
    with time_machine.travel(_START, tick=False) as clock:
        watch = ConnectionWatch(gateway)
        clock.move_to(_START + _MINUTE)
        assert watch.status().since == _START
        watch.handle(_error(1100))
        clock.move_to(_START + 2 * _MINUTE)
        watch.handle(_error(2110))  # the same problem again
        assert watch.status().since == _START + _MINUTE
        gateway.is_connected = False
        watch.handle({"type": "connection_closed"})
        clock.move_to(_START + 3 * _MINUTE)
        watch.handle({"type": "heartbeat_timeout"})
        status = watch.status()
    assert (status.problem, status.since) == ("no connection to TWS", _START + 2 * _MINUTE)


def test_a_lost_link_is_still_reported_after_tws_is_back() -> None:
    gateway = _Gateway()
    watch = ConnectionWatch(gateway)
    watch.handle(_error(1100))
    gateway.is_connected = False
    assert watch.status().problem == "no connection to TWS"
    gateway.is_connected = True
    assert watch.status().problem == "TWS has lost its own connection to IBKR"
    watch.handle({"type": "reconnection_complete"})
    assert watch.status().connected


def test_run_follows_events_until_cancelled() -> None:
    gateway = _Gateway()
    watch = ConnectionWatch(gateway)

    async def body() -> None:
        task = asyncio.create_task(watch.run())
        await asyncio.sleep(0)
        ((name, (queue, kinds)),) = gateway.consumers.items()
        assert name == "connection_status"
        assert kinds == {"connection_closed", "heartbeat_timeout", "reconnection_complete", "error"}
        queue.put_nowait(_error(1100))
        await asyncio.sleep(0)
        assert not watch.status().connected
        queue.put_nowait(_error(1102))
        await asyncio.sleep(0)
        assert watch.status().connected
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(body())
    assert gateway.consumers == {}


# ── Reporting a loss to the operator ─────────────────────────────────────


class _Notifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    def notify(self, severity: str, event: str, message: str, strategy: str | None = None) -> None:
        self.sent.append((severity, event, message))


async def _until(condition: Any) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


def _run_watch(gateway: _Gateway, notifier: _Notifier | None, body: Any) -> None:
    """Run the watch beside *body*, which gets the watch and the queue of its events."""

    async def both() -> None:
        watch = ConnectionWatch(gateway, notifier)  # type: ignore[arg-type]
        task = asyncio.create_task(watch.run())
        await _until(lambda: gateway.consumers)
        queue, _ = gateway.consumers["connection_status"]
        try:
            await body(watch, queue)
            assert not task.done()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(both())


def test_the_time_to_report_is_three_minutes() -> None:
    assert timedelta(minutes=3) == connection._REPORT_AFTER


def test_a_short_loss_is_not_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection, "_REPORT_AFTER", timedelta(seconds=0.3))
    notifier = _Notifier()

    async def body(watch: ConnectionWatch, queue: asyncio.Queue[dict[str, Any]]) -> None:
        queue.put_nowait(_error(1100))
        await asyncio.sleep(0.05)
        queue.put_nowait(_error(1102))
        await asyncio.sleep(0.5)

    _run_watch(_Gateway(), notifier, body)

    assert notifier.sent == []


@pytest.mark.parametrize(
    ("tws_is_up", "words"),
    [
        (True, "TWS has lost its own connection to IBKR, since {since} UTC."),
        (False, "Since {since} UTC there is no connection to TWS."),
    ],
)
def test_a_long_loss_and_its_return_are_reported_once(
    monkeypatch: pytest.MonkeyPatch, tws_is_up: bool, words: str
) -> None:
    monkeypatch.setattr(connection, "_REPORT_AFTER", timedelta(seconds=0.1))
    notifier, gateway = _Notifier(), _Gateway()
    lost: list[datetime] = []

    async def body(watch: ConnectionWatch, queue: asyncio.Queue[dict[str, Any]]) -> None:
        if tws_is_up:
            queue.put_nowait(_error(1100))
        else:
            gateway.is_connected = False
            queue.put_nowait({"type": "connection_closed"})
        await _until(lambda: notifier.sent)
        lost.append(watch.status().since)
        queue.put_nowait(_error(2110) if tws_is_up else {"type": "heartbeat_timeout"})
        await asyncio.sleep(0.3)  # still lost, so nothing is said again
        assert len(notifier.sent) == 1
        gateway.is_connected = True
        queue.put_nowait({"type": "reconnection_complete"})
        await _until(lambda: len(notifier.sent) == 2)
        queue.put_nowait({"type": "reconnection_complete"})
        await asyncio.sleep(0.2)

    _run_watch(gateway, notifier, body)

    assert notifier.sent == [
        ("CRITICAL", "connection_lost", words.format(since=f"{lost[0]:%H:%M}")),
        ("INFO", "connection_back", "It was lost for 0 minutes."),
    ]


def test_the_return_says_for_how_many_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    notifier = _Notifier()
    with time_machine.travel(_START, tick=False) as clock:
        watch = ConnectionWatch(_Gateway(), notifier)  # type: ignore[arg-type]
        watch.handle(_error(1100))
        clock.move_to(_START + 3 * _MINUTE - timedelta(seconds=1))
        watch._report()
        assert notifier.sent == []
        clock.move_to(_START + 3 * _MINUTE)
        watch._report()
        clock.move_to(_START + 17 * _MINUTE)
        watch.handle(_error(1101))
        watch._report()
        watch._report()

    assert [event for _, event, _ in notifier.sent] == ["connection_lost", "connection_back"]
    assert notifier.sent[1][2] == "It was lost for 17 minutes."


def test_a_loss_from_the_start_is_reported_without_any_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection, "_REPORT_AFTER", timedelta(seconds=0.1))
    notifier = _Notifier()

    async def body(watch: ConnectionWatch, queue: asyncio.Queue[dict[str, Any]]) -> None:
        await _until(lambda: notifier.sent)

    _run_watch(_Gateway(connected=False), notifier, body)

    assert [event for _, event, _ in notifier.sent] == ["connection_lost"]


def test_without_a_notifier_a_long_loss_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection, "_REPORT_AFTER", timedelta(seconds=0.05))

    async def body(watch: ConnectionWatch, queue: asyncio.Queue[dict[str, Any]]) -> None:
        queue.put_nowait(_error(1100))
        await asyncio.sleep(0.2)
        assert not watch.status().connected
        queue.put_nowait(_error(1102))
        await asyncio.sleep(0.05)
        assert watch.status().connected

    _run_watch(_Gateway(), None, body)
