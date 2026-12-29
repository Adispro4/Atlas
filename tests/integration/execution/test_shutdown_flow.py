# Feature: graceful-shutdown
# Task 9.2: Integration tests for full shutdown and pause-resume flows
"""Integration tests for ShutdownManager end-to-end flows.

Uses mock gateway, real StatePersistence (with tmp_path SQLite),
real VirtualLedger, mock KillSwitchMonitor, mock CapitalAllocator,
mock TickBasedEquityProvider.

Tests verify:
  - Full shutdown: all 4 phases, snapshot in audit.sqlite, incident file, clean mark.
  - Pause then resume: strategy transitions round-trip.
  - Kill switch preemption during Phase 2.
  - Empty strategy set: shutdown completes normally.
  - Gateway already disconnected: no crash.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime
from typing import Any
from unittest.mock import MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger
from src.execution.shutdown import ShutdownManager
from src.execution.state.state import StatePersistence


# ── Mock helpers ──────────────────────────────────────────────────────────────


class _MockGateway:
    """Records outbound calls.  Controls ``is_connected``."""

    def __init__(self, *, connected: bool = True) -> None:
        self.calls: list[tuple[str, Any, ...]] = []
        self._connected = connected

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def cancel_order(self, order_id: int, order_cancel: Any = None) -> None:
        self.calls.append(("cancel_order", order_id))

    async def request_global_cancel(self) -> None:
        self.calls.append(("global_cancel",))

    async def disconnect(self) -> None:
        self.calls.append(("disconnect",))
        self._connected = False


class _MockKillSwitchMonitor:
    """Provides high_water_mark property."""

    def __init__(self, hwm: Decimal | None = Decimal("100000")) -> None:
        self._hwm = hwm

    @property
    def high_water_mark(self) -> Decimal | None:
        return self._hwm


class _MockEquityProvider:
    """Provides async get_equity()."""

    def __init__(self, equity: Decimal = Decimal("100000")) -> None:
        self._equity = equity

    async def get_equity(self) -> Decimal:
        return self._equity


def _make_context(tmp_path: Path) -> LiveContext:
    """Create a LiveContext with tmp_path-based DB paths."""
    config = SystemConfig(
        storage={"log_dir": str(tmp_path / "logs")},
    )
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / "audit.sqlite",
    )


async def _build_shutdown_manager(
    tmp_path: Path,
    *,
    strategy_states: dict[str, str] | None = None,
    kill_switch_set: bool = False,
    gateway_connected: bool = True,
    leave_orders: bool = True,
    mode: str = "full",
) -> tuple[ShutdownManager, StatePersistence, _MockGateway, VirtualLedger]:
    """Build a ShutdownManager with real StatePersistence for integration tests."""
    context = _make_context(tmp_path)
    ledger = VirtualLedger()

    sp = StatePersistence(context, ledger)
    await sp.__aenter__()

    # Register strategies if provided
    if strategy_states:
        for name, state in strategy_states.items():
            sp.register_strategy(name)
            if state != "discovered":
                # Walk through lifecycle to reach target state
                _walk_to_state(sp, name, state)

    # Transition session to operational so shutdown can work
    sp.update_phase("reconciling")
    sp.update_phase("operational")

    kill_switch_event = asyncio.Event()
    if kill_switch_set:
        kill_switch_event.set()

    shutdown_event = asyncio.Event()
    gw = _MockGateway(connected=gateway_connected)
    ksm = _MockKillSwitchMonitor()
    equity = _MockEquityProvider()

    config = SystemConfig(
        storage={"log_dir": str(tmp_path / "logs")},
        shutdown={"mode": mode, "leave_orders_on_exchange": leave_orders},
    )

    sm = ShutdownManager(
        config=config,
        shutdown_event=shutdown_event,
        kill_switch_event=kill_switch_event,
        gateway=gw,
        state_persistence=sp,
        ledger=ledger,
        execution_manager=MagicMock(),
        kill_switch_monitor=ksm,
        capital_allocator=None,
        equity_provider=equity,
        dispatcher_task=None,
        dispatcher=None,
        notifier=None,
        process_start_time=None,
        config_path=None,
    )

    return sm, sp, gw, ledger


def _walk_to_state(sp: StatePersistence, name: str, target: str) -> None:
    """Walk a strategy through lifecycle states to reach the target."""
    # discovered → validated → backtested → promoted → active
    path_to_active = ["validated", "backtested", "promoted", "active"]

    if target in path_to_active:
        idx = path_to_active.index(target)
        for step in path_to_active[: idx + 1]:
            sp.transition_state(name, step, reason="test_setup")
        return

    # For paused/isolated: first get to active, then transition
    if target in {"paused", "isolated"}:
        for step in path_to_active:
            sp.transition_state(name, step, reason="test_setup")
        sp.transition_state(name, target, reason="test_setup")
        return

    # For disabled: active → disabled
    if target == "disabled":
        for step in path_to_active:
            sp.transition_state(name, step, reason="test_setup")
        sp.transition_state(name, "disabled", reason="test_setup")


def _read_snapshot_rows(audit_db_path: Path) -> list[tuple[Any, ...]]:
    """Query all rows from shutdown_snapshots table."""
    conn = sqlite3.connect(str(audit_db_path))
    try:
        return conn.execute(
            "SELECT id, snapshot_json, shutdown_mode, trigger_source, created_at FROM shutdown_snapshots ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _find_incident_files(log_dir: Path, event_type: str) -> list[Path]:
    """Return all incident JSON files matching the event type."""
    incidents_dir = log_dir / "incidents"
    if not incidents_dir.exists():
        return []
    return sorted(incidents_dir.glob(f"*_{event_type}.json"))


# ══════════════════════════════════════════════════════════════════════════════
# Full shutdown end-to-end
# ══════════════════════════════════════════════════════════════════════════════


class TestFullShutdownEndToEnd:
    """Full shutdown with real StatePersistence and SQLite."""

    def test_four_phases_execute_and_snapshot_written(self, tmp_path: Path) -> None:
        async def _run() -> int:
            sm, sp, gw, _ledger = await _build_shutdown_manager(
                tmp_path,
                strategy_states={"sma_cross": "active"},
                leave_orders=True,
            )
            try:
                await sm.initiate("full")
                return await sm.run_teardown()
            finally:
                await sp.__aexit__(None, None, None)

        exit_code = asyncio.run(_run())
        assert exit_code == 0

        # Snapshot written to audit.sqlite
        rows = _read_snapshot_rows(tmp_path / "audit.sqlite")
        assert len(rows) == 1
        assert rows[0][2] == "full"
        assert rows[0][3] == "programmatic"

        # Incident file created
        files = _find_incident_files(tmp_path / "logs", "shutdown_snapshot")
        assert len(files) == 1

    def test_clean_shutdown_marked(self, tmp_path: Path) -> None:
        async def _run() -> None:
            sm, sp, gw, _ledger = await _build_shutdown_manager(
                tmp_path,
                strategy_states={"sma_cross": "active"},
            )
            try:
                await sm.initiate("full")
                await sm.run_teardown()

                # Check session_state
                state = sp.get_session_state()
                assert state is not None
                assert state["session_dirty"] == 0
                assert state["phase"] == "stopped"
            finally:
                await sp.__aexit__(None, None, None)

        asyncio.run(_run())

    def test_gateway_disconnect_called(self, tmp_path: Path) -> None:
        async def _run() -> _MockGateway:
            sm, sp, gw, _ledger = await _build_shutdown_manager(tmp_path)
            try:
                await sm.initiate("full")
                await sm.run_teardown()
                return gw
            finally:
                await sp.__aexit__(None, None, None)

        gw = asyncio.run(_run())
        assert ("disconnect",) in gw.calls

    def test_strategies_transitioned_to_paused(self, tmp_path: Path) -> None:
        async def _run() -> dict[str, str]:
            sm, sp, gw, _ledger = await _build_shutdown_manager(
                tmp_path,
                strategy_states={"s1": "active", "s2": "active"},
            )
            try:
                await sm.initiate("full")
                await sm.run_teardown()
                return sp.get_all_states()
            finally:
                await sp.__aexit__(None, None, None)

        states = asyncio.run(_run())
        assert states["s1"] == "paused"
        assert states["s2"] == "paused"


# ══════════════════════════════════════════════════════════════════════════════
# Pause then resume round trip
# ══════════════════════════════════════════════════════════════════════════════


class TestPauseResumeRoundTrip:
    """Pause mode with resume back to active."""

    def test_pause_transitions_and_resume_restores(self, tmp_path: Path) -> None:
        async def _run() -> tuple[dict[str, str], dict[str, str], bool]:
            sm, sp, gw, _ledger = await _build_shutdown_manager(
                tmp_path,
                strategy_states={"s1": "active", "s2": "active"},
                mode="pause",
            )
            try:
                await sm.initiate("pause")
                await sm.run_teardown()
                paused_states = sp.get_all_states()

                result = await sm.resume()
                resumed_states = sp.get_all_states()
                return paused_states, resumed_states, result
            finally:
                await sp.__aexit__(None, None, None)

        paused, resumed, success = asyncio.run(_run())
        assert success is True
        assert paused["s1"] == "paused"
        assert paused["s2"] == "paused"
        assert resumed["s1"] == "active"
        assert resumed["s2"] == "active"

    def test_pause_writes_incident_record(self, tmp_path: Path) -> None:
        async def _run() -> None:
            sm, sp, gw, _ledger = await _build_shutdown_manager(
                tmp_path,
                strategy_states={"s1": "active"},
                mode="pause",
            )
            try:
                await sm.initiate("pause")
                await sm.run_teardown()
            finally:
                await sp.__aexit__(None, None, None)

        asyncio.run(_run())
        files = _find_incident_files(tmp_path / "logs", "graceful_pause")
        assert len(files) == 1
        content = json.loads(files[0].read_text(encoding="utf-8"))
        assert content["event_type"] == "graceful_pause"


# ══════════════════════════════════════════════════════════════════════════════
# Kill switch preemption
# ══════════════════════════════════════════════════════════════════════════════


class TestKillSwitchPreemptionIntegration:
    """Kill switch during shutdown prevents clean mark."""

    def test_kill_switch_before_teardown_skips_all(self, tmp_path: Path) -> None:
        async def _run() -> int:
            sm, sp, gw, _ledger = await _build_shutdown_manager(
                tmp_path,
                strategy_states={"s1": "active"},
                kill_switch_set=True,
            )
            try:
                return await sm.run_teardown()
            finally:
                await sp.__aexit__(None, None, None)

        exit_code = asyncio.run(_run())
        assert exit_code == 0

        # No snapshot should be written
        rows = _read_snapshot_rows(tmp_path / "audit.sqlite")
        assert len(rows) == 0

    def test_kill_switch_mid_phase2_prevents_clean_mark(self, tmp_path: Path) -> None:
        async def _run() -> dict[str, object] | None:
            sm, sp, gw, _ledger = await _build_shutdown_manager(
                tmp_path,
                strategy_states={"s1": "active"},
            )
            try:
                await sm.initiate("full")
                # Set kill switch just before running teardown
                # (it checks during phase 2 before mark_clean_shutdown)
                sm._kill_switch_event.set()
                await sm.run_teardown()
                return sp.get_session_state()
            finally:
                await sp.__aexit__(None, None, None)

        state = asyncio.run(_run())
        assert state is not None
        # session_dirty should still be 1 because kill switch prevented clean mark
        assert state["session_dirty"] == 1


# ══════════════════════════════════════════════════════════════════════════════
# Edge cases
# ══════════════════════════════════════════════════════════════════════════════


class TestEdgeCases:
    """Edge cases: empty strategies, gateway disconnected."""

    def test_empty_strategy_set(self, tmp_path: Path) -> None:
        """EC-5: zero strategies — shutdown completes normally."""

        async def _run() -> int:
            sm, sp, gw, _ledger = await _build_shutdown_manager(
                tmp_path,
                strategy_states={},
            )
            try:
                await sm.initiate("full")
                return await sm.run_teardown()
            finally:
                await sp.__aexit__(None, None, None)

        exit_code = asyncio.run(_run())
        assert exit_code == 0

    def test_gateway_already_disconnected(self, tmp_path: Path) -> None:
        """EC-3: gateway disconnected before shutdown — no crash."""

        async def _run() -> int:
            sm, sp, gw, _ledger = await _build_shutdown_manager(
                tmp_path,
                gateway_connected=False,
            )
            try:
                await sm.initiate("full")
                return await sm.run_teardown()
            finally:
                await sp.__aexit__(None, None, None)

        exit_code = asyncio.run(_run())
        assert exit_code == 0
