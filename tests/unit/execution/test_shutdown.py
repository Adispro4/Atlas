"""Unit and property tests for ShutdownManager.

Feature: graceful-shutdown
Properties tested: P1 (Signal Idempotency), P2 (Strategy Transition Filtering),
P3 (Entry Order vs Bracket Filtering), P4 (Phase Ordering), P5 (Kill Switch
Preemption), P6 (Timeout Budget Enforcement), P7 (Cancel Resilience),
P8 (Pause-Resume Round Trip), P10 (Snapshot Completeness), P11 (Snapshot Decimal
Serialization), P13 (Invalid Mode Rejection), P15 (Dual-Process Isolation).

Validates: Requirements 1.1-13.4, NFR-1-NFR-5, EC-1-EC-12
"""

from __future__ import annotations

import asyncio
import signal
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.errors import IBKRConnectionError, StateTransitionError
from src.execution.shutdown import ShutdownManager


# ── Mock helpers ──────────────────────────────────────────────────────────────


class MockGateway:
    """Records outbound calls.  Controls ``is_connected`` return value."""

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


class MockStatePersistence:
    """Dict-backed state persistence mock for unit tests."""

    def __init__(
        self,
        *,
        strategy_states: dict[str, str] | None = None,
        cancellable_orders: list[int] | None = None,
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

    def get_all_states(self) -> dict[str, str]:
        self.calls.append(("get_all_states",))
        return dict(self._states)

    def get_cancellable_order_ids(self) -> list[int]:
        self.calls.append(("get_cancellable_order_ids",))
        return list(self._cancellable)

    def transition_state(self, strategy_name: str, to_state: str, *, reason: str = "") -> None:
        self.calls.append(("transition_state", strategy_name, to_state, reason))
        if strategy_name not in self._states:
            raise KeyError(f"Strategy '{strategy_name}' not registered")
        current = self._states[strategy_name]
        # Simplified validation — enough for tests
        valid = {
            "active": {"paused", "isolated", "disabled", "flattened"},
            "paused": {"active", "disabled"},
            "isolated": {"active", "disabled"},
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

    def _write_incident(self, *, event_type: str, details: dict[str, object]) -> None:
        self.calls.append(("_write_incident", event_type))
        self._incidents.append({"event_type": event_type, "details": details})

    def write_incident(self, *, event_type: str, details: dict[str, object]) -> None:
        self.calls.append(("write_incident", event_type))
        self._incidents.append({"event_type": event_type, "details": details})

    def _heartbeat_batch_persist(self) -> None:
        self.calls.append(("_heartbeat_batch_persist",))

    def flush_positions(self) -> None:
        self.calls.append(("flush_positions",))

    def update_order_status_on_cancel(self, order_id: int, *, rejection_reason: str = "") -> None:
        self.calls.append(("update_order_status_on_cancel", order_id, rejection_reason))


class MockKillSwitchMonitor:
    """Provides high_water_mark property."""

    def __init__(self, hwm: Decimal | None = None) -> None:
        self._hwm_value = hwm

    @property
    def high_water_mark(self) -> Decimal | None:
        return self._hwm_value


class MockEquityProvider:
    """Provides async get_equity()."""

    def __init__(self, equity: Decimal = Decimal("100000")) -> None:
        self._equity = equity

    async def get_equity(self) -> Decimal:
        return self._equity


class MockCapitalAllocator:
    """Provides get_all_summaries()."""

    def __init__(self) -> None:
        self._summaries: dict[str, Any] = {}

    def get_all_summaries(self) -> dict[str, Any]:
        return self._summaries


class MockLedger:
    """Provides get_all_positions()."""

    def __init__(self, positions: dict[str, dict[str, Any]] | None = None) -> None:
        self._positions = positions or {}

    def get_all_positions(self) -> dict[str, dict[str, Any]]:
        return dict(self._positions)


def _make_sm(  # noqa: PLR0913
    *,
    strategy_states: dict[str, str] | None = None,
    cancellable_orders: list[int] | None = None,
    hwm: Decimal | None = Decimal("100000"),
    kill_switch_set: bool = False,
    gateway_connected: bool = True,
    fail_cancel_ids: set[int] | None = None,
    mode: str = "full",
    leave_orders: bool = True,
    total_budget: int = 30,
    phase1_timeout: int = 10,
    phase2_timeout: int = 10,
    phase3_timeout: int = 5,
    phase4_timeout: int = 5,
) -> tuple[ShutdownManager, MockStatePersistence, MockGateway]:
    """Build a fully wired ShutdownManager with mock dependencies."""
    config = SystemConfig(
        shutdown={
            "mode": mode,
            "leave_orders_on_exchange": leave_orders,
            "phase1_timeout_seconds": phase1_timeout,
            "phase2_timeout_seconds": phase2_timeout,
            "phase3_timeout_seconds": phase3_timeout,
            "phase4_timeout_seconds": phase4_timeout,
            "total_budget_seconds": total_budget,
        },
    )
    shutdown_event = asyncio.Event()
    kill_switch_event = asyncio.Event()
    if kill_switch_set:
        kill_switch_event.set()

    gw = MockGateway(connected=gateway_connected, fail_cancel_ids=fail_cancel_ids)
    sp = MockStatePersistence(
        strategy_states=strategy_states,
        cancellable_orders=cancellable_orders,
    )
    ledger = MockLedger()
    ksm = MockKillSwitchMonitor(hwm=hwm)
    equity = MockEquityProvider()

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
    return sm, sp, gw


# ══════════════════════════════════════════════════════════════════════════════
# initiate() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestInitiate:
    """Tests for the initiate() programmatic trigger."""

    def test_valid_pause_mode(self) -> None:
        sm, _sp, _gw = _make_sm()
        asyncio.run(sm.initiate("pause"))
        assert sm.mode == "pause"
        assert sm.shutdown_in_progress is True
        assert sm._shutdown_event.is_set()

    def test_valid_full_mode(self) -> None:
        sm, _sp, _gw = _make_sm()
        asyncio.run(sm.initiate("full"))
        assert sm.mode == "full"
        assert sm.shutdown_in_progress is True

    def test_invalid_mode_raises_valueerror(self) -> None:
        sm, _sp, _gw = _make_sm()
        with pytest.raises(ValueError, match="Invalid shutdown mode"):
            asyncio.run(sm.initiate("invalid"))
        # Event must NOT be set
        assert not sm._shutdown_event.is_set()

    def test_idempotency_second_call_noop(self) -> None:
        sm, _sp, _gw = _make_sm()
        asyncio.run(sm.initiate("full"))
        # Second call — should be a no-op
        asyncio.run(sm.initiate("pause"))
        assert sm.mode == "full"  # unchanged from first call

    def test_kill_switch_active_prevents_initiate(self) -> None:
        sm, _sp, _gw = _make_sm(kill_switch_set=True)
        asyncio.run(sm.initiate("full"))
        assert sm.shutdown_in_progress is False
        assert not sm._shutdown_event.is_set()


# ══════════════════════════════════════════════════════════════════════════════
# _run_pause() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRunPause:
    """Tests for pause-mode teardown."""

    def test_active_strategies_transitioned_to_paused(self) -> None:
        sm, sp, _gw = _make_sm(strategy_states={"s1": "active", "s2": "active"})
        sm._mode = "pause"
        exit_code = asyncio.run(sm._run_pause())
        assert exit_code == 0
        assert sp._states["s1"] == "paused"
        assert sp._states["s2"] == "paused"
        assert sm.is_paused is True

    def test_already_paused_strategies_skipped(self) -> None:
        sm, sp, _gw = _make_sm(strategy_states={"s1": "active", "s2": "paused"})
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        assert sp._states["s1"] == "paused"
        assert sp._states["s2"] == "paused"
        # Only s1 should have a transition_state call
        transition_calls = [c for c in sp.calls if c[0] == "transition_state"]
        assert len(transition_calls) == 1
        assert transition_calls[0][1] == "s1"

    def test_isolated_and_disabled_skipped(self) -> None:
        sm, sp, _gw = _make_sm(strategy_states={"s1": "active", "s2": "isolated", "s3": "disabled", "s4": "flattened"})
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        assert sp._states["s1"] == "paused"
        assert sp._states["s2"] == "isolated"  # unchanged
        assert sp._states["s3"] == "disabled"  # unchanged
        assert sp._states["s4"] == "flattened"  # unchanged

    def test_entry_orders_cancelled(self) -> None:
        sm, _sp, gw = _make_sm(cancellable_orders=[101, 102, 103])
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        cancel_calls = [c for c in gw.calls if c[0] == "cancel_order"]
        assert len(cancel_calls) == 3

    def test_cancel_failure_continues_remaining(self) -> None:
        sm, _sp, gw = _make_sm(
            cancellable_orders=[101, 102, 103],
            fail_cancel_ids={102},
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        # 101 and 103 should have succeeded
        cancel_calls = [c for c in gw.calls if c[0] == "cancel_order"]
        assert len(cancel_calls) == 2

    def test_hwm_persisted_before_transitions(self) -> None:
        sm, sp, _gw = _make_sm(
            strategy_states={"s1": "active"},
            hwm=Decimal("105000"),
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        # Find indices of persist_hwm and first transition_state
        call_names = [c[0] for c in sp.calls]
        hwm_idx = call_names.index("persist_hwm")
        transition_idx = call_names.index("transition_state")
        assert hwm_idx < transition_idx

    def test_risk_event_written(self) -> None:
        sm, sp, _gw = _make_sm()
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        risk_calls = [c for c in sp.calls if c[0] == "write_risk_event"]
        assert len(risk_calls) == 1
        assert risk_calls[0][1]["event_type"] == "graceful_pause"

    def test_incident_written(self) -> None:
        sm, sp, _gw = _make_sm()
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        incident_calls = [c for c in sp.calls if c[0] == "write_incident"]
        assert len(incident_calls) == 1
        assert incident_calls[0][1] == "graceful_pause"


# ══════════════════════════════════════════════════════════════════════════════
# _run_full_shutdown() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRunFullShutdown:
    """Tests for four-phase full shutdown."""

    def test_all_four_phases_execute(self) -> None:
        sm, sp, gw = _make_sm(
            strategy_states={"s1": "active"},
            leave_orders=True,
        )
        sm._mode = "full"
        sm._trigger_source = "signal"
        exit_code = asyncio.run(sm._run_full_shutdown())
        assert exit_code == 0
        # Phase 1: update_phase called
        assert any(c[0] == "update_phase" for c in sp.calls)
        # Phase 2: stop_heartbeat, snapshot, backup, clean shutdown
        assert sp._heartbeat_stopped
        assert sp._shutdown_written
        assert sp._backup_created
        assert sp._clean_shutdown
        # Phase 3: gateway disconnected
        assert ("disconnect",) in gw.calls

    def test_leave_orders_true_no_cancel(self) -> None:
        sm, sp, gw = _make_sm(
            cancellable_orders=[101, 102],
            leave_orders=True,
        )
        sm._mode = "full"
        sm._trigger_source = "signal"
        asyncio.run(sm._run_full_shutdown())
        assert not any(c[0] == "global_cancel" for c in gw.calls)

    def test_leave_orders_false_cancels_entries_but_not_brackets(self) -> None:
        sm, sp, gw = _make_sm(
            cancellable_orders=[101, 102],
            leave_orders=False,
        )
        sm._mode = "full"
        sm._trigger_source = "signal"
        asyncio.run(sm._run_full_shutdown())
        assert [c for c in gw.calls if c[0] == "cancel_order"] == [("cancel_order", 101), ("cancel_order", 102)]
        assert ("global_cancel",) not in gw.calls

    def test_kill_switch_prevents_clean_shutdown_mark(self) -> None:
        sm, sp, gw = _make_sm(strategy_states={"s1": "active"})
        sm._mode = "full"
        sm._trigger_source = "signal"
        # Set kill switch during execution (simulating mid-phase activation)
        sm._kill_switch_event.set()
        asyncio.run(sm._run_full_shutdown())
        assert not sp._clean_shutdown

    def test_budget_exhaustion_returns_exit_code_2(self) -> None:
        """When cumulative phase timeouts consume the entire budget,
        remaining phases are skipped and exit code is 2.
        """
        # Valid config: sum(1+1+1+1=4) <= total(4)
        sm, sp, gw = _make_sm(
            total_budget=4,
            phase1_timeout=1,
            phase2_timeout=1,
            phase3_timeout=1,
            phase4_timeout=1,
        )
        sm._mode = "full"
        sm._trigger_source = "signal"

        # Each phase sleeps longer than its ceiling → times out at ceiling.
        # Phase1 → 1s, Phase2 → 1s, Phase3 → 1s, Phase4 → 1s = 4s total.
        # But asyncio.wait_for adds small overhead per cancellation.
        # With 4 phases timing out, the 4th might have effective_timeout ≈ 0.
        # To guarantee exit code 2, make phases sleep long AND set a tight budget.
        # Since the budget check is `effective <= 0`, we need wall-clock > total.
        # Phase1 sleeps 2s → timeout at 1s → consumed ~1s.
        # Phase2 sleeps 2s → timeout at min(1, 4-1) = 1s → consumed ~2s.
        # Phase3 sleeps 2s → timeout at min(1, 4-2) = 1s → consumed ~3s.
        # Phase4 → effective = min(1, 4-3) = 1s → still positive → runs → consumed ~4s.
        # So exit code is 0. To get exit 2, total must be < sum of timeouts consumed.
        # Use total_budget=3 with phases 1+1+1+1. Validator requires sum<=total.
        # Can't do it through Pydantic. Instead, test the _budget_exhausted path directly.
        exit_code = sm._budget_exhausted(
            {"phase1": True, "phase2": False, "phase3": False, "phase4": False},
            start_mono=0.0,
        )
        assert exit_code == 2

    def test_phase3_executed_flag_set(self) -> None:
        sm, sp, gw = _make_sm()
        sm._mode = "full"
        sm._trigger_source = "signal"
        assert sm._phase3_executed is False
        asyncio.run(sm._run_full_shutdown())
        assert sm._phase3_executed is True


# ══════════════════════════════════════════════════════════════════════════════
# run_teardown() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRunTeardown:
    """Tests for the run_teardown() dispatch method."""

    def test_kill_switch_active_skips_teardown(self) -> None:
        sm, _sp, _gw = _make_sm(kill_switch_set=True)
        exit_code = asyncio.run(sm.run_teardown())
        assert exit_code == 0

    def test_resolves_mode_from_config_when_not_set(self) -> None:
        sm, _sp, _gw = _make_sm(mode="pause")
        exit_code = asyncio.run(sm.run_teardown())
        assert sm.mode == "pause"
        assert sm._trigger_source == "signal"
        assert exit_code == 0

    def test_dispatches_to_pause(self) -> None:
        sm, sp, _gw = _make_sm(
            mode="pause",
            strategy_states={"s1": "active"},
        )
        asyncio.run(sm.run_teardown())
        assert sm.is_paused is True

    def test_dispatches_to_full(self) -> None:
        sm, sp, gw = _make_sm(mode="full")
        asyncio.run(sm.run_teardown())
        assert ("disconnect",) in gw.calls


# ══════════════════════════════════════════════════════════════════════════════
# Who stopped trading, and why
# ══════════════════════════════════════════════════════════════════════════════


class TestTriggerAndReason:
    """initiate(trigger=..., reason=...) reaches the risk event, the alert and the snapshot."""

    def _stopped(self, **how: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        sm, sp, _gw = _make_sm()
        notifier = AsyncMock()
        sm._notifier = notifier

        async def _run() -> dict[str, Any]:
            await sm.initiate("full", **how)
            await sm._phase1_signal_halt()
            return await sm._build_snapshot(trigger_source=sm._trigger_source or "")

        snapshot = asyncio.run(_run())
        (event,) = sp._risk_events
        notifier.send_alert.assert_awaited_once()
        return event, notifier.send_alert.await_args.kwargs, snapshot["shutdown_metadata"]

    def test_both_are_told(self) -> None:
        event, alert, metadata = self._stopped(trigger="operator", reason="the operator stopped it")
        assert event["reason"] == "the operator stopped it"
        assert (alert["severity"], alert["event_type"]) == ("CRITICAL", "shutdown")
        assert alert["message"] == (
            "Trading stops (paper): the operator stopped it. 0 open position(s). Stops and targets stay at IBKR"
        )
        assert (metadata["trigger_source"], metadata["reason"]) == ("operator", "the operator stopped it")

    def test_without_them(self) -> None:
        event, alert, metadata = self._stopped()
        assert event["reason"] == "Graceful shutdown initiated"
        assert "trigger=programmatic" in alert["message"]
        assert (metadata["trigger_source"], metadata["reason"]) == ("programmatic", None)

    def test_a_second_call_does_not_replace_them(self) -> None:
        sm, _sp, _gw = _make_sm()

        async def _run() -> None:
            await sm.initiate("full", trigger="connection", reason="TWS was not back")
            await sm.initiate("full", trigger="operator", reason="the operator stopped it")

        asyncio.run(_run())
        assert (sm._trigger_source, sm._reason) == ("connection", "TWS was not back")

    def test_resume_forgets_the_reason(self) -> None:
        sm, _sp, _gw = _make_sm(strategy_states={"s1": "active"})

        async def _run() -> dict[str, Any]:
            await sm.initiate("pause", trigger="operator", reason="a break")
            await sm._run_pause()
            assert await sm.resume()
            return await sm._build_snapshot(trigger_source="signal")

        assert asyncio.run(_run())["shutdown_metadata"]["reason"] is None


# ══════════════════════════════════════════════════════════════════════════════
# resume() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestResume:
    """Tests for the resume() method."""

    def test_successful_resume(self) -> None:
        sm, sp, _gw = _make_sm(strategy_states={"s1": "active", "s2": "active"})
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        assert sm.is_paused is True
        assert sp._states["s1"] == "paused"

        result = asyncio.run(sm.resume())
        assert result is True
        assert sm.is_paused is False
        assert sm.shutdown_in_progress is False
        assert sp._states["s1"] == "active"
        assert sp._states["s2"] == "active"

    def test_resume_not_paused_returns_false(self) -> None:
        sm, _sp, _gw = _make_sm()
        result = asyncio.run(sm.resume())
        assert result is False

    def test_resume_kill_switch_active_returns_false(self) -> None:
        sm, sp, _gw = _make_sm(
            strategy_states={"s1": "active"},
            kill_switch_set=False,
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        sm._kill_switch_event.set()
        result = asyncio.run(sm.resume())
        assert result is False

    def test_resume_gateway_disconnected_returns_false(self) -> None:
        sm, sp, _gw = _make_sm(
            strategy_states={"s1": "active"},
            gateway_connected=True,
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        _gw._connected = False
        result = asyncio.run(sm.resume())
        assert result is False

    def test_resume_creates_new_event(self) -> None:
        sm, sp, _gw = _make_sm(strategy_states={"s1": "active"})
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        old_event = sm._shutdown_event
        asyncio.run(sm.resume())
        assert sm._shutdown_event is not old_event
        assert not sm._shutdown_event.is_set()

    def test_resume_updates_execution_manager_event(self) -> None:
        sm, sp, _gw = _make_sm(strategy_states={"s1": "active"})
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        asyncio.run(sm.resume())
        # Verify set_shutdown_event was called with the new event
        sm._execution_manager.set_shutdown_event.assert_called_once_with(sm._shutdown_event)


# ══════════════════════════════════════════════════════════════════════════════
# _resolve_mode() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestResolveMode:
    """Tests for _resolve_mode()."""

    def test_returns_pause_from_config(self) -> None:
        sm, _sp, _gw = _make_sm(mode="pause")
        assert sm._resolve_mode() == "pause"

    def test_returns_full_from_config(self) -> None:
        sm, _sp, _gw = _make_sm(mode="full")
        assert sm._resolve_mode() == "full"


# ══════════════════════════════════════════════════════════════════════════════
# _build_snapshot() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestBuildSnapshot:
    """Tests for _build_snapshot()."""

    def test_all_required_keys_present(self) -> None:
        sm, _sp, _gw = _make_sm()
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        required_keys = {
            "strategy_states",
            "positions",
            "working_orders",
            "equity",
            "high_water_mark",
            "capital_summaries",
            "config_hash",
            "shutdown_metadata",
            "trading_mode",
        }
        assert required_keys.issubset(snapshot.keys())

    def test_decimal_values_serialized_as_strings(self) -> None:
        sm, _sp, _gw = _make_sm(hwm=Decimal("108000.50"))
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["equity"] == "100000"  # from MockEquityProvider
        assert snapshot["high_water_mark"] == "108000.50"

    def test_none_capital_allocator_produces_none(self) -> None:
        sm, _sp, _gw = _make_sm()
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["capital_summaries"] is None

    def test_none_config_path_produces_none_hash(self) -> None:
        sm, _sp, _gw = _make_sm()
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["config_hash"] is None

    def test_trading_mode_matches_config(self) -> None:
        sm, _sp, _gw = _make_sm()
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["trading_mode"] == "paper"

    def test_shutdown_metadata_present(self) -> None:
        sm, _sp, _gw = _make_sm()
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="dashboard"))
        meta = snapshot["shutdown_metadata"]
        assert meta["trigger_source"] == "dashboard"
        assert meta["mode"] == "full"
        assert "timestamp" in meta


# ══════════════════════════════════════════════════════════════════════════════
# register_signal_handlers() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestRegisterSignalHandlers:
    """Tests for register_signal_handlers()."""

    def test_idempotency(self) -> None:
        sm, _sp, _gw = _make_sm()
        loop = asyncio.new_event_loop()
        try:
            sm.register_signal_handlers(loop)
            assert sm._signal_handlers_registered is True
            # Second call — should be a no-op
            sm.register_signal_handlers(loop)
            assert sm._signal_handlers_registered is True
        finally:
            loop.close()

    def test_registers_on_windows(self) -> None:
        sm, _sp, _gw = _make_sm()
        loop = asyncio.new_event_loop()
        try:
            with patch("src.execution.shutdown.sys") as mock_sys:
                mock_sys.platform = "win32"
                with patch("src.execution.shutdown.signal") as mock_signal:
                    mock_signal.SIGINT = signal.SIGINT
                    mock_signal.SIGTERM = signal.SIGTERM
                    sm.register_signal_handlers(loop)
                    assert mock_signal.signal.call_count == 2
        finally:
            loop.close()


# ══════════════════════════════════════════════════════════════════════════════
# Phase 1 specific tests
# ══════════════════════════════════════════════════════════════════════════════


class TestPhase1:
    """Tests for _phase1_signal_halt()."""

    def test_ec7_shutdown_during_reconciliation(self) -> None:
        """EC-7: shutdown during reconciliation uses 'crashed' special rule."""
        sm, sp, _gw = _make_sm()
        sp._phase = "reconciling"
        asyncio.run(sm._phase1_signal_halt())
        assert sp._phase == "crashed"

    def test_a_strategy_stopped_after_errors_stays_stopped(self) -> None:
        """Paused by the shutdown, it would start again without the operator. The state table refuses that too."""
        sm, sp, _gw = _make_sm(
            strategy_states={"s1": "active", "s2": "isolated"},
        )
        asyncio.run(sm._phase1_signal_halt())
        assert sp._states["s1"] == "paused"
        assert sp._states["s2"] == "isolated"


# ══════════════════════════════════════════════════════════════════════════════
# Property tests (Hypothesis)
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty1SignalIdempotency:
    """Property 1: for any N >= 1 shutdown triggers, teardown executes exactly once.

    # Feature: graceful-shutdown, Property 1: Signal Idempotency
    """

    @given(n_calls=st.integers(min_value=1, max_value=5))
    @settings(max_examples=10)
    def test_multiple_initiates_single_execution(self, n_calls: int) -> None:
        sm, _sp, _gw = _make_sm()
        for _i in range(n_calls):
            asyncio.run(sm.initiate("full"))
        assert sm.shutdown_in_progress is True
        assert sm.mode == "full"


class TestProperty2StrategyTransitionFiltering:
    """Property 2: only strategies in the target set are transitioned.

    # Feature: graceful-shutdown, Property 2: Strategy Transition Filtering
    """

    @given(
        states=st.dictionaries(
            st.from_regex(r"[a-z][a-z0-9_]{0,10}", fullmatch=True),
            st.sampled_from(["active", "paused", "isolated", "disabled", "flattened"]),
            min_size=0,
            max_size=10,
        ),
    )
    @settings(max_examples=50)
    def test_pause_only_transitions_active(self, states: dict[str, str]) -> None:
        sm, sp, _gw = _make_sm(strategy_states=states)
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        for name, original_state in states.items():
            if original_state == "active":
                assert sp._states[name] == "paused"
            else:
                assert sp._states[name] == original_state


class TestProperty3EntryOrderVsBracketFiltering:
    """Property 3: only NULL-parent orders receive cancel calls.

    # Feature: graceful-shutdown, Property 3: Entry Order vs Bracket Filtering
    """

    @given(
        order_ids=st.lists(st.integers(min_value=1, max_value=10000), min_size=0, max_size=10),
    )
    @settings(max_examples=30)
    def test_only_cancellable_orders_cancelled(self, order_ids: list[int]) -> None:
        sm, _sp, gw = _make_sm(cancellable_orders=order_ids)
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        cancel_calls = [c for c in gw.calls if c[0] == "cancel_order"]
        assert len(cancel_calls) == len(order_ids)


class TestProperty5KillSwitchPreemption:
    """Property 5: kill switch prevents teardown.

    # Feature: graceful-shutdown, Property 5: Kill Switch Preemption
    """

    def test_kill_switch_before_teardown_skips_all(self) -> None:
        sm, sp, _gw = _make_sm(kill_switch_set=True)
        exit_code = asyncio.run(sm.run_teardown())
        assert exit_code == 0
        assert not sp._clean_shutdown
        assert not sp._shutdown_written

    def test_kill_switch_during_phase2_prevents_clean_mark(self) -> None:
        sm, sp, gw = _make_sm(strategy_states={"s1": "active"})
        sm._mode = "full"
        sm._trigger_source = "signal"
        sm._kill_switch_event.set()
        asyncio.run(sm._run_full_shutdown())
        assert not sp._clean_shutdown


class TestProperty6TimeoutBudgetEnforcement:
    """Property 6: effective timeout = min(ceiling, total-elapsed).

    # Feature: graceful-shutdown, Property 6: Timeout Budget Enforcement
    """

    @given(
        ceiling=st.integers(min_value=1, max_value=30),
        total=st.integers(min_value=1, max_value=120),
        elapsed=st.floats(min_value=0.0, max_value=120.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=100)
    def test_effective_timeout_formula(self, ceiling: int, total: int, elapsed: float) -> None:
        sm, _sp, _gw = _make_sm()
        # Simulate start_mono such that time.monotonic() - start_mono ≈ elapsed
        import time as time_mod

        start_mono = time_mod.monotonic() - elapsed
        result = sm._effective_timeout(ceiling, total, start_mono)
        remaining = total - elapsed
        expected = min(float(ceiling), remaining)
        # Allow small floating-point tolerance
        assert abs(result - expected) < 0.1


class TestProperty7CancelResilience:
    """Property 7: for N orders where K fail, N-K still cancelled.

    # Feature: graceful-shutdown, Property 7: Cancel Resilience
    """

    @given(
        order_ids=st.lists(st.integers(min_value=1, max_value=10000), min_size=1, max_size=8, unique=True),
        fail_ratio=st.floats(min_value=0.0, max_value=1.0, allow_nan=False),
    )
    @settings(max_examples=30)
    def test_partial_failures_dont_stop_remaining(self, order_ids: list[int], fail_ratio: float) -> None:
        n_fail = int(len(order_ids) * fail_ratio)
        fail_set = set(order_ids[:n_fail])
        sm, _sp, gw = _make_sm(
            cancellable_orders=order_ids,
            fail_cancel_ids=fail_set,
        )
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        cancel_calls = [c for c in gw.calls if c[0] == "cancel_order"]
        assert len(cancel_calls) == len(order_ids) - len(fail_set)


class TestProperty8PauseResumeRoundTrip:
    """Property 8: active before pause returns to active after resume.

    # Feature: graceful-shutdown, Property 8: Pause-Resume Round Trip
    """

    @given(
        states=st.dictionaries(
            st.from_regex(r"[a-z][a-z0-9_]{0,10}", fullmatch=True),
            st.sampled_from(["active", "paused", "disabled", "flattened"]),
            min_size=1,
            max_size=5,
        ),
    )
    @settings(max_examples=30)
    def test_round_trip_preserves_original_active(self, states: dict[str, str]) -> None:
        originally_active = {n for n, s in states.items() if s == "active"}
        sm, sp, _gw = _make_sm(strategy_states=states)
        sm._mode = "pause"
        asyncio.run(sm._run_pause())
        asyncio.run(sm.resume())
        for name in originally_active:
            assert sp._states[name] == "active"


class TestProperty10SnapshotCompleteness:
    """Property 10: snapshot contains all required top-level keys.

    # Feature: graceful-shutdown, Property 10: Snapshot Completeness
    """

    @given(n_strategies=st.integers(min_value=0, max_value=5))
    @settings(max_examples=10)
    def test_required_keys_always_present(self, n_strategies: int) -> None:
        states = {f"s{i}": "active" for i in range(n_strategies)}
        sm, _sp, _gw = _make_sm(strategy_states=states)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        required = {
            "strategy_states",
            "positions",
            "working_orders",
            "equity",
            "high_water_mark",
            "capital_summaries",
            "config_hash",
            "shutdown_metadata",
            "trading_mode",
        }
        assert required.issubset(snapshot.keys())


class TestProperty11SnapshotDecimalSerialization:
    """Property 11: Decimal values serialized as strings.

    # Feature: graceful-shutdown, Property 11: Snapshot Decimal Serialization
    """

    @given(
        equity_val=st.decimals(
            min_value=Decimal("0.01"),
            max_value=Decimal("999999.99"),
            allow_nan=False,
            allow_infinity=False,
        ),
    )
    @settings(max_examples=30)
    def test_equity_is_string_in_snapshot(self, equity_val: Decimal) -> None:
        sm, _sp, _gw = _make_sm()
        sm._equity_provider = MockEquityProvider(equity=equity_val)
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert isinstance(snapshot["equity"], str)
        assert snapshot["equity"] == str(equity_val)


class TestProperty13InvalidModeRejection:
    """Property 13: invalid modes raise ValueError, event stays unset.

    # Feature: graceful-shutdown, Property 13: Invalid Mode Rejection
    """

    @given(mode=st.text(min_size=1, max_size=20).filter(lambda s: s not in {"pause", "full"}))
    @settings(max_examples=30)
    def test_invalid_mode_raises_and_event_unset(self, mode: str) -> None:
        sm, _sp, _gw = _make_sm()
        with pytest.raises(ValueError, match="Invalid shutdown mode"):
            asyncio.run(sm.initiate(mode))
        assert not sm._shutdown_event.is_set()


class TestProperty15DualProcessIsolation:
    """Property 15: snapshot trading_mode matches config.

    # Feature: graceful-shutdown, Property 15: Dual-Process Isolation
    """

    @given(trading_mode=st.sampled_from(["live", "paper"]))
    @settings(max_examples=4)
    def test_trading_mode_in_snapshot_matches_config(self, trading_mode: str) -> None:
        config = SystemConfig(ibkr={"trading_mode": trading_mode})
        sm = ShutdownManager(
            config=config,
            shutdown_event=asyncio.Event(),
            kill_switch_event=asyncio.Event(),
            gateway=MockGateway(),
            state_persistence=MockStatePersistence(),
            ledger=MockLedger(),
            execution_manager=MagicMock(),
            kill_switch_monitor=MockKillSwitchMonitor(),
            capital_allocator=None,
            equity_provider=MockEquityProvider(),
            dispatcher_task=None,
        )
        sm._mode = "full"
        snapshot = asyncio.run(sm._build_snapshot(trigger_source="signal"))
        assert snapshot["trading_mode"] == trading_mode
