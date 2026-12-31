# Feature: kill-switch-circuit-breakers
# Task 5.2: Unit tests for CircuitBreakerState and protocol structural subtyping
"""Unit tests for Layer 2 definitions: CircuitBreakerState, DrawdownMonitor, KillSwitchTrigger.

Tests verify:
  - ``CircuitBreakerState`` is frozen (assignment raises).
  - ``CircuitBreakerState`` default values: ``triggered=False``, ``triggered_at=None``.
  - ``CircuitBreakerState`` construction with all explicit fields.
  - ``DrawdownMonitor`` structural subtyping: a minimal async class satisfies the protocol.
  - ``KillSwitchTrigger`` structural subtyping: a minimal async class satisfies the protocol.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.orders.risk import (
    CircuitBreakerState,
    DailyCircuitBreaker,
    DrawdownMonitor,
    KillSwitchMonitor,
    KillSwitchTrigger,
    LockfileTrigger,
    TickBasedEquityProvider,
)


if TYPE_CHECKING:
    from pathlib import Path


# ══════════════════════════════════════════════════════════════════════════════
# CircuitBreakerState tests
# ══════════════════════════════════════════════════════════════════════════════


class TestCircuitBreakerState:
    """Tests for the CircuitBreakerState frozen dataclass."""

    def test_default_triggered_is_false(self) -> None:
        """Default triggered value is False."""
        state = CircuitBreakerState(
            session_start_equity=Decimal("100000"),
            daily_loss_limit=Decimal("10000"),
        )
        assert state.triggered is False

    def test_default_triggered_at_is_none(self) -> None:
        """Default triggered_at value is None."""
        state = CircuitBreakerState(
            session_start_equity=Decimal("100000"),
            daily_loss_limit=Decimal("10000"),
        )
        assert state.triggered_at is None

    def test_construction_with_all_fields(self) -> None:
        """All fields can be set explicitly at construction time."""
        now = datetime(2024, 6, 15, 14, 30, 0, tzinfo=UTC)
        state = CircuitBreakerState(
            session_start_equity=Decimal("105000.50"),
            daily_loss_limit=Decimal("10000"),
            triggered=True,
            triggered_at=now,
        )
        assert state.session_start_equity == Decimal("105000.50")
        assert state.daily_loss_limit == Decimal("10000")
        assert state.triggered is True
        assert state.triggered_at == now

    def test_frozen_session_start_equity(self) -> None:
        """Assignment to session_start_equity raises on frozen dataclass."""
        state = CircuitBreakerState(
            session_start_equity=Decimal("100000"),
            daily_loss_limit=Decimal("10000"),
        )
        with pytest.raises(AttributeError):
            state.session_start_equity = Decimal("999")  # type: ignore[misc]

    def test_frozen_daily_loss_limit(self) -> None:
        """Assignment to daily_loss_limit raises on frozen dataclass."""
        state = CircuitBreakerState(
            session_start_equity=Decimal("100000"),
            daily_loss_limit=Decimal("10000"),
        )
        with pytest.raises(AttributeError):
            state.daily_loss_limit = Decimal("999")  # type: ignore[misc]

    def test_frozen_triggered(self) -> None:
        """Assignment to triggered raises on frozen dataclass."""
        state = CircuitBreakerState(
            session_start_equity=Decimal("100000"),
            daily_loss_limit=Decimal("10000"),
        )
        with pytest.raises(AttributeError):
            state.triggered = True  # type: ignore[misc]

    def test_frozen_triggered_at(self) -> None:
        """Assignment to triggered_at raises on frozen dataclass."""
        state = CircuitBreakerState(
            session_start_equity=Decimal("100000"),
            daily_loss_limit=Decimal("10000"),
        )
        with pytest.raises(AttributeError):
            state.triggered_at = datetime.now(UTC)  # type: ignore[misc]


# ══════════════════════════════════════════════════════════════════════════════
# Protocol structural subtyping tests
# ══════════════════════════════════════════════════════════════════════════════


class _StubEquityProvider:
    """Minimal class satisfying the DrawdownMonitor protocol."""

    def __init__(self, equity: Decimal) -> None:
        self._equity = equity

    async def get_equity(self) -> Decimal:
        return self._equity


class _StubTrigger:
    """Minimal class satisfying the KillSwitchTrigger protocol."""

    async def wait_for_trigger(self) -> None:
        return


class TestDrawdownMonitorProtocol:
    """Tests for DrawdownMonitor structural subtyping."""

    def test_stub_satisfies_protocol(self) -> None:
        """A class with async get_equity() -> Decimal satisfies DrawdownMonitor."""
        provider = _StubEquityProvider(Decimal("100000"))
        # Structural subtyping: if this function accepts DrawdownMonitor,
        # passing a _StubEquityProvider should work without error.
        assert _accepts_drawdown_monitor(provider) is True

    def test_stub_returns_correct_equity(self) -> None:
        """The stub returns the equity it was constructed with."""
        provider = _StubEquityProvider(Decimal("55000.25"))
        result = asyncio.run(provider.get_equity())
        assert result == Decimal("55000.25")
        assert isinstance(result, Decimal)


class TestKillSwitchTriggerProtocol:
    """Tests for KillSwitchTrigger structural subtyping."""

    def test_stub_satisfies_protocol(self) -> None:
        """A class with async wait_for_trigger() -> None satisfies KillSwitchTrigger."""
        trigger = _StubTrigger()
        assert _accepts_kill_switch_trigger(trigger) is True

    def test_stub_returns_none(self) -> None:
        """wait_for_trigger() returns None (completes normally)."""
        trigger = _StubTrigger()
        result = asyncio.run(trigger.wait_for_trigger())
        assert result is None


# ── Protocol acceptance helpers ──────────────────────────────────────────────


def _accepts_drawdown_monitor(monitor: DrawdownMonitor) -> bool:
    """Type-check helper: accepts any DrawdownMonitor-compatible object."""
    return hasattr(monitor, "get_equity")


def _accepts_kill_switch_trigger(trigger: KillSwitchTrigger) -> bool:
    """Type-check helper: accepts any KillSwitchTrigger-compatible object."""
    return hasattr(trigger, "wait_for_trigger")


# ══════════════════════════════════════════════════════════════════════════════
# LockfileTrigger tests (Feature 5.4, Task 7.3)
# ══════════════════════════════════════════════════════════════════════════════


class TestLockfileTrigger:
    """Tests for LockfileTrigger — filesystem lockfile poller."""

    def test_returns_when_lockfile_created_during_polling(self, tmp_path: Path) -> None:
        """wait_for_trigger() returns when lockfile is created after a short delay."""
        lockfile = tmp_path / "KILLSWITCH_PAPER"
        trigger = LockfileTrigger(lockfile_path=lockfile)

        async def _create_after_delay() -> None:
            await asyncio.sleep(0.1)
            lockfile.touch()

        async def _run() -> None:
            create_task = asyncio.create_task(_create_after_delay())
            await trigger.wait_for_trigger()
            create_task.cancel()

        asyncio.run(_run())
        # If we reach here, wait_for_trigger returned — test passes
        assert lockfile.exists()

    def test_does_not_return_when_lockfile_absent(self, tmp_path: Path) -> None:
        """wait_for_trigger() does not return when lockfile is absent (timeout proves it)."""
        lockfile = tmp_path / "KILLSWITCH_LIVE"
        trigger = LockfileTrigger(lockfile_path=lockfile)

        async def _run() -> None:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(trigger.wait_for_trigger(), timeout=1.2)

        asyncio.run(_run())

    def test_lockfile_path_stored_correctly(self, tmp_path: Path) -> None:
        """Constructor stores the lockfile_path for later polling."""
        lockfile = tmp_path / "KILLSWITCH_PAPER"
        trigger = LockfileTrigger(lockfile_path=lockfile)
        assert trigger._lockfile_path == lockfile

    def test_poll_interval_within_one_second(self, tmp_path: Path) -> None:
        """Detection latency is at most ~1 second after lockfile creation."""
        import time

        lockfile = tmp_path / "KILLSWITCH_PAPER"
        trigger = LockfileTrigger(lockfile_path=lockfile)

        async def _run() -> float:
            # Create the lockfile after a tiny delay
            await asyncio.sleep(0.05)
            lockfile.touch()
            creation_time = time.monotonic()
            await trigger.wait_for_trigger()
            return time.monotonic() - creation_time

        elapsed = asyncio.run(_run())
        # Should detect within one poll cycle (0.5s) plus some overhead
        assert elapsed <= 1.0

    def test_returns_immediately_if_lockfile_already_exists(self, tmp_path: Path) -> None:
        """If the lockfile already exists at start, wait_for_trigger returns immediately."""
        lockfile = tmp_path / "KILLSWITCH_LIVE"
        lockfile.touch()  # Pre-create
        trigger = LockfileTrigger(lockfile_path=lockfile)

        async def _run() -> None:
            # Should return nearly instantly — use a tight timeout
            await asyncio.wait_for(trigger.wait_for_trigger(), timeout=0.5)

        asyncio.run(_run())


# ── Shared helpers for equity provider tests ─────────────────────────────────

_ZERO = Decimal("0")


def _ts(minute: int = 0) -> datetime:
    """Create a UTC timestamp with a given minute offset for determinism."""
    return datetime(2024, 6, 15, 14, minute, 0, tzinfo=UTC)


def _make_position(
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    side: str = "LONG",
    quantity: Decimal = Decimal("100"),
    avg_entry_price: Decimal = Decimal("150"),
    unrealized_pnl: Decimal = _ZERO,
    realized_pnl: Decimal = _ZERO,
    sec_type: str = "STK",
) -> VirtualPosition:
    """Create a VirtualPosition with sensible defaults for equity tests."""
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry_price,
        entry_time=_ts(0),
        last_update_time=_ts(5),
        perm_id=1,
        unrealized_pnl=unrealized_pnl,
        realized_pnl=realized_pnl,
        sec_type=sec_type,
    )


# ══════════════════════════════════════════════════════════════════════════════
# TickBasedEquityProvider tests (Feature 5.4, Task 7.4)
# ══════════════════════════════════════════════════════════════════════════════


class TestTickBasedEquityProvider:
    """Tests for TickBasedEquityProvider — mark-to-market equity computation."""

    def test_empty_ledger_returns_initial_equity(self) -> None:
        """get_equity() on an empty ledger returns initial_equity unchanged."""
        ledger = VirtualLedger()
        provider = TickBasedEquityProvider(ledger=ledger, initial_equity=Decimal("100000"), currency="GBP")
        result = asyncio.run(provider.get_equity())
        assert result == Decimal("100000")
        assert isinstance(result, Decimal)

    def test_one_long_position(self) -> None:
        """Equity is initial + realized + unrealized. The position's cost is not profit."""
        ledger = VirtualLedger()
        # Buy 100 shares at $150, unrealized +$200, realized +$50
        pos = _make_position(
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            unrealized_pnl=Decimal("200"),
            realized_pnl=Decimal("50"),
        )
        ledger.restore_position(pos)

        provider = TickBasedEquityProvider(ledger=ledger, initial_equity=Decimal("100000"), currency="GBP")
        result = asyncio.run(provider.get_equity())
        # 100000 + 200 + 50
        assert result == Decimal("100250")

    def test_one_short_position(self) -> None:
        """Short position has negative quantity — arithmetic is correct."""
        ledger = VirtualLedger()
        # Short 50 shares at $200, unrealized -$100, realized +$0
        pos = _make_position(
            side="SHORT",
            quantity=Decimal("-50"),
            avg_entry_price=Decimal("200"),
            unrealized_pnl=Decimal("-100"),
            realized_pnl=_ZERO,
        )
        ledger.restore_position(pos)

        provider = TickBasedEquityProvider(ledger=ledger, initial_equity=Decimal("100000"), currency="GBP")
        result = asyncio.run(provider.get_equity())
        # 100000 - 100
        assert result == Decimal("99900")

    def test_multiple_positions_across_strategies(self) -> None:
        """Equity is sum across all strategies and symbols."""
        ledger = VirtualLedger()

        pos_a = _make_position(
            strategy_name="strat_a",
            symbol="AAPL",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            unrealized_pnl=Decimal("500"),
            realized_pnl=Decimal("100"),
        )
        pos_b = _make_position(
            strategy_name="strat_b",
            symbol="MSFT",
            quantity=Decimal("50"),
            avg_entry_price=Decimal("300"),
            unrealized_pnl=Decimal("-200"),
            realized_pnl=Decimal("75"),
        )
        ledger.restore_position(pos_a)
        ledger.restore_position(pos_b)

        provider = TickBasedEquityProvider(ledger=ledger, initial_equity=Decimal("100000"), currency="GBP")
        result = asyncio.run(provider.get_equity())
        # strat_a: 500 + 100; strat_b: -200 + 75
        assert result == Decimal("100475")

    def test_return_type_is_decimal(self) -> None:
        """Verify no float or numpy.float64 appears — return is always Decimal."""
        ledger = VirtualLedger()
        pos = _make_position(
            quantity=Decimal("10"),
            avg_entry_price=Decimal("50"),
            unrealized_pnl=Decimal("7"),
            realized_pnl=Decimal("3"),
        )
        ledger.restore_position(pos)

        provider = TickBasedEquityProvider(ledger=ledger, initial_equity=Decimal("1000"), currency="GBP")
        result = asyncio.run(provider.get_equity())
        assert type(result) is Decimal

    def test_flat_position_contributes_only_realized(self) -> None:
        """A FLAT position (qty=0) contributes only realized_pnl, not notional."""
        ledger = VirtualLedger()
        # Simulate a closed position: qty=0, realized_pnl=500
        pos = _make_position(
            side="FLAT",
            quantity=_ZERO,
            avg_entry_price=Decimal("150"),
            unrealized_pnl=_ZERO,
            realized_pnl=Decimal("500"),
        )
        ledger.restore_position(pos)

        provider = TickBasedEquityProvider(ledger=ledger, initial_equity=Decimal("100000"), currency="GBP")
        result = asyncio.run(provider.get_equity())
        # 100000 + 0 (no notional for flat) + 500 (realized) = 100500
        assert result == Decimal("100500")


# ══════════════════════════════════════════════════════════════════════════════
# DailyCircuitBreaker tests (Feature 5.4, Task 9.2)
# ══════════════════════════════════════════════════════════════════════════════


def _make_mock_config(daily_loss_limit: float = 10000.0) -> Any:
    """Create a mock config with risk.daily_loss_limit."""
    from unittest.mock import MagicMock

    config = MagicMock()
    config.risk.daily_loss_limit = daily_loss_limit
    return config


def _make_mock_gateway(connected: bool = True) -> Any:
    """Create a mock gateway with configurable connection state."""
    from unittest.mock import AsyncMock, MagicMock

    from src.gateway.gateway import ConnectionState

    gw = MagicMock()
    gw._connection_state = ConnectionState.CONNECTED if connected else ConnectionState.DISCONNECTED
    gw.is_connected = connected
    gw.cancel_order = AsyncMock()
    return gw


def _make_mock_state_persistence(order_rows: list[tuple[int]] | None = None) -> Any:
    """Create a mock state_persistence with a _conn that returns order rows."""
    from unittest.mock import MagicMock

    sp = MagicMock()
    conn = MagicMock()
    if order_rows is not None:
        conn.execute.return_value.fetchall.return_value = order_rows
        sp.get_cancellable_order_ids = MagicMock(return_value=[row[0] for row in order_rows])
    else:
        conn.execute.return_value.fetchall.return_value = []
        sp.get_cancellable_order_ids = MagicMock(return_value=[])
    sp._conn = conn
    return sp


class TestDailyCircuitBreaker:
    """Tests for DailyCircuitBreaker — session-scoped trading halt state machine."""

    def test_session_start_equity_capture_first_evaluate(self) -> None:
        """First evaluate() captures session_start_equity and returns False."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        result = breaker.evaluate(Decimal("100000"))
        assert result is False
        assert breaker.state is not None
        assert breaker.state.session_start_equity == Decimal("100000")
        assert breaker.is_halted is False

    def test_loss_threshold_breach_triggers_halt(self) -> None:
        """Equity drop >= daily_loss_limit triggers halt, returns True."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))  # capture session start

        # Drop equity by exactly $10000 — run in async context for cancel task
        async def _run() -> bool:
            result = breaker.evaluate(Decimal("90000"))
            await asyncio.sleep(0.05)  # let cancel task run
            return result

        result = asyncio.run(_run())
        assert result is True
        assert breaker.is_halted is True
        assert breaker.state is not None
        assert breaker.state.triggered is True
        assert breaker.state.triggered_at is not None

    def test_already_halted_returns_false(self) -> None:
        """Second evaluate() after halt returns False (idempotent)."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))
        breaker.evaluate(Decimal("89000"))  # triggers halt
        assert breaker.is_halted is True

        result = breaker.evaluate(Decimal("85000"))  # already halted
        assert result is False
        assert breaker.is_halted is True

    def test_below_threshold_no_halt(self) -> None:
        """Loss below limit: no halt, returns False."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))

        result = breaker.evaluate(Decimal("91000"))  # loss=9000 < 10000
        assert result is False
        assert breaker.is_halted is False

    def test_bracket_preserving_cancel(self) -> None:
        """On halt, only parent_id IS NULL orders are cancelled; bracket children preserved."""
        config = _make_mock_config(daily_loss_limit=5000.0)
        # Orders: 101 (parent, NULL parent_id), 103 (another parent)
        # The SQL filter "parent_id IS NULL" is in the query — only these rows appear
        sp = _make_mock_state_persistence(order_rows=[(101,), (103,)])
        gw = _make_mock_gateway(connected=True)
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("50000"))

        async def _run() -> None:
            breaker.evaluate(Decimal("44000"))  # loss=6000 >= 5000
            await asyncio.sleep(0.05)  # let cancel task run

        asyncio.run(_run())

        assert gw.cancel_order.call_count == 2
        cancelled_ids = [call.args[0] for call in gw.cancel_order.call_args_list]
        assert 101 in cancelled_ids
        assert 103 in cancelled_ids

    def test_session_reset_at_rth_open(self) -> None:
        """try_session_reset at 09:30 ET clears halt, next evaluate captures new equity."""
        from zoneinfo import ZoneInfo

        config = _make_mock_config(daily_loss_limit=10000.0)
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))

        async def _trigger_halt() -> None:
            breaker.evaluate(Decimal("89000"))
            await asyncio.sleep(0.05)

        asyncio.run(_trigger_halt())
        assert breaker.is_halted is True

        # Simulate next day RTH open at 09:30 ET
        et = ZoneInfo("US/Eastern")
        next_day_rth = datetime(2024, 6, 17, 9, 30, 0, tzinfo=et).astimezone(UTC)

        breaker.try_session_reset(Decimal("89000"), next_day_rth)
        assert breaker.is_halted is False
        assert breaker.state is None  # cleared

        # Next evaluate captures fresh session-start
        result = breaker.evaluate(Decimal("89000"))
        assert result is False
        assert breaker.state is not None
        assert breaker.state.session_start_equity == Decimal("89000")

    def test_no_reset_before_rth_open(self) -> None:
        """try_session_reset at 09:29 ET does not reset."""
        from zoneinfo import ZoneInfo

        config = _make_mock_config(daily_loss_limit=10000.0)
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))

        async def _trigger_halt() -> None:
            breaker.evaluate(Decimal("89000"))
            await asyncio.sleep(0.05)

        asyncio.run(_trigger_halt())

        et = ZoneInfo("US/Eastern")
        before_rth = datetime(2024, 6, 17, 9, 29, 0, tzinfo=et).astimezone(UTC)

        breaker.try_session_reset(Decimal("89000"), before_rth)
        assert breaker.is_halted is True  # not reset

    def test_no_double_reset_same_day(self) -> None:
        """try_session_reset twice on same day only resets once."""
        from zoneinfo import ZoneInfo

        config = _make_mock_config(daily_loss_limit=10000.0)
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))

        et = ZoneInfo("US/Eastern")
        rth_open = datetime(2024, 6, 17, 9, 30, 0, tzinfo=et).astimezone(UTC)

        breaker.try_session_reset(Decimal("100000"), rth_open)
        # Manually set a halt to verify second reset does nothing
        breaker._daily_halt_active = True
        breaker.try_session_reset(Decimal("100000"), rth_open)
        assert breaker.is_halted is True  # second call didn't reset

    def test_gateway_disconnected_skips_cancellation(self) -> None:
        """When gateway not connected, halt flag set but cancel skipped."""
        config = _make_mock_config(daily_loss_limit=5000.0)
        sp = _make_mock_state_persistence(order_rows=[(101,)])
        gw = _make_mock_gateway(connected=False)
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("50000"))

        async def _run() -> None:
            breaker.evaluate(Decimal("44000"))  # triggers halt
            await asyncio.sleep(0.05)

        asyncio.run(_run())

        assert breaker.is_halted is True
        gw.cancel_order.assert_not_called()

    def test_state_property_returns_circuit_breaker_state(self) -> None:
        """state property returns CircuitBreakerState after init."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        assert breaker.state is None  # before first evaluate

        breaker.evaluate(Decimal("100000"))
        state = breaker.state
        assert isinstance(state, CircuitBreakerState)
        assert state.session_start_equity == Decimal("100000")
        assert state.triggered is False

    def test_mid_session_process_start(self) -> None:
        """EC-9: when first evaluate occurs mid-session (e.g. 14:00 ET), session_start captured immediately."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        # Simulate a mid-session start — first evaluate at 14:00 ET
        result = breaker.evaluate(Decimal("95000"))
        assert result is False
        assert breaker.state is not None
        assert breaker.state.session_start_equity == Decimal("95000")

        # Now a loss relative to that mid-session equity
        async def _run() -> bool:
            r = breaker.evaluate(Decimal("84000"))  # loss=11000 >= 10000
            await asyncio.sleep(0.05)
            return r

        result = asyncio.run(_run())
        assert result is True
        assert breaker.is_halted is True


# ══════════════════════════════════════════════════════════════════════════════
# KillSwitchMonitor helpers
# ══════════════════════════════════════════════════════════════════════════════


def _make_mock_equity_provider(equity: Decimal = Decimal("100000")) -> Any:
    """Create a mock equity provider returning a fixed Decimal."""
    from unittest.mock import AsyncMock, MagicMock

    provider = MagicMock()
    provider.get_equity = AsyncMock(return_value=equity)
    return provider


def _make_mock_trigger(*, fires: bool = False) -> Any:
    """Create a mock trigger. If fires=True, returns immediately; otherwise hangs."""
    from unittest.mock import AsyncMock, MagicMock

    trigger = MagicMock()
    if fires:
        trigger.wait_for_trigger = AsyncMock(return_value=None)
    else:
        # Never returns — simulates a trigger that doesn't fire
        async def _hang() -> None:
            await asyncio.sleep(9999)

        trigger.wait_for_trigger = _hang
    return trigger


def _make_monitor(
    *,
    max_drawdown_pct: float = 5.0,
    gap_scenario_action: str = "flatten_and_halt",
    trading_mode: str = "paper",
    initial_hwm: Decimal | None = None,
    equity: Decimal = Decimal("100000"),
    daily_loss_limit: float = 10000.0,
    evaluation_interval: float = 1.0,
) -> tuple[KillSwitchMonitor, asyncio.Event, Any, Any]:
    """Create a KillSwitchMonitor with mock dependencies.

    Returns (monitor, kill_switch_event, mock_state_persistence, mock_equity_provider).
    """
    import tempfile
    from unittest.mock import AsyncMock, MagicMock

    from src.gateway.gateway import ConnectionState

    config = MagicMock()
    config.risk.kill_switch_max_drawdown_pct = max_drawdown_pct
    config.risk.gap_scenario_action = gap_scenario_action
    config.risk.daily_loss_limit = daily_loss_limit
    config.ibkr.trading_mode = trading_mode
    # Prevent MagicMock leak: a stringified MagicMock attr creates
    # a literal "MagicMock/" directory tree on disk when Path.mkdir()
    # is called inside _write_kill_switch_incident().
    config.storage.log_dir = tempfile.mkdtemp()

    ks_event = asyncio.Event()
    equity_provider = _make_mock_equity_provider(equity)
    trigger = _make_mock_trigger(fires=False)

    execution_manager = MagicMock()
    execution_manager.liquidate_all = AsyncMock()

    gateway = MagicMock()
    gateway._connection_state = ConnectionState.CONNECTED
    gateway.is_connected = True
    gateway.request_emergency_global_cancel = AsyncMock()
    gateway.cancel_order = AsyncMock()

    state_persistence = MagicMock()
    state_persistence.persist_hwm = MagicMock()
    state_persistence.write_risk_event = MagicMock()
    state_persistence._conn = MagicMock()
    state_persistence._conn.execute.return_value.fetchall.return_value = []

    daily_breaker = DailyCircuitBreaker(
        config=config,
        gateway=gateway,
        state_persistence=state_persistence,
    )

    monitor = KillSwitchMonitor(
        config=config,
        kill_switch_event=ks_event,
        equity_provider=equity_provider,
        triggers=[trigger],
        execution_manager=execution_manager,
        gateway=gateway,
        state_persistence=state_persistence,
        daily_circuit_breaker=daily_breaker,
        initial_hwm=initial_hwm,
        evaluation_interval_seconds=evaluation_interval,
    )

    return monitor, ks_event, state_persistence, equity_provider


# ══════════════════════════════════════════════════════════════════════════════
# _evaluate_drawdown() tests (Feature 5.4, Task 13.4)
# ══════════════════════════════════════════════════════════════════════════════


class TestEvaluateDrawdown:
    """Tests for KillSwitchMonitor._evaluate_drawdown()."""

    def test_hwm_update_when_equity_exceeds(self) -> None:
        """HWM updated when equity exceeds current HWM; persist_hwm called."""
        monitor, ks_event, sp, _ = _make_monitor(initial_hwm=Decimal("100000"))

        asyncio.run(monitor._evaluate_drawdown(Decimal("105000")))

        assert monitor.high_water_mark == Decimal("105000")
        sp.persist_hwm.assert_called_with(Decimal("105000"))

    def test_hwm_unchanged_when_equity_below(self) -> None:
        """HWM not updated when equity is below current HWM."""
        monitor, _, sp, _ = _make_monitor(initial_hwm=Decimal("100000"), max_drawdown_pct=10.0)
        monitor._first_rth_check_done = True  # Skip gap scenario path

        asyncio.run(monitor._evaluate_drawdown(Decimal("95000")))

        assert monitor.high_water_mark == Decimal("100000")
        # persist_hwm not called because HWM didn't change
        sp.persist_hwm.assert_not_called()

    def test_hwm_initial_set_from_none(self) -> None:
        """First equity sets HWM when initial_hwm is None."""
        monitor, _, sp, _ = _make_monitor(initial_hwm=None)

        asyncio.run(monitor._evaluate_drawdown(Decimal("80000")))

        assert monitor.high_water_mark == Decimal("80000")
        sp.persist_hwm.assert_called_with(Decimal("80000"))

    def test_drawdown_pct_computation_triggers_activation(self) -> None:
        """Drawdown >= threshold triggers _activate (sets event)."""
        # HWM=100000, equity=95000 → drawdown=5% → triggers at 5% threshold
        monitor, ks_event, _, _ = _make_monitor(
            initial_hwm=Decimal("100000"),
            max_drawdown_pct=5.0,
        )
        # Skip first-RTH check by marking it done
        monitor._first_rth_check_done = True

        with pytest.raises(SystemExit):
            asyncio.run(monitor._evaluate_drawdown(Decimal("95000")))

        assert ks_event.is_set()

    def test_below_threshold_no_activation(self) -> None:
        """Drawdown below threshold: no activation."""
        monitor, ks_event, _, _ = _make_monitor(
            initial_hwm=Decimal("100000"),
            max_drawdown_pct=5.0,
        )
        monitor._first_rth_check_done = True

        asyncio.run(monitor._evaluate_drawdown(Decimal("96000")))  # 4% < 5%

        assert not ks_event.is_set()

    def test_hwm_zero_guard(self, caplog: Any) -> None:
        """HWM=0 logs WARNING and skips computation."""
        import logging

        monitor, ks_event, _, _ = _make_monitor(initial_hwm=Decimal("0"))

        with caplog.at_level(logging.WARNING, logger="src.execution.orders.risk"):
            asyncio.run(monitor._evaluate_drawdown(Decimal("0")))

        assert not ks_event.is_set()
        assert any("Invalid HWM" in r.message for r in caplog.records)

    def test_gap_scenario_flatten_and_halt(self) -> None:
        """Gap scenario first-RTH breach with flatten_and_halt → immediate activation."""
        monitor, ks_event, _, _ = _make_monitor(
            initial_hwm=Decimal("100000"),
            max_drawdown_pct=5.0,
            gap_scenario_action="flatten_and_halt",
        )
        assert monitor._first_rth_check_done is False

        with pytest.raises(SystemExit):
            asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))  # 6% > 5%

        assert ks_event.is_set()
        assert monitor._first_rth_check_done is True

    def test_gap_scenario_alert_only(self, caplog: Any) -> None:
        """Gap scenario first-RTH breach with alert_only → CRITICAL log, NO activation."""
        import logging

        monitor, ks_event, _, _ = _make_monitor(
            initial_hwm=Decimal("100000"),
            max_drawdown_pct=5.0,
            gap_scenario_action="alert_only",
            trading_mode="paper",
        )

        with caplog.at_level(logging.CRITICAL, logger="src.execution.orders.risk"):
            asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))

        assert not ks_event.is_set()
        assert any("Gap scenario detected" in r.message for r in caplog.records)

    def test_daily_breaker_delegation(self) -> None:
        """Daily circuit breaker try_session_reset and evaluate are called."""
        monitor, _, _, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._first_rth_check_done = True

        # Spy on the daily breaker
        from unittest.mock import patch

        with (
            patch.object(monitor._daily_circuit_breaker, "try_session_reset") as mock_reset,
            patch.object(monitor._daily_circuit_breaker, "evaluate") as mock_eval,
        ):
            asyncio.run(monitor._evaluate_drawdown(Decimal("98000")))

        mock_reset.assert_called_once()
        mock_eval.assert_called_once_with(Decimal("98000"))

    def test_hwm_never_decreases(self) -> None:
        """HWM only increases — a lower equity does not reduce it."""
        monitor, _, _, _ = _make_monitor(initial_hwm=Decimal("100000"))

        asyncio.run(monitor._evaluate_drawdown(Decimal("105000")))
        assert monitor.high_water_mark == Decimal("105000")

        asyncio.run(monitor._evaluate_drawdown(Decimal("102000")))
        assert monitor.high_water_mark == Decimal("105000")  # unchanged


# ══════════════════════════════════════════════════════════════════════════════
# KillSwitchMonitor.run() tests (Feature 5.4, Task 13.5)
# ══════════════════════════════════════════════════════════════════════════════


class TestKillSwitchMonitorRun:
    """Tests for KillSwitchMonitor.run() — trigger handling and evaluation loop."""

    def test_trigger_fires_activates_kill_switch(self) -> None:
        """A trigger returning normally activates the kill switch."""

        monitor, ks_event, _, _ = _make_monitor(
            initial_hwm=Decimal("100000"),
            evaluation_interval=1.0,
        )
        # Replace the non-firing trigger with one that fires immediately
        firing_trigger = _make_mock_trigger(fires=True)
        monitor._triggers = [firing_trigger]

        async def _run() -> None:
            await asyncio.wait_for(monitor.run(), timeout=3.0)

        with pytest.raises(SystemExit):
            asyncio.run(_run())
        assert ks_event.is_set()

    def test_drawdown_breach_activates_via_evaluation(self) -> None:
        """Equity drop below threshold in eval loop activates kill switch."""
        monitor, ks_event, _, equity_provider = _make_monitor(
            initial_hwm=Decimal("100000"),
            max_drawdown_pct=5.0,
            evaluation_interval=1.0,
        )
        monitor._first_rth_check_done = True
        # Provider returns breach-level equity
        equity_provider.get_equity.return_value = Decimal("94000")

        async def _run() -> None:
            # run() will evaluate, detect breach, activate, and loop exits
            await asyncio.wait_for(monitor.run(), timeout=3.0)

        with pytest.raises(SystemExit):
            asyncio.run(_run())
        assert ks_event.is_set()

    def test_trigger_exception_does_not_activate(self, caplog: Any) -> None:
        """A trigger raising an exception logs ERROR but does NOT activate."""
        import logging
        from unittest.mock import AsyncMock, MagicMock

        monitor, ks_event, _, _ = _make_monitor(
            initial_hwm=Decimal("100000"),
            evaluation_interval=1.0,
        )

        # Replace trigger with one that raises
        bad_trigger = MagicMock()
        bad_trigger.wait_for_trigger = AsyncMock(side_effect=RuntimeError("trigger crashed"))
        monitor._triggers = [bad_trigger]

        async def _run() -> None:
            # After the trigger fails, run() continues with remaining tasks.
            # Since no triggers remain and the eval loop runs forever,
            # we cancel after a short delay.
            run_task = asyncio.create_task(monitor.run())
            await asyncio.sleep(0.5)
            assert not ks_event.is_set()
            assert not run_task.done()
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_task

        with caplog.at_level(logging.ERROR, logger="src.execution.orders.risk"):
            asyncio.run(_run())

        assert any("trigger" in r.message.lower() and "RuntimeError" in r.message for r in caplog.records)

    def test_invalid_equity_skipped_evaluation(self, caplog: Any) -> None:
        """Invalid equity (NaN) from provider: WARNING logged, evaluation skipped."""
        import logging

        monitor, ks_event, _, equity_provider = _make_monitor(
            initial_hwm=Decimal("100000"),
            evaluation_interval=1.0,
        )
        # Return NaN Decimal
        equity_provider.get_equity.return_value = Decimal("NaN")

        async def _run() -> None:
            run_task = asyncio.create_task(monitor.run())
            await asyncio.sleep(1.5)  # Let one eval cycle run
            assert not ks_event.is_set()
            assert not run_task.done()
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_task

        with caplog.at_level(logging.WARNING, logger="src.execution.orders.risk"):
            asyncio.run(_run())

        assert any("invalid value" in r.message.lower() for r in caplog.records)
        # _last_valid_equity should NOT have been updated
        assert monitor._last_valid_equity is None

    def test_equity_exception_skipped_evaluation(self, caplog: Any) -> None:
        """Exception from get_equity(): WARNING logged, evaluation skipped."""
        import logging
        from unittest.mock import AsyncMock

        monitor, ks_event, _, equity_provider = _make_monitor(
            initial_hwm=Decimal("100000"),
            evaluation_interval=1.0,
        )
        equity_provider.get_equity = AsyncMock(side_effect=RuntimeError("provider down"))

        async def _run() -> None:
            run_task = asyncio.create_task(monitor.run())
            await asyncio.sleep(1.5)
            assert not ks_event.is_set()
            assert not run_task.done()
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_task

        with caplog.at_level(logging.WARNING, logger="src.execution.orders.risk"):
            asyncio.run(_run())

        assert any("exception" in r.message.lower() for r in caplog.records)

    def test_consecutive_equity_failures_escalation(self, caplog: Any) -> None:
        """10 consecutive equity failures escalate from WARNING to ERROR."""
        import logging
        from unittest.mock import AsyncMock

        monitor, ks_event, _, equity_provider = _make_monitor(
            initial_hwm=Decimal("100000"),
            evaluation_interval=1.0,
        )
        equity_provider.get_equity = AsyncMock(side_effect=RuntimeError("down"))

        # Pre-set 9 failures so the next one triggers escalation
        monitor._consecutive_equity_failures = 9

        async def _run() -> None:
            run_task = asyncio.create_task(monitor.run())
            await asyncio.sleep(1.5)  # one eval cycle
            assert not ks_event.is_set()
            assert not run_task.done()
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_task

        with caplog.at_level(logging.ERROR, logger="src.execution.orders.risk"):
            asyncio.run(_run())

        assert any("consecutive failures" in r.message.lower() for r in caplog.records)

    def test_failed_loss_check_is_tried_again(self, caplog: Any) -> None:
        """An error while checking the limits must not end the monitoring."""
        from unittest.mock import AsyncMock

        monitor, _, _, _ = _make_monitor(initial_hwm=Decimal("100000"), evaluation_interval=1.0)
        monitor._evaluate_drawdown = AsyncMock(side_effect=[RuntimeError("disk full"), SystemExit(1)])  # type: ignore[method-assign]

        with pytest.raises(SystemExit):
            asyncio.run(asyncio.wait_for(monitor.run(), timeout=5.0))

        assert monitor._evaluate_drawdown.await_count == 2
        assert "could not be checked" in caplog.text

    def test_is_active_property(self) -> None:
        """is_active is False before activation, True after."""
        monitor, ks_event, _, _ = _make_monitor()

        assert monitor.is_active is False
        ks_event.set()
        assert monitor.is_active is True

    def test_high_water_mark_property(self) -> None:
        """high_water_mark is None before first equity, value after update."""
        monitor, _, _, _ = _make_monitor(initial_hwm=None)
        assert monitor.high_water_mark is None

        asyncio.run(monitor._evaluate_drawdown(Decimal("50000")))
        assert monitor.high_water_mark == Decimal("50000")

    def test_multiple_triggers_idempotent(self) -> None:
        """Two triggers firing simultaneously: _activate called once (event set once)."""
        monitor, ks_event, _, _ = _make_monitor(
            initial_hwm=Decimal("100000"),
            evaluation_interval=1.0,
        )

        trigger_a = _make_mock_trigger(fires=True)
        trigger_b = _make_mock_trigger(fires=True)
        monitor._triggers = [trigger_a, trigger_b]

        async def _run() -> None:
            await asyncio.wait_for(monitor.run(), timeout=3.0)

        with pytest.raises(SystemExit):
            asyncio.run(_run())
        assert ks_event.is_set()


# ══════════════════════════════════════════════════════════════════════════════
# KillSwitchMonitor._activate() tests (Feature 5.4, Task 15.5)
# ══════════════════════════════════════════════════════════════════════════════


class TestActivateProtocol:
    """Tests for _activate() — 6-step atomic liquidation protocol."""

    def test_happy_path_all_steps_succeed(self) -> None:
        """All 6 steps succeed: event set, cancel called, liquidate called, exit(1)."""
        from unittest.mock import AsyncMock

        monitor, ks_event, sp, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._last_valid_equity = Decimal("94000")

        # Ensure gateway is connected
        from src.gateway.gateway import ConnectionState

        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock()
        monitor._execution_manager._ledger = VirtualLedger()

        with pytest.raises(SystemExit, match="1"):
            asyncio.run(monitor._activate("test_trigger"))

        assert ks_event.is_set()
        monitor._gateway.request_emergency_global_cancel.assert_called_once()
        monitor._execution_manager.liquidate_all.assert_called_once()
        sp.write_risk_event.assert_called_once()

    def test_lockfile_exists_before_the_liquidation(self, tmp_path: Path) -> None:
        """A crash during the liquidation must still keep Atlas from starting again."""
        monitor, _, _, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._gateway.is_connected = True
        seen: list[list[str]] = []

        async def liquidate() -> None:
            seen.append([path.name for path in (tmp_path / "data").iterdir()])

        monitor._execution_manager.liquidate_all = liquidate
        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("test_trigger"))
        assert seen == [["KILLSWITCH_PAPER"]]

    def test_step2_timeout_proceeds_to_step3(self) -> None:
        """Step 2 (global cancel) timeout → CRITICAL log, Step 3 still called."""
        from unittest.mock import AsyncMock

        monitor, ks_event, _, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()

        from src.gateway.gateway import ConnectionState

        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.is_connected = True

        # Make global cancel hang forever
        async def _hang() -> None:
            await asyncio.sleep(9999)

        monitor._gateway.request_emergency_global_cancel = _hang
        monitor._execution_manager.liquidate_all = AsyncMock()

        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("timeout_test"))

        assert ks_event.is_set()
        # liquidate_all still called despite Step 2 timeout
        monitor._execution_manager.liquidate_all.assert_called_once()

    def test_step3_error_proceeds_to_step4(self) -> None:
        """Step 3 (liquidate_all) raises → CRITICAL log, Step 4+ still execute."""
        from unittest.mock import AsyncMock

        monitor, ks_event, sp, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()

        from src.gateway.gateway import ConnectionState

        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock(
            side_effect=RuntimeError("liquidation failed"),
        )

        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("error_test"))

        assert ks_event.is_set()
        # Step 4 (risk event) still attempted
        sp.write_risk_event.assert_called_once()

    def test_gateway_not_connected_skips_steps_2_3(self) -> None:
        """Gateway not CONNECTED → Steps 2-3 skipped, Steps 1,4,5,6 execute."""
        from unittest.mock import AsyncMock

        monitor, ks_event, sp, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()

        from src.gateway.gateway import ConnectionState

        monitor._gateway._connection_state = ConnectionState.DISCONNECTED
        monitor._gateway.is_connected = False
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock()

        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("disconnected_test"))

        assert ks_event.is_set()
        # Steps 2-3 NOT called
        monitor._gateway.request_emergency_global_cancel.assert_not_called()
        monitor._execution_manager.liquidate_all.assert_not_called()
        # Step 4 still called
        sp.write_risk_event.assert_called_once()

    def test_step4_failure_proceeds_to_step5(self, caplog: Any) -> None:
        """Step 4 (incident + risk event) failure → CRITICAL log, Step 5+ still run."""
        import logging
        from unittest.mock import AsyncMock

        monitor, ks_event, sp, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()

        from src.gateway.gateway import ConnectionState

        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock()

        # Make risk event write fail
        sp.write_risk_event.side_effect = RuntimeError("DB error")

        with (
            caplog.at_level(logging.CRITICAL, logger="src.execution.orders.risk"),
            pytest.raises(SystemExit),
        ):
            asyncio.run(monitor._activate("step4_fail"))

        assert ks_event.is_set()
        assert any("Step 4" in r.message and "FAILED" in r.message for r in caplog.records)

    def test_step5_notifier_timeout(self, caplog: Any) -> None:
        """Step 5 (Telegram) timeout → WARNING log, Step 6 still runs."""
        import logging
        from unittest.mock import AsyncMock, MagicMock

        monitor, ks_event, _, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()

        from src.gateway.gateway import ConnectionState

        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock()

        # Make notifier hang
        async def _hang_notify(**kwargs: object) -> None:
            await asyncio.sleep(9999)

        notifier = MagicMock()
        notifier.send_alert = _hang_notify
        monitor._notifier = notifier

        with (
            caplog.at_level(logging.WARNING, logger="src.execution.orders.risk"),
            pytest.raises(SystemExit),
        ):
            asyncio.run(monitor._activate("notifier_timeout"))

        assert ks_event.is_set()
        assert any("Step 5" in r.message and "FAILED" in r.message for r in caplog.records)

    def test_notifier_none_skips_step5(self) -> None:
        """Notifier is None → Step 5 skipped silently, Step 6 still runs."""
        from unittest.mock import AsyncMock

        monitor, ks_event, _, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()
        monitor._notifier = None

        from src.gateway.gateway import ConnectionState

        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock()

        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("no_notifier"))

        assert ks_event.is_set()

    def test_all_steps_fail_still_reaches_exit(self) -> None:
        """ALL steps 2-5 fail → protocol still reaches sys.exit(1)."""
        from unittest.mock import AsyncMock, MagicMock

        monitor, ks_event, sp, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()

        from src.gateway.gateway import ConnectionState

        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True

        # Step 2: hang
        async def _hang() -> None:
            await asyncio.sleep(9999)

        monitor._gateway.request_emergency_global_cancel = _hang

        # Step 3: error
        monitor._execution_manager.liquidate_all = AsyncMock(
            side_effect=RuntimeError("boom"),
        )

        # Step 4: error
        sp.write_risk_event.side_effect = RuntimeError("DB crash")

        # Step 5: hang
        async def _hang_notify(**kwargs: object) -> None:
            await asyncio.sleep(9999)

        notifier = MagicMock()
        notifier.send_alert = _hang_notify
        monitor._notifier = notifier

        with pytest.raises(SystemExit, match="1"):
            asyncio.run(monitor._activate("total_failure"))

        assert ks_event.is_set()


# ══════════════════════════════════════════════════════════════════════════════
# _create_lockfile(), incident writers, Telegram tests (Feature 5.4, Task 15.6)
# ══════════════════════════════════════════════════════════════════════════════


class TestCreateLockfile:
    """Tests for KillSwitchMonitor._create_lockfile()."""

    def test_lockfile_created_at_correct_path(self, tmp_path: Path) -> None:
        """Lockfile is created at data/KILLSWITCH_{MODE}."""
        import os

        monitor, _, _, _ = _make_monitor(trading_mode="paper")
        original_cwd = os.getcwd()
        try:
            os.chdir(tmp_path)
            monitor._create_lockfile()
            lockfile = tmp_path / "data" / "KILLSWITCH_PAPER"
            assert lockfile.exists()
            assert lockfile.stat().st_size == 0
        finally:
            os.chdir(original_cwd)

    def test_lockfile_idempotent(self, tmp_path: Path) -> None:
        """Creating lockfile twice produces no error."""
        import os

        monitor, _, _, _ = _make_monitor(trading_mode="live")
        original_cwd = os.getcwd()
        try:
            os.chdir(tmp_path)
            monitor._create_lockfile()
            monitor._create_lockfile()  # second call — idempotent
            lockfile = tmp_path / "data" / "KILLSWITCH_LIVE"
            assert lockfile.exists()
        finally:
            os.chdir(original_cwd)

    def test_lockfile_path_paper(self, tmp_path: Path) -> None:
        """Mode 'paper' → data/KILLSWITCH_PAPER."""
        import os

        monitor, _, _, _ = _make_monitor(trading_mode="paper")
        original_cwd = os.getcwd()
        try:
            os.chdir(tmp_path)
            monitor._create_lockfile()
            assert (tmp_path / "data" / "KILLSWITCH_PAPER").exists()
        finally:
            os.chdir(original_cwd)

    def test_lockfile_path_live(self, tmp_path: Path) -> None:
        """Mode 'live' → data/KILLSWITCH_LIVE."""
        import os

        monitor, _, _, _ = _make_monitor(trading_mode="live")
        original_cwd = os.getcwd()
        try:
            os.chdir(tmp_path)
            monitor._create_lockfile()
            assert (tmp_path / "data" / "KILLSWITCH_LIVE").exists()
        finally:
            os.chdir(original_cwd)

    def test_lockfile_creation_failure_logged(self, tmp_path: Path, caplog: Any) -> None:
        """OSError on lockfile creation: CRITICAL logged, no exception raised."""
        import logging
        from unittest.mock import patch

        monitor, _, _, _ = _make_monitor(trading_mode="paper")

        # Patch os.replace to raise OSError
        with (
            caplog.at_level(logging.CRITICAL, logger="src.execution.orders.risk"),
            patch("os.replace", side_effect=OSError("disk full")),
            patch("os.close"),
            patch("tempfile.mkstemp", return_value=(99, str(tmp_path / "fake.tmp"))),
        ):
            monitor._create_lockfile()  # Should NOT raise

        assert any("Failed to create kill switch lockfile" in r.message for r in caplog.records)


class TestIncidentWriters:
    """Tests for _write_kill_switch_incident and _write_daily_breaker_incident."""

    def test_kill_switch_incident_writes_json(self, tmp_path: Path) -> None:
        """Kill switch incident file created with correct JSON schema."""
        import json

        monitor, _, _, _ = _make_monitor()
        monitor._config.storage.log_dir = str(tmp_path / "logs")

        monitor._write_kill_switch_incident(
            trigger_source="drawdown_breach",
            hwm_equity=Decimal("100000"),
            current_equity=Decimal("94000"),
            drawdown_pct=Decimal("6.0"),
            positions={},
        )

        incidents_dir = tmp_path / "logs" / "incidents"
        assert incidents_dir.exists()
        files = list(incidents_dir.glob("*_kill_switch_activation.json"))
        assert len(files) == 1

        data = json.loads(files[0].read_text(encoding="utf-8"))
        assert data["event_type"] == "kill_switch_activation"
        assert data["trigger_source"] == "drawdown_breach"
        assert data["hwm_equity"] == "100000"
        assert data["current_equity"] == "94000"
        assert data["drawdown_pct"] == "6.0"

    def test_daily_breaker_incident_writes_json(self, tmp_path: Path) -> None:
        """Daily breaker incident file created with correct JSON schema."""
        import json

        monitor, _, _, _ = _make_monitor()
        monitor._config.storage.log_dir = str(tmp_path / "logs")

        monitor._write_daily_breaker_incident(
            session_start_equity=Decimal("100000"),
            current_equity=Decimal("89000"),
            loss_amount=Decimal("11000"),
        )

        incidents_dir = tmp_path / "logs" / "incidents"
        files = list(incidents_dir.glob("*_daily_circuit_breaker_activation.json"))
        assert len(files) == 1

        data = json.loads(files[0].read_text(encoding="utf-8"))
        assert data["event_type"] == "daily_circuit_breaker_activation"
        assert data["session_start_equity"] == "100000"
        assert data["current_equity"] == "89000"
        assert data["loss_amount"] == "11000"

    def test_incident_write_failure_no_raise(self, tmp_path: Path, caplog: Any) -> None:
        """Incident write failure: CRITICAL logged, no exception raised."""
        import logging
        from unittest.mock import patch

        monitor, _, _, _ = _make_monitor()
        monitor._config.storage.log_dir = str(tmp_path / "logs")

        with (
            caplog.at_level(logging.CRITICAL, logger="src.execution.orders.risk"),
            patch("pathlib.Path.write_text", side_effect=OSError("permission denied")),
        ):
            monitor._write_kill_switch_incident(
                trigger_source="test",
                hwm_equity=Decimal("100"),
                current_equity=Decimal("90"),
                drawdown_pct=Decimal("10"),
                positions={},
            )

        assert any("Failed to write kill switch incident" in r.message for r in caplog.records)

    def test_kill_switch_incident_with_positions(self, tmp_path: Path) -> None:
        """Incident serializes position data correctly."""
        import json

        monitor, _, _, _ = _make_monitor()
        monitor._config.storage.log_dir = str(tmp_path / "logs")

        pos = _make_position(
            strategy_name="strat_a",
            symbol="AAPL",
            quantity=Decimal("100"),
            avg_entry_price=Decimal("150"),
            sec_type="STK",
        )
        positions: dict[str, dict[str, object]] = {"strat_a": {"AAPL": pos}}

        monitor._write_kill_switch_incident(
            trigger_source="test",
            hwm_equity=Decimal("100000"),
            current_equity=Decimal("95000"),
            drawdown_pct=Decimal("5.0"),
            positions=positions,
        )

        incidents_dir = tmp_path / "logs" / "incidents"
        files = list(incidents_dir.glob("*_kill_switch_activation.json"))
        data = json.loads(files[0].read_text(encoding="utf-8"))
        assert "strat_a" in data["positions"]
        assert data["positions"]["strat_a"]["AAPL"]["symbol"] == "AAPL"
        assert data["positions"]["strat_a"]["AAPL"]["sec_type"] == "STK"


class TestTelegramAlerting:
    """Tests for Telegram notification in _activate() Step 5."""

    @staticmethod
    def _monitor_with_notifier(*, connected: bool = True) -> tuple[KillSwitchMonitor, Any, list[str]]:
        """A monitor whose notifier and liquidation write down the order in which they are called."""
        from unittest.mock import AsyncMock, MagicMock

        monitor, _, _, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._last_valid_equity = Decimal("94000")
        monitor._gateway.is_connected = connected
        monitor._execution_manager.ledger = VirtualLedger()

        calls: list[str] = []
        monitor._execution_manager.liquidate_all = AsyncMock(side_effect=lambda: calls.append("liquidate_all"))
        notifier = MagicMock()
        notifier.notify = MagicMock(side_effect=lambda *_args: calls.append("notify"))
        notifier.send_alert = AsyncMock(side_effect=lambda **_kwargs: calls.append("send_alert"))
        monitor._notifier = notifier
        return monitor, notifier, calls

    def test_notifier_called_with_correct_args(self) -> None:
        """One message before the liquidation, and one with its result after it."""
        monitor, notifier, calls = self._monitor_with_notifier()

        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("telegram_test"))

        assert calls == ["notify", "liquidate_all", "send_alert"]
        severity, event, message = notifier.notify.call_args.args
        assert (severity, event) == ("CRITICAL", "kill_switch")
        assert "set by hand" in message
        assert "closes all positions now" in message
        assert "Highest equity 100000, last 94000." in message
        notifier.send_alert.assert_called_once()
        sent = notifier.send_alert.call_args.kwargs
        assert (sent["severity"], sent["event_type"]) == ("CRITICAL", "kill_switch")
        assert sent["message"].startswith("All positions are closed.")

    def test_positions_still_open_are_named(self) -> None:
        monitor, notifier, _ = self._monitor_with_notifier()
        monitor._execution_manager.ledger.on_fill(
            strategy_name="trend",
            symbol="AAPL",
            fill_qty=Decimal("10"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )

        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("telegram_test"))

        message = notifier.send_alert.call_args.kwargs["message"]
        assert message.startswith("STILL OPEN: 10 AAPL (trend).")

    def test_without_a_connection_it_says_that_nothing_is_closed(self) -> None:
        monitor, notifier, calls = self._monitor_with_notifier(connected=False)

        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("telegram_test"))

        assert "NOTHING IS CLOSED" in notifier.notify.call_args.args[2]
        assert calls[0] == "notify"

    def test_a_failing_first_alert_does_not_stop_the_protocol(self, caplog: Any) -> None:
        monitor, notifier, calls = self._monitor_with_notifier()
        notifier.notify.side_effect = RuntimeError("no network")

        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate("telegram_test"))

        assert calls == ["liquidate_all", "send_alert"]
        assert "the first alert failed" in caplog.text

    def test_notifier_timeout_logs_warning(self, caplog: Any) -> None:
        """Notifier timeout in Step 5: WARNING logged, protocol continues to Step 6."""
        import logging
        from unittest.mock import AsyncMock, MagicMock

        monitor, ks_event, _, _ = _make_monitor(initial_hwm=Decimal("100000"))
        monitor._execution_manager._ledger = VirtualLedger()

        from src.gateway.gateway import ConnectionState

        monitor._gateway._connection_state = ConnectionState.CONNECTED
        monitor._gateway.is_connected = True
        monitor._gateway.request_emergency_global_cancel = AsyncMock()
        monitor._execution_manager.liquidate_all = AsyncMock()

        async def _slow_alert(**kwargs: object) -> None:
            await asyncio.sleep(9999)

        notifier = MagicMock()
        notifier.send_alert = _slow_alert
        monitor._notifier = notifier

        with (
            caplog.at_level(logging.WARNING, logger="src.execution.orders.risk"),
            pytest.raises(SystemExit),
        ):
            asyncio.run(monitor._activate("timeout_alert"))

        assert any("Step 5" in r.message and "FAILED" in r.message for r in caplog.records)


# ══════════════════════════════════════════════════════════════════════════════
# KillSwitchMonitor.__init__() alert_only WARNING verification (Task 17.2)
# ══════════════════════════════════════════════════════════════════════════════


class TestAlertOnlyWarning:
    """Verify gap_scenario_action='alert_only' in live mode logs WARNING at init."""

    def test_alert_only_warning_in_live_mode(self, caplog: Any) -> None:
        """trading_mode='live' + gap_scenario_action='alert_only' → WARNING logged."""
        import logging

        monitor, _, _, _ = _make_monitor(
            trading_mode="live",
            gap_scenario_action="alert_only",
        )

        # The WARNING is logged in __init__, so check caplog from _make_monitor
        # But _make_monitor doesn't capture logs. Re-create with caplog context.
        from unittest.mock import AsyncMock, MagicMock

        from src.gateway.gateway import ConnectionState

        config = MagicMock()
        config.risk.kill_switch_max_drawdown_pct = 5.0
        config.risk.gap_scenario_action = "alert_only"
        config.risk.daily_loss_limit = 10000.0
        config.ibkr.trading_mode = "live"

        ks_event = asyncio.Event()
        equity_provider = _make_mock_equity_provider()
        trigger = _make_mock_trigger(fires=False)

        gw = MagicMock()
        gw._connection_state = ConnectionState.CONNECTED
        gw.request_emergency_global_cancel = AsyncMock()
        gw.cancel_order = AsyncMock()

        sp = MagicMock()
        sp.persist_hwm = MagicMock()
        sp.write_risk_event = MagicMock()
        sp._conn = MagicMock()
        sp._conn.execute.return_value.fetchall.return_value = []

        daily_breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        with caplog.at_level(logging.WARNING, logger="src.execution.orders.risk"):
            KillSwitchMonitor(
                config=config,
                kill_switch_event=ks_event,
                equity_provider=equity_provider,
                triggers=[trigger],
                execution_manager=MagicMock(),
                gateway=gw,
                state_persistence=sp,
                daily_circuit_breaker=daily_breaker,
            )

        assert any("alert_only" in r.message and "operator must monitor" in r.message for r in caplog.records)

    def test_no_warning_in_paper_mode(self, caplog: Any) -> None:
        """trading_mode='paper' + gap_scenario_action='alert_only' → no WARNING."""
        import logging
        from unittest.mock import AsyncMock, MagicMock

        from src.gateway.gateway import ConnectionState

        config = MagicMock()
        config.risk.kill_switch_max_drawdown_pct = 5.0
        config.risk.gap_scenario_action = "alert_only"
        config.risk.daily_loss_limit = 10000.0
        config.ibkr.trading_mode = "paper"

        ks_event = asyncio.Event()
        gw = MagicMock()
        gw._connection_state = ConnectionState.CONNECTED
        gw.cancel_order = AsyncMock()
        sp = MagicMock()
        sp._conn = MagicMock()
        sp._conn.execute.return_value.fetchall.return_value = []
        daily_breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        with caplog.at_level(logging.WARNING, logger="src.execution.orders.risk"):
            KillSwitchMonitor(
                config=config,
                kill_switch_event=ks_event,
                equity_provider=_make_mock_equity_provider(),
                triggers=[_make_mock_trigger(fires=False)],
                execution_manager=MagicMock(),
                gateway=gw,
                state_persistence=sp,
                daily_circuit_breaker=daily_breaker,
            )

        # No "operator must monitor" warning for paper mode
        assert not any("operator must monitor" in r.message for r in caplog.records)


# ══════════════════════════════════════════════════════════════════════════════
# Feature 9.1: Dry Run Mode — Kill Switch & Circuit Breaker Monitoring-Only
# (Task 5.3)
# ══════════════════════════════════════════════════════════════════════════════


class TestKillSwitchMonitorDryRunGlobalDrawdown:
    """KillSwitchMonitor in dry_run mode: global drawdown monitoring-only."""

    def _pass_gap_scenario(self, monitor: Any) -> None:
        """Run one evaluation at safe equity to mark _first_rth_check_done."""
        asyncio.run(monitor._evaluate_drawdown(Decimal("100000")))

    def test_global_drawdown_breach_does_not_set_event(self) -> None:
        """kill_switch_event.is_set() remains False after breach in dry run."""
        monitor, ks_event, sp, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        self._pass_gap_scenario(monitor)
        # Equity drops 6% → breaches 5% threshold (Step 5)
        asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        assert not ks_event.is_set()

    def test_global_drawdown_breach_logs_warning(self, caplog: Any) -> None:
        """WARNING logged with 'DRY RUN: Kill switch WOULD have triggered'."""
        import logging

        monitor, _, _, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        self._pass_gap_scenario(monitor)
        with caplog.at_level(logging.WARNING):
            asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        assert any("DRY RUN: Kill switch WOULD have triggered" in m for m in caplog.messages)

    def test_global_drawdown_breach_writes_risk_event(self) -> None:
        """risk_event written with event_type='dry_run_would_trigger' and trigger_source=global_drawdown."""
        monitor, _, sp, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        self._pass_gap_scenario(monitor)
        sp.write_risk_event.reset_mock()
        asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        sp.write_risk_event.assert_called_once()
        call_kwargs = sp.write_risk_event.call_args[1]
        assert call_kwargs["event_type"] == "dry_run_would_trigger"
        assert "trigger_source=global_drawdown" in call_kwargs["reason"]

    def test_activate_not_called(self) -> None:
        """_activate() never invoked for drawdown breaches in dry run."""
        from unittest.mock import patch

        monitor, _, _, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        self._pass_gap_scenario(monitor)
        with patch.object(monitor, "_activate") as mock_activate:
            asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        mock_activate.assert_not_called()

    def test_hwm_tracking_continues(self) -> None:
        """HWM updates and persist_hwm is called even in dry run."""
        monitor, _, sp, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        asyncio.run(monitor._evaluate_drawdown(Decimal("105000")))
        assert monitor.high_water_mark == Decimal("105000")
        sp.persist_hwm.assert_called_with(Decimal("105000"))


class TestKillSwitchMonitorDryRunGapScenario:
    """KillSwitchMonitor in dry_run mode: gap scenario monitoring-only."""

    def test_gap_scenario_breach_no_activation(self) -> None:
        """Gap scenario breach in dry run does NOT activate the kill switch."""
        monitor, ks_event, _, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            gap_scenario_action="flatten_and_halt",
            initial_hwm=Decimal("100000"),
        )
        # First RTH check with drawdown >= threshold
        asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        assert not ks_event.is_set()

    def test_gap_scenario_breach_writes_risk_event(self) -> None:
        """risk_event written with trigger_source=gap_scenario."""
        monitor, _, sp, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            gap_scenario_action="flatten_and_halt",
            initial_hwm=Decimal("100000"),
        )
        asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        sp.write_risk_event.assert_called_once()
        call_kwargs = sp.write_risk_event.call_args[1]
        assert "trigger_source=gap_scenario" in call_kwargs["reason"]

    def test_gap_scenario_alert_only_behaves_same_as_non_dry_run(self) -> None:
        """alert_only: no activation in either dry_run or non-dry_run mode."""
        # Dry run + alert_only
        m_dry, ks_dry, _, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            gap_scenario_action="alert_only",
            initial_hwm=Decimal("100000"),
        )
        asyncio.run(m_dry._evaluate_drawdown(Decimal("94000")))
        assert not ks_dry.is_set()

        # Non-dry_run + alert_only
        m_live, ks_live, _, _ = _make_monitor(
            trading_mode="paper",
            max_drawdown_pct=5.0,
            gap_scenario_action="alert_only",
            initial_hwm=Decimal("100000"),
        )
        asyncio.run(m_live._evaluate_drawdown(Decimal("94000")))
        assert not ks_live.is_set()

    def test_gap_scenario_warning_includes_action(self, caplog: Any) -> None:
        """WARNING message includes the gap_scenario_action value."""
        import logging

        monitor, _, _, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            gap_scenario_action="flatten_and_halt",
            initial_hwm=Decimal("100000"),
        )
        with caplog.at_level(logging.WARNING):
            asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        warnings = [m for m in caplog.messages if "DRY RUN: Gap scenario" in m]
        assert len(warnings) == 1
        assert "flatten_and_halt" in warnings[0]


class TestKillSwitchMonitorDryRunOncePerTransition:
    """KillSwitchMonitor in dry_run: once-per-transition WARNING emission."""

    def _pass_gap_scenario(self, monitor: Any) -> None:
        """Run one evaluation at safe equity to mark _first_rth_check_done."""
        asyncio.run(monitor._evaluate_drawdown(Decimal("100000")))

    def test_warning_emitted_once_on_first_breach(self) -> None:
        """First breach emits WARNING; subsequent above-threshold evals are silent."""

        monitor, _, sp, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        self._pass_gap_scenario(monitor)
        sp.write_risk_event.reset_mock()

        # First breach (Step 5)
        asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        assert sp.write_risk_event.call_count == 1

        # Still above threshold — no additional warning
        sp.write_risk_event.reset_mock()
        asyncio.run(monitor._evaluate_drawdown(Decimal("93000")))
        asyncio.run(monitor._evaluate_drawdown(Decimal("92000")))
        asyncio.run(monitor._evaluate_drawdown(Decimal("91000")))
        asyncio.run(monitor._evaluate_drawdown(Decimal("90000")))
        asyncio.run(monitor._evaluate_drawdown(Decimal("89000")))
        sp.write_risk_event.assert_not_called()

    def test_warning_re_emitted_after_recovery(self) -> None:
        """Recovery below threshold resets flag; second breach emits a second WARNING."""
        monitor, _, sp, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        self._pass_gap_scenario(monitor)
        sp.write_risk_event.reset_mock()

        # First breach
        asyncio.run(monitor._evaluate_drawdown(Decimal("94000")))
        assert sp.write_risk_event.call_count == 1

        # Recovery below threshold (drawdown ~2%)
        sp.write_risk_event.reset_mock()
        asyncio.run(monitor._evaluate_drawdown(Decimal("98000")))
        assert monitor._dry_run_global_warned is False

        # Second breach
        asyncio.run(monitor._evaluate_drawdown(Decimal("93000")))
        assert sp.write_risk_event.call_count == 1  # One fresh call


class TestKillSwitchMonitorDryRunManualLockfile:
    """KillSwitchMonitor in dry_run: manual lockfile trigger → sys.exit(1)."""

    def test_manual_trigger_exits(self) -> None:
        """Manual lockfile trigger in dry run → sys.exit(1) with event set."""
        monitor, ks_event, sp, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        with pytest.raises(SystemExit) as exc_info:
            asyncio.run(monitor._activate(trigger_source="trigger_0"))
        assert exc_info.value.code == 1
        assert ks_event.is_set()

    def test_manual_trigger_writes_risk_event(self) -> None:
        """Manual lockfile trigger writes kill_switch_activation risk event."""
        monitor, _, sp, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate(trigger_source="trigger_0"))
        sp.write_risk_event.assert_called_once()
        call_kwargs = sp.write_risk_event.call_args[1]
        assert call_kwargs["event_type"] == "kill_switch_activation"
        assert "dry_run" in call_kwargs["reason"]

    def test_manual_trigger_skips_gateway_calls(self) -> None:
        """Steps 2-3 (global cancel, liquidation) are skipped in dry run manual trigger."""
        monitor, _, _, _ = _make_monitor(
            trading_mode="dry_run",
            max_drawdown_pct=5.0,
            initial_hwm=Decimal("100000"),
        )
        with pytest.raises(SystemExit):
            asyncio.run(monitor._activate(trigger_source="trigger_0"))
        monitor._gateway.request_emergency_global_cancel.assert_not_called()
        monitor._execution_manager.liquidate_all.assert_not_called()


class TestDailyCircuitBreakerDryRun:
    """DailyCircuitBreaker in dry_run mode: monitoring-only."""

    def test_daily_loss_breach_does_not_halt(self) -> None:
        """is_halted remains False after daily loss breach in dry run."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        config.ibkr.trading_mode = "dry_run"
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))  # Capture session start
        result = breaker.evaluate(Decimal("89000"))  # Loss = $11,000 > $10,000

        assert result is False
        assert breaker.is_halted is False

    def test_daily_loss_breach_logs_warning(self, caplog: Any) -> None:
        """WARNING logged with 'DRY RUN: Daily circuit breaker WOULD have triggered'."""
        import logging

        config = _make_mock_config(daily_loss_limit=10000.0)
        config.ibkr.trading_mode = "dry_run"
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))  # Capture session start
        with caplog.at_level(logging.WARNING):
            breaker.evaluate(Decimal("89000"))

        assert any("DRY RUN: Daily circuit breaker WOULD have triggered" in m for m in caplog.messages)

    def test_daily_loss_breach_writes_risk_event(self) -> None:
        """risk_event written with trigger_source=daily_loss."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        config.ibkr.trading_mode = "dry_run"
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))  # Capture session start
        breaker.evaluate(Decimal("89000"))

        sp.write_risk_event.assert_called_once()
        call_kwargs = sp.write_risk_event.call_args[1]
        assert call_kwargs["event_type"] == "dry_run_would_trigger"
        assert "trigger_source=daily_loss" in call_kwargs["reason"]

    def test_cancel_orders_not_called(self) -> None:
        """_cancel_non_bracket_orders() NOT invoked in dry run breach."""
        from unittest.mock import patch

        config = _make_mock_config(daily_loss_limit=10000.0)
        config.ibkr.trading_mode = "dry_run"
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))  # Capture session start
        with patch.object(breaker, "_cancel_non_bracket_orders") as mock_cancel:
            breaker.evaluate(Decimal("89000"))
        mock_cancel.assert_not_called()

    def test_once_per_session_warning(self) -> None:
        """Second breach in same session → no additional WARNING."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        config.ibkr.trading_mode = "dry_run"
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))  # Capture session start
        breaker.evaluate(Decimal("89000"))  # First breach
        assert sp.write_risk_event.call_count == 1

        sp.write_risk_event.reset_mock()
        breaker.evaluate(Decimal("88000"))  # Second breach — silent
        sp.write_risk_event.assert_not_called()

    def test_session_reset_clears_flag(self) -> None:
        """try_session_reset() clears _dry_run_daily_warned."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        config.ibkr.trading_mode = "dry_run"
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))  # Capture session start
        breaker.evaluate(Decimal("89000"))  # Breach → flag set
        assert breaker._dry_run_daily_warned is True

        # Simulate session reset at next RTH open
        next_day = datetime(2024, 6, 16, 13, 31, 0, tzinfo=UTC)  # 09:31 ET
        breaker.try_session_reset(Decimal("95000"), next_day)

        assert breaker._dry_run_daily_warned is False

    def test_live_mode_behavior_unchanged(self) -> None:
        """Live/paper mode: daily halt activates normally on breach."""
        config = _make_mock_config(daily_loss_limit=10000.0)
        config.ibkr.trading_mode = "paper"
        gw = _make_mock_gateway()
        sp = _make_mock_state_persistence()
        breaker = DailyCircuitBreaker(config=config, gateway=gw, state_persistence=sp)

        breaker.evaluate(Decimal("100000"))  # Capture session start
        result = breaker.evaluate(Decimal("89000"))  # Breach → halt

        assert result is True
        assert breaker.is_halted is True
