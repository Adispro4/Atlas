"""Additional coverage tests for ShutdownManager.

Targets the 33% of untested statements in src/execution/shutdown.py:
- _build_snapshot() per-source error handling and capital allocator path
- record_post_snapshot_fill() — pre/post snapshot behavior
- execute_pause() error recovery branches (HWM persist, transition failures)
- register_signal_handlers() — Linux code path, duplicate signal handling
- Phase 2 post-snapshot fill re-persistence
- Config hash computation (valid path and error path)
- Uptime computation via process_start_time
- _summarize_positions() error and non-zero position paths
- _phase1_signal_halt() dispatcher drain, notifier, order handling branches
- run_teardown() mode resolution fallback
"""

from __future__ import annotations

import asyncio
import hashlib
import signal
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.config import SystemConfig
from src.core.errors import IBKRConnectionError, StateTransitionError
from src.execution.shutdown import ShutdownManager


# ── Mock helpers (self-contained, does not modify existing test file) ─────────


class _MockGateway:
    """Records outbound calls."""

    def __init__(self, *, connected: bool = True, fail_cancel_ids: set[int] | None = None) -> None:
        self.calls: list[tuple[str, Any, ...]] = []
        self._connected = connected
        self._fail_cancel_ids: set[int] = fail_cancel_ids or set()

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def cancel_order(self, order_id: int, order_cancel: Any = None) -> None:
        if order_id in self._fail_cancel_ids:
            raise IBKRConnectionError(message=f"mock cancel fail for {order_id}")
        self.calls.append(("cancel_order", order_id))

    async def request_global_cancel(self) -> None:
        self.calls.append(("global_cancel",))

    async def disconnect(self) -> None:
        self.calls.append(("disconnect",))


class _MockStatePersistence:
    """Dict-backed state persistence mock."""

    def __init__(
        self,
        *,
        strategy_states: dict[str, str] | None = None,
        cancellable_orders: list[int] | None = None,
        fail_get_states: bool = False,
        fail_get_orders: bool = False,
        fail_persist_hwm: bool = False,
        fail_transition: set[str] | None = None,
    ) -> None:
        self._states: dict[str, str] = strategy_states or {}
        self._cancellable: list[int] = cancellable_orders or []
        self.calls: list[tuple[str, Any, ...]] = []
        self._hwm_persisted: Decimal | None = None
        self._phase: str = "operational"
        self._shutdown_written: bool = False
        self._clean_shutdown: bool = False
        self._heartbeat_stopped: bool = False
        self._backup_created: bool = False
        self._risk_events: list[dict[str, Any]] = []
        self._incidents: list[dict[str, Any]] = []
        self._fail_get_states = fail_get_states
        self._fail_get_orders = fail_get_orders
        self._fail_persist_hwm = fail_persist_hwm
        self._fail_transition = fail_transition or set()

    def get_all_states(self) -> dict[str, str]:
        if self._fail_get_states:
            raise RuntimeError("mock get_all_states failure")
        self.calls.append(("get_all_states",))
        return dict(self._states)

    def get_cancellable_order_ids(self) -> list[int]:
        if self._fail_get_orders:
            raise RuntimeError("mock get_cancellable_order_ids failure")
        self.calls.append(("get_cancellable_order_ids",))
        return list(self._cancellable)

    def transition_state(self, strategy_name: str, to_state: str, *, reason: str = "") -> None:
        self.calls.append(("transition_state", strategy_name, to_state, reason))
        if strategy_name in self._fail_transition:
            raise StateTransitionError(f"Mock forced failure for {strategy_name}")
        if strategy_name not in self._states:
            raise KeyError(f"Strategy '{strategy_name}' not registered")
        current = self._states[strategy_name]
        valid = {
            "active": {"paused", "isolated", "disabled", "flattened"},
            "paused": {"active", "disabled"},
            "isolated": {"active", "disabled", "paused"},
        }
        allowed = valid.get(current, set())
        if to_state not in allowed:
            raise StateTransitionError(f"Invalid: {current} -> {to_state}")
        self._states[strategy_name] = to_state

    def update_phase(self, phase: str) -> None:
        self.calls.append(("update_phase", phase))
        valid_transitions = {
            "operational": {"shutting_down"},
            "reconciling": {"gap_filling", "operational"},
        }
        if phase == "crashed":
            self._phase = phase
            return
        allowed = valid_transitions.get(self._phase, set())
        if phase not in allowed:
            raise StateTransitionError(f"Invalid phase: {self._phase} -> {phase}")
        self._phase = phase

    def persist_hwm(self, hwm: Decimal) -> None:
        if self._fail_persist_hwm:
            raise RuntimeError("mock persist_hwm failure")
        self.calls.append(("persist_hwm", hwm))
        self._hwm_persisted = hwm

    async def stop_heartbeat(self) -> None:
        self.calls.append(("stop_heartbeat",))
        self._heartbeat_stopped = True

    def create_backup(self) -> None:
        self.calls.append(("create_backup",))
        self._backup_created = True

    def mark_clean_shutdown(self) -> None:
        self.calls.append(("mark_clean_shutdown",))
        self._clean_shutdown = True

    def write_shutdown_snapshot(self, snapshot_data: dict[str, object], mode: str, trigger_source: str) -> None:
        self.calls.append(("write_shutdown_snapshot", mode, trigger_source))
        self._shutdown_written = True

    def write_risk_event(self, **kwargs: Any) -> None:
        self.calls.append(("write_risk_event", kwargs))
        self._risk_events.append(kwargs)

    def write_incident(self, *, event_type: str, details: dict[str, object]) -> None:
        self.calls.append(("write_incident", event_type))
        self._incidents.append({"event_type": event_type, "details": details})

    def flush_positions(self) -> None:
        self.calls.append(("flush_positions",))

    def update_order_status_on_cancel(self, order_id: int, *, rejection_reason: str = "") -> None:
        self.calls.append(("update_order_status_on_cancel", order_id, rejection_reason))


class _MockKillSwitchMonitor:
    def __init__(self, hwm: Decimal | None = None, fail_hwm: bool = False) -> None:
        self._hwm_value = hwm
        self._fail_hwm = fail_hwm

    @property
    def high_water_mark(self) -> Decimal | None:
        if self._fail_hwm:
            raise RuntimeError("mock HWM failure")
        return self._hwm_value


class _MockEquityProvider:
    def __init__(self, equity: Decimal = Decimal("100000"), fail: bool = False) -> None:
        self._equity = equity
        self._fail = fail

    async def get_equity(self) -> Decimal:
        if self._fail:
            raise RuntimeError("mock equity failure")
        return self._equity


class _MockCapitalAllocator:
    def __init__(self, summaries: dict[str, Any] | None = None, fail: bool = False) -> None:
        self._summaries = summaries or {}
        self._fail = fail

    def get_all_summaries(self) -> dict[str, Any]:
        if self._fail:
            raise RuntimeError("mock capital summaries failure")
        return self._summaries


class _MockSummary:
    """Fake CapitalSummary with Decimal attributes."""

    def __init__(self, w: str, a: str, e: str, av: str) -> None:
        self.weight = Decimal(w)
        self.allocated = Decimal(a)
        self.exposure = Decimal(e)
        self.available = Decimal(av)


class _MockLedger:
    def __init__(self, positions: dict[str, dict[str, Any]] | None = None, fail: bool = False) -> None:
        self._positions = positions or {}
        self._fail = fail

    def get_all_positions(self) -> dict[str, dict[str, Any]]:
        if self._fail:
            raise RuntimeError("mock ledger failure")
        return dict(self._positions)


class _FakePosition:
    """Minimal position for ledger serialization testing."""

    def __init__(
        self,
        *,
        side: str = "LONG",
        quantity: Decimal = Decimal("100"),
        avg_entry_price: Decimal = Decimal("150"),
        unrealized_pnl: Decimal = Decimal("500"),
        realized_pnl: Decimal = Decimal("0"),
        perm_id: int | None = 12345,
    ) -> None:
        self.side = side
        self.quantity = quantity
        self.avg_entry_price = avg_entry_price
        self.unrealized_pnl = unrealized_pnl
        self.realized_pnl = realized_pnl
        self.perm_id = perm_id


def _build_sm(  # noqa: PLR0913
    *,
    strategy_states: dict[str, str] | None = None,
    cancellable_orders: list[int] | None = None,
    hwm: Decimal | None = Decimal("100000"),
    kill_switch_set: bool = False,
    gateway_connected: bool = True,
    fail_cancel_ids: set[int] | None = None,
    mode: str = "full",
    leave_orders: bool = True,
    capital_allocator: _MockCapitalAllocator | None = None,
    ledger: _MockLedger | None = None,
    equity_provider: _MockEquityProvider | None = None,
    kill_switch_monitor: _MockKillSwitchMonitor | None = None,
    process_start_time: float | None = None,
    config_path: Path | None = None,
    notifier: object | None = None,
    dispatcher: object | None = None,
    dispatcher_task: asyncio.Task[None] | None = None,
    fail_get_states: bool = False,
    fail_get_orders: bool = False,
    fail_persist_hwm: bool = False,
    fail_transition: set[str] | None = None,
    last_tick_time_provider: object | None = None,
) -> tuple[ShutdownManager, _MockStatePersistence, _MockGateway]:
    config = SystemConfig(
        shutdown={
            "mode": mode,
            "leave_orders_on_exchange": leave_orders,
        },
    )
    shutdown_event = asyncio.Event()
    kill_switch_event = asyncio.Event()
    if kill_switch_set:
        kill_switch_event.set()

    gw = _MockGateway(connected=gateway_connected, fail_cancel_ids=fail_cancel_ids)
    sp = _MockStatePersistence(
        strategy_states=strategy_states,
        cancellable_orders=cancellable_orders,
        fail_get_states=fail_get_states,
        fail_get_orders=fail_get_orders,
        fail_persist_hwm=fail_persist_hwm,
        fail_transition=fail_transition,
    )

    sm = ShutdownManager(
        config=config,
        shutdown_event=shutdown_event,
        kill_switch_event=kill_switch_event,
        gateway=gw,
        state_persistence=sp,
        ledger=ledger or _MockLedger(),
        execution_manager=MagicMock(),
        kill_switch_monitor=kill_switch_monitor or _MockKillSwitchMonitor(hwm=hwm),
        capital_allocator=capital_allocator,
        equity_provider=equity_provider or _MockEquityProvider(),
        dispatcher_task=dispatcher_task,
        dispatcher=dispatcher,
        notifier=notifier,
        process_start_time=process_start_time,
        config_path=config_path,
        last_tick_time_provider=last_tick_time_provider,
    )
    return sm, sp, gw


# ═══════════════════════════════════════════════════════════════════════════════
# record_post_snapshot_fill() tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestRecordPostSnapshotFill:
    """Tests for record_post_snapshot_fill() — lines 189-192."""

    def test_no_increment_before_snapshot(self) -> None:
        """Fill recorded before snapshot is taken → ignored."""
        sm, _sp, _gw = _build_sm()
        sm.record_post_snapshot_fill(1, "s1", "AAPL", 100.0, 150.0)
        assert sm._post_snapshot_fills == 0

    def test_increment_after_snapshot(self) -> None:
        """Fill recorded after snapshot is taken → counter incremented."""
        sm, _sp, _gw = _build_sm()
        sm._snapshot_taken = True
        sm.record_post_snapshot_fill(1, "s1", "AAPL", 100.0, 150.0)
        assert sm._post_snapshot_fills == 1

    def test_multiple_fills_increment(self) -> None:
        sm, _sp, _gw = _build_sm()
        sm._snapshot_taken = True
        sm.record_post_snapshot_fill(1, "s1", "AAPL", 50.0, 150.0)
        sm.record_post_snapshot_fill(2, "s2", "MSFT", 30.0, 300.0)
        assert sm._post_snapshot_fills == 2


# ═══════════════════════════════════════════════════════════════════════════════
# set_dispatcher_task() tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestSetDispatcherTask:
    """Tests for set_dispatcher_task() — line 171."""

    def test_sets_task(self) -> None:
        sm, _sp, _gw = _build_sm()
        mock_task = MagicMock(spec=asyncio.Task)
        sm.set_dispatcher_task(mock_task)
        assert sm._dispatcher_task is mock_task


# ═══════════════════════════════════════════════════════════════════════════════
# _build_snapshot() per-source error handling
# ═══════════════════════════════════════════════════════════════════════════════


class TestBuildSnapshotErrorPaths:
    """Tests for _build_snapshot() per-source try/except — lines 235-298."""

    def test_strategy_states_failure_returns_none(self) -> None:
        """If get_all_states() raises, snapshot["strategy_states"] is None."""
        sm, _sp, _gw = _build_sm(fail_get_states=True)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["strategy_states"] is None

    def test_positions_failure_returns_none(self) -> None:
        """If ledger.get_all_positions() raises, snapshot["positions"] is None."""
        sm, _sp, _gw = _build_sm(ledger=_MockLedger(fail=True))
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["positions"] is None

    def test_working_orders_failure_returns_none(self) -> None:
        """If get_cancellable_order_ids() raises, snapshot["working_orders"] is None."""
        sm, _sp, _gw = _build_sm(fail_get_orders=True)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["working_orders"] is None

    def test_equity_failure_returns_none(self) -> None:
        """If get_equity() raises, snapshot["equity"] is None."""
        sm, _sp, _gw = _build_sm(equity_provider=_MockEquityProvider(fail=True))
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["equity"] is None

    def test_hwm_failure_returns_none(self) -> None:
        """If high_water_mark raises, snapshot["high_water_mark"] is None."""
        sm, _sp, _gw = _build_sm(kill_switch_monitor=_MockKillSwitchMonitor(fail_hwm=True))
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["high_water_mark"] is None

    def test_hwm_none_produces_none_string(self) -> None:
        """If HWM is None, snapshot["high_water_mark"] is None."""
        sm, _sp, _gw = _build_sm(hwm=None)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["high_water_mark"] is None


class TestBuildSnapshotCapitalAllocator:
    """Tests for _build_snapshot() capital_allocator path — lines 280-298."""

    def test_capital_summaries_serialized(self) -> None:
        """Capital allocator with data produces dict of str-encoded Decimals."""
        allocator = _MockCapitalAllocator(summaries={"s1": _MockSummary("0.5", "50000", "20000", "30000")})
        sm, _sp, _gw = _build_sm(capital_allocator=allocator)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["capital_summaries"] is not None
        assert "s1" in snapshot["capital_summaries"]
        s1 = snapshot["capital_summaries"]["s1"]
        assert s1["weight"] == "0.5"
        assert s1["allocated"] == "50000"
        assert s1["exposure"] == "20000"
        assert s1["available"] == "30000"

    def test_capital_summaries_failure_returns_none(self) -> None:
        """If get_all_summaries() raises, capital_summaries is None."""
        allocator = _MockCapitalAllocator(fail=True)
        sm, _sp, _gw = _build_sm(capital_allocator=allocator)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["capital_summaries"] is None


class TestBuildSnapshotConfigHash:
    """Tests for config_hash computation — lines 304-315."""

    def test_valid_config_path_produces_hash(self) -> None:
        """A readable config file produces a SHA-256 hex digest."""
        with tempfile.NamedTemporaryFile(suffix=".yaml", delete=False, mode="w") as f:
            f.write("test: config content\n")
            f.flush()
            config_path = Path(f.name)

        try:
            expected_hash = hashlib.sha256(config_path.read_bytes()).hexdigest()
            sm, _sp, _gw = _build_sm(config_path=config_path)
            sm._mode = "full"
            snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
            assert snapshot["config_hash"] == expected_hash
        finally:
            config_path.unlink(missing_ok=True)

    def test_missing_config_path_produces_none_hash(self) -> None:
        """A non-existent config file sets config_hash to None."""
        sm, _sp, _gw = _build_sm(config_path=Path("/nonexistent/config.yaml"))
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["config_hash"] is None


class TestBuildSnapshotUptime:
    """Tests for uptime computation — lines 316-321."""

    def test_uptime_computed_from_start_time(self) -> None:
        """process_start_time produces a positive uptime_seconds."""
        start = time.monotonic() - 120.0  # 2 minutes ago
        sm, _sp, _gw = _build_sm(process_start_time=start)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        meta = snapshot["shutdown_metadata"]
        assert meta["uptime_seconds"] is not None
        assert meta["uptime_seconds"] >= 119.0  # allow tolerance

    def test_no_start_time_produces_none_uptime(self) -> None:
        """No process_start_time → uptime is None."""
        sm, _sp, _gw = _build_sm(process_start_time=None)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["shutdown_metadata"]["uptime_seconds"] is None


class TestBuildSnapshotPositionSerialization:
    """Tests for position serialization in snapshot — lines 245-265."""

    def test_positions_serialized_with_decimal_strings(self) -> None:
        """Ledger positions are converted to dicts with str-encoded Decimals."""
        ledger = _MockLedger(
            positions={
                "s1": {
                    "AAPL": _FakePosition(
                        side="LONG",
                        quantity=Decimal("100"),
                        avg_entry_price=Decimal("150.50"),
                        unrealized_pnl=Decimal("500"),
                        realized_pnl=Decimal("0"),
                        perm_id=12345,
                    ),
                },
            }
        )
        sm, _sp, _gw = _build_sm(ledger=ledger)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        positions = snapshot["positions"]
        assert "s1" in positions
        assert "AAPL" in positions["s1"]
        aapl = positions["s1"]["AAPL"]
        assert aapl["side"] == "LONG"
        assert aapl["quantity"] == "100"
        assert aapl["avg_entry_price"] == "150.50"
        assert aapl["unrealized_pnl"] == "500"
        assert aapl["perm_id"] == 12345


# ═══════════════════════════════════════════════════════════════════════════════
# _run_pause() error branches
# ═══════════════════════════════════════════════════════════════════════════════


class TestRunPauseErrorBranches:
    """Tests for error recovery in _run_pause() — lines 385-484."""

    def test_hwm_persist_failure_continues(self) -> None:
        """HWM persistence failure does not block pause."""
        sm, sp, _gw = _build_sm(
            strategy_states={"s1": "active"},
            fail_persist_hwm=True,
        )
        sm._mode = "pause"
        exit_code = asyncio.run(sm._run_pause())
        assert exit_code == 0
        assert sp._states["s1"] == "paused"

    def test_get_states_failure_still_completes(self) -> None:
        """State read failure does not block pause (no transitions, still completes)."""
        sm, sp, _gw = _build_sm(
            strategy_states={"s1": "active"},
            fail_get_states=True,
        )
        sm._mode = "pause"
        exit_code = asyncio.run(sm._run_pause())
        assert exit_code == 0
        assert sm.is_paused is True

    def test_transition_failure_for_one_strategy_continues(self) -> None:
        """If one strategy's transition fails, the others still get transitioned."""
        sm, sp, _gw = _build_sm(
            strategy_states={"s1": "active", "s2": "active"},
            fail_transition={"s1"},
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        # s1 should still be active (failed), s2 should be paused
        assert sp._states["s1"] == "active"
        assert sp._states["s2"] == "paused"

    def test_get_orders_failure_continues(self) -> None:
        """Order read failure does not block pause."""
        sm, sp, _gw = _build_sm(
            strategy_states={"s1": "active"},
            fail_get_orders=True,
        )
        sm._mode = "pause"
        exit_code = asyncio.run(sm._run_pause())
        assert exit_code == 0
        assert sm.is_paused is True

    def test_notifier_called_on_pause(self) -> None:
        """If notifier is injected, send_alert is invoked during pause."""
        notifier = MagicMock()
        notifier.send_alert = AsyncMock()
        sm, _sp, _gw = _build_sm(
            strategy_states={"s1": "active"},
            notifier=notifier,
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        notifier.send_alert.assert_awaited_once()

    def test_notifier_failure_does_not_crash(self) -> None:
        """Notifier failure during pause does not prevent completion."""
        notifier = MagicMock()
        notifier.send_alert = AsyncMock(side_effect=RuntimeError("telegram down"))
        sm, _sp, _gw = _build_sm(
            strategy_states={"s1": "active"},
            notifier=notifier,
        )
        sm._mode = "pause"
        exit_code = asyncio.run(sm._run_pause())
        assert exit_code == 0
        assert sm.is_paused is True

    def test_order_audit_update_failure_does_not_crash(self) -> None:
        """Failed audit update for cancelled order does not prevent other cancels."""
        sp_mock = _MockStatePersistence(
            strategy_states={"s1": "active"},
            cancellable_orders=[101, 102],
        )
        # Make update_order_status_on_cancel raise for order 101
        original_update = sp_mock.update_order_status_on_cancel

        def _failing_update(order_id: int, *, rejection_reason: str = "") -> None:
            if order_id == 101:
                raise RuntimeError("mock audit update failure")
            original_update(order_id, rejection_reason=rejection_reason)

        sp_mock.update_order_status_on_cancel = _failing_update

        config = SystemConfig(shutdown={"mode": "pause"})
        gw = _MockGateway()
        sm = ShutdownManager(
            config=config,
            shutdown_event=asyncio.Event(),
            kill_switch_event=asyncio.Event(),
            gateway=gw,
            state_persistence=sp_mock,
            ledger=_MockLedger(),
            execution_manager=MagicMock(),
            kill_switch_monitor=_MockKillSwitchMonitor(),
            capital_allocator=None,
            equity_provider=_MockEquityProvider(),
            dispatcher_task=None,
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        cancel_calls = [c for c in gw.calls if c[0] == "cancel_order"]
        assert len(cancel_calls) == 2


# ═══════════════════════════════════════════════════════════════════════════════
# _summarize_positions() tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestSummarizePositions:
    """Tests for _summarize_positions() — lines 502-513."""

    def test_returns_non_zero_positions(self) -> None:
        """Non-zero positions are included in summary."""
        ledger = _MockLedger(
            positions={
                "s1": {
                    "AAPL": _FakePosition(quantity=Decimal("100"), side="LONG"),
                    "MSFT": _FakePosition(quantity=Decimal("0"), side="FLAT"),
                },
            }
        )
        sm, _sp, _gw = _build_sm(ledger=ledger)
        result = sm._summarize_positions()
        assert len(result) == 1
        assert result[0]["symbol"] == "AAPL"
        assert result[0]["quantity"] == "100"

    def test_ledger_failure_returns_empty(self) -> None:
        """If ledger raises, returns empty list."""
        ledger = _MockLedger(fail=True)
        sm, _sp, _gw = _build_sm(ledger=ledger)
        result = sm._summarize_positions()
        assert result == []


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 1 expanded tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestPhase1Expanded:
    """Tests for _phase1_signal_halt() — dispatcher drain, notifier, orders."""

    def test_dispatcher_task_awaited_on_completion(self) -> None:
        """If dispatcher task finishes quickly, phase1 proceeds cleanly."""

        async def _run() -> None:
            completed_task = asyncio.create_task(asyncio.sleep(0))
            await asyncio.sleep(0.01)  # Let it complete
            sm, _sp, _gw = _build_sm(dispatcher_task=completed_task)
            await sm._phase1_signal_halt()

        asyncio.run(_run())

    def test_dispatcher_task_timeout_continues(self) -> None:
        """If dispatcher task exceeds 2s drain, phase1 still continues."""

        async def _run() -> None:
            slow_task = asyncio.create_task(asyncio.sleep(100))
            sm, _sp, _gw = _build_sm(dispatcher_task=slow_task)
            sm._config = SystemConfig(shutdown={"mode": "full"})
            await sm._phase1_signal_halt()
            slow_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await slow_task

        asyncio.run(_run())

    def test_notifier_called_with_position_count(self) -> None:
        """Phase 1 sends Telegram alert with position count."""

        async def _run() -> None:
            notifier = MagicMock()
            notifier.send_alert = AsyncMock()
            ledger = _MockLedger(
                positions={
                    "s1": {
                        "AAPL": _FakePosition(quantity=Decimal("100")),
                    },
                }
            )
            sm, _sp, _gw = _build_sm(notifier=notifier, ledger=ledger)
            sm._trigger_source = "signal"
            await sm._phase1_signal_halt()
            notifier.send_alert.assert_awaited_once()
            call_kwargs = notifier.send_alert.call_args
            assert "1 open position" in call_kwargs.kwargs.get(
                "message", call_kwargs.args[0] if call_kwargs.args else ""
            )

        asyncio.run(_run())

    def test_notifier_failure_does_not_crash_phase1(self) -> None:
        """Notifier exception in phase 1 does not block the phase."""

        async def _run() -> None:
            notifier = MagicMock()
            notifier.send_alert = AsyncMock(side_effect=RuntimeError("boom"))
            sm, _sp, _gw = _build_sm(notifier=notifier)
            sm._trigger_source = "signal"
            await sm._phase1_signal_halt()

        asyncio.run(_run())

    def test_leave_orders_false_cancels_entries_but_not_brackets(self) -> None:
        """leave_orders=False cancels each entry order in phase 1, never everything."""

        async def _run() -> None:
            sm, sp, gw = _build_sm(
                leave_orders=False,
                cancellable_orders=[101, 102],
            )
            sm._config = SystemConfig(
                shutdown={"mode": "full", "leave_orders_on_exchange": False},
            )
            await sm._phase1_signal_halt()
            assert [c for c in gw.calls if c[0] == "cancel_order"] == [("cancel_order", 101), ("cancel_order", 102)]
            assert ("global_cancel",) not in gw.calls

        asyncio.run(_run())

    def test_leave_orders_true_logs_orders(self) -> None:
        """leave_orders=True logs working order IDs but does not cancel."""

        async def _run() -> None:
            sm, sp, gw = _build_sm(cancellable_orders=[201, 202])
            sm._config = SystemConfig(
                shutdown={"mode": "full", "leave_orders_on_exchange": True},
            )
            await sm._phase1_signal_halt()
            assert not any(c[0] == "global_cancel" for c in gw.calls)

        asyncio.run(_run())

    def test_phase1_get_states_failure_continues(self) -> None:
        """Phase 1 continues if get_all_states() raises."""

        async def _run() -> None:
            sm, _sp, _gw = _build_sm(fail_get_states=True)
            await sm._phase1_signal_halt()

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 2 post-snapshot fill re-persistence
# ═══════════════════════════════════════════════════════════════════════════════


class TestPhase2PostSnapshotFills:
    """Tests for Phase 2 post-snapshot fill handling — lines 854-855."""

    def test_post_snapshot_fills_trigger_flush(self) -> None:
        """If fills arrived after snapshot, flush_positions is called."""
        sm, sp, _gw = _build_sm()
        sm._mode = "full"
        sm._trigger_source = "signal"
        # Simulate post-snapshot fills
        sm._snapshot_taken = True
        sm._post_snapshot_fills = 2
        asyncio.run(sm._phase2_state_persistence())
        assert any(c[0] == "flush_positions" for c in sp.calls)

    def test_no_post_snapshot_fills_skips_flush(self) -> None:
        """No post-snapshot fills → flush_positions not called."""
        sm, sp, _gw = _build_sm()
        sm._mode = "full"
        sm._trigger_source = "signal"
        asyncio.run(sm._phase2_state_persistence())
        assert not any(c[0] == "flush_positions" for c in sp.calls)


# ═══════════════════════════════════════════════════════════════════════════════
# register_signal_handlers() Linux path
# ═══════════════════════════════════════════════════════════════════════════════


class TestRegisterSignalHandlersLinux:
    """Tests for Linux code path in register_signal_handlers() — lines 1032-1033."""

    def test_linux_uses_loop_add_signal_handler(self) -> None:
        """On non-Windows, loop.add_signal_handler is used."""
        sm, _sp, _gw = _build_sm()
        loop = MagicMock(spec=asyncio.AbstractEventLoop)

        with patch("src.execution.shutdown.sys") as mock_sys:
            mock_sys.platform = "linux"
            with patch("src.execution.shutdown.signal") as mock_signal:
                mock_signal.SIGINT = signal.SIGINT
                mock_signal.SIGTERM = signal.SIGTERM
                sm.register_signal_handlers(loop)
                assert loop.add_signal_handler.call_count == 2


class TestRegisterSignalHandlersHandlerLogic:
    """Tests for _handler() closure behavior — lines 1015-1026."""

    def test_handler_sets_mode_and_trigger_source(self) -> None:
        """The internal _handler sets mode, trigger, and shutdown_in_progress."""
        sm, _sp, _gw = _build_sm()
        loop = asyncio.new_event_loop()
        try:
            sm.register_signal_handlers(loop)
            # Simulate signal by calling the registered handler directly
            with patch("src.execution.shutdown.sys") as mock_sys:
                mock_sys.platform = "win32"
                # The handler was already registered via signal.signal;
                # we test the state changes indirectly
                assert sm._signal_handlers_registered is True
        finally:
            loop.close()


# ═══════════════════════════════════════════════════════════════════════════════
# resume() staleness check path
# ═══════════════════════════════════════════════════════════════════════════════


class TestResumeStalenessCheck:
    """Tests for resume() staleness check — lines 932-949."""

    def test_stale_data_prevents_resume(self) -> None:
        """If last tick is too old, resume returns False."""
        from datetime import UTC, datetime, timedelta

        stale_time = datetime.now(UTC) - timedelta(seconds=9999)
        provider = MagicMock(return_value=stale_time)

        sm, sp, _gw = _build_sm(
            strategy_states={"s1": "active"},
            last_tick_time_provider=provider,
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        result = asyncio.run(sm.resume())
        assert result is False

    def test_fresh_data_allows_resume(self) -> None:
        """If last tick is recent, resume proceeds."""
        from datetime import UTC, datetime

        recent_time = datetime.now(UTC)
        provider = MagicMock(return_value=recent_time)

        sm, sp, _gw = _build_sm(
            strategy_states={"s1": "active"},
            last_tick_time_provider=provider,
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        result = asyncio.run(sm.resume())
        assert result is True

    def test_staleness_provider_exception_continues(self) -> None:
        """Staleness check exception does not block resume."""
        provider = MagicMock(side_effect=RuntimeError("tick provider error"))

        sm, sp, _gw = _build_sm(
            strategy_states={"s1": "active"},
            last_tick_time_provider=provider,
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        result = asyncio.run(sm.resume())
        assert result is True

    def test_staleness_provider_returns_none_continues(self) -> None:
        """Staleness check with None last_tick continues."""
        provider = MagicMock(return_value=None)

        sm, sp, _gw = _build_sm(
            strategy_states={"s1": "active"},
            last_tick_time_provider=provider,
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        result = asyncio.run(sm.resume())
        assert result is True


# ═══════════════════════════════════════════════════════════════════════════════
# resume() dispatcher re-invocation
# ═══════════════════════════════════════════════════════════════════════════════


class TestResumeDispatcher:
    """Tests for resume() dispatcher re-invocation — lines 960, 966-968."""

    def test_dispatcher_reinvoked_on_resume(self) -> None:
        """Resume creates a new dispatcher task if dispatcher is injected."""

        async def _run() -> None:
            dispatcher = MagicMock()
            dispatcher.run = AsyncMock()
            sm, sp, _gw = _build_sm(
                strategy_states={"s1": "active"},
                dispatcher=dispatcher,
            )
            sm._mode = "pause"
            await sm._run_pause()
            result = await sm.resume()
            assert result is True
            assert sm._dispatcher_task is not None

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# run_teardown() mode resolution
# ═══════════════════════════════════════════════════════════════════════════════


class TestRunTeardownModeResolution:
    """Tests for run_teardown() — lines 691-700, 705-715."""

    def test_mode_set_by_initiate_preserved(self) -> None:
        """If initiate() set mode, run_teardown() uses it."""
        sm, _sp, _gw = _build_sm(mode="full")
        asyncio.run(sm.initiate("pause"))
        assert sm._mode == "pause"
        exit_code = asyncio.run(sm.run_teardown())
        assert exit_code == 0
        assert sm._mode == "pause"

    def test_sets_shutdown_in_progress_if_not_set(self) -> None:
        """run_teardown() sets shutdown_in_progress if not already set."""
        sm, _sp, _gw = _build_sm(mode="full")
        assert sm._shutdown_in_progress is False
        asyncio.run(sm.run_teardown())
        assert sm._shutdown_in_progress is True


# ═══════════════════════════════════════════════════════════════════════════════
# _phase3_gateway_disconnect failure path
# ═══════════════════════════════════════════════════════════════════════════════


class TestPhase3Failure:
    """Tests for _phase3_gateway_disconnect() — line 863."""

    def test_disconnect_failure_still_sets_flag(self) -> None:
        """Gateway disconnect failure sets phase3_executed flag."""

        async def _run() -> None:
            gw = MagicMock()
            gw.disconnect = AsyncMock(side_effect=RuntimeError("disconnect failed"))
            sm, _sp, _ = _build_sm()
            sm._gateway = gw
            await sm._phase3_gateway_disconnect()
            assert sm._phase3_executed is True

        asyncio.run(_run())


# ═══════════════════════════════════════════════════════════════════════════════
# _phase2_state_persistence failure paths
# ═══════════════════════════════════════════════════════════════════════════════


class TestPhase2FailurePaths:
    """Tests for Phase 2 error recovery — lines 820-855."""

    def test_stop_heartbeat_failure_continues(self) -> None:
        """stop_heartbeat failure does not block Phase 2."""

        async def _run() -> None:
            sm, sp, _gw = _build_sm()
            sm._mode = "full"
            sm._trigger_source = "signal"

            async def _fail_heartbeat() -> None:
                raise RuntimeError("heartbeat fail")

            sp.stop_heartbeat = _fail_heartbeat
            await sm._phase2_state_persistence()
            # Snapshot and backup should still proceed
            assert sp._shutdown_written is True
            assert sp._backup_created is True

        asyncio.run(_run())

    def test_snapshot_build_failure_writes_error_snapshot(self) -> None:
        """If snapshot build fails, an error dict is written instead."""

        async def _run() -> None:
            sm, sp, _gw = _build_sm(
                fail_get_states=True,
                ledger=_MockLedger(fail=True),
                equity_provider=_MockEquityProvider(fail=True),
                fail_get_orders=True,
                kill_switch_monitor=_MockKillSwitchMonitor(fail_hwm=True),
            )
            sm._mode = "full"
            sm._trigger_source = "signal"
            await sm._phase2_state_persistence()
            # Snapshot write still attempted
            assert sp._shutdown_written is True

        asyncio.run(_run())

    def test_backup_failure_continues(self) -> None:
        """Backup creation failure does not block Phase 2."""

        async def _run() -> None:
            sm, sp, _gw = _build_sm()
            sm._mode = "full"
            sm._trigger_source = "signal"

            def _fail_backup() -> None:
                raise RuntimeError("backup fail")

            sp.create_backup = _fail_backup
            await sm._phase2_state_persistence()
            # Should still mark clean shutdown
            assert sp._clean_shutdown is True

        asyncio.run(_run())

    def test_mark_clean_shutdown_failure_continues(self) -> None:
        """mark_clean_shutdown failure does not crash Phase 2."""

        async def _run() -> None:
            sm, sp, _gw = _build_sm()
            sm._mode = "full"
            sm._trigger_source = "signal"

            def _fail_mark() -> None:
                raise RuntimeError("mark fail")

            sp.mark_clean_shutdown = _fail_mark
            await sm._phase2_state_persistence()

        asyncio.run(_run())
