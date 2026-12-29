# Feature: boot-reconciliation
# Task 13.2: Integration tests for full reconciliation flow with mocked gateway
"""Integration tests for BootReconciler.run() orchestration.

Tests use a MockGateway that injects events into the reconciler's
consumer queue, real VirtualLedger, and mocked StatePersistence.
No live TWS connection required.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime in tmp_path fixtures
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger
from src.execution.state.reconciliation import (
    BootReconciler,
    ReconciliationResult,
)
from src.gateway.order_ids import OrderIdDispenser


# ── Shared helpers ────────────────────────────────────────────────────────────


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
        "    created_at TEXT NOT NULL,"
        "    submitted_at TEXT,"
        "    last_updated_at TEXT NOT NULL,"
        "    UNIQUE(order_id)"
        ")"
    )
    conn.commit()
    conn.close()


def _make_integration_reconciler(
    tmp_path: Path,
    *,
    policy: str = "auto_adopt",
    kill_switch_set: bool = False,
    session_state: dict[str, Any] | None = None,
    seed_dispenser: bool = True,
    request_timeout_sec: float = 5.0,
) -> tuple[BootReconciler, MagicMock, VirtualLedger, MagicMock, MagicMock]:
    """Build a BootReconciler for integration tests with injectable gateway.

    Returns (reconciler, mock_gateway, ledger, mock_state_persistence, mock_em).
    """
    config = SystemConfig(risk={"reconciliation_policy": policy})
    mock_q: Any = MagicMock()
    mock_q.sync_q = MagicMock()
    mock_q.async_q = MagicMock()

    audit_path = tmp_path / "audit.sqlite"
    _init_audit_db(audit_path)

    dispenser = OrderIdDispenser(db_path=tmp_path / "oid.sqlite", start_id=1)
    if seed_dispenser:
        dispenser.seed(100)

    context = LiveContext(
        config=config,
        janus_queue=mock_q,
        request_id_dispenser=RequestIdDispenser(start_id=5000),
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=audit_path,
        order_id_dispenser=dispenser,
    )

    mock_gw = MagicMock()
    ledger = VirtualLedger()
    mock_sp = MagicMock()
    mock_sp._write_incident = MagicMock()
    mock_sp.get_session_state = MagicMock(return_value=session_state)
    mock_sp.update_phase = MagicMock()
    mock_sp.persist_position = MagicMock()
    mock_sp.persist_fill = MagicMock()
    mock_sp.get_intentionally_closed_positions = MagicMock(return_value={})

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

    async def no_executions(**_request: Any) -> None:
        await reconciler._consumer_queue.put({"type": "exec_details_end", "timestamp": datetime.now(UTC)})

    mock_gw.request_executions = no_executions
    return reconciler, mock_gw, ledger, mock_sp, mock_em


def _wire_empty_broker(
    reconciler: BootReconciler,
    mock_gw: MagicMock,
) -> None:
    """Configure mock gateway to return empty broker state (no orders, no positions)."""

    async def mock_open_orders() -> None:
        await reconciler._consumer_queue.put({"type": "open_order_end", "timestamp": datetime.now(UTC)})

    async def mock_positions() -> None:
        await reconciler._consumer_queue.put({"type": "position_end", "timestamp": datetime.now(UTC)})

    mock_gw.request_open_orders = mock_open_orders
    mock_gw.request_positions = mock_positions
    mock_gw.register_consumer = MagicMock()
    mock_gw.deregister_consumer = MagicMock()


# ══════════════════════════════════════════════════════════════════════════════
# EC-1: First-ever boot
# ══════════════════════════════════════════════════════════════════════════════


class TestFirstEverBoot:
    def test_no_session_no_positions_passes(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(
            tmp_path,
            session_state=None,
        )
        _wire_empty_broker(r, gw)

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.PASSED
        sp.update_phase.assert_any_call("reconciling")
        sp.update_phase.assert_any_call("operational")


# ══════════════════════════════════════════════════════════════════════════════
# EC-2: Clean restart
# ══════════════════════════════════════════════════════════════════════════════


class TestCleanRestart:
    def test_clean_shutdown_no_crash_detected(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(
            tmp_path,
            session_state={
                "session_dirty": 0,
                "phase": "stopped",
                "pid": None,
                "process_start_time": "",
                "last_heartbeat_time": "",
                "active_strategies": "[]",
                "trading_mode": "paper",
                "active_strategy_count": 0,
            },
        )
        _wire_empty_broker(r, gw)

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.PASSED
        sp._write_incident.assert_not_called()


# ══════════════════════════════════════════════════════════════════════════════
# EC-5: Multi-strategy opposing positions
# ══════════════════════════════════════════════════════════════════════════════


class TestMultiStrategyOpposing:
    def test_long_100_short_50_broker_50_passes(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_integration_reconciler(tmp_path)
        _wire_empty_broker(r, gw)

        ledger.on_fill(
            strategy_name="s1",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )
        ledger.on_fill(
            strategy_name="s2",
            symbol="AAPL",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("155"),
            perm_id=2,
            timestamp=datetime.now(UTC),
        )

        async def mock_positions() -> None:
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

        gw.request_positions = mock_positions

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.PASSED


# ══════════════════════════════════════════════════════════════════════════════
# EC-6: Kill switch during reconciliation
# ══════════════════════════════════════════════════════════════════════════════


class TestKillSwitchDuringReconciliation:
    def test_kill_switch_aborts_with_system_exit(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(
            tmp_path,
            kill_switch_set=True,
        )
        gw.register_consumer = MagicMock()
        gw.deregister_consumer = MagicMock()

        with pytest.raises(SystemExit):
            asyncio.run(r.run())


# ══════════════════════════════════════════════════════════════════════════════
# EC-7: TWS disconnect during reconciliation
# ══════════════════════════════════════════════════════════════════════════════


class TestTWSDisconnect:
    def test_connection_error_returns_failed(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(tmp_path)
        gw.register_consumer = MagicMock()
        gw.deregister_consumer = MagicMock()

        async def mock_open_orders() -> None:
            raise IBKRConnectionError(message="TWS disconnected")

        gw.request_open_orders = mock_open_orders

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.FAILED
        gw.deregister_consumer.assert_called_once()


# ══════════════════════════════════════════════════════════════════════════════
# EC-9: Orphan broker position (auto_adopt)
# ══════════════════════════════════════════════════════════════════════════════


class TestOrphanBrokerPosition:
    def test_auto_adopt_assigns_to_orphan(self, tmp_path: Path) -> None:
        r, gw, ledger, sp, _ = _make_integration_reconciler(tmp_path)
        _wire_empty_broker(r, gw)

        # Broker has AAPL 50, virtual ledger is empty
        async def mock_positions() -> None:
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

        gw.request_positions = mock_positions

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.ADOPTED

        # Verify orphan position was created
        pos = ledger.get_position("orphan", "AAPL")
        assert pos.quantity == Decimal("50")


# ══════════════════════════════════════════════════════════════════════════════
# EC-10: Intentional close
# ══════════════════════════════════════════════════════════════════════════════


class TestIntentionalClose:
    def test_flat_with_close_reason_no_discrepancy(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(tmp_path)
        _wire_empty_broker(r, gw)

        sp.get_intentionally_closed_positions.return_value = {
            ("s1", "AAPL"): "strategy_exit",
        }

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.PASSED


# ══════════════════════════════════════════════════════════════════════════════
# halt_and_alert policy
# ══════════════════════════════════════════════════════════════════════════════


class TestHaltAndAlertPolicy:
    def test_discrepancy_returns_failed(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(
            tmp_path,
            policy="halt_and_alert",
        )
        _wire_empty_broker(r, gw)

        # Broker has position, virtual is empty
        async def mock_positions() -> None:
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

        gw.request_positions = mock_positions

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.FAILED


# ══════════════════════════════════════════════════════════════════════════════
# OrderIdDispenser not seeded
# ══════════════════════════════════════════════════════════════════════════════


class TestOrderIdDispenserNotSeeded:
    def test_not_seeded_returns_failed(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(
            tmp_path,
            seed_dispenser=False,
        )
        gw.register_consumer = MagicMock()
        gw.deregister_consumer = MagicMock()

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.FAILED
        sp._write_incident.assert_called()


# ══════════════════════════════════════════════════════════════════════════════
# Consumer deregistration
# ══════════════════════════════════════════════════════════════════════════════


class TestConsumerDeregistration:
    def test_deregistered_on_success(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(tmp_path)
        _wire_empty_broker(r, gw)

        asyncio.run(r.run())
        gw.deregister_consumer.assert_called_once_with("boot_reconciler")

    def test_deregistered_on_error(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(tmp_path)
        gw.register_consumer = MagicMock()
        gw.deregister_consumer = MagicMock()

        async def mock_open_orders() -> None:
            raise IBKRConnectionError(message="fail")

        gw.request_open_orders = mock_open_orders

        asyncio.run(r.run())
        gw.deregister_consumer.assert_called_once_with("boot_reconciler")

    def test_deregistered_on_timeout(self, tmp_path: Path) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(
            tmp_path,
            request_timeout_sec=0.1,
        )
        gw.register_consumer = MagicMock()
        gw.deregister_consumer = MagicMock()

        async def mock_open_orders() -> None:
            # Don't put any end event — _collect_events will timeout
            pass

        gw.request_open_orders = mock_open_orders

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.FAILED
        gw.deregister_consumer.assert_called_once_with("boot_reconciler")


# ══════════════════════════════════════════════════════════════════════════════
# Elapsed time WARNING
# ══════════════════════════════════════════════════════════════════════════════


class TestElapsedTimeWarning:
    def test_warning_logged_when_slow(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        r, gw, _, sp, _ = _make_integration_reconciler(tmp_path)
        _wire_empty_broker(r, gw)

        # Override the threshold to a very low value so any run triggers the warning
        r._ELAPSED_TIME_WARNING_THRESHOLD_SEC = 0.0  # type: ignore[misc]

        with caplog.at_level(logging.WARNING):
            asyncio.run(r.run())

        assert any("took" in rec.message and "seconds" in rec.message for rec in caplog.records)


# ══════════════════════════════════════════════════════════════════════════════
# Auto-adopt verification failure
# ══════════════════════════════════════════════════════════════════════════════


class TestAutoAdoptVerificationFailure:
    def test_remaining_discrepancies_escalate_to_failed(self, tmp_path: Path) -> None:
        """If adoption doesn't fully resolve discrepancies, result is FAILED."""
        r, gw, ledger, sp, _ = _make_integration_reconciler(tmp_path)
        _wire_empty_broker(r, gw)

        # Broker has AAPL 50, virtual is empty
        async def mock_positions() -> None:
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

        gw.request_positions = mock_positions

        # Sabotage persist_position to make adoption fail silently — the orphan
        # position is created in the ledger but _verify_after_adoption will
        # compare against _last_physical_positions which uses identity
        # (AAPL, STK, SMART, USD), while the ledger stores under
        # (AAPL, STK, SMART, USD). So adoption actually works here.
        # To force a verification failure, we need to make the physical differ.
        # Instead, let's mock _verify_after_adoption to return a remaining discrepancy.

        def mock_verify() -> list[Any]:
            from src.execution.state.reconciliation import _PositionDiscrepancy

            return [
                _PositionDiscrepancy(
                    contract_identity=("AAPL", "STK", "SMART", "USD"),
                    virtual_qty=Decimal("0"),
                    physical_qty=Decimal("50"),
                    delta=Decimal("-50"),
                    discrepancy_type="broker_extra",
                )
            ]

        r._verify_after_adoption = mock_verify  # type: ignore[assignment]

        result = asyncio.run(r.run())
        assert result == ReconciliationResult.FAILED
