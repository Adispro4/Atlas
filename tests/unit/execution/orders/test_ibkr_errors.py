# Feature: execution-manager-risk-gate
# Task 9.16: Unit tests for IBKR error handling
"""Unit tests for ExecutionManager.on_error() IBKR error code dispatch.

Tests verify each error code's handling per execution_live.md §11:
  - 110: WARNING logged, audit error_code updated, order NOT rejected.
  - 201: audit REJECTED, strategy notified, notifier called.
  - 202: audit CANCELLED, expiry task cancelled if active.
  - 203: audit REJECTED, symbol flagged untradeable.
  - 399: audit REJECTED, no auto-retry.
  - 404: audit REJECTED, skip.
  - 434: WARNING logged with cap comparison.
  - 10147: CRITICAL, all submissions halted.
  - No auto-retry for any rejected order.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path  # noqa: TC003 — used at runtime
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.core.alerts import alert_of
from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import RiskGate
from src.gateway.order_ids import OrderIdDispenser


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_em(tmp_path: Path) -> ExecutionManager:
    """Create a fully wired ExecutionManager for error handling tests."""
    config = SystemConfig(
        risk={
            "per_strategy_max_notional": 25000,
            "per_strategy_max_contracts": 100,
            "max_position_size": 50000,
            "concentration_limit_pct": 100.0,
        },
    )
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty

    audit_path = tmp_path / "audit.sqlite"
    dispenser = OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100)
    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=audit_path,
        order_id_dispenser=dispenser,
    )
    ks = asyncio.Event()
    risk_gate = RiskGate(config=config, kill_switch_event=ks)
    mock_gateway: Any = MagicMock()
    em = ExecutionManager(
        context=context,
        gateway=mock_gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
    )
    em.initialize_audit_db()
    return em


def _insert_submitted_order(db_path: Path, order_id: int) -> None:
    """Insert a SUBMITTED order row for testing error callbacks."""
    now_iso = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, "
            "quantity, status, remaining_qty, timeframe, created_at, "
            "submitted_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                "test_strat",
                "AAPL",
                "BUY",
                "LMT",
                100.0,
                "SUBMITTED",
                100.0,
                "5 mins",
                now_iso,
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _get_audit_row(db_path: Path, order_id: int) -> dict[str, Any] | None:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.execute(
            "SELECT * FROM order_audit WHERE order_id = ?",
            (order_id,),
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _make_error_event(
    *,
    error_code: int,
    order_id: int = 100,
    error_string: str = "test error",
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
) -> dict[str, object]:
    return {
        "type": "error",
        "error_code": error_code,
        "order_id": order_id,
        "error_string": error_string,
        "strategy_name": strategy_name,
        "symbol": symbol,
    }


# ══════════════════════════════════════════════════════════════════════════════
# Error code tests
# ══════════════════════════════════════════════════════════════════════════════


class TestIBKRError110:
    """Code 110: price exceeds cap."""

    def test_audit_error_code_updated(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        asyncio.run(em.on_error(_make_error_event(error_code=110)))

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["error_code"] == 110
        # Status NOT changed — IBKR handles it
        assert row["status"] == "SUBMITTED"


class TestIBKRError201:
    """Code 201: order rejected."""

    def test_audit_marked_rejected(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        asyncio.run(em.on_error(_make_error_event(error_code=201)))

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["status"] == "REJECTED"
        assert row["error_code"] == 201

    def test_strategy_notified(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        mock_strategy = MagicMock()
        em._strategy_registry["test_strat"] = mock_strategy

        asyncio.run(em.on_error(_make_error_event(error_code=201)))

        mock_strategy.on_fill.assert_called_once()
        call_arg = mock_strategy.on_fill.call_args[0][0]
        assert call_arg["error_code"] == 201
        assert call_arg["status"] == "Rejected"

    def test_strategy_exception_continues(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        mock_strategy = MagicMock()
        mock_strategy.on_fill.side_effect = ValueError("strategy bug")
        em._strategy_registry["test_strat"] = mock_strategy

        # Should not raise
        asyncio.run(em.on_error(_make_error_event(error_code=201)))

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["status"] == "REJECTED"


class TestIBKRError202:
    """Code 202: cancelled by broker."""

    def test_audit_marked_cancelled(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        asyncio.run(em.on_error(_make_error_event(error_code=202)))

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["status"] == "CANCELLED"

    def test_expiry_task_cancelled(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        mock_task = MagicMock()
        em._expiry_tasks[100] = mock_task

        asyncio.run(em.on_error(_make_error_event(error_code=202)))

        mock_task.cancel.assert_called_once()
        assert 100 not in em._expiry_tasks


class TestIBKRError203:
    """Code 203: security unavailable."""

    def test_audit_marked_rejected(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        asyncio.run(em.on_error(_make_error_event(error_code=203)))

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["status"] == "REJECTED"
        assert row["error_code"] == 203


class TestIBKRError399:
    """Code 399: order message error."""

    def test_audit_marked_rejected(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        asyncio.run(em.on_error(_make_error_event(error_code=399)))

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["status"] == "REJECTED"


class TestIBKRError404:
    """Code 404: shares not available for short."""

    def test_audit_marked_rejected(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        asyncio.run(em.on_error(_make_error_event(error_code=404)))

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["status"] == "REJECTED"


class TestIBKRError434:
    """Code 434: size exceeds max."""

    def test_audit_error_code_updated(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        asyncio.run(em.on_error(_make_error_event(error_code=434)))

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["error_code"] == 434
        # Status NOT changed — just a warning
        assert row["status"] == "SUBMITTED"


class TestIBKRError10147:
    """Code 10147: OrderId in use — dispenser failure."""

    def test_all_submissions_halted(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)
        assert em._liquidation_in_progress is False

        asyncio.run(em.on_error(_make_error_event(error_code=10147)))

        assert em._liquidation_in_progress is True

    def test_audit_error_code_recorded(self, tmp_path: Path) -> None:
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        asyncio.run(em.on_error(_make_error_event(error_code=10147)))

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["error_code"] == 10147


class TestIBKRErrorNoAutoRetry:
    """No auto-retry for any rejected order."""

    def test_no_gateway_calls_on_rejection(self, tmp_path: Path) -> None:
        """Error 201 does NOT trigger any gateway calls (no retry)."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", 100)

        asyncio.run(em.on_error(_make_error_event(error_code=201)))

        # Gateway mock should have zero calls
        em._gateway.place_order.assert_not_called()  # type: ignore[union-attr]


# ══════════════════════════════════════════════════════════════════════════════
# T2-3 coverage: Audit helper early-return when audit_db_path is None
# ══════════════════════════════════════════════════════════════════════════════


def _make_em_no_audit() -> ExecutionManager:
    """Create an ExecutionManager WITHOUT audit_db_path for early-return tests."""
    config = SystemConfig(
        risk={
            "per_strategy_max_notional": 25000,
            "per_strategy_max_contracts": 100,
            "max_position_size": 50000,
            "concentration_limit_pct": 100.0,
        },
    )
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty

    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        # audit_db_path deliberately omitted (None)
    )
    ks = asyncio.Event()
    risk_gate = RiskGate(config=config, kill_switch_event=ks)
    mock_gateway: Any = MagicMock()
    return ExecutionManager(
        context=context,
        gateway=mock_gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
    )


class TestAuditHelperNoAuditDB:
    """Coverage: _update_audit_error / _update_audit_status_and_error early-return when no audit DB."""

    def test_update_audit_error_no_db_no_exception(self) -> None:
        """_update_audit_error returns silently when audit_db_path is None."""
        em = _make_em_no_audit()
        # Should not raise — just returns immediately
        em._update_audit_error(100, 201, "test error", "2024-01-01T00:00:00")

    def test_update_audit_status_and_error_no_db_no_exception(self) -> None:
        """_update_audit_status_and_error returns silently when audit_db_path is None."""
        em = _make_em_no_audit()
        # Should not raise — just returns immediately
        em._update_audit_status_and_error(100, "REJECTED", 201, "test error", "2024-01-01T00:00:00")

    def test_on_error_with_no_audit_db_completes(self) -> None:
        """on_error() handles IBKR errors gracefully even without an audit DB.

        The error handler calls _update_audit_error / _update_audit_status_and_error
        which return immediately when no audit DB is configured. The error
        handling logic itself should still complete without exception.
        """
        em = _make_em_no_audit()
        # Code 201 triggers _update_audit_status_and_error
        asyncio.run(em.on_error(_make_error_event(error_code=201)))
        # Code 110 triggers _update_audit_error
        asyncio.run(em.on_error(_make_error_event(error_code=110)))
        # Both completed without exception


# ══════════════════════════════════════════════════════════════════════════════
# What the operator is told
# ══════════════════════════════════════════════════════════════════════════════


def _alerts(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str | None, str | None]]:
    return [found for record in caplog.records if (found := alert_of(record)) is not None]


@pytest.mark.parametrize("code", [201, 203, 399, 404, 103, 10147])
def test_a_refusal_of_ibkr_is_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture, code: int) -> None:
    em = _make_em(tmp_path)
    _insert_submitted_order(tmp_path / "audit.sqlite", 100)

    asyncio.run(em.on_error(_make_error_event(error_code=code)))

    [(event, strategy, text)] = _alerts(caplog)
    assert (event, strategy) == ("order_refused", "test_strat")
    assert text is not None
    assert "AAPL" in text


@pytest.mark.parametrize("code", [110, 202, 434])
def test_other_codes_are_not_reported(tmp_path: Path, caplog: pytest.LogCaptureFixture, code: int) -> None:
    em = _make_em(tmp_path)
    _insert_submitted_order(tmp_path / "audit.sqlite", 100)

    asyncio.run(em.on_error(_make_error_event(error_code=code)))

    assert _alerts(caplog) == []


def test_an_order_that_tws_never_accepted_is_reported_once(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    em = _make_em(tmp_path)
    _insert_submitted_order(tmp_path / "audit.sqlite", 100)

    em.reject_if_never_accepted(100, "no such security")
    em.reject_if_never_accepted(100, "no such security")  # it no longer counts as working
    em.reject_if_never_accepted(999, "an order that Atlas does not know")

    [(event, strategy, text)] = _alerts(caplog)
    assert (event, strategy) == ("order_refused", "test_strat")
    assert text == "BUY 100.0 AAPL: no such security"
