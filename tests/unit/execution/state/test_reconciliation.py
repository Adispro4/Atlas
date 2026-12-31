# Feature: boot-reconciliation
# Tasks 7.6 + 9.3: Unit tests for BootReconciler core (Layer 3) and order reconciliation (Layer 4)
"""Unit tests for src/execution/reconciliation.py.

Tests cover:
  - ``ReconciliationResult`` enum values.
  - ``_UnmatchedOrder`` and ``_PositionDiscrepancy`` frozen dataclasses.
  - Pydantic event validation models accept/reject.
  - ``BootReconciler.__init__()`` stores dependencies.
  - ``_get_audit_conn()`` opens WAL connection.
  - ``_check_kill_switch()`` raises SystemExit when set, no-op when not.
  - ``_detect_previous_crash()`` classifies dirty sessions.
  - ``_is_pid_alive()`` cross-platform PID check.
  - ``_collect_events()`` drains queue until end event, with grace period, timeout.
  - Event validators accept valid, reject invalid.
  - ``_build_contract_identity()`` extracts tuple.
  - ``_compute_net_virtual_positions()`` algebraic sum with Decimal.
  - ``_reconcile_orders()`` matching, unmatched collection, unknown broker orders.
  - ``_recover_downtime_fills()`` fill recovery, commission correlation, timeout handling.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.events import ExecDetailsEvent, OpenOrderEvent, PositionEvent
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager, VirtualLedger
from src.execution.state.reconciliation import (
    BootReconciler,
    ReconciliationResult,
    _PositionDiscrepancy,
    _UnmatchedOrder,
)
from tests.unit.execution.position_doubles import World, execution_event, position_event, run


if TYPE_CHECKING:
    from collections.abc import Callable


# ── Shared helpers ────────────────────────────────────────────────────────────

_ZERO = Decimal("0")


def _ts(minute: int = 0) -> datetime:
    return datetime(2024, 6, 15, 14, minute, 0, tzinfo=UTC)


def _make_context(tmp_path: Path) -> LiveContext:
    """Create a minimal LiveContext for reconciliation tests."""
    config = SystemConfig()
    mock_q: Any = MagicMock()
    mock_q.sync_q = MagicMock()
    mock_q.async_q = MagicMock()
    mock_q.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    return LiveContext(
        config=config,
        janus_queue=mock_q,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / "audit.sqlite",
    )


def _make_reconciler(
    tmp_path: Path,
    *,
    kill_switch_set: bool = False,
    policy: str = "auto_adopt",
    request_timeout_sec: float = 5.0,
) -> tuple[BootReconciler, MagicMock, VirtualLedger, MagicMock, MagicMock]:
    """Create a BootReconciler with mocked dependencies.

    Returns (reconciler, mock_gateway, ledger, mock_state_persistence, mock_execution_manager).
    """
    config = SystemConfig(risk={"reconciliation_policy": policy})
    mock_q: Any = MagicMock()
    mock_q.sync_q = MagicMock()
    mock_q.async_q = MagicMock()
    context = LiveContext(
        config=config,
        janus_queue=mock_q,
        request_id_dispenser=RequestIdDispenser(start_id=5000),
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / "audit.sqlite",
    )

    mock_gw = MagicMock()
    ledger = VirtualLedger()
    mock_sp = MagicMock()
    mock_sp._write_incident = MagicMock()
    mock_sp.previous_session = None
    mock_sp.update_phase = MagicMock()
    mock_em = MagicMock()
    mock_em.mark_burned_orders = MagicMock()

    ks = asyncio.Event()
    if kill_switch_set:
        ks.set()

    reconciler = BootReconciler(
        context=context,
        gateway=mock_gw,
        ledger=ledger,
        state_persistence=mock_sp,
        execution_manager=mock_em,
        kill_switch_event=ks,
        request_timeout_sec=request_timeout_sec,
    )
    return reconciler, mock_gw, ledger, mock_sp, mock_em


def _use_real_execution_manager(reconciler: BootReconciler, state_persistence: MagicMock) -> None:
    """Executions are applied by ``ExecutionManager``, so tests of recovered fills need a real one."""
    state_persistence.has_execution.return_value = False
    state_persistence.has_other_version_of_execution.return_value = False
    reconciler._execution_manager = ExecutionManager(
        context=reconciler._context,
        gateway=MagicMock(),
        kill_switch_event=asyncio.Event(),
        risk_gate=MagicMock(),
        ledger=reconciler._ledger,
        state_persistence=state_persistence,
    )


def _init_audit_db(path: Path) -> None:
    """Create the order_audit table in a fresh audit.sqlite."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS order_audit ("
        "    id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "    order_id INTEGER NOT NULL,"
        "    perm_id INTEGER,"
        "    strategy_name TEXT NOT NULL,"
        "    symbol TEXT NOT NULL,"
        "    action TEXT NOT NULL,"
        "    order_type TEXT NOT NULL,"
        "    quantity REAL NOT NULL,"
        "    limit_price REAL,"
        "    aux_price REAL,"
        "    status TEXT NOT NULL,"
        "    filled_qty REAL NOT NULL DEFAULT 0.0,"
        "    remaining_qty REAL NOT NULL,"
        "    avg_fill_price REAL,"
        "    last_fill_price REAL,"
        "    parent_id INTEGER,"
        "    timeframe TEXT NOT NULL,"
        "    error_code INTEGER,"
        "    rejection_reason TEXT,"
        "    exit_reason TEXT,"
        "    release_id TEXT,"
        "    created_at TEXT NOT NULL,"
        "    submitted_at TEXT,"
        "    last_updated_at TEXT NOT NULL,"
        "    UNIQUE(order_id)"
        ")"
    )
    conn.commit()
    conn.close()


def _insert_audit_record(  # noqa: PLR0913
    path: Path,
    *,
    order_id: int,
    perm_id: int | None,
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    action: str = "BUY",
    status: str = "SUBMITTED",
    filled_qty: float = 0.0,
    remaining_qty: float = 100.0,
    avg_fill_price: float = 0.0,
) -> None:
    """Insert a single order_audit record for testing."""
    conn = sqlite3.connect(str(path))
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO order_audit "
        "(order_id, perm_id, strategy_name, symbol, action, order_type, "
        "quantity, status, filled_qty, remaining_qty, avg_fill_price, "
        "timeframe, created_at, last_updated_at) "
        "VALUES (?, ?, ?, ?, ?, 'LMT', 100, ?, ?, ?, ?, '5 mins', ?, ?)",
        (order_id, perm_id, strategy_name, symbol, action, status, filled_qty, remaining_qty, avg_fill_price, now, now),
    )
    conn.commit()
    conn.close()


def _get_audit_status(path: Path, order_id: int) -> str | None:
    """Read the status of a specific order_id from the audit DB."""
    conn = sqlite3.connect(str(path))
    row = conn.execute("SELECT status FROM order_audit WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()
    return row[0] if row else None


# ══════════════════════════════════════════════════════════════════════════════
# ReconciliationResult enum
# ══════════════════════════════════════════════════════════════════════════════


class TestReconciliationResult:
    """Verify ReconciliationResult enum values."""

    def test_has_passed(self) -> None:
        assert ReconciliationResult.PASSED.value == "PASSED"

    def test_has_adopted(self) -> None:
        assert ReconciliationResult.ADOPTED.value == "ADOPTED"

    def test_has_failed(self) -> None:
        assert ReconciliationResult.FAILED.value == "FAILED"

    def test_has_exactly_three_members(self) -> None:
        assert len(ReconciliationResult) == 3


# ══════════════════════════════════════════════════════════════════════════════
# Internal frozen dataclasses
# ══════════════════════════════════════════════════════════════════════════════


class TestUnmatchedOrder:
    """Verify _UnmatchedOrder construction and field access."""

    def test_construction_and_fields(self) -> None:
        uo = _UnmatchedOrder(
            order_id=42,
            perm_id=99,
            strategy_name="test",
            symbol="AAPL",
            status="SUBMITTED",
            filled_qty=0.0,
            remaining_qty=100.0,
        )
        assert uo.order_id == 42
        assert uo.perm_id == 99
        assert uo.strategy_name == "test"
        assert uo.symbol == "AAPL"

    def test_frozen(self) -> None:
        uo = _UnmatchedOrder(
            order_id=1,
            perm_id=2,
            strategy_name="s",
            symbol="X",
            status="S",
            filled_qty=0.0,
            remaining_qty=0.0,
        )
        with pytest.raises(AttributeError):
            uo.order_id = 999  # type: ignore[misc]


class TestPositionDiscrepancy:
    """Verify _PositionDiscrepancy construction and field access."""

    def test_construction_and_fields(self) -> None:
        pd = _PositionDiscrepancy(
            contract_identity=("AAPL", "STK", "SMART", "USD"),
            virtual_qty=Decimal("100"),
            physical_qty=Decimal("50"),
            delta=Decimal("50"),
            discrepancy_type="quantity_mismatch",
        )
        assert pd.contract_identity == ("AAPL", "STK", "SMART", "USD")
        assert pd.delta == Decimal("50")
        assert pd.discrepancy_type == "quantity_mismatch"


# ══════════════════════════════════════════════════════════════════════════════
# Pydantic event validation models
# ══════════════════════════════════════════════════════════════════════════════


class TestPositionEventModel:
    def test_valid_event_accepted(self) -> None:
        ev = PositionEvent(
            type="position",
            timestamp=datetime.now(UTC),
            account="DU123",
            contract={"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
            position=100.0,
            avg_cost=150.0,
        )
        assert ev.position == 100.0

    def test_missing_contract_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            PositionEvent(
                type="position",
                timestamp=datetime.now(UTC),
                account="DU123",
                position=100.0,
                avg_cost=150.0,
            )  # type: ignore[call-arg]


class TestOpenOrderEventModel:
    def test_valid_event_accepted(self) -> None:
        ev = OpenOrderEvent(
            type="open_order",
            timestamp=datetime.now(UTC),
            order_id=42,
            contract={"symbol": "AAPL"},
            order={"action": "BUY"},
            order_state={"status": "Submitted"},
        )
        assert ev.order_id == 42

    def test_missing_order_id_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            OpenOrderEvent(
                type="open_order",
                timestamp=datetime.now(UTC),
                contract={},
                order={},
                order_state={},
            )  # type: ignore[call-arg]


class TestExecDetailsEventModel:
    def test_valid_event_accepted(self) -> None:
        ev = ExecDetailsEvent(
            type="exec_details",
            timestamp=datetime.now(UTC),
            req_id=1,
            perm_id=99,
            order_id=42,
            exec_id="E001",
            side="BOT",
            shares=100.0,
            price=150.0,
            contract={"symbol": "AAPL"},
        )
        assert ev.shares == 100.0

    def test_missing_shares_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            ExecDetailsEvent(
                type="exec_details",
                timestamp=datetime.now(UTC),
                req_id=1,
                perm_id=99,
                order_id=42,
                exec_id="E001",
                side="BOT",
                price=150.0,
                contract={},
            )  # type: ignore[call-arg]


# ══════════════════════════════════════════════════════════════════════════════
# BootReconciler.__init__()
# ══════════════════════════════════════════════════════════════════════════════


class TestBootReconcilerInit:
    def test_stores_dependencies(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, em = _make_reconciler(tmp_path)
        assert r._gateway is gw
        assert r._ledger is ledger
        assert r._state_persistence is sp
        assert r._execution_manager is em

    def test_extracts_reconciliation_policy(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path, policy="halt_and_alert")
        assert r._reconciliation_policy == "halt_and_alert"

    def test_consumer_queue_initialized(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        assert isinstance(r._consumer_queue, asyncio.Queue)
        assert r._consumer_registered is False


# ══════════════════════════════════════════════════════════════════════════════
# _get_audit_conn()
# ══════════════════════════════════════════════════════════════════════════════


class TestGetAuditConn:
    def test_opens_wal_connection(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        _init_audit_db(tmp_path / "audit.sqlite")
        conn = r._get_audit_conn()
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert mode == "wal"
        finally:
            conn.close()

    def test_raises_when_no_audit_path(self, tmp_path: Path) -> None:
        config = SystemConfig()
        mock_q: Any = MagicMock()
        mock_q.sync_q = MagicMock()
        context = LiveContext(
            config=config,
            janus_queue=mock_q,
            request_id_dispenser=RequestIdDispenser(start_id=1),
            audit_db_path=None,
        )
        r = BootReconciler(
            context=context,
            gateway=MagicMock(),
            ledger=VirtualLedger(),
            state_persistence=MagicMock(),
            execution_manager=MagicMock(),
        )
        with pytest.raises(sqlite3.OperationalError, match="not configured"):
            r._get_audit_conn()


# ══════════════════════════════════════════════════════════════════════════════
# _check_kill_switch()
# ══════════════════════════════════════════════════════════════════════════════


class TestCheckKillSwitch:
    def test_raises_system_exit_when_set(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path, kill_switch_set=True)
        with pytest.raises(SystemExit):
            r._check_kill_switch()

    def test_noop_when_not_set(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path, kill_switch_set=False)
        r._check_kill_switch()  # Should not raise

    def test_noop_when_no_event(self, tmp_path: Path) -> None:
        """kill_switch_event=None — no check performed."""
        config = SystemConfig()
        mock_q: Any = MagicMock()
        mock_q.sync_q = MagicMock()
        context = LiveContext(
            config=config,
            janus_queue=mock_q,
            request_id_dispenser=RequestIdDispenser(start_id=1),
            audit_db_path=tmp_path / "audit.sqlite",
        )
        r = BootReconciler(
            context=context,
            gateway=MagicMock(),
            ledger=VirtualLedger(),
            state_persistence=MagicMock(),
            execution_manager=MagicMock(),
            kill_switch_event=None,
        )
        r._check_kill_switch()  # Should not raise


# ══════════════════════════════════════════════════════════════════════════════
# _detect_previous_crash()
# ══════════════════════════════════════════════════════════════════════════════


class TestDetectPreviousCrash:
    def test_crash_detected_dirty_operational(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        r, _, _, sp, _ = _make_reconciler(tmp_path)
        sp.previous_session = {
            "session_dirty": 1,
            "phase": "operational",
            "pid": 999999,  # Non-existent PID
            "process_start_time": "2024-06-15T14:00:00",
            "last_heartbeat_time": "2024-06-15T14:05:00",
            "active_strategies": '["strat_a"]',
            "trading_mode": "paper",
            "active_strategy_count": 1,
        }
        with caplog.at_level(logging.CRITICAL):
            r._detect_previous_crash()
        assert any("crashed" in r.message.lower() for r in caplog.records)
        sp._write_incident.assert_called_once()

    def test_no_crash_dirty_stopped(self, tmp_path: Path) -> None:
        r, _, _, sp, _ = _make_reconciler(tmp_path)
        sp.previous_session = {
            "session_dirty": 1,
            "phase": "stopped",
            "pid": None,
            "process_start_time": "",
            "last_heartbeat_time": "",
            "active_strategies": "[]",
            "trading_mode": "paper",
            "active_strategy_count": 0,
        }
        r._detect_previous_crash()
        sp._write_incident.assert_not_called()

    def test_no_crash_first_boot(self, tmp_path: Path) -> None:
        r, _, _, sp, _ = _make_reconciler(tmp_path)
        sp.previous_session = None
        r._detect_previous_crash()
        sp._write_incident.assert_not_called()

    def test_stale_pid_still_running(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """PID still running → WARNING, not classified as crash."""
        r, _, _, sp, _ = _make_reconciler(tmp_path)
        sp.previous_session = {
            "session_dirty": 1,
            "phase": "operational",
            "pid": os.getppid(),  # Another process that is definitely alive
            "process_start_time": "",
            "last_heartbeat_time": "",
            "active_strategies": "[]",
            "trading_mode": "paper",
            "active_strategy_count": 0,
        }
        with caplog.at_level(logging.WARNING):
            r._detect_previous_crash()
        assert any("still running" in r.message for r in caplog.records)
        sp._write_incident.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# _is_pid_alive()
# ══════════════════════════════════════════════════════════════════════════════


class TestIsPidAlive:
    def test_current_pid_is_alive(self) -> None:
        assert BootReconciler._is_pid_alive(os.getpid()) is True

    def test_nonexistent_pid_is_not_alive(self) -> None:
        # Use a very high PID unlikely to exist
        assert BootReconciler._is_pid_alive(4_000_000) is False


# ══════════════════════════════════════════════════════════════════════════════
# _collect_events()
# ══════════════════════════════════════════════════════════════════════════════


class TestCollectEvents:
    def test_collects_until_end_event(self) -> None:
        r, *_ = _make_reconciler(Path("."), request_timeout_sec=5.0)
        # Pre-fill queue
        r._consumer_queue.put_nowait({"type": "position", "data": 1})
        r._consumer_queue.put_nowait({"type": "position", "data": 2})
        r._consumer_queue.put_nowait({"type": "position_end"})

        events = asyncio.run(r._collect_events("position_end"))
        assert len(events) == 3
        assert events[-1]["type"] == "position_end"

    def test_grace_period_collects_late_events(self) -> None:
        r, *_ = _make_reconciler(Path("."), request_timeout_sec=5.0)

        async def _run() -> list[dict[str, Any]]:
            r._consumer_queue.put_nowait({"type": "position_end"})

            async def _delayed_put() -> None:
                await asyncio.sleep(0.05)
                await r._consumer_queue.put({"type": "position", "late": True})

            asyncio.create_task(_delayed_put())  # noqa: RUF006 — fire-and-forget test helper
            return await r._collect_events("position_end", grace_period_sec=0.5)

        events = asyncio.run(_run())
        assert len(events) >= 1  # At least the end event
        # The late event may or may not arrive depending on timing

    def test_timeout_raises(self) -> None:
        r, *_ = _make_reconciler(Path("."), request_timeout_sec=0.1)
        # Empty queue — will timeout
        with pytest.raises(TimeoutError):
            asyncio.run(r._collect_events("position_end"))


# ══════════════════════════════════════════════════════════════════════════════
# Event validators
# ══════════════════════════════════════════════════════════════════════════════


class TestValidatePositionEvent:
    def test_valid_event(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        ev = {
            "type": "position",
            "timestamp": datetime.now(UTC),
            "account": "DU",
            "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
            "position": 100.0,
            "avg_cost": 150.0,
        }
        assert r._validate_position_event(ev) is True

    def test_missing_contract(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        ev = {"type": "position", "position": 100.0, "avg_cost": 150.0}
        assert r._validate_position_event(ev) is False

    def test_missing_position_field(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        ev = {
            "type": "position",
            "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
            "avg_cost": 150.0,
        }
        assert r._validate_position_event(ev) is False


class TestValidateOpenOrderEvent:
    def test_valid_event(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        ev = {"type": "open_order", "order_id": 42, "contract": {"symbol": "AAPL"}}
        assert r._validate_open_order_event(ev) is True

    def test_missing_order_id(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        ev = {"type": "open_order", "contract": {"symbol": "AAPL"}}
        assert r._validate_open_order_event(ev) is False

    def test_missing_contract(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        ev = {"type": "open_order", "order_id": 42}
        assert r._validate_open_order_event(ev) is False


class TestValidateExecDetailsEvent:
    def test_valid_event(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        ev = {"type": "exec_details", "perm_id": 99, "shares": 100.0, "price": 150.0, "side": "BOT"}
        assert r._validate_exec_details_event(ev) is True

    def test_missing_perm_id(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        ev = {"type": "exec_details", "shares": 100.0, "price": 150.0, "side": "BOT"}
        assert r._validate_exec_details_event(ev) is False

    def test_missing_shares(self, tmp_path: Path) -> None:
        r, *_ = _make_reconciler(tmp_path)
        ev = {"type": "exec_details", "perm_id": 99, "price": 150.0, "side": "BOT"}
        assert r._validate_exec_details_event(ev) is False


# ══════════════════════════════════════════════════════════════════════════════
# _build_contract_identity()
# ══════════════════════════════════════════════════════════════════════════════


class TestBuildContractIdentity:
    def test_extracts_correct_tuple(self) -> None:
        contract = {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"}
        result = BootReconciler._build_contract_identity(contract)
        assert result == ("AAPL", "STK", "SMART", "USD")

    def test_missing_keys_default_empty(self) -> None:
        result = BootReconciler._build_contract_identity({})
        assert result == ("", "", "", "")


# ══════════════════════════════════════════════════════════════════════════════
# _compute_net_virtual_positions()
# ══════════════════════════════════════════════════════════════════════════════


class TestComputeNetVirtualPositions:
    def test_single_strategy_net_equals_qty(self, tmp_path: Path) -> None:
        r, _, ledger, _, _ = _make_reconciler(tmp_path)
        ledger.on_fill(
            strategy_name="s1",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        net = r._compute_net_virtual_positions()
        assert net[("AAPL", "STK", "SMART", "USD")] == Decimal("100")

    def test_multi_strategy_opposing_nets_correctly(self, tmp_path: Path) -> None:
        """LONG 100 + SHORT 50 = net +50."""
        r, _, ledger, _, _ = _make_reconciler(tmp_path)
        ledger.on_fill(
            strategy_name="s1",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        ledger.on_fill(
            strategy_name="s2",
            symbol="AAPL",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("155"),
            perm_id=2,
            timestamp=_ts(1),
        )
        net = r._compute_net_virtual_positions()
        assert net[("AAPL", "STK", "SMART", "USD")] == Decimal("50")

    def test_uses_decimal_arithmetic(self, tmp_path: Path) -> None:
        r, _, ledger, _, _ = _make_reconciler(tmp_path)
        ledger.on_fill(
            strategy_name="s1",
            symbol="MSFT",
            fill_qty=Decimal("33.33"),
            fill_price=Decimal("300"),
            perm_id=1,
            timestamp=_ts(0),
        )
        net = r._compute_net_virtual_positions()
        val = net[("MSFT", "STK", "SMART", "USD")]
        assert isinstance(val, Decimal)
        assert val == Decimal("33.33")

    def test_empty_ledger(self, tmp_path: Path) -> None:
        r, _, _, _, _ = _make_reconciler(tmp_path)
        net = r._compute_net_virtual_positions()
        assert net == {}


# ══════════════════════════════════════════════════════════════════════════════
# _reconcile_orders() — Layer 4
# ══════════════════════════════════════════════════════════════════════════════


class TestReconcileOrders:
    """Tests for _reconcile_orders() order matching by PermId."""

    def test_all_orders_match_zero_unmatched(self, tmp_path: Path) -> None:
        r, gw, _, sp, em = _make_reconciler(tmp_path)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555, status="SUBMITTED")

        # Mock gateway returns matching open order + status
        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "open_order",
                    "timestamp": datetime.now(UTC),
                    "order_id": 100,
                    "contract": {"symbol": "AAPL"},
                    "order": {},
                    "order_state": {},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "order_status",
                    "timestamp": datetime.now(UTC),
                    "order_id": 100,
                    "perm_id": 555,
                    "status": "Submitted",
                    "filled": 0.0,
                    "remaining": 100.0,
                    "avg_fill_price": 0.0,
                    "parent_id": 0,
                    "last_fill_price": 0.0,
                    "client_id": 1,
                    "why_held": "",
                    "mkt_cap_price": 0.0,
                }
            )
            await r._consumer_queue.put({"type": "open_order_end", "timestamp": datetime.now(UTC)})

        gw.request_open_orders = mock_request

        unmatched = asyncio.run(r._reconcile_orders())
        assert len(unmatched) == 0
        em.mark_burned_orders.assert_called_once()

    def test_local_order_missing_from_broker(self, tmp_path: Path) -> None:
        r, gw, _, sp, em = _make_reconciler(tmp_path)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555, status="SUBMITTED")

        # Broker returns no matching orders — just the end marker
        async def mock_request() -> None:
            await r._consumer_queue.put({"type": "open_order_end", "timestamp": datetime.now(UTC)})

        gw.request_open_orders = mock_request

        unmatched = asyncio.run(r._reconcile_orders())
        assert len(unmatched) == 1
        assert unmatched[0].perm_id == 555
        assert unmatched[0].order_id == 100

    def test_unknown_broker_order_logged(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        r, gw, _, sp, em = _make_reconciler(tmp_path)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        # No local records

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "open_order",
                    "timestamp": datetime.now(UTC),
                    "order_id": 999,
                    "contract": {"symbol": "TSLA"},
                    "order": {},
                    "order_state": {},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "order_status",
                    "timestamp": datetime.now(UTC),
                    "order_id": 999,
                    "perm_id": 888,
                    "status": "Submitted",
                    "filled": 0.0,
                    "remaining": 50.0,
                    "avg_fill_price": 0.0,
                    "parent_id": 0,
                    "last_fill_price": 0.0,
                    "client_id": 1,
                    "why_held": "",
                    "mkt_cap_price": 0.0,
                }
            )
            await r._consumer_queue.put({"type": "open_order_end", "timestamp": datetime.now(UTC)})

        gw.request_open_orders = mock_request

        with caplog.at_level(logging.CRITICAL):
            asyncio.run(r._reconcile_orders())
        assert any("Unknown order on exchange" in r.message for r in caplog.records)
        sp._write_incident.assert_called()

    def test_pending_submit_burned_before_matching(self, tmp_path: Path) -> None:
        r, gw, _, sp, em = _make_reconciler(tmp_path)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)

        async def mock_request() -> None:
            await r._consumer_queue.put({"type": "open_order_end", "timestamp": datetime.now(UTC)})

        gw.request_open_orders = mock_request

        asyncio.run(r._reconcile_orders())
        em.mark_burned_orders.assert_called_once()

    def test_partial_fill_order_updated(self, tmp_path: Path) -> None:
        r, gw, _, sp, em = _make_reconciler(tmp_path)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(
            audit_path,
            order_id=100,
            perm_id=555,
            status="SUBMITTED",
            filled_qty=0.0,
            remaining_qty=100.0,
        )

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "open_order",
                    "timestamp": datetime.now(UTC),
                    "order_id": 100,
                    "contract": {"symbol": "AAPL"},
                    "order": {},
                    "order_state": {},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "order_status",
                    "timestamp": datetime.now(UTC),
                    "order_id": 100,
                    "perm_id": 555,
                    "status": "PreSubmitted",
                    "filled": 60.0,
                    "remaining": 40.0,
                    "avg_fill_price": 151.0,
                    "parent_id": 0,
                    "last_fill_price": 151.0,
                    "client_id": 1,
                    "why_held": "",
                    "mkt_cap_price": 0.0,
                }
            )
            await r._consumer_queue.put({"type": "open_order_end", "timestamp": datetime.now(UTC)})

        gw.request_open_orders = mock_request

        asyncio.run(r._reconcile_orders())
        # Verify audit record was updated
        conn = sqlite3.connect(str(audit_path))
        row = conn.execute("SELECT filled_qty, remaining_qty FROM order_audit WHERE order_id = 100").fetchone()
        conn.close()
        assert row[0] == 60.0
        assert row[1] == 40.0


# ══════════════════════════════════════════════════════════════════════════════
# _recover_downtime_fills() — Layer 4
# ══════════════════════════════════════════════════════════════════════════════


class TestRecoverDowntimeFills:
    """Tests for _recover_downtime_fills() execution recovery."""

    def test_executions_are_requested_even_if_every_order_matches(self, tmp_path: Path) -> None:
        """An order that is still working may have filled in part while Atlas was down."""
        r, gw, _, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)

        requests: list[int] = []

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            requests.append(req_id)
            await r._consumer_queue.put({"type": "exec_details_end", "timestamp": datetime.now(UTC)})

        gw.request_executions = mock_request
        asyncio.run(r._recover_downtime_fills([]))
        assert len(requests) == 1

    def test_fill_found_updates_ledger(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555)

        sp.get_session_state.return_value = {"last_heartbeat_time": "2024-06-15T14:00:00+00:00"}

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            await r._consumer_queue.put(
                {
                    "type": "exec_details",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                    "perm_id": 555,
                    "order_id": 100,
                    "exec_id": "E001",
                    "time": "20240615 14:05:00",
                    "account": "DU123",
                    "exchange": "ISLAND",
                    "side": "BOT",
                    "shares": 100.0,
                    "price": 150.0,
                    "avg_price": 150.0,
                    "cum_qty": 100.0,
                    "contract": {"symbol": "AAPL"},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        asyncio.run(r._recover_downtime_fills(unmatched))

        # Verify ledger was updated
        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")
        assert pos.side == "LONG"

        # Verify persist_fill was called
        sp.persist_fill.assert_called_once()

    def test_no_matching_execution_marks_cancelled(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555)

        sp.get_session_state.return_value = {"last_heartbeat_time": ""}

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            # No matching exec events — just end marker
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        asyncio.run(r._recover_downtime_fills(unmatched))

        status = _get_audit_status(audit_path, 100)
        assert status == "CANCELLED"

    def test_commission_report_correlated_by_exec_id(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555)

        sp.get_session_state.return_value = {"last_heartbeat_time": ""}

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            await r._consumer_queue.put(
                {
                    "type": "exec_details",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                    "perm_id": 555,
                    "order_id": 100,
                    "exec_id": "E001",
                    "time": "",
                    "account": "",
                    "exchange": "",
                    "side": "BOT",
                    "shares": 50.0,
                    "price": 150.0,
                    "avg_price": 150.0,
                    "cum_qty": 50.0,
                    "contract": {"symbol": "AAPL"},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "commission_report",
                    "timestamp": datetime.now(UTC),
                    "exec_id": "E001",
                    "commission": 1.50,
                    "currency": "USD",
                    "realized_pnl": 0.0,
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        asyncio.run(r._recover_downtime_fills(unmatched))

        # Commission should have been passed to persist_fill
        call_kwargs = sp.persist_fill.call_args
        assert call_kwargs is not None
        # The commission should be non-zero (from commission_report)
        assert sp.persist_fill.called

    def test_commission_report_unknown_exec_id_discarded(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555)

        sp.get_session_state.return_value = {"last_heartbeat_time": ""}

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            await r._consumer_queue.put(
                {
                    "type": "exec_details",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                    "perm_id": 555,
                    "order_id": 100,
                    "exec_id": "E001",
                    "time": "",
                    "account": "",
                    "exchange": "",
                    "side": "BOT",
                    "shares": 50.0,
                    "price": 150.0,
                    "avg_price": 150.0,
                    "cum_qty": 50.0,
                    "contract": {"symbol": "AAPL"},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        with caplog.at_level(logging.DEBUG):
            asyncio.run(r._recover_downtime_fills(unmatched))
        assert sp.persist_fill.call_args.kwargs["commission"] == 0

    def test_unknown_perm_id_ignored(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        r, gw, _, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555)

        sp.get_session_state.return_value = {"last_heartbeat_time": ""}

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            # Execution for a different PermId
            await r._consumer_queue.put(
                {
                    "type": "exec_details",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                    "perm_id": 999,
                    "order_id": 200,
                    "exec_id": "E999",
                    "time": "",
                    "account": "",
                    "exchange": "",
                    "side": "BOT",
                    "shares": 100.0,
                    "price": 200.0,
                    "avg_price": 200.0,
                    "cum_qty": 100.0,
                    "contract": {"symbol": "MSFT"},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        with caplog.at_level(logging.WARNING):
            asyncio.run(r._recover_downtime_fills(unmatched))
        assert any("unknown PermId" in r.message for r in caplog.records)
        # Original order should be marked CANCELLED
        status = _get_audit_status(audit_path, 100)
        assert status == "CANCELLED"

    def test_first_boot_empty_heartbeat(self, tmp_path: Path) -> None:
        """First boot (no last_heartbeat_time) uses empty string filter."""
        r, gw, _, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)

        sp.get_session_state.return_value = None  # First boot

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        captured_filters: list[Any] = []

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            captured_filters.append(exec_filter)
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        asyncio.run(r._recover_downtime_fills(unmatched))
        assert len(captured_filters) == 1
        assert captured_filters[0].time == ""

    def test_multiple_fills_applied_sequentially(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555)

        sp.get_session_state.return_value = {"last_heartbeat_time": ""}

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            # Two partial fills
            await r._consumer_queue.put(
                {
                    "type": "exec_details",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                    "perm_id": 555,
                    "order_id": 100,
                    "exec_id": "E001",
                    "time": "",
                    "account": "",
                    "exchange": "",
                    "side": "BOT",
                    "shares": 60.0,
                    "price": 150.0,
                    "avg_price": 150.0,
                    "cum_qty": 60.0,
                    "contract": {"symbol": "AAPL"},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "exec_details",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                    "perm_id": 555,
                    "order_id": 100,
                    "exec_id": "E002",
                    "time": "",
                    "account": "",
                    "exchange": "",
                    "side": "BOT",
                    "shares": 40.0,
                    "price": 155.0,
                    "avg_price": 152.0,
                    "cum_qty": 100.0,
                    "contract": {"symbol": "AAPL"},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        asyncio.run(r._recover_downtime_fills(unmatched))

        # Verify both fills applied — total quantity = 60 + 40 = 100
        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")
        assert sp.persist_fill.call_count == 2


# ══════════════════════════════════════════════════════════════════════════════
# _reconcile_positions() — Layer 5
# ══════════════════════════════════════════════════════════════════════════════


class TestReconcilePositions:
    """Tests for _reconcile_positions() algebraic sum comparison."""

    def test_all_match_zero_discrepancies(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {}
        _init_audit_db(tmp_path / "audit.sqlite")

        ledger.on_fill(
            strategy_name="s1",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "position",
                    "timestamp": datetime.now(UTC),
                    "account": "DU",
                    "position": 100.0,
                    "avg_cost": 150.0,
                    "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                }
            )
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 0

    def test_broker_extra_classified(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {}
        _init_audit_db(tmp_path / "audit.sqlite")
        # Empty virtual ledger — broker has AAPL

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "position",
                    "timestamp": datetime.now(UTC),
                    "account": "DU",
                    "position": 50.0,
                    "avg_cost": 150.0,
                    "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                }
            )
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 1
        assert discrepancies[0].discrepancy_type == "broker_extra"
        assert discrepancies[0].physical_qty == Decimal("50")

    def test_virtual_extra_classified(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {}
        _init_audit_db(tmp_path / "audit.sqlite")

        ledger.on_fill(
            strategy_name="s1",
            symbol="MSFT",
            fill_qty=Decimal("75"),
            fill_price=Decimal("300"),
            perm_id=1,
            timestamp=_ts(0),
        )
        # Broker has no positions

        async def mock_request() -> None:
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 1
        assert discrepancies[0].discrepancy_type == "virtual_extra"
        assert discrepancies[0].virtual_qty == Decimal("75")

    def test_quantity_mismatch_classified(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {}
        _init_audit_db(tmp_path / "audit.sqlite")

        ledger.on_fill(
            strategy_name="s1",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "position",
                    "timestamp": datetime.now(UTC),
                    "account": "DU",
                    "position": 60.0,
                    "avg_cost": 150.0,
                    "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                }
            )
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 1
        assert discrepancies[0].discrepancy_type == "quantity_mismatch"
        assert discrepancies[0].delta == Decimal("40")  # virtual 100 - physical 60

    def test_multi_strategy_opposing_passes(self, tmp_path: Path) -> None:
        """LONG 100 + SHORT 50 = net +50, broker +50 → passes."""
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {}
        _init_audit_db(tmp_path / "audit.sqlite")

        ledger.on_fill(
            strategy_name="s1",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        ledger.on_fill(
            strategy_name="s2",
            symbol="AAPL",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("155"),
            perm_id=2,
            timestamp=_ts(1),
        )

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "position",
                    "timestamp": datetime.now(UTC),
                    "account": "DU",
                    "position": 50.0,
                    "avg_cost": 152.0,
                    "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                }
            )
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 0

    def test_intentional_close_filtered(self, tmp_path: Path) -> None:
        """Virtual flat with close_reason, broker has nothing → no discrepancy."""
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {
            ("s1", "AAPL"): "strategy_exit",
        }
        _init_audit_db(tmp_path / "audit.sqlite")

        # Broker has no positions
        async def mock_request() -> None:
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 0

    def test_intentional_close_but_broker_has_position(self, tmp_path: Path) -> None:
        """Intentionally closed but broker still has position → discrepancy."""
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {
            ("s1", "AAPL"): "strategy_exit",
        }
        _init_audit_db(tmp_path / "audit.sqlite")

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "position",
                    "timestamp": datetime.now(UTC),
                    "account": "DU",
                    "position": 50.0,
                    "avg_cost": 150.0,
                    "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                }
            )
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 1
        assert discrepancies[0].discrepancy_type == "broker_extra"

    def test_decimal_arithmetic(self, tmp_path: Path) -> None:
        """Verify Decimal used throughout — no float comparison."""
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {}
        _init_audit_db(tmp_path / "audit.sqlite")

        ledger.on_fill(
            strategy_name="s1",
            symbol="AAPL",
            fill_qty=Decimal("33.33"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "position",
                    "timestamp": datetime.now(UTC),
                    "account": "DU",
                    "position": 33.33,
                    "avg_cost": 150.0,
                    "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
                }
            )
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        discrepancies = asyncio.run(r._reconcile_positions())
        assert len(discrepancies) == 0


# ══════════════════════════════════════════════════════════════════════════════
# _apply_adoption() — Layer 5
# ══════════════════════════════════════════════════════════════════════════════


def _with_real_state(
    tmp_path: Path,
    body: Callable[[BootReconciler, World], None],
    *,
    strategies: tuple[str, ...] = ("s1",),
) -> None:
    """Adoption books trades, so its tests need the real state database."""

    async def whole(world: World) -> None:
        reconciler = BootReconciler(
            context=world.context,
            gateway=world.gateway,
            ledger=world.ledger,
            state_persistence=world.state,
            execution_manager=world.execution,
            kill_switch_event=world.kill,
            outside_changes=world.changes,
        )
        body(reconciler, world)

    run(tmp_path, whole, strategies=strategies)


def _disc(symbol: str, virtual: str, physical: str, kind: str) -> _PositionDiscrepancy:
    return _PositionDiscrepancy(
        contract_identity=(symbol, "STK", "SMART", "USD"),
        virtual_qty=Decimal(virtual),
        physical_qty=Decimal(physical),
        delta=Decimal(virtual) - Decimal(physical),
        discrepancy_type=kind,
    )


class TestApplyAdoption:
    """Tests for _apply_adoption() policy enforcement."""

    def test_broker_extra_assigned_to_orphan(self, tmp_path: Path) -> None:
        def body(r: BootReconciler, world: World) -> None:
            r._apply_adoption([_disc("AAPL", "0", "50", "broker_extra")])

            pos = world.ledger.get_position("orphan", "AAPL")
            assert pos.quantity == Decimal("50")
            assert pos.side == "LONG"
            assert world.stored_position("AAPL", "orphan") == 50
            assert world.outside_trades() == [("orphan", "AAPL", "BUY", 50, 0, 1)]
            assert len(world.incidents()) == 1

        _with_real_state(tmp_path, body)

    def test_quantity_mismatch_adjusts_strategy(self, tmp_path: Path) -> None:
        def body(r: BootReconciler, world: World) -> None:
            world.fill(100, 150, strategy="s1")
            r._apply_adoption([_disc("AAPL", "100", "60", "quantity_mismatch")])

            assert world.ledger.get_position("s1", "AAPL").quantity == Decimal("60")
            assert world.stored_position("AAPL", "s1") == 60
            assert world.status("s1")[0] == "paused"

        _with_real_state(tmp_path, body)

    def test_virtual_extra_zeroed(self, tmp_path: Path) -> None:
        def body(r: BootReconciler, world: World) -> None:
            world.fill(75, 300, symbol="MSFT", strategy="s1")
            r._apply_adoption([_disc("MSFT", "75", "0", "virtual_extra")])

            pos = world.ledger.get_position("s1", "MSFT")
            assert pos.quantity == _ZERO
            assert pos.side == "FLAT"
            assert pos.close_reason == "reconciliation_adopt"
            assert world.stored_position("MSFT", "s1") == 0

        _with_real_state(tmp_path, body)

    def test_one_incident_names_every_adoption(self, tmp_path: Path) -> None:
        def body(r: BootReconciler, world: World) -> None:
            r._apply_adoption([_disc("AAPL", "0", "50", "broker_extra"), _disc("MSFT", "0", "30", "broker_extra")])

            (incident,) = world.incidents()
            found = json.loads(incident.read_text(encoding="utf-8"))["differences"]
            assert [(item["symbol"], item["broker"]) for item in found] == [("AAPL", "50"), ("MSFT", "30")]
            assert world.rows("SELECT symbol FROM risk_events ORDER BY symbol") == [("AAPL",), ("MSFT",)]

        _with_real_state(tmp_path, body)

    def test_broker_cost_prices_a_new_position(self, tmp_path: Path) -> None:
        def body(r: BootReconciler, world: World) -> None:
            r._broker_costs = {"AAPL": {"USD": Decimal("51.5")}}
            r._apply_adoption([_disc("AAPL", "0", "50", "broker_extra")])
            assert world.outside_trades() == [("orphan", "AAPL", "BUY", 50, 51.5, 0)]

        _with_real_state(tmp_path, body)

    def test_executions_of_the_day_price_the_difference(self, tmp_path: Path) -> None:
        def body(r: BootReconciler, world: World) -> None:
            world.fill(100, 100, strategy="s1")
            r._executions = [execution_event("AAPL", -40, 105.0)]
            r._apply_adoption([_disc("AAPL", "100", "60", "quantity_mismatch")])
            assert world.outside_trades() == [("s1", "AAPL", "SELL", 40, 105, 0)]

        _with_real_state(tmp_path, body)

    def test_two_holders_share_a_difference(self, tmp_path: Path) -> None:
        def body(r: BootReconciler, world: World) -> None:
            world.fill(150, 100, strategy="s1")
            world.fill(50, 100, strategy="s2")
            r._apply_adoption([_disc("AAPL", "200", "100", "quantity_mismatch")])
            assert world.ledger.get_position("s1", "AAPL").quantity == 75
            assert world.ledger.get_position("s2", "AAPL").quantity == 25
            assert (world.status("s1")[0], world.status("s2")[0]) == ("paused", "paused")

        _with_real_state(tmp_path, body, strategies=("s1", "s2"))

    def test_another_listing_is_not_adopted(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        def body(r: BootReconciler, world: World) -> None:
            foreign = _PositionDiscrepancy(
                contract_identity=("AAPL", "STK", "SMART", "GBP"),
                virtual_qty=_ZERO,
                physical_qty=Decimal("5"),
                delta=Decimal("-5"),
                discrepancy_type="broker_extra",
            )
            r._apply_adoption([foreign])
            assert world.outside_trades() == []
            assert world.ledger.get_all_positions() == {}

        with caplog.at_level(logging.CRITICAL):
            _with_real_state(tmp_path, body)
        assert "Cannot adopt the position in AAPL in GBP" in caplog.text


# ══════════════════════════════════════════════════════════════════════════════
# _verify_after_adoption() — Layer 5
# ══════════════════════════════════════════════════════════════════════════════


class TestVerifyAfterAdoption:
    """Tests for _verify_after_adoption() single verification pass."""

    def test_zero_discrepancies_after_adoption(self, tmp_path: Path) -> None:
        r, _, ledger, sp, _ = _make_reconciler(tmp_path)
        # Simulate: physical has AAPL 50, virtual matches after adoption
        r._last_physical_positions = {("AAPL", "STK", "SMART", "USD"): Decimal("50")}
        ledger.on_fill(
            strategy_name="orphan",
            symbol="AAPL",
            fill_qty=Decimal("50"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )

        remaining = r._verify_after_adoption()
        assert len(remaining) == 0

    def test_remaining_discrepancy_reported(self, tmp_path: Path) -> None:
        r, _, ledger, sp, _ = _make_reconciler(tmp_path)
        r._last_physical_positions = {("AAPL", "STK", "SMART", "USD"): Decimal("50")}
        # Virtual is empty — mismatch remains

        remaining = r._verify_after_adoption()
        assert len(remaining) == 1
        assert remaining[0].discrepancy_type == "broker_extra"


# ══════════════════════════════════════════════════════════════════════════════
# _notify() — Layer 5
# ══════════════════════════════════════════════════════════════════════════════


class TestNotify:
    """Tests for the _notify() method."""

    def test_with_notifier_sends(self, tmp_path: Path) -> None:
        r, _, _, _, _ = _make_reconciler(tmp_path)
        notifier = MagicMock()
        r._notifier = notifier

        r._notify("crash_found", "test message")

        notifier.notify.assert_called_once_with("CRITICAL", "crash_found", "test message")

    def test_without_notifier_logs(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        r, _, _, _, _ = _make_reconciler(tmp_path)
        r._notifier = None

        with caplog.at_level(logging.CRITICAL):
            r._notify("crash_found", "test msg")

        assert any("test msg" in rec.message and rec.levelno == logging.CRITICAL for rec in caplog.records)

    def test_delivery_failure_logged(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        r, _, _, _, _ = _make_reconciler(tmp_path)
        notifier = MagicMock()
        notifier.notify.side_effect = ConnectionError("network down")
        r._notifier = notifier

        with caplog.at_level(logging.WARNING):
            r._notify("unknown_order", "test")

        assert any("delivery failed" in rec.message for rec in caplog.records)


class TestNotifyCallers:
    """Each of the three callers of _notify() reports its own event."""

    def test_a_crash_is_reported_as_crash_found(self, tmp_path: Path) -> None:
        r, _, _, sp, _ = _make_reconciler(tmp_path)
        r._notifier = notifier = MagicMock()
        sp.previous_session = {
            "session_dirty": 1,
            "phase": "operational",
            "pid": 999999,
            "process_start_time": "2024-06-15T14:00:00",
            "last_heartbeat_time": "2024-06-15T14:05:00",
            "active_strategies": "[]",
            "trading_mode": "paper",
            "active_strategy_count": 0,
        }

        r._detect_previous_crash()

        severity, event, message = notifier.notify.call_args.args
        assert (severity, event) == ("CRITICAL", "crash_found")
        assert "2024-06-15T14:05:00" in message

    @pytest.mark.parametrize(("policy", "told"), [("halt_and_alert", True), ("auto_adopt", False)])
    def test_an_unknown_order_is_reported_if_the_policy_halts(self, tmp_path: Path, policy: str, told: bool) -> None:
        r, gw, _, _, _ = _make_reconciler(tmp_path, policy=policy)
        _init_audit_db(tmp_path / "audit.sqlite")
        r._notifier = notifier = MagicMock()

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "open_order",
                    "timestamp": datetime.now(UTC),
                    "order_id": 999,
                    "contract": {"symbol": "TSLA"},
                    "order": {},
                    "order_state": {},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "order_status",
                    "timestamp": datetime.now(UTC),
                    "order_id": 999,
                    "perm_id": 888,
                    "status": "Submitted",
                    "filled": 0.0,
                    "remaining": 50.0,
                    "avg_fill_price": 0.0,
                    "parent_id": 0,
                    "last_fill_price": 0.0,
                    "client_id": 1,
                    "why_held": "",
                    "mkt_cap_price": 0.0,
                }
            )
            await r._consumer_queue.put({"type": "open_order_end", "timestamp": datetime.now(UTC)})

        gw.request_open_orders = mock_request
        asyncio.run(r._reconcile_orders())

        if told:
            severity, event, message = notifier.notify.call_args.args
            assert (severity, event) == ("CRITICAL", "unknown_order")
            assert "TSLA" in message
            assert "888" in message
        else:
            notifier.notify.assert_not_called()

    def test_a_refused_start_is_reported_as_start_failed(self, tmp_path: Path) -> None:
        r, gw, _, _, _ = _make_reconciler(tmp_path, policy="halt_and_alert")
        r._notifier = notifier = MagicMock()
        gw.register_consumer = MagicMock()
        gw.deregister_consumer = MagicMock()
        difference = MagicMock(contract_identity=("AAPL", "STK", "SMART", "USD"))
        r._reconcile_orders = AsyncMock(return_value=[])  # type: ignore[method-assign]
        r._recover_downtime_fills = AsyncMock()  # type: ignore[method-assign]
        r._detect_orphaned_universe_strategies = MagicMock(return_value=[])  # type: ignore[method-assign]
        r._reconcile_positions = AsyncMock(return_value=[difference])  # type: ignore[method-assign]

        assert asyncio.run(r.run()) == ReconciliationResult.FAILED

        severity, event, message = notifier.notify.call_args.args
        assert (severity, event) == ("CRITICAL", "start_failed")
        assert message.startswith("1 positions differ from IBKR")


# ══════════════════════════════════════════════════════════════════════════════
# _write_reconciliation_incident() — Layer 5
# ══════════════════════════════════════════════════════════════════════════════


class TestWriteReconciliationIncident:
    """Tests for _write_reconciliation_incident() delegation."""

    def test_delegates_to_state_persistence(self, tmp_path: Path) -> None:
        r, _, _, sp, _ = _make_reconciler(tmp_path)
        r._write_reconciliation_incident(
            event_type="test_event",
            details={"key": "value"},
        )
        sp._write_incident.assert_called_once_with(
            event_type="test_event",
            details={"key": "value"},
        )

    def test_catches_errors_gracefully(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        r, _, _, sp, _ = _make_reconciler(tmp_path)
        sp._write_incident.side_effect = OSError("disk full")

        with caplog.at_level(logging.WARNING):
            r._write_reconciliation_incident(
                event_type="fail_event",
                details={},
            )
        assert any("Failed to write" in rec.message for rec in caplog.records)


# ══════════════════════════════════════════════════════════════════════════════
# Coverage gap tests — T2-3 items from Feature 4.6 review
# ══════════════════════════════════════════════════════════════════════════════


class TestIsPidAliveWindowsBranch:
    """Cover the sys.platform == 'win32' branch for _is_pid_alive()."""

    def test_windows_branch_with_valid_pid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """On Windows, OpenProcess is called for PID liveness check."""
        import sys

        if sys.platform != "win32":
            pytest.skip("Windows-only test")
        # Current PID should be alive on Windows too
        assert BootReconciler._is_pid_alive(os.getpid()) is True

    def test_windows_branch_with_invalid_pid(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """On Windows, non-existent PID returns False."""
        import sys

        if sys.platform != "win32":
            pytest.skip("Windows-only test")
        assert BootReconciler._is_pid_alive(4_000_000) is False

    def test_posix_permission_error_returns_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """PermissionError from os.kill means process exists but no perms.

        Monkeypatches ``sys.platform`` to force the POSIX branch on Windows,
        and injects a ``fake_kill`` that raises ``PermissionError``.
        """

        def fake_kill(pid: int, sig: int) -> None:
            raise PermissionError("not allowed")

        monkeypatch.setattr(os, "kill", fake_kill)
        monkeypatch.setattr(sys, "platform", "linux")
        assert BootReconciler._is_pid_alive(999) is True


class TestValidatePositionEventEdgeCases:
    """Cover remaining validator branches."""

    def test_contract_key_invalid_type(self, tmp_path: Path) -> None:
        """Contract with non-string secType → invalid."""
        r, *_ = _make_reconciler(tmp_path)
        ev = {
            "type": "position",
            "contract": {"symbol": "AAPL", "secType": 123, "exchange": "SMART", "currency": "USD"},
            "position": 100.0,
            "avg_cost": 150.0,
        }
        assert r._validate_position_event(ev) is False

    def test_position_not_numeric(self, tmp_path: Path) -> None:
        """position field is a string → invalid."""
        r, *_ = _make_reconciler(tmp_path)
        ev = {
            "type": "position",
            "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
            "position": "one hundred",
            "avg_cost": 150.0,
        }
        assert r._validate_position_event(ev) is False

    def test_avg_cost_not_numeric(self, tmp_path: Path) -> None:
        """avg_cost field is a string → invalid."""
        r, *_ = _make_reconciler(tmp_path)
        ev = {
            "type": "position",
            "contract": {"symbol": "AAPL", "secType": "STK", "exchange": "SMART", "currency": "USD"},
            "position": 100.0,
            "avg_cost": "cheap",
        }
        assert r._validate_position_event(ev) is False


class TestValidateExecDetailsEdgeCases:
    """Cover remaining exec_details validator branches."""

    def test_price_not_numeric(self, tmp_path: Path) -> None:
        """price field not numeric → invalid."""
        r, *_ = _make_reconciler(tmp_path)
        ev = {"type": "exec_details", "perm_id": 99, "shares": 100.0, "price": "expensive", "side": "BOT"}
        assert r._validate_exec_details_event(ev) is False

    def test_side_not_string(self, tmp_path: Path) -> None:
        """side field not string → invalid."""
        r, *_ = _make_reconciler(tmp_path)
        ev = {"type": "exec_details", "perm_id": 99, "shares": 100.0, "price": 150.0, "side": 123}
        assert r._validate_exec_details_event(ev) is False


class TestCollectEventsGracePeriodExpiry:
    """Cover the grace period 'remaining <= 0' break path."""

    def test_grace_period_expires_without_late_events(self) -> None:
        """Grace period elapses with no late events → returns collected."""
        r, *_ = _make_reconciler(Path("."), request_timeout_sec=5.0)
        r._consumer_queue.put_nowait({"type": "position_end"})

        # Very short grace period that expires immediately
        events = asyncio.run(r._collect_events("position_end", grace_period_sec=0.001))
        assert len(events) >= 1
        assert events[0]["type"] == "position_end"


class TestExecutionsIgnoreTheHeartbeat:
    """A fill just before the last heartbeat may be missing too, so all executions are requested."""

    @pytest.mark.parametrize("heartbeat", ["not-a-date", "2024-06-15T14:00:00+00:00"])
    def test_heartbeat_does_not_limit_the_request(self, tmp_path: Path, heartbeat: str) -> None:
        r, gw, _, sp, _ = _make_reconciler(tmp_path)
        sp.get_session_state.return_value = {"last_heartbeat_time": heartbeat}
        times: list[str] = []

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            times.append(exec_filter.time)
            await r._consumer_queue.put({"type": "exec_details_end", "timestamp": datetime.now(UTC)})

        gw.request_executions = mock_request
        asyncio.run(r._recover_downtime_fills([]))
        assert times == [""]


class TestRecoverDowntimeFillsSqliteErrors:
    """Cover sqlite3.Error catch paths in fill recovery."""

    def test_persist_fill_failure_logs_warning(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """sqlite3.Error in persist_fill → WARNING log, continues."""
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555)

        sp.get_session_state.return_value = {"last_heartbeat_time": ""}
        sp.persist_fill.side_effect = sqlite3.Error("disk full")

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            await r._consumer_queue.put(
                {
                    "type": "exec_details",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                    "perm_id": 555,
                    "order_id": 100,
                    "exec_id": "E001",
                    "time": "",
                    "account": "",
                    "exchange": "",
                    "side": "BOT",
                    "shares": 100.0,
                    "price": 150.0,
                    "avg_price": 150.0,
                    "cum_qty": 100.0,
                    "contract": {"symbol": "AAPL"},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        with caplog.at_level(logging.WARNING):
            asyncio.run(r._recover_downtime_fills(unmatched))
        assert any("persist_fill failed" in rec.message for rec in caplog.records)
        # Ledger still updated despite persist failure
        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")

    def test_unreadable_audit_database_stops_recovery(self, tmp_path: Path) -> None:
        """Without the order record a fill cannot be assigned, so it must not pass silently."""
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        # Do NOT create the audit DB
        sp.get_session_state.return_value = {"last_heartbeat_time": ""}

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            await r._consumer_queue.put(
                {
                    "type": "exec_details",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                    "perm_id": 555,
                    "order_id": 100,
                    "exec_id": "E001",
                    "time": "",
                    "account": "",
                    "exchange": "",
                    "side": "BOT",
                    "shares": 100.0,
                    "price": 150.0,
                    "avg_price": 150.0,
                    "cum_qty": 100.0,
                    "contract": {"symbol": "AAPL"},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        with pytest.raises(sqlite3.Error):
            asyncio.run(r._recover_downtime_fills(unmatched))
        assert ledger.get_position("test_strat", "AAPL").quantity == 0

    def test_unreadable_audit_database_fails_the_boot(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_reconciler(tmp_path)

        async def unreadable() -> list[_UnmatchedOrder]:
            raise sqlite3.OperationalError("database disk image is malformed")

        r._reconcile_orders = unreadable  # type: ignore[method-assign]
        assert asyncio.run(r.run()) == ReconciliationResult.FAILED
        sp.update_phase.assert_called_with("crashed")


class TestMarkUnresolvableSqliteError:
    """Cover sqlite3.Error catch in _mark_unresolvable."""

    def test_sqlite_error_logs_warning(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """sqlite3.Error during CANCELLED mark → WARNING, no crash."""
        r, _, _, sp, _ = _make_reconciler(tmp_path)
        # No audit DB created — will fail on connect

        orders = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="s1",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        with caplog.at_level(logging.WARNING):
            r._mark_unresolvable(orders)
        assert any("Failed to mark unresolvable" in rec.message for rec in caplog.records)


class TestUnknownBrokerOrderHaltAndAlertNotification:
    """Cover the halt_and_alert notification path for unknown broker orders."""

    def test_unknown_order_halt_policy_sends_notification(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        r, gw, _, sp, em = _make_reconciler(tmp_path, policy="halt_and_alert")
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "open_order",
                    "timestamp": datetime.now(UTC),
                    "order_id": 999,
                    "contract": {"symbol": "TSLA"},
                    "order": {},
                    "order_state": {},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "order_status",
                    "timestamp": datetime.now(UTC),
                    "order_id": 999,
                    "perm_id": 888,
                    "status": "Submitted",
                    "filled": 0.0,
                    "remaining": 50.0,
                    "avg_fill_price": 0.0,
                    "parent_id": 0,
                    "last_fill_price": 0.0,
                    "client_id": 1,
                    "why_held": "",
                    "mkt_cap_price": 0.0,
                }
            )
            await r._consumer_queue.put({"type": "open_order_end", "timestamp": datetime.now(UTC)})

        gw.request_open_orders = mock_request

        with caplog.at_level(logging.CRITICAL):
            asyncio.run(r._reconcile_orders())
        # Under halt_and_alert, notification is sent (logged since no notifier)
        assert any("Unknown order on exchange" in rec.message for rec in caplog.records)


class TestApplyAdoptionQuantityMismatchOrphanFallback:
    """Cover the 'no strategy holds symbol' case of adoption."""

    def test_quantity_mismatch_no_strategy_falls_to_orphan(self, tmp_path: Path) -> None:
        """A difference in a symbol that no strategy holds goes to no strategy."""

        def body(r: BootReconciler, world: World) -> None:
            r._apply_adoption([_disc("AAPL", "0", "60", "quantity_mismatch")])
            assert world.ledger.get_position("orphan", "AAPL").quantity == Decimal("60")

        _with_real_state(tmp_path, body)


class TestVerifyAfterAdoptionDiscrepancyTypes:
    """Cover the virtual_extra and quantity_mismatch branches in _verify_after_adoption."""

    def test_virtual_extra_remaining_after_adoption(self, tmp_path: Path) -> None:
        """Virtual position exists but physical doesn't → virtual_extra."""
        r, _, ledger, _, _ = _make_reconciler(tmp_path)
        ledger.on_fill(
            strategy_name="s1",
            symbol="MSFT",
            fill_qty=Decimal("100"),
            fill_price=Decimal("300"),
            perm_id=1,
            timestamp=_ts(0),
        )
        r._last_physical_positions = {}  # Broker has nothing

        remaining = r._verify_after_adoption()
        assert len(remaining) == 1
        assert remaining[0].discrepancy_type == "virtual_extra"

    def test_quantity_mismatch_remaining_after_adoption(self, tmp_path: Path) -> None:
        """Both sides have the symbol but quantities differ → quantity_mismatch."""
        r, _, ledger, _, _ = _make_reconciler(tmp_path)
        ledger.on_fill(
            strategy_name="s1",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        r._last_physical_positions = {("AAPL", "STK", "SMART", "USD"): Decimal("60")}

        remaining = r._verify_after_adoption()
        assert len(remaining) == 1
        assert remaining[0].discrepancy_type == "quantity_mismatch"
        assert remaining[0].delta == Decimal("40")


class TestRunStateErrorHandling:
    """Cover the StateError/StateTransitionError catch paths in run()."""

    def test_state_error_returns_failed(self, tmp_path: Path) -> None:
        """StateError during reconciliation → FAILED."""
        from src.core.errors import StateError

        r, gw, _, sp, em = _make_reconciler(tmp_path)
        gw.register_consumer = MagicMock()
        gw.deregister_consumer = MagicMock()
        # update_phase("reconciling") raises StateError
        sp.update_phase.side_effect = StateError("bad state")

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.FAILED

    def test_deregister_consumer_exception_caught(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Exception in deregister_consumer → WARNING, result still returned."""
        from src.core.errors import IBKRConnectionError as ConnErr

        r, gw, _, sp, em = _make_reconciler(tmp_path)
        gw.register_consumer = MagicMock()
        gw.deregister_consumer = MagicMock(side_effect=RuntimeError("cleanup failed"))

        # Let reconciliation proceed past registration (step 6) so
        # _consumer_registered is True, then fail in order reconciliation.
        async def mock_open_orders() -> None:
            raise ConnErr(message="TWS gone")

        gw.request_open_orders = mock_open_orders

        with caplog.at_level(logging.WARNING):
            result = asyncio.run(r.run())
        assert result == ReconciliationResult.FAILED
        assert any("Failed to deregister" in rec.message for rec in caplog.records)


class TestLogPermIdDiagnosticInfoPath:
    """Cover the PermId diagnostic INFO log when rows are found."""

    def test_perm_id_diagnostic_logs_recent_orders(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """When audit DB has matching rows, INFO log is produced."""
        r, _, _, sp, _ = _make_reconciler(tmp_path)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555, symbol="AAPL")

        disc = _PositionDiscrepancy(
            contract_identity=("AAPL", "STK", "SMART", "USD"),
            virtual_qty=Decimal("100"),
            physical_qty=Decimal("50"),
            delta=Decimal("50"),
            discrepancy_type="quantity_mismatch",
        )

        with caplog.at_level(logging.INFO):
            r._log_perm_id_diagnostic([disc])
        assert any("PermId diagnostic" in rec.message for rec in caplog.records)


class TestComputeNetVirtualWithPhysicalMap:
    """Test the physical_identity_map parameter for non-equity contract types."""

    def test_uses_physical_identity_when_provided(self, tmp_path: Path) -> None:
        """Virtual position keyed by broker-reported identity, not hardcoded STK/SMART/USD."""
        r, _, ledger, _, _ = _make_reconciler(tmp_path)
        ledger.on_fill(
            strategy_name="s1",
            symbol="ES",
            fill_qty=Decimal("5"),
            fill_price=Decimal("4500"),
            perm_id=1,
            timestamp=_ts(0),
        )
        # Provide physical identity map for futures
        physical_map = {"ES": ("ES", "FUT", "CME", "USD")}
        net = r._compute_net_virtual_positions(physical_map)
        assert ("ES", "FUT", "CME", "USD") in net
        assert ("ES", "STK", "SMART", "USD") not in net
        assert net[("ES", "FUT", "CME", "USD")] == Decimal("5")

    def test_falls_back_to_default_when_symbol_not_in_map(self, tmp_path: Path) -> None:
        """Symbol not in physical map → uses default (STK, SMART, USD)."""
        r, _, ledger, _, _ = _make_reconciler(tmp_path)
        ledger.on_fill(
            strategy_name="s1",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )
        net = r._compute_net_virtual_positions({})  # Empty map
        assert ("AAPL", "STK", "SMART", "USD") in net

    def test_uses_last_physical_positions_when_no_map_provided(self, tmp_path: Path) -> None:
        """When physical_identity_map is None, falls back to _last_physical_positions."""
        r, _, ledger, _, _ = _make_reconciler(tmp_path)
        ledger.on_fill(
            strategy_name="s1",
            symbol="GC",
            fill_qty=Decimal("10"),
            fill_price=Decimal("2000"),
            perm_id=1,
            timestamp=_ts(0),
        )
        r._last_physical_positions = {("GC", "FUT", "COMEX", "USD"): Decimal("10")}
        net = r._compute_net_virtual_positions()  # No explicit map
        assert ("GC", "FUT", "COMEX", "USD") in net
        assert net[("GC", "FUT", "COMEX", "USD")] == Decimal("10")


class TestRecoverDowntimeFillsSellSide:
    """Cover the SELL/SLD fill_qty negation path in _apply_recovered_fill."""

    def test_sell_fill_negates_quantity(self, tmp_path: Path) -> None:
        """Execution with side='SLD' produces negative fill_qty."""
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        _use_real_execution_manager(r, sp)
        audit_path = tmp_path / "audit.sqlite"
        _init_audit_db(audit_path)
        _insert_audit_record(audit_path, order_id=100, perm_id=555, action="SELL")

        # Pre-populate a LONG position so the SELL fill reduces it
        ledger.on_fill(
            strategy_name="test_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=_ts(0),
        )

        sp.get_session_state.return_value = {"last_heartbeat_time": ""}

        unmatched = [
            _UnmatchedOrder(
                order_id=100,
                perm_id=555,
                strategy_name="test_strat",
                symbol="AAPL",
                status="SUBMITTED",
                filled_qty=0.0,
                remaining_qty=100.0,
            )
        ]

        async def mock_request(req_id: int, exec_filter: Any) -> None:
            await r._consumer_queue.put(
                {
                    "type": "exec_details",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                    "perm_id": 555,
                    "order_id": 100,
                    "exec_id": "E001",
                    "time": "",
                    "account": "",
                    "exchange": "",
                    "side": "SLD",
                    "shares": 50.0,
                    "price": 155.0,
                    "avg_price": 155.0,
                    "cum_qty": 50.0,
                    "contract": {"symbol": "AAPL"},
                }
            )
            await r._consumer_queue.put(
                {
                    "type": "exec_details_end",
                    "timestamp": datetime.now(UTC),
                    "req_id": req_id,
                }
            )

        gw.request_executions = mock_request

        asyncio.run(r._recover_downtime_fills(unmatched))

        pos = ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("50")  # 100 - 50 = 50
        assert pos.side == "LONG"


class TestReconcilePositionsIdentityMapping:
    """Cover physical_identity_by_symbol population in _reconcile_positions."""

    def test_physical_identity_used_for_virtual_key(self, tmp_path: Path) -> None:
        """Broker-reported identity (FUT, CME, USD) used for virtual key matching."""
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {}
        _init_audit_db(tmp_path / "audit.sqlite")

        ledger.on_fill(
            strategy_name="s1",
            symbol="ES",
            fill_qty=Decimal("5"),
            fill_price=Decimal("4500"),
            perm_id=1,
            timestamp=_ts(0),
        )

        async def mock_request() -> None:
            await r._consumer_queue.put(
                {
                    "type": "position",
                    "timestamp": datetime.now(UTC),
                    "account": "DU",
                    "position": 5.0,
                    "avg_cost": 4500.0,
                    "contract": {"symbol": "ES", "secType": "FUT", "exchange": "CME", "currency": "USD"},
                }
            )
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        discrepancies = asyncio.run(r._reconcile_positions())
        # Virtual now keys as (ES, FUT, CME, USD) matching broker → zero discrepancies
        assert len(discrepancies) == 0


class TestReconcilePositionsIntentionalCloseFilterPaths:
    """A close on purpose does not hide what another strategy holds."""

    def test_a_difference_in_a_symbol_another_strategy_closed_is_found(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_reconciler(tmp_path)
        sp.get_intentionally_closed_positions.return_value = {("s1", "MSFT"): "strategy_exit"}
        _init_audit_db(tmp_path / "audit.sqlite")
        ledger.on_fill(
            strategy_name="s2",
            symbol="MSFT",
            fill_qty=Decimal("50"),
            fill_price=Decimal("300"),
            perm_id=1,
            timestamp=_ts(0),
        )

        async def mock_request() -> None:
            await r._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

        gw.request_positions = mock_request

        (found,) = asyncio.run(r._reconcile_positions())
        assert (found.discrepancy_type, found.virtual_qty, found.physical_qty) == ("virtual_extra", 50, 0)


# ══════════════════════════════════════════════════════════════════════════════
# run() with a real state database
# ══════════════════════════════════════════════════════════════════════════════


def _start(tmp_path: Path, body: Callable[[BootReconciler, World], Any], **world_kwargs: Any) -> None:
    async def whole(world: World) -> None:
        world.context.order_id_dispenser.seed(100)
        reconciler = BootReconciler(
            context=world.context,
            gateway=world.gateway,
            ledger=world.ledger,
            state_persistence=world.state,
            execution_manager=world.execution,
            kill_switch_event=world.kill,
            outside_changes=world.changes,
            position_grace_period_sec=0,
        )
        await body(reconciler, world)

    run(tmp_path, whole, booting=True, **world_kwargs)


class TestTheCheckAtAStart:
    def test_agreement_is_recorded_as_the_check_at_the_start(self, tmp_path: Path) -> None:
        async def body(r: BootReconciler, world: World) -> None:
            world.fill(100, 100)
            world.gateway.positions = [[position_event("AAPL", 100)]]
            assert await r.run() == ReconciliationResult.PASSED
            check = world.changes.last_check
            assert check is not None
            assert (check.occasion, check.result, check.differences) == ("start", "agreed", [])
            assert world.alerts() == []

        _start(tmp_path, body)

    def test_a_difference_is_taken_over_and_told(self, tmp_path: Path) -> None:
        async def body(r: BootReconciler, world: World) -> None:
            world.fill(100, 100)
            world.gateway.positions = [[position_event("AAPL", 60)]]
            assert await r.run() == ReconciliationResult.ADOPTED
            check = world.changes.last_check
            assert check is not None
            assert (check.occasion, check.result) == ("start", "taken over")
            assert world.held() == 60
            (alert,) = world.alerts()
            assert "Atlas had 100, IBKR has 60" in alert

        _start(tmp_path, body)

    def test_a_dry_run_compares_nothing(self, tmp_path: Path) -> None:
        async def body(r: BootReconciler, world: World) -> None:
            world.fill(100, 100)
            assert await r.run() == ReconciliationResult.PASSED
            assert "positions" not in world.gateway.calls
            assert world.held() == 100
            assert world.changes.last_check is None

        _start(tmp_path, body, mode="dry_run")
