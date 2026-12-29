"""Startup, shutdown and connection loss, through the real ``live._run_gateway``."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from src.execution.universe.universe_scheduler import EODRefreshTask
from src.gateway.gateway import IBKRGateway


if TYPE_CHECKING:
    import pytest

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
