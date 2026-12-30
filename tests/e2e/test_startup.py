"""Startup, shutdown and connection loss, through the real ``live._run_gateway``."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from src.core.errors import WrongAccountError
from src.execution.universe.universe_scheduler import EODRefreshTask
from src.gateway.gateway import IBKRGateway


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness


def test_starts_and_stops_cleanly(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.stop()

    assert harness.run(script) == 0
    assert harness.rows("live_state", "SELECT phase, session_dirty FROM session_state") == [("stopped", 0)]


def test_kill_switch_file_stops_the_gateway_taking_orders(harness: Harness) -> None:
    async def script(atlas: Atlas) -> None:
        await atlas.started()
        gateway = atlas.gateway
        assert gateway._kill_switch_event is atlas.kill_switch_event
        (harness.folder / "data/KILLSWITCH_PAPER").touch()
        await asyncio.sleep(30)

    assert harness.run(script) == 1


def test_stops_when_the_broker_event_loop_dies(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    original = IBKRGateway.run_dispatcher
    die = asyncio.Event()

    async def dies(self: IBKRGateway) -> None:
        task = asyncio.create_task(original(self))
        await die.wait()
        task.cancel()

    monkeypatch.setattr(IBKRGateway, "run_dispatcher", dies)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        die.set()
        await asyncio.sleep(30)

    assert harness.run(script) == 1
    assert not (harness.folder / "data/KILLSWITCH_PAPER").exists()


def test_stops_when_the_connection_cannot_be_restored(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(IBKRGateway, "_RTH_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr(IBKRGateway, "_RTH_BACKOFF_DELAYS", (0.1,))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        harness.broker.faults.refuse_connections = True
        harness.broker.drop_connection()
        await asyncio.sleep(30)

    assert harness.run(script) == 1


def test_paper_mode_refuses_a_live_account(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    harness.broker.account = "U0000000"

    async def script(_atlas: Atlas) -> None:
        await asyncio.sleep(30)

    with pytest.raises(WrongAccountError):
        harness.run(script)
    assert "Atlas runs in paper mode, but TWS is logged in to a live account" in caplog.text
    assert set(harness.broker.calls) == {"connect", "disconnect"}


def test_stops_when_tws_comes_back_with_a_live_account(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(IBKRGateway, "_RTH_BACKOFF_DELAYS", (0.1,))

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.place_buy(harness.broker)
        harness.broker.account = "U0000000"
        harness.broker.calls.clear()
        harness.broker.drop_connection()
        await atlas.until(lambda: harness.broker.calls.count("connect") == 1, "the reconnection")
        await asyncio.sleep(30)

    assert harness.run(script) == 1
    calls = harness.broker.calls
    assert calls.count("connect") == 1
    assert set(calls) == {"connect", "disconnect"}


def test_unexpected_error_in_a_background_task_ends_with_an_error_code(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    die = asyncio.Event()

    async def dies(_self: EODRefreshTask, _shutdown_event: asyncio.Event) -> None:
        await die.wait()
        raise RuntimeError("unexpected")

    monkeypatch.setattr(EODRefreshTask, "run", dies)

    async def script(atlas: Atlas) -> None:
        await atlas.started()
        die.set()
        await asyncio.sleep(30)

    assert harness.run(script) == 1
    assert harness.rows("live_state", "SELECT phase, session_dirty FROM session_state") == [("stopped", 0)]
