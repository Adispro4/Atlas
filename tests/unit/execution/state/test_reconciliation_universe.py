"""Unit tests for boot reconciliation universe strategy integration.

Tests cover:
  - Universe positions included in ``_compute_net_virtual_positions()`` sum.
  - Orphaned strategy detection: WARNING logged, names returned.
  - Non-orphaned universe strategies excluded from orphan list.
  - DAY-TIF expired orders handled gracefully by existing order reconciliation.
  - Mixed single-symbol + universe positions coexist with correct algebraic sum.

Feature 8.2, Tasks 10.1 / 10.3.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.state.reconciliation import BootReconciler


if TYPE_CHECKING:
    from pathlib import Path

    import pytest


# ── Shared helpers (mirrors _make_reconciler from test_reconciliation.py) ─────


def _make_reconciler(
    tmp_path: Path,
    *,
    strategies: list[str] | None = None,
    universe_strategies: list[str] | None = None,
    policy: str = "auto_adopt",
    kill_switch_set: bool = False,
) -> tuple[BootReconciler, MagicMock, VirtualLedger, MagicMock, MagicMock]:
    """Create a BootReconciler with mocked dependencies for universe tests.

    Returns (reconciler, mock_gateway, ledger, mock_state_persistence, mock_execution_manager).
    """
    execution_kwargs: dict[str, Any] = {}
    if strategies is not None:
        execution_kwargs["strategies"] = strategies
    if universe_strategies is not None:
        execution_kwargs["universe_strategies"] = universe_strategies

    config = SystemConfig(
        risk={"reconciliation_policy": policy},
        execution=execution_kwargs,
    )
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
    mock_sp.get_session_state = MagicMock(return_value=None)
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
        request_timeout_sec=5.0,
    )
    return reconciler, mock_gw, ledger, mock_sp, mock_em


def _make_position(
    strategy_name: str,
    symbol: str,
    quantity: Decimal,
    side: str = "LONG",
) -> VirtualPosition:
    """Create a minimal VirtualPosition for testing."""
    now = datetime(2024, 8, 1, 12, 0, 0, tzinfo=UTC)
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=Decimal("100.00"),
        entry_time=now,
        last_update_time=now,
        perm_id=None,
        unrealized_pnl=Decimal("0"),
        realized_pnl=Decimal("0"),
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Test 1: Universe positions included in _compute_net_virtual_positions() sum
# ═══════════════════════════════════════════════════════════════════════════════


class TestUniversePositionsInNetSum:
    """Verify universe strategy positions contribute to the net virtual sum."""

    def test_single_symbol_and_universe_both_counted(self, tmp_path: Path) -> None:
        """Both single-symbol and universe strategy positions should be
        included in the net position sum for the same symbol."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=["strat_single"],
            universe_strategies=["strat_universe"],
        )

        # Add positions: single-symbol strategy holds 50 AAPL
        ledger.restore_position(_make_position("strat_single", "AAPL", Decimal("50")))
        # Universe strategy holds 30 AAPL
        ledger.restore_position(_make_position("strat_universe", "AAPL", Decimal("30")))

        net = reconciler._compute_net_virtual_positions()

        # Expect a single key with algebraic sum = 80
        aapl_key = ("AAPL", "STK", "SMART", "USD")
        assert aapl_key in net
        assert net[aapl_key] == Decimal("80")

    def test_universe_only_positions(self, tmp_path: Path) -> None:
        """Net sum works when only a universe strategy holds positions."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=[],
            universe_strategies=["my_factor"],
        )

        ledger.restore_position(_make_position("my_factor", "MSFT", Decimal("200")))

        net = reconciler._compute_net_virtual_positions()

        msft_key = ("MSFT", "STK", "SMART", "USD")
        assert msft_key in net
        assert net[msft_key] == Decimal("200")


# ═══════════════════════════════════════════════════════════════════════════════
# Test 2: Orphaned strategy detection — WARNING logged, names returned
# ═══════════════════════════════════════════════════════════════════════════════


class TestOrphanedStrategyDetection:
    """Verify _detect_orphaned_universe_strategies() identifies orphaned names."""

    def test_orphaned_strategy_detected(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """A strategy with positions not in config should be flagged as orphaned."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=["strat_a"],
            universe_strategies=[],
        )

        # strat_a is configured, orphan_univ is NOT
        ledger.restore_position(_make_position("strat_a", "AAPL", Decimal("100")))
        ledger.restore_position(_make_position("orphan_univ", "TSLA", Decimal("50")))
        ledger.restore_position(_make_position("orphan_univ", "GOOG", Decimal("25")))

        with caplog.at_level(logging.WARNING):
            result = reconciler._detect_orphaned_universe_strategies()

        assert result == ["orphan_univ"]
        # Verify WARNING was logged with strategy name and symbol count
        warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("orphan_univ" in r.message and "symbols=2" in r.message for r in warning_records)

    def test_multiple_orphans_detected(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Multiple orphaned strategies should all be detected."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=[],
            universe_strategies=[],
        )

        ledger.restore_position(_make_position("orphan_a", "AAPL", Decimal("10")))
        ledger.restore_position(_make_position("orphan_b", "MSFT", Decimal("20")))

        with caplog.at_level(logging.WARNING):
            result = reconciler._detect_orphaned_universe_strategies()

        assert sorted(result) == ["orphan_a", "orphan_b"]
        warning_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warning_records) >= 2

    def test_zero_quantity_positions_not_flagged(self, tmp_path: Path) -> None:
        """Strategies with only zero-quantity positions should not be flagged."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=[],
            universe_strategies=[],
        )

        ledger.restore_position(_make_position("flat_strat", "AAPL", Decimal("0"), side="FLAT"))

        result = reconciler._detect_orphaned_universe_strategies()

        assert result == []


# ═══════════════════════════════════════════════════════════════════════════════
# Test 3: Non-orphaned strategy in execution.universe_strategies
# ═══════════════════════════════════════════════════════════════════════════════


class TestNonOrphanedUniverseStrategy:
    """Verify configured universe strategies are NOT flagged as orphaned."""

    def test_configured_universe_strategy_not_orphaned(self, tmp_path: Path) -> None:
        """A strategy listed in universe_strategies should NOT be orphaned."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=[],
            universe_strategies=["my_univ"],
        )

        ledger.restore_position(_make_position("my_univ", "AAPL", Decimal("100")))
        ledger.restore_position(_make_position("my_univ", "MSFT", Decimal("200")))

        result = reconciler._detect_orphaned_universe_strategies()

        assert result == []

    def test_configured_single_strategy_not_orphaned(self, tmp_path: Path) -> None:
        """A strategy listed in execution.strategies should NOT be orphaned."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=["my_single"],
            universe_strategies=[],
        )

        ledger.restore_position(_make_position("my_single", "AAPL", Decimal("50")))

        result = reconciler._detect_orphaned_universe_strategies()

        assert result == []

    def test_empty_config_all_strategies_orphaned(self, tmp_path: Path) -> None:
        """When both config lists are empty, every strategy with positions is orphaned."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=[],
            universe_strategies=[],
        )

        ledger.restore_position(_make_position("strat_x", "AAPL", Decimal("10")))

        result = reconciler._detect_orphaned_universe_strategies()

        assert result == ["strat_x"]


# ═══════════════════════════════════════════════════════════════════════════════
# Test 4: DAY-TIF expired orders — verification test
# ═══════════════════════════════════════════════════════════════════════════════


class TestDayTifExpiredOrders:
    """Verify existing _reconcile_orders() logic handles DAY-TIF expired orders.

    DAY-TIF orders expire at market close and will NOT appear in the
    broker's ``reqAllOpenOrders()`` response.  The existing reconciliation
    logic treats these as unmatched local orders and routes them through
    the downtime fill recovery path.  This is a verification test — no
    code was changed for this behavior.
    """

    def test_expired_day_order_becomes_unmatched(self, tmp_path: Path) -> None:
        """A local SUBMITTED record with no matching broker order becomes unmatched."""
        import sqlite3

        reconciler, mock_gw, ledger, _, mock_em = _make_reconciler(
            tmp_path,
            strategies=["test_strat"],
            universe_strategies=[],
        )

        # Create audit DB with a SUBMITTED order
        audit_path = tmp_path / "audit.sqlite"
        conn = sqlite3.connect(str(audit_path))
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
        now = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, perm_id, strategy_name, symbol, action, order_type, "
            "quantity, status, filled_qty, remaining_qty, avg_fill_price, "
            "timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, 'BUY', 'LMT', 100, 'SUBMITTED', 0.0, 100.0, 0.0, "
            "'5 mins', ?, ?)",
            (1001, 9999, "test_strat", "AAPL", now, now),
        )
        conn.commit()
        conn.close()

        # Gateway returns no open orders (DAY order expired)
        async def _fake_open_orders() -> None:
            await reconciler._consumer_queue.put({"type": "open_order_end", "timestamp": now})

        mock_gw.request_open_orders = _fake_open_orders

        # Register consumer to satisfy _reconcile_orders flow
        mock_gw.register_consumer = MagicMock()
        reconciler._consumer_registered = True

        async def _run() -> list[object]:
            return await reconciler._reconcile_orders()

        unmatched = asyncio.run(_run())

        # The SUBMITTED order should appear as unmatched (no broker match)
        assert len(unmatched) == 1
        assert unmatched[0].order_id == 1001
        assert unmatched[0].perm_id == 9999
        assert unmatched[0].strategy_name == "test_strat"


# ═══════════════════════════════════════════════════════════════════════════════
# Test 5: Mixed single-symbol + universe positions coexist with correct sum
# ═══════════════════════════════════════════════════════════════════════════════


class TestMixedPositionAlgebraicSum:
    """Verify algebraic sum is correct with mixed strategy types and directions."""

    def test_opposing_positions_cancel(self, tmp_path: Path) -> None:
        """Single-symbol long + universe short on same symbol should net out."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=["long_strat"],
            universe_strategies=["short_univ"],
        )

        ledger.restore_position(_make_position("long_strat", "AAPL", Decimal("100"), "LONG"))
        ledger.restore_position(_make_position("short_univ", "AAPL", Decimal("-50"), "SHORT"))

        net = reconciler._compute_net_virtual_positions()

        aapl_key = ("AAPL", "STK", "SMART", "USD")
        assert net[aapl_key] == Decimal("50")

    def test_multiple_symbols_across_strategies(self, tmp_path: Path) -> None:
        """Multiple symbols across multiple strategy types compute independently."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=["single_a"],
            universe_strategies=["univ_b"],
        )

        ledger.restore_position(_make_position("single_a", "AAPL", Decimal("100")))
        ledger.restore_position(_make_position("single_a", "MSFT", Decimal("50")))
        ledger.restore_position(_make_position("univ_b", "AAPL", Decimal("200")))
        ledger.restore_position(_make_position("univ_b", "GOOG", Decimal("75")))

        net = reconciler._compute_net_virtual_positions()

        assert net[("AAPL", "STK", "SMART", "USD")] == Decimal("300")
        assert net[("MSFT", "STK", "SMART", "USD")] == Decimal("50")
        assert net[("GOOG", "STK", "SMART", "USD")] == Decimal("75")

    def test_three_strategies_same_symbol(self, tmp_path: Path) -> None:
        """Three different strategies on the same symbol should all contribute."""
        reconciler, _, ledger, _, _ = _make_reconciler(
            tmp_path,
            strategies=["s1", "s2"],
            universe_strategies=["u1"],
        )

        ledger.restore_position(_make_position("s1", "TSLA", Decimal("100")))
        ledger.restore_position(_make_position("s2", "TSLA", Decimal("-30")))
        ledger.restore_position(_make_position("u1", "TSLA", Decimal("50")))

        net = reconciler._compute_net_virtual_positions()

        assert net[("TSLA", "STK", "SMART", "USD")] == Decimal("120")
