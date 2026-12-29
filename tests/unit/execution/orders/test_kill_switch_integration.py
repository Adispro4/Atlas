# Feature: kill-switch-circuit-breakers
# Task 17.3: Integration tests (mocked boundary) — full boot sequence with kill switch
"""Integration tests for KillSwitchMonitor wiring with mocked gateway boundary.

Tests verify:
  - Full boot sequence: monitor starts after reconciliation, runs as background task.
  - Drawdown evaluation fires periodically via the evaluation loop.
  - Lockfile trigger detection activates kill switch → sys.exit(1).
  - Persisted HWM loading from session_state.
  - First-run (no HWM persisted) initializes from first equity.
"""

from __future__ import annotations

import asyncio
import contextlib
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.execution.orders.execution import VirtualLedger
from src.execution.orders.risk import (
    DailyCircuitBreaker,
    KillSwitchMonitor,
    LockfileTrigger,
)
from src.gateway.gateway import ConnectionState


if TYPE_CHECKING:
    from pathlib import Path


# ── Helpers ──────────────────────────────────────────────────────────────────

_ZERO = Decimal("0")


def _make_mock_config(
    *,
    max_drawdown_pct: float = 5.0,
    gap_scenario_action: str = "flatten_and_halt",
    trading_mode: str = "paper",
    daily_loss_limit_usd: float = 10000.0,
    log_dir: str = "./logs",
) -> Any:
    """Create a mock config matching SystemConfig shape."""
    config = MagicMock()
    config.risk.kill_switch_max_drawdown_pct = max_drawdown_pct
    config.risk.gap_scenario_action = gap_scenario_action
    config.risk.daily_loss_limit_usd = daily_loss_limit_usd
    config.ibkr.trading_mode = trading_mode
    config.storage.log_dir = log_dir
    return config


def _make_mock_gateway() -> Any:
    """Create a connected mock gateway."""
    gw = MagicMock()
    gw._connection_state = ConnectionState.CONNECTED
    gw.is_connected = True
    gw.request_emergency_global_cancel = AsyncMock()
    gw.cancel_order = AsyncMock()
    return gw


def _make_mock_state_persistence(hwm: Decimal | None = None) -> Any:
    """Create a mock StatePersistence with configurable HWM."""
    sp = MagicMock()
    sp.persist_hwm = MagicMock()
    sp.load_hwm = MagicMock(return_value=hwm)
    sp.write_risk_event = MagicMock()
    sp._conn = MagicMock()
    sp._conn.execute.return_value.fetchall.return_value = []
    return sp


def _wire_monitor(
    *,
    config: Any | None = None,
    ledger: VirtualLedger | None = None,
    gateway: Any | None = None,
    state_persistence: Any | None = None,
    initial_hwm: Decimal | None = None,
    equity: Decimal = Decimal("100000"),
    evaluation_interval: float = 1.0,
    triggers: list[Any] | None = None,
) -> tuple[KillSwitchMonitor, asyncio.Event, Any]:
    """Wire a KillSwitchMonitor as live.py would after boot reconciliation.

    Returns (monitor, kill_switch_event, mock_equity_provider).
    """
    cfg = config or _make_mock_config()
    gw = gateway or _make_mock_gateway()
    sp = state_persistence or _make_mock_state_persistence()
    ldg = ledger or VirtualLedger()

    ks_event = asyncio.Event()

    equity_provider = MagicMock()
    equity_provider.get_equity = AsyncMock(return_value=equity)

    execution_manager = MagicMock()
    execution_manager.liquidate_all = AsyncMock()
    execution_manager._ledger = ldg

    daily_breaker = DailyCircuitBreaker(config=cfg, gateway=gw, state_persistence=sp)

    default_trigger = MagicMock()

    async def _hang() -> None:
        await asyncio.sleep(9999)

    default_trigger.wait_for_trigger = _hang

    monitor = KillSwitchMonitor(
        config=cfg,
        kill_switch_event=ks_event,
        equity_provider=equity_provider,
        triggers=triggers or [default_trigger],
        execution_manager=execution_manager,
        gateway=gw,
        state_persistence=sp,
        daily_circuit_breaker=daily_breaker,
        initial_hwm=initial_hwm,
        evaluation_interval_seconds=evaluation_interval,
    )

    return monitor, ks_event, equity_provider


# ══════════════════════════════════════════════════════════════════════════════
# Integration tests
# ══════════════════════════════════════════════════════════════════════════════


class TestBootSequenceWithKillSwitch:
    """Integration: monitor starts after reconciliation, runs as background task."""

    def test_monitor_task_runs_and_cancels_cleanly(self) -> None:
        """Start monitor, let it run briefly, cancel, verify clean teardown."""
        monitor, ks_event, _ = _wire_monitor()

        async def _run() -> None:
            task = asyncio.create_task(monitor.run())
            await asyncio.sleep(0.2)  # Let eval loop tick once
            assert not task.done()  # Still running
            ks_event.set()  # Force exit
            await asyncio.sleep(0.3)
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        asyncio.run(_run())

    def test_drawdown_evaluation_fires_periodically(self) -> None:
        """Equity provider's get_equity is called by the eval loop."""
        monitor, ks_event, equity_provider = _wire_monitor(evaluation_interval=1.0)

        async def _run() -> None:
            task = asyncio.create_task(monitor.run())
            await asyncio.sleep(1.5)  # Enough for at least one eval cycle
            ks_event.set()
            await asyncio.sleep(0.3)
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        asyncio.run(_run())
        assert equity_provider.get_equity.call_count >= 1


class TestLockfileTriggerIntegration:
    """Integration: lockfile trigger detection activates kill switch."""

    def test_lockfile_detection_activates(self, tmp_path: Path) -> None:
        """Create lockfile during monitoring → kill switch fires → sys.exit(1)."""
        lockfile = tmp_path / "KILLSWITCH_PAPER"
        trigger = LockfileTrigger(lockfile_path=lockfile)

        config = _make_mock_config(log_dir=str(tmp_path / "logs"))
        monitor, ks_event, _ = _wire_monitor(config=config, triggers=[trigger])
        monitor._execution_manager._ledger = VirtualLedger()

        async def _run() -> None:
            task = asyncio.create_task(monitor.run())
            await asyncio.sleep(0.1)
            lockfile.touch()  # Trigger fires
            await task  # Should exit via sys.exit(1)

        with pytest.raises(SystemExit, match="1"):
            asyncio.run(_run())

        assert ks_event.is_set()


class TestPersistedHWMLoading:
    """Integration: HWM persistence across sessions."""

    def test_persisted_hwm_used_at_init(self) -> None:
        """Pre-existing HWM from session_state is used as initial_hwm."""
        monitor, _, _ = _wire_monitor(initial_hwm=Decimal("105000"))
        assert monitor.high_water_mark == Decimal("105000")

    def test_no_hwm_persisted_first_run(self) -> None:
        """First run (no HWM): initial_hwm=None, first equity becomes HWM."""
        monitor, ks_event, _ = _wire_monitor(initial_hwm=None, equity=Decimal("80000"))
        monitor._first_rth_check_done = True

        # First evaluation sets HWM from equity
        asyncio.run(monitor._evaluate_drawdown(Decimal("80000")))
        assert monitor.high_water_mark == Decimal("80000")

    def test_hwm_persisted_on_update(self) -> None:
        """When equity exceeds HWM, persist_hwm is called."""
        sp = _make_mock_state_persistence()
        monitor, _, _ = _wire_monitor(
            initial_hwm=Decimal("100000"),
            state_persistence=sp,
        )
        monitor._first_rth_check_done = True

        asyncio.run(monitor._evaluate_drawdown(Decimal("105000")))
        assert monitor.high_water_mark == Decimal("105000")
        sp.persist_hwm.assert_called_with(Decimal("105000"))
