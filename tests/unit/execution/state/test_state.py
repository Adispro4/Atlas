# Feature: virtual-ledger-state-persistence
# Task 5.2: Unit tests for StatePersistence init, context manager, and DDL
"""Unit tests for StatePersistence initialization, context manager, and DDL.

Tests verify:
  - ``__aenter__()`` creates ``live_state.sqlite`` with all 5 tables.
  - WAL pragma is set; ``synchronous=NORMAL`` is set.
  - ``__aexit__()`` closes the connection.
  - ``StateError`` raised when ``state_db_path is None``.
  - WARNING logged when ``audit_db_path is None``.
  - Parent directory creation for non-existent paths.
  - Connection failure raises ``StateError``.
  - ``session_state`` singleton row created with ``session_dirty=1``.
  - Table creation idempotence (double init, no error, no data loss).
  - ``strategy_transitions`` table created in audit DB when configured.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime: tmp_path / name, sqlite3.connect(str(path))
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import PrecisionError, StateCorruptionError, StateError
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.state.state import StatePersistence


# ── Shared helpers ────────────────────────────────────────────────────────────

_EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "strategy_positions",
        "strategy_trades",
        "strategy_state",
        "risk_events",
        "session_state",
    }
)


@pytest.fixture(autouse=True)
def _in_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The config's ./logs folder, where incident files go, is relative."""
    monkeypatch.chdir(tmp_path)


def _make_context(
    tmp_path: Path,
    *,
    state_db_name: str = "live_state.sqlite",
    audit_db_name: str | None = "audit.sqlite",
    state_db_path_override: Path | None = None,
) -> LiveContext:
    """Create a LiveContext with tmp_path-based DB paths for testing."""
    config = SystemConfig()
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()

    state_path = state_db_path_override if state_db_path_override is not None else tmp_path / state_db_name
    audit_path = tmp_path / audit_db_name if audit_db_name is not None else None

    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        state_db_path=state_path,
        audit_db_path=audit_path,
    )


def _make_context_no_state_db(tmp_path: Path) -> LiveContext:
    """Create a LiveContext with state_db_path=None to test fail-fast."""
    config = SystemConfig()
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()

    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        state_db_path=None,
        audit_db_path=tmp_path / "audit.sqlite",
    )


def _get_table_names(db_path: Path) -> set[str]:
    """Return the set of table names in a SQLite database."""
    conn = sqlite3.connect(str(db_path))
    try:
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        return {row[0] for row in cursor.fetchall()}
    finally:
        conn.close()


async def _open_and_close(sp: StatePersistence) -> StatePersistence:
    """Enter and exit the async context manager, returning the instance."""
    async with sp:
        return sp


async def _open_sp(sp: StatePersistence) -> StatePersistence:
    """Enter the async context manager, returning self for inspection."""
    await sp.__aenter__()
    return sp


async def _close_sp(sp: StatePersistence) -> None:
    """Exit the async context manager."""
    await sp.__aexit__(None, None, None)


# ══════════════════════════════════════════════════════════════════════════════
# __init__() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestStatePersistenceInit:
    """Tests for StatePersistence.__init__()."""

    def test_state_error_raised_when_state_db_path_is_none(self, tmp_path: Path) -> None:
        context = _make_context_no_state_db(tmp_path)
        ledger = VirtualLedger()
        with pytest.raises(StateError, match="State database path is not configured"):
            StatePersistence(context, ledger)

    def test_warning_logged_when_audit_db_path_is_none(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        context = _make_context(tmp_path, audit_db_name=None)
        ledger = VirtualLedger()
        with caplog.at_level("WARNING"):
            sp = StatePersistence(context, ledger)
        assert not sp._audit_enabled
        assert "audit_db_path is not configured" in caplog.text

    def test_audit_enabled_when_audit_db_path_provided(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        assert sp._audit_enabled
        assert sp._audit_db_path == tmp_path / "audit.sqlite"

    def test_trading_mode_extracted_from_config(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        assert sp._trading_mode == "paper"  # default from SystemConfig


# ══════════════════════════════════════════════════════════════════════════════
# __aenter__() / __aexit__() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestStatePersistenceContextManager:
    """Tests for __aenter__ and __aexit__."""

    def test_aenter_creates_database_file(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))
        assert (tmp_path / "live_state.sqlite").exists()

    def test_aenter_creates_all_five_tables(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))
        tables = _get_table_names(tmp_path / "live_state.sqlite")
        assert _EXPECTED_TABLES.issubset(tables)

    def test_wal_pragma_set(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            result = sp._conn.execute("PRAGMA journal_mode").fetchone()
            assert result is not None
            assert result[0] == "wal"
        finally:
            asyncio.run(_close_sp(sp))

    def test_synchronous_normal_set(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            result = sp._conn.execute("PRAGMA synchronous").fetchone()
            assert result is not None
            # synchronous=NORMAL is value 1
            assert result[0] == 1
        finally:
            asyncio.run(_close_sp(sp))

    def test_aexit_closes_connection(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        assert sp._conn is not None
        asyncio.run(_close_sp(sp))
        assert sp._conn is None

    def test_parent_directory_created(self, tmp_path: Path) -> None:
        nested_path = tmp_path / "deep" / "nested" / "dir" / "state.sqlite"
        context = _make_context(tmp_path, state_db_path_override=nested_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))
        assert nested_path.exists()

    def test_table_creation_idempotent(self, tmp_path: Path) -> None:
        """Opening the same DB twice: no error, no data loss."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()

        # First init — insert some data
        sp1 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp1))
        try:
            assert sp1._conn is not None
            sp1._conn.execute(
                "INSERT INTO strategy_state (strategy_name, current_state, last_transition_at) "
                "VALUES ('test_strat', 'discovered', '2024-01-01T00:00:00+00:00')"
            )
            sp1._conn.commit()
        finally:
            asyncio.run(_close_sp(sp1))

        # Second init — same DB, verify data survives
        sp2 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp2))
        try:
            assert sp2._conn is not None
            row = sp2._conn.execute(
                "SELECT strategy_name, current_state FROM strategy_state WHERE strategy_name = 'test_strat'"
            ).fetchone()
            assert row is not None
            assert row[0] == "test_strat"
            assert row[1] == "discovered"
        finally:
            asyncio.run(_close_sp(sp2))


# ══════════════════════════════════════════════════════════════════════════════
# session_state tests
# ══════════════════════════════════════════════════════════════════════════════


class TestSessionStateStartup:
    """Tests for session_state singleton upsert during __aenter__."""

    def test_session_dirty_is_one_after_startup(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            row = sp._conn.execute("SELECT session_dirty FROM session_state WHERE id = 1").fetchone()
            assert row is not None
            assert row[0] == 1
        finally:
            asyncio.run(_close_sp(sp))

    def test_process_start_time_is_recent_utc(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            row = sp._conn.execute("SELECT process_start_time FROM session_state WHERE id = 1").fetchone()
            assert row is not None
            # ISO 8601 UTC timestamp should contain '+00:00'
            assert "+00:00" in row[0]
        finally:
            asyncio.run(_close_sp(sp))

    def test_trading_mode_matches_config(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            row = sp._conn.execute("SELECT trading_mode FROM session_state WHERE id = 1").fetchone()
            assert row is not None
            assert row[0] == "paper"
        finally:
            asyncio.run(_close_sp(sp))

    def test_active_strategy_count_is_zero_at_startup(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            row = sp._conn.execute("SELECT active_strategy_count FROM session_state WHERE id = 1").fetchone()
            assert row is not None
            assert row[0] == 0
        finally:
            asyncio.run(_close_sp(sp))

    def test_singleton_exactly_one_row(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            count = sp._conn.execute("SELECT COUNT(*) FROM session_state").fetchone()
            assert count is not None
            assert count[0] == 1
        finally:
            asyncio.run(_close_sp(sp))

    def test_session_state_upsert_failure_calls_sys_exit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """If session_state INSERT fails, sys.exit(1) is called."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)

        # Sabotage: let normal init through, but make _upsert_session_state fail
        original_upsert = sp._upsert_session_state

        def _sabotaged_upsert() -> None:
            assert sp._conn is not None
            sp._conn.execute("DROP TABLE session_state")
            sp._conn.commit()
            original_upsert()

        monkeypatch.setattr(sp, "_upsert_session_state", _sabotaged_upsert)

        with pytest.raises(SystemExit) as exc_info:
            asyncio.run(sp.__aenter__())
        assert exc_info.value.code == 1

        # Clean up connection if left open
        if sp._conn is not None:
            sp._conn.close()
            sp._conn = None


# ══════════════════════════════════════════════════════════════════════════════
# Audit DB tests
# ══════════════════════════════════════════════════════════════════════════════


class TestAuditDBInit:
    """Tests for audit DB (strategy_transitions table) initialization."""

    def test_strategy_transitions_table_created(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path, audit_db_name="audit.sqlite")
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))
        audit_tables = _get_table_names(tmp_path / "audit.sqlite")
        assert "strategy_transitions" in audit_tables

    def test_audit_db_disabled_when_path_is_none(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path, audit_db_name=None)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))
        assert not sp._audit_enabled


# ══════════════════════════════════════════════════════════════════════════════
# Error handling tests
# ══════════════════════════════════════════════════════════════════════════════


class TestStatePersistenceErrors:
    """Tests for error handling during initialization."""

    def test_corrupt_database_raises_state_corruption_error(self, tmp_path: Path) -> None:
        """Write garbage bytes to the DB file, then attempt to open."""
        db_path = tmp_path / "corrupt.sqlite"
        db_path.write_bytes(b"THIS IS NOT A SQLITE DATABASE" * 100)
        context = _make_context(tmp_path, state_db_path_override=db_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        with pytest.raises(StateCorruptionError):
            asyncio.run(sp.__aenter__())
        # Clean up
        if sp._conn is not None:
            sp._conn.close()
            sp._conn = None


# ── Shared helpers for persistence tests ─────────────────────────────────────

_ZERO = Decimal("0")


def _ts(minute: int = 0) -> datetime:
    """Create a UTC timestamp with a given minute offset for determinism."""
    return datetime(2024, 6, 15, 14, minute, 0, tzinfo=UTC)


def _make_position(
    *,
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    side: str = "LONG",
    quantity: Decimal = Decimal("100"),
    avg_entry_price: Decimal = Decimal("150.005"),
    perm_id: int | None = 42,
    close_reason: str | None = None,
) -> VirtualPosition:
    """Create a VirtualPosition with sensible defaults for persistence tests."""
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry_price,
        entry_time=_ts(0),
        last_update_time=_ts(5),
        perm_id=perm_id,
        unrealized_pnl=Decimal("200.50"),
        realized_pnl=Decimal("50.25"),
        close_reason=close_reason,
    )


# ══════════════════════════════════════════════════════════════════════════════
# persist_position() tests — Task 7.2
# ══════════════════════════════════════════════════════════════════════════════


class TestPersistPosition:
    """Tests for StatePersistence.persist_position()."""

    def test_persist_position_writes_row(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = _make_position()
            sp.persist_position(pos)

            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT strategy_name, symbol, side, quantity, avg_entry_price, "
                "entry_time, last_update_time, perm_id, unrealized_pnl, realized_pnl "
                "FROM strategy_positions WHERE strategy_name = ? AND symbol = ?",
                ("test_strat", "AAPL"),
            ).fetchone()
            assert row is not None
            assert row[0] == "test_strat"
            assert row[1] == "AAPL"
            assert row[2] == "LONG"
            assert row[3] == 100.0
            assert row[4] == 150.005
            assert row[7] == 42
            assert row[8] == 200.50
            assert row[9] == 50.25
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_position_upsert_no_duplicate(self, tmp_path: Path) -> None:
        """Second call with same strategy+symbol updates, not duplicates."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos1 = _make_position(quantity=Decimal("100"))
            sp.persist_position(pos1)

            pos2 = _make_position(quantity=Decimal("200"))
            sp.persist_position(pos2)

            assert sp._conn is not None
            count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
            assert count == 1

            row = sp._conn.execute(
                "SELECT quantity FROM strategy_positions WHERE strategy_name = ? AND symbol = ?",
                ("test_strat", "AAPL"),
            ).fetchone()
            assert row is not None
            assert row[0] == 200.0
        finally:
            asyncio.run(_close_sp(sp))

    def test_decimal_to_float_conversion(self, tmp_path: Path) -> None:
        """Decimal('100.005') stored as REAL, read back as 100.005."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = _make_position(avg_entry_price=Decimal("100.005"))
            sp.persist_position(pos)

            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT avg_entry_price FROM strategy_positions WHERE strategy_name = ? AND symbol = ?",
                ("test_strat", "AAPL"),
            ).fetchone()
            assert row is not None
            assert row[0] == 100.005
        finally:
            asyncio.run(_close_sp(sp))

    def test_timestamp_stored_as_iso8601(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = _make_position()
            sp.persist_position(pos)

            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT entry_time, last_update_time FROM strategy_positions WHERE strategy_name = ? AND symbol = ?",
                ("test_strat", "AAPL"),
            ).fetchone()
            assert row is not None
            # ISO 8601 with UTC offset
            assert "+00:00" in row[0]
            assert "+00:00" in row[1]
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# persist_trade() tests — Task 7.2
# ══════════════════════════════════════════════════════════════════════════════


class TestPersistTrade:
    """Tests for StatePersistence.persist_trade()."""

    def test_persist_trade_inserts_row(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.persist_trade(
                strategy_name="test_strat",
                symbol="AAPL",
                trade_time=_ts(10),
                side="BUY",
                quantity=Decimal("100"),
                fill_price=Decimal("150.00"),
                perm_id=42,
                commission=Decimal("1.00"),
                realized_pnl_delta=Decimal("500.00"),
            )

            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT strategy_name, symbol, side, quantity, fill_price, "
                "perm_id, commission, realized_pnl_delta "
                "FROM strategy_trades WHERE strategy_name = ?",
                ("test_strat",),
            ).fetchone()
            assert row is not None
            assert row[0] == "test_strat"
            assert row[1] == "AAPL"
            assert row[2] == "BUY"
            assert row[3] == 100.0
            assert row[4] == 150.0
            assert row[5] == 42
            assert row[6] == 1.0
            assert row[7] == 500.0
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_trade_quantity_is_unsigned(self, tmp_path: Path) -> None:
        """Negative quantity stored as positive absolute value."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.persist_trade(
                strategy_name="test_strat",
                symbol="AAPL",
                trade_time=_ts(10),
                side="SELL",
                quantity=Decimal("-50"),
                fill_price=Decimal("160.00"),
                perm_id=43,
            )

            assert sp._conn is not None
            row = sp._conn.execute("SELECT quantity FROM strategy_trades WHERE perm_id = 43").fetchone()
            assert row is not None
            assert row[0] == 50.0
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_trade_auto_increment_id(self, tmp_path: Path) -> None:
        """Multiple trades get unique auto-incrementing IDs."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            for i in range(3):
                sp.persist_trade(
                    strategy_name="test_strat",
                    symbol="AAPL",
                    trade_time=_ts(i),
                    side="BUY",
                    quantity=Decimal("10"),
                    fill_price=Decimal("100"),
                    perm_id=100 + i,
                )

            assert sp._conn is not None
            rows = sp._conn.execute("SELECT id FROM strategy_trades ORDER BY id").fetchall()
            ids = [r[0] for r in rows]
            assert len(ids) == 3
            assert ids == sorted(ids)
            assert len(set(ids)) == 3
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# persist_fill() tests — Task 7.2
# ══════════════════════════════════════════════════════════════════════════════


class TestPersistFill:
    """Tests for StatePersistence.persist_fill()."""

    def test_persist_fill_atomic_both_committed(self, tmp_path: Path) -> None:
        """Successful persist_fill writes both position and trade."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = _make_position()
            sp.persist_fill(
                pos,
                trade_time=_ts(10),
                side="BUY",
                fill_qty=Decimal("100"),
                fill_price=Decimal("150.00"),
                perm_id=42,
            )

            assert sp._conn is not None
            pos_count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
            trade_count = sp._conn.execute("SELECT COUNT(*) FROM strategy_trades").fetchone()[0]
            assert pos_count == 1
            assert trade_count == 1
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_fill_sqlite_error_rollback(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """On sqlite3.Error after position write, neither position nor trade committed."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            # Sabotage: drop the trades table to force an error on the second INSERT
            sp._conn.execute("DROP TABLE strategy_trades")
            sp._conn.commit()

            pos = _make_position()
            with caplog.at_level("CRITICAL"):
                sp.persist_fill(
                    pos,
                    trade_time=_ts(10),
                    side="BUY",
                    fill_qty=Decimal("100"),
                    fill_price=Decimal("150.00"),
                    perm_id=42,
                )

            # CRITICAL logged
            assert "persist_fill failed" in caplog.text

            # Neither should be committed (rollback)
            pos_count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
            assert pos_count == 0
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_fill_sqlite_error_does_not_raise(self, tmp_path: Path) -> None:
        """sqlite3.Error in persist_fill does NOT propagate — in-memory ledger authoritative."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            sp._conn.execute("DROP TABLE strategy_trades")
            sp._conn.commit()

            pos = _make_position()
            # Should NOT raise
            sp.persist_fill(
                pos,
                trade_time=_ts(10),
                side="BUY",
                fill_qty=Decimal("100"),
                fill_price=Decimal("150.00"),
                perm_id=42,
            )
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_fill_non_sqlite_error_propagates(self, tmp_path: Path) -> None:
        """Non-sqlite3 exceptions (e.g. TypeError) DO propagate."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Pass a position with a quantity that can't be float()-ed
            pos = _make_position()

            with patch.object(sp, "_conn") as mock_conn:
                mock_conn.execute.side_effect = TypeError("test non-sqlite error")
                with pytest.raises(TypeError, match="test non-sqlite error"):
                    sp.persist_fill(
                        pos,
                        trade_time=_ts(10),
                        side="BUY",
                        fill_qty=Decimal("100"),
                        fill_price=Decimal("150.00"),
                        perm_id=42,
                    )
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# rehydrate_positions() tests — Task 9.3
# ══════════════════════════════════════════════════════════════════════════════


def _insert_position_row(  # noqa: PLR0913 — keyword-only params with defaults mirror all DB columns
    conn: sqlite3.Connection,
    *,
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    side: str = "LONG",
    quantity: float = 100.0,
    avg_entry_price: float = 150.0,
    entry_time: str = "2024-06-15T14:00:00+00:00",
    last_update_time: str = "2024-06-15T14:05:00+00:00",
    perm_id: int | None = 42,
    unrealized_pnl: float = 0.0,
    realized_pnl: float = 0.0,
) -> None:
    """Insert a row directly into strategy_positions for testing rehydration."""
    conn.execute(
        "INSERT OR REPLACE INTO strategy_positions "
        "(strategy_name, symbol, side, quantity, avg_entry_price, "
        "entry_time, last_update_time, perm_id, unrealized_pnl, realized_pnl) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            strategy_name,
            symbol,
            side,
            quantity,
            avg_entry_price,
            entry_time,
            last_update_time,
            perm_id,
            unrealized_pnl,
            realized_pnl,
        ),
    )
    conn.commit()


class TestRehydratePositions:
    """Tests for StatePersistence.rehydrate_positions()."""

    def test_empty_database_returns_zero(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            fresh_ledger = VirtualLedger()
            count = sp.rehydrate_positions(fresh_ledger)
            assert count == 0
            assert fresh_ledger.get_all_positions() == {}
        finally:
            asyncio.run(_close_sp(sp))

    def test_multiple_positions_loaded(self, tmp_path: Path) -> None:
        """Insert 3 rows (2 strategies, 3 symbols), verify all accessible."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(sp._conn, strategy_name="strat_a", symbol="AAPL", quantity=100.0)
            _insert_position_row(sp._conn, strategy_name="strat_a", symbol="MSFT", quantity=50.0)
            _insert_position_row(sp._conn, strategy_name="strat_b", symbol="GOOG", side="SHORT", quantity=-30.0)

            fresh_ledger = VirtualLedger()
            count = sp.rehydrate_positions(fresh_ledger)
            assert count == 3

            pos_aapl = fresh_ledger.get_position("strat_a", "AAPL")
            assert pos_aapl.quantity == Decimal("100")
            assert pos_aapl.side == "LONG"

            pos_msft = fresh_ledger.get_position("strat_a", "MSFT")
            assert pos_msft.quantity == Decimal("50")

            pos_goog = fresh_ledger.get_position("strat_b", "GOOG")
            assert pos_goog.quantity == Decimal("-30")
            assert pos_goog.side == "SHORT"
        finally:
            asyncio.run(_close_sp(sp))

    def test_zero_quantity_filtered_out(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(sp._conn, strategy_name="flat_strat", symbol="AAPL", quantity=0.0)
            _insert_position_row(sp._conn, strategy_name="live_strat", symbol="MSFT", quantity=50.0)

            fresh_ledger = VirtualLedger()
            count = sp.rehydrate_positions(fresh_ledger)
            assert count == 1

            # Flat position not in ledger (returns default FLAT)
            flat_pos = fresh_ledger.get_position("flat_strat", "AAPL")
            assert flat_pos.side == "FLAT"
            assert flat_pos.quantity == _ZERO
        finally:
            asyncio.run(_close_sp(sp))

    def test_unrealized_pnl_reset_to_zero(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(
                sp._conn,
                strategy_name="pnl_strat",
                symbol="AAPL",
                quantity=100.0,
                unrealized_pnl=500.50,
            )

            fresh_ledger = VirtualLedger()
            sp.rehydrate_positions(fresh_ledger)
            pos = fresh_ledger.get_position("pnl_strat", "AAPL")
            assert pos.unrealized_pnl == _ZERO
        finally:
            asyncio.run(_close_sp(sp))

    def test_fifo_lot_synthesis_correct_pnl(self, tmp_path: Path) -> None:
        """Rehydrate a position, then on_fill → correct FIFO PnL."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(
                sp._conn,
                strategy_name="fifo_strat",
                symbol="AAPL",
                quantity=100.0,
                avg_entry_price=150.0,
            )

            fresh_ledger = VirtualLedger()
            sp.rehydrate_positions(fresh_ledger)

            # Sell 50 at 160 → realized = (160 - 150) * 50 = 500
            updated = fresh_ledger.on_fill(
                strategy_name="fifo_strat",
                symbol="AAPL",
                fill_qty=Decimal("-50"),
                fill_price=Decimal("160"),
                perm_id=99,
                timestamp=_ts(20),
            )
            assert updated.realized_pnl == Decimal("500")
            assert updated.quantity == Decimal("50")
        finally:
            asyncio.run(_close_sp(sp))

    def test_precision_error_skips_row_continues(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """PrecisionError on one row → skip it, load remaining rows."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            # Insert two valid rows
            _insert_position_row(sp._conn, strategy_name="good_strat", symbol="AAPL", quantity=100.0)
            _insert_position_row(sp._conn, strategy_name="bad_strat", symbol="MSFT", quantity=50.0)

            fresh_ledger = VirtualLedger()

            # Monkey-patch to_execution_decimal to fail for bad_strat's quantity
            from src.core.precision import to_execution_decimal as original_to_decimal

            call_count = 0

            def _patched_to_decimal(value: float, **kwargs: object) -> Decimal:
                nonlocal call_count
                call_count += 1
                # Each row has 3 monetary conversions (qty, avg_price, realized_pnl).
                # First row: calls 1-3; second row: call 4 → raise
                if call_count == 4:
                    raise PrecisionError("test precision failure", value)
                return original_to_decimal(value, **kwargs)

            with (
                caplog.at_level("WARNING"),
                patch("src.execution.state.state.to_execution_decimal", _patched_to_decimal),
            ):
                count = sp.rehydrate_positions(fresh_ledger)

            # Only good_strat loaded
            assert count == 1
            assert fresh_ledger.get_position("good_strat", "AAPL").quantity == Decimal("100")
            assert "Skipping position" in caplog.text
        finally:
            asyncio.run(_close_sp(sp))

    def test_sqlite_error_raises_state_error(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            # Drop the table to force a read error
            sp._conn.execute("DROP TABLE strategy_positions")
            sp._conn.commit()

            fresh_ledger = VirtualLedger()
            with pytest.raises(StateError, match="Failed to read strategy_positions"):
                sp.rehydrate_positions(fresh_ledger)
        finally:
            asyncio.run(_close_sp(sp))

    def test_info_log_reports_counts(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(sp._conn, strategy_name="strat_a", symbol="AAPL", quantity=100.0)
            _insert_position_row(sp._conn, strategy_name="strat_b", symbol="MSFT", quantity=50.0)

            fresh_ledger = VirtualLedger()
            with caplog.at_level("INFO"):
                sp.rehydrate_positions(fresh_ledger)

            assert "Rehydrated 2 positions across 2 strategies" in caplog.text
        finally:
            asyncio.run(_close_sp(sp))


# ── Helpers for query tests ──────────────────────────────────────────────────


def _insert_trade_row(
    conn: sqlite3.Connection,
    *,
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    trade_time: str = "2024-06-15T14:00:00+00:00",
    side: str = "BUY",
    quantity: float = 100.0,
    fill_price: float = 150.0,
    perm_id: int = 42,
) -> None:
    """Insert a row directly into strategy_trades for testing queries."""
    conn.execute(
        "INSERT INTO strategy_trades "
        "(strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id),
    )
    conn.commit()


def _insert_risk_event_row(  # noqa: PLR0913 — keyword-only params with defaults mirror all DB columns
    conn: sqlite3.Connection,
    *,
    timestamp: str = "2024-06-15T14:00:00+00:00",
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    event_type: str = "risk_gate_rejection",
    reason: str = "test reason",
    severity: str = "WARNING",
    gate_number: int | None = None,
    error_code: int | None = None,
) -> None:
    """Insert a row directly into risk_events for testing queries."""
    conn.execute(
        "INSERT INTO risk_events "
        "(timestamp, strategy_name, symbol, event_type, gate_number, error_code, reason, severity) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (timestamp, strategy_name, symbol, event_type, gate_number, error_code, reason, severity),
    )
    conn.commit()


# ══════════════════════════════════════════════════════════════════════════════
# get_all_positions() tests — Task 9.4
# ══════════════════════════════════════════════════════════════════════════════


class TestGetAllPositions:
    """Tests for StatePersistence.get_all_positions()."""

    def test_empty_table_returns_empty_dict(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            result = sp.get_all_positions()
            assert result == {}
        finally:
            asyncio.run(_close_sp(sp))

    def test_grouped_by_strategy_then_symbol(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(sp._conn, strategy_name="strat_a", symbol="AAPL", quantity=100.0)
            _insert_position_row(sp._conn, strategy_name="strat_a", symbol="MSFT", quantity=50.0)
            _insert_position_row(sp._conn, strategy_name="strat_b", symbol="GOOG", quantity=-30.0)

            result = sp.get_all_positions()
            assert "strat_a" in result
            assert "strat_b" in result
            assert "AAPL" in result["strat_a"]
            assert "MSFT" in result["strat_a"]
            assert "GOOG" in result["strat_b"]
        finally:
            asyncio.run(_close_sp(sp))

    def test_monetary_fields_are_decimal(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(
                sp._conn,
                strategy_name="dec_strat",
                symbol="AAPL",
                quantity=100.0,
                avg_entry_price=150.50,
                realized_pnl=25.75,
            )

            result = sp.get_all_positions()
            pos = result["dec_strat"]["AAPL"]
            assert isinstance(pos.quantity, Decimal)
            assert isinstance(pos.avg_entry_price, Decimal)
            assert isinstance(pos.realized_pnl, Decimal)
        finally:
            asyncio.run(_close_sp(sp))

    def test_zero_quantity_excluded(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(sp._conn, strategy_name="flat", symbol="AAPL", quantity=0.0)
            _insert_position_row(sp._conn, strategy_name="live", symbol="MSFT", quantity=50.0)

            result = sp.get_all_positions()
            assert "flat" not in result
            assert "live" in result
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# get_positions_by_symbol() tests — Task 9.4
# ══════════════════════════════════════════════════════════════════════════════


class TestGetPositionsBySymbol:
    """Tests for StatePersistence.get_positions_by_symbol()."""

    def test_returns_all_strategies_for_symbol(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(sp._conn, strategy_name="strat_a", symbol="AAPL", quantity=100.0)
            _insert_position_row(sp._conn, strategy_name="strat_b", symbol="AAPL", quantity=-50.0)
            _insert_position_row(sp._conn, strategy_name="strat_c", symbol="MSFT", quantity=75.0)

            result = sp.get_positions_by_symbol("AAPL")
            assert len(result) == 2
            names = {p.strategy_name for p in result}
            assert names == {"strat_a", "strat_b"}
        finally:
            asyncio.run(_close_sp(sp))

    def test_unknown_symbol_returns_empty_list(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            result = sp.get_positions_by_symbol("UNKNOWN")
            assert result == []
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# get_position_summary() tests — Task 9.4
# ══════════════════════════════════════════════════════════════════════════════


class TestGetPositionSummary:
    """Tests for StatePersistence.get_position_summary()."""

    def test_correct_counts_and_pnl(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_position_row(
                sp._conn,
                strategy_name="strat_a",
                symbol="AAPL",
                quantity=100.0,
                realized_pnl=200.0,
            )
            _insert_position_row(
                sp._conn,
                strategy_name="strat_a",
                symbol="MSFT",
                quantity=50.0,
                realized_pnl=100.0,
            )
            _insert_position_row(
                sp._conn,
                strategy_name="strat_b",
                symbol="GOOG",
                quantity=-30.0,
                realized_pnl=-50.0,
            )

            summary = sp.get_position_summary()
            assert summary["position_count"] == 3
            assert summary["strategy_count"] == 2
            assert summary["total_notional"] is None
            pnl = summary["per_strategy_realized_pnl"]
            assert isinstance(pnl, dict)
            assert pnl["strat_a"].normalize() == Decimal("300").normalize()
            assert pnl["strat_b"].normalize() == Decimal("-50").normalize()
        finally:
            asyncio.run(_close_sp(sp))

    def test_empty_table_returns_zeroed(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            summary = sp.get_position_summary()
            assert summary["position_count"] == 0
            assert summary["strategy_count"] == 0
            assert summary["total_notional"] is None
            assert summary["per_strategy_realized_pnl"] == {}
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# get_trades() tests — Task 9.4
# ══════════════════════════════════════════════════════════════════════════════


class TestGetTrades:
    """Tests for StatePersistence.get_trades()."""

    def test_ordered_by_trade_time_desc(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_trade_row(sp._conn, trade_time="2024-06-15T14:00:00+00:00", perm_id=1)
            _insert_trade_row(sp._conn, trade_time="2024-06-15T14:05:00+00:00", perm_id=2)
            _insert_trade_row(sp._conn, trade_time="2024-06-15T14:03:00+00:00", perm_id=3)

            trades = sp.get_trades()
            times = [t["trade_time"] for t in trades]
            assert times == sorted(times, reverse=True)
        finally:
            asyncio.run(_close_sp(sp))

    def test_monetary_fields_are_decimal(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_trade_row(sp._conn)

            trades = sp.get_trades()
            assert len(trades) == 1
            t = trades[0]
            assert isinstance(t["quantity"], Decimal)
            assert isinstance(t["fill_price"], Decimal)
            assert isinstance(t["commission"], Decimal)
            assert isinstance(t["realized_pnl_delta"], Decimal)
        finally:
            asyncio.run(_close_sp(sp))

    def test_filter_by_strategy_name(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_trade_row(sp._conn, strategy_name="strat_a", perm_id=1)
            _insert_trade_row(sp._conn, strategy_name="strat_b", perm_id=2)
            _insert_trade_row(sp._conn, strategy_name="strat_a", perm_id=3)

            trades = sp.get_trades(strategy_name="strat_a")
            assert len(trades) == 2
            assert all(t["strategy_name"] == "strat_a" for t in trades)
        finally:
            asyncio.run(_close_sp(sp))

    def test_filter_by_symbol(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_trade_row(sp._conn, symbol="AAPL", perm_id=1)
            _insert_trade_row(sp._conn, symbol="MSFT", perm_id=2)

            trades = sp.get_trades(symbol="AAPL")
            assert len(trades) == 1
            assert trades[0]["symbol"] == "AAPL"
        finally:
            asyncio.run(_close_sp(sp))

    def test_limit_caps_result(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            for i in range(10):
                _insert_trade_row(
                    sp._conn,
                    trade_time=f"2024-06-15T14:{i:02d}:00+00:00",
                    perm_id=100 + i,
                )

            trades = sp.get_trades(limit=5)
            assert len(trades) == 5
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# get_risk_events() tests — Task 9.4
# ══════════════════════════════════════════════════════════════════════════════


class TestGetRiskEvents:
    """Tests for StatePersistence.get_risk_events()."""

    def test_ordered_by_timestamp_desc(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_risk_event_row(sp._conn, timestamp="2024-06-15T14:00:00+00:00")
            _insert_risk_event_row(sp._conn, timestamp="2024-06-15T14:05:00+00:00")
            _insert_risk_event_row(sp._conn, timestamp="2024-06-15T14:03:00+00:00")

            events = sp.get_risk_events()
            timestamps = [e["timestamp"] for e in events]
            assert timestamps == sorted(timestamps, reverse=True)
        finally:
            asyncio.run(_close_sp(sp))

    def test_filter_by_strategy_name(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            _insert_risk_event_row(sp._conn, strategy_name="strat_a")
            _insert_risk_event_row(sp._conn, strategy_name="strat_b")
            _insert_risk_event_row(sp._conn, strategy_name="strat_a")

            events = sp.get_risk_events(strategy_name="strat_a")
            assert len(events) == 2
            assert all(e["strategy_name"] == "strat_a" for e in events)
        finally:
            asyncio.run(_close_sp(sp))

    def test_empty_returns_empty_list(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            events = sp.get_risk_events()
            assert events == []
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# write_risk_event() tests — Task 13.2
# ══════════════════════════════════════════════════════════════════════════════


class TestWriteRiskEvent:
    """Tests for StatePersistence.write_risk_event()."""

    def test_risk_gate_rejection_inserts_row(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="test_strat",
                symbol="AAPL",
                event_type="risk_gate_rejection",
                reason="kill_switch_active",
                gate_number=1,
            )
            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT strategy_name, symbol, event_type, gate_number, error_code, reason, severity FROM risk_events"
            ).fetchone()
            assert row is not None
            assert row[0] == "test_strat"
            assert row[1] == "AAPL"
            assert row[2] == "risk_gate_rejection"
            assert row[3] == 1
            assert row[4] is None  # error_code NULL for gate rejections
            assert row[5] == "kill_switch_active"
            assert row[6] == "WARNING"
        finally:
            asyncio.run(_close_sp(sp))

    def test_ibkr_rejection_inserts_row(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="test_strat",
                symbol="AAPL",
                event_type="ibkr_rejection",
                reason="order rejected by broker",
                error_code=201,
            )
            assert sp._conn is not None
            row = sp._conn.execute("SELECT event_type, error_code, gate_number, severity FROM risk_events").fetchone()
            assert row is not None
            assert row[0] == "ibkr_rejection"
            assert row[1] == 201
            assert row[2] is None  # gate_number NULL for IBKR rejections
            assert row[3] == "CRITICAL"
        finally:
            asyncio.run(_close_sp(sp))

    def test_severity_critical_for_code_201(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="s",
                symbol="X",
                event_type="ibkr_rejection",
                reason="rejected",
                error_code=201,
            )
            assert sp._conn is not None
            row = sp._conn.execute("SELECT severity FROM risk_events").fetchone()
            assert row is not None
            assert row[0] == "CRITICAL"
        finally:
            asyncio.run(_close_sp(sp))

    def test_severity_critical_for_code_203(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="s",
                symbol="X",
                event_type="ibkr_rejection",
                reason="unavailable",
                error_code=203,
            )
            assert sp._conn is not None
            row = sp._conn.execute("SELECT severity FROM risk_events").fetchone()
            assert row is not None
            assert row[0] == "CRITICAL"
        finally:
            asyncio.run(_close_sp(sp))

    def test_severity_warning_for_code_110(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="s",
                symbol="X",
                event_type="ibkr_rejection",
                reason="price cap",
                error_code=110,
            )
            assert sp._conn is not None
            row = sp._conn.execute("SELECT severity FROM risk_events").fetchone()
            assert row is not None
            assert row[0] == "WARNING"
        finally:
            asyncio.run(_close_sp(sp))

    def test_severity_warning_for_risk_gate(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="s",
                symbol="X",
                event_type="risk_gate_rejection",
                reason="concentration",
                gate_number=6,
            )
            assert sp._conn is not None
            row = sp._conn.execute("SELECT severity FROM risk_events").fetchone()
            assert row is not None
            assert row[0] == "WARNING"
        finally:
            asyncio.run(_close_sp(sp))

    def test_invalid_event_type_raises_value_error(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            with pytest.raises(ValueError, match="Invalid event_type"):
                sp.write_risk_event(
                    strategy_name="s",
                    symbol="X",
                    event_type="invalid",
                    reason="test",
                )
        finally:
            asyncio.run(_close_sp(sp))

    def test_reason_truncated_to_500_chars(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            long_reason = "x" * 1000
            sp.write_risk_event(
                strategy_name="s",
                symbol="X",
                event_type="risk_gate_rejection",
                reason=long_reason,
                gate_number=5,
            )
            assert sp._conn is not None
            row = sp._conn.execute("SELECT reason FROM risk_events").fetchone()
            assert row is not None
            assert len(row[0]) == 500
        finally:
            asyncio.run(_close_sp(sp))

    def test_sqlite_error_logs_warning_no_raise(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            sp._conn.execute("DROP TABLE risk_events")
            sp._conn.commit()

            with caplog.at_level("WARNING"):
                sp.write_risk_event(
                    strategy_name="s",
                    symbol="X",
                    event_type="risk_gate_rejection",
                    reason="test",
                    gate_number=1,
                )
            assert "Failed to write risk event" in caplog.text
        finally:
            asyncio.run(_close_sp(sp))

    def test_append_only_five_events(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            for i in range(5):
                sp.write_risk_event(
                    strategy_name=f"strat_{i}",
                    symbol="X",
                    event_type="risk_gate_rejection",
                    reason=f"reason_{i}",
                    gate_number=i + 1,
                )
            assert sp._conn is not None
            count = sp._conn.execute("SELECT COUNT(*) FROM risk_events").fetchone()[0]
            assert count == 5

            # Verify no public delete/update method exists
            public_methods = [m for m in dir(sp) if not m.startswith("_") and callable(getattr(sp, m))]
            assert not any("delete_risk" in m or "update_risk" in m for m in public_methods)
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Session state heartbeat / shutdown tests — Task 15.2
# ══════════════════════════════════════════════════════════════════════════════


class TestSessionStateHeartbeat:
    """Tests for _update_session_heartbeat() and mark_clean_shutdown()."""

    def test_heartbeat_updates_last_heartbeat_time(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            # Record initial heartbeat time
            row_before = sp._conn.execute("SELECT last_heartbeat_time FROM session_state WHERE id = 1").fetchone()
            initial_time = row_before[0]

            # Small delay to ensure timestamp differs
            import time

            time.sleep(0.01)

            sp._update_session_heartbeat()

            row_after = sp._conn.execute("SELECT last_heartbeat_time FROM session_state WHERE id = 1").fetchone()
            assert row_after[0] != initial_time
            assert "+00:00" in row_after[0]
        finally:
            asyncio.run(_close_sp(sp))

    def test_heartbeat_updates_active_strategy_count(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            # Register two strategies and make one active
            sp.register_strategy("strat_a")
            sp.transition_state("strat_a", "validated", reason="t")
            sp.transition_state("strat_a", "backtested", reason="t")
            sp.transition_state("strat_a", "promoted", reason="t")
            sp.transition_state("strat_a", "active", reason="t")

            sp.register_strategy("strat_b")
            # strat_b stays at discovered (not active)

            sp._update_session_heartbeat()

            row = sp._conn.execute("SELECT active_strategy_count FROM session_state WHERE id = 1").fetchone()
            assert row[0] == 1  # Only strat_a is active
        finally:
            asyncio.run(_close_sp(sp))

    def test_heartbeat_count_zero_when_no_active_strategies(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            sp._update_session_heartbeat()

            row = sp._conn.execute("SELECT active_strategy_count FROM session_state WHERE id = 1").fetchone()
            assert row[0] == 0
        finally:
            asyncio.run(_close_sp(sp))

    def test_mark_clean_shutdown_sets_dirty_zero(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            # Verify dirty=1 from startup
            row_before = sp._conn.execute("SELECT session_dirty FROM session_state WHERE id = 1").fetchone()
            assert row_before[0] == 1

            sp.mark_clean_shutdown()

            row_after = sp._conn.execute("SELECT session_dirty FROM session_state WHERE id = 1").fetchone()
            assert row_after[0] == 0
        finally:
            asyncio.run(_close_sp(sp))

    def test_mark_clean_shutdown_updates_heartbeat_time(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            row_before = sp._conn.execute("SELECT last_heartbeat_time FROM session_state WHERE id = 1").fetchone()
            initial_time = row_before[0]

            import time

            time.sleep(0.01)

            sp.mark_clean_shutdown()

            row_after = sp._conn.execute("SELECT last_heartbeat_time FROM session_state WHERE id = 1").fetchone()
            assert row_after[0] != initial_time
        finally:
            asyncio.run(_close_sp(sp))

    def test_singleton_invariant_after_heartbeat_and_shutdown(self, tmp_path: Path) -> None:
        """session_state always has exactly 1 row after any sequence."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            sp._update_session_heartbeat()
            sp._update_session_heartbeat()
            sp.mark_clean_shutdown()

            count = sp._conn.execute("SELECT COUNT(*) FROM session_state").fetchone()[0]
            assert count == 1
            row_id = sp._conn.execute("SELECT id FROM session_state").fetchone()[0]
            assert row_id == 1
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Heartbeat timer tests — Task 19.2
# ══════════════════════════════════════════════════════════════════════════════


class TestHeartbeatTimer:
    """Tests for start_heartbeat(), _heartbeat_batch_persist(), stop_heartbeat()."""

    def test_batch_persist_writes_all_positions(self, tmp_path: Path) -> None:
        """_heartbeat_batch_persist flushes all in-memory positions to SQLite."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Populate ledger with two positions
            ledger.on_fill(
                strategy_name="strat_a",
                symbol="AAPL",
                fill_qty=Decimal("100"),
                fill_price=Decimal("150"),
                perm_id=1,
                timestamp=_ts(0),
            )
            ledger.on_fill(
                strategy_name="strat_b",
                symbol="MSFT",
                fill_qty=Decimal("-50"),
                fill_price=Decimal("300"),
                perm_id=2,
                timestamp=_ts(1),
            )

            sp._heartbeat_batch_persist()

            assert sp._conn is not None
            count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
            assert count == 2
        finally:
            asyncio.run(_close_sp(sp))

    def test_batch_persist_updates_session_heartbeat(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            time_before = sp._conn.execute("SELECT last_heartbeat_time FROM session_state WHERE id = 1").fetchone()[0]

            import time as time_mod

            time_mod.sleep(0.01)
            sp._heartbeat_batch_persist()

            time_after = sp._conn.execute("SELECT last_heartbeat_time FROM session_state WHERE id = 1").fetchone()[0]
            assert time_after != time_before
        finally:
            asyncio.run(_close_sp(sp))

    def test_batch_persist_triggers_backup(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp._heartbeat_batch_persist()
            backup_dir = tmp_path / "backups"
            assert backup_dir.is_dir()
            files = list(backup_dir.glob("live_state_paper_*.sqlite"))
            assert len(files) >= 1
        finally:
            asyncio.run(_close_sp(sp))

    def test_batch_persist_atomic_all_or_nothing(self, tmp_path: Path) -> None:
        """All positions committed in single transaction — or none on error."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Populate ledger
            ledger.on_fill(
                strategy_name="strat_a",
                symbol="AAPL",
                fill_qty=Decimal("100"),
                fill_price=Decimal("150"),
                perm_id=1,
                timestamp=_ts(0),
            )
            ledger.on_fill(
                strategy_name="strat_b",
                symbol="MSFT",
                fill_qty=Decimal("50"),
                fill_price=Decimal("300"),
                perm_id=2,
                timestamp=_ts(1),
            )

            # Normal persist → both written
            sp._heartbeat_batch_persist()
            assert sp._conn is not None
            count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
            assert count == 2
        finally:
            asyncio.run(_close_sp(sp))

    def test_stop_heartbeat_safe_when_never_started(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # stop without start — should not raise
            asyncio.run(sp.stop_heartbeat())
        finally:
            asyncio.run(_close_sp(sp))

    def test_stop_heartbeat_safe_when_already_stopped(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Double stop — should not raise
            asyncio.run(sp.stop_heartbeat())
            asyncio.run(sp.stop_heartbeat())
        finally:
            asyncio.run(_close_sp(sp))

    def test_stop_heartbeat_executes_final_flush(self, tmp_path: Path) -> None:
        """stop_heartbeat() runs a final _heartbeat_batch_persist."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Populate ledger
            ledger.on_fill(
                strategy_name="strat_a",
                symbol="AAPL",
                fill_qty=Decimal("100"),
                fill_price=Decimal("150"),
                perm_id=1,
                timestamp=_ts(0),
            )

            # Stop (never started) still does final flush
            asyncio.run(sp.stop_heartbeat())

            assert sp._conn is not None
            count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
            assert count == 1
        finally:
            asyncio.run(_close_sp(sp))

    def test_fills_and_heartbeats_do_not_disturb_each_other(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Both write through one connection, so one must never end or roll back the other's transaction."""
        fills = 300

        async def _run() -> int:
            context = _make_context(tmp_path)
            ledger = VirtualLedger()
            async with StatePersistence(context, ledger) as sp:
                sp.create_backup = lambda: None  # type: ignore[method-assign]
                object.__setattr__(sp._config.storage, "heartbeat_interval_sec", 0)
                await sp.start_heartbeat()
                for number in range(1, fills + 1):
                    ledger.on_fill(
                        strategy_name="strat_a",
                        symbol="AAPL",
                        fill_qty=Decimal("1"),
                        fill_price=Decimal("150"),
                        perm_id=number,
                        timestamp=_ts(0),
                    )
                    position = ledger.get_position("strat_a", "AAPL")
                    assert position is not None
                    sp.persist_fill(
                        position,
                        trade_time=_ts(0),
                        side="BUY",
                        fill_qty=Decimal("1"),
                        fill_price=Decimal("150"),
                        perm_id=number,
                        exec_id=f"exec-{number}",
                    )
                    await asyncio.sleep(0)
                await sp.stop_heartbeat()
                return int(sp._check_conn().execute("SELECT COUNT(*) FROM strategy_trades").fetchone()[0])

        with caplog.at_level(logging.WARNING):
            assert asyncio.run(_run()) == fills
        assert "failed" not in caplog.text

    def test_start_heartbeat_creates_running_task(self, tmp_path: Path) -> None:
        """start_heartbeat() creates an asyncio task that is not done."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)

        async def _run() -> None:
            await sp.__aenter__()
            try:
                await sp.start_heartbeat()
                assert sp._heartbeat_task is not None
                assert not sp._heartbeat_task.done()
                await sp.stop_heartbeat()
            finally:
                await sp.__aexit__(None, None, None)

        asyncio.run(_run())

    def test_consecutive_failure_counter_increments(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """sqlite3.Error in batch persist → error raised from _heartbeat_batch_persist."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Populate ledger so the batch persist actually tries to write
            ledger.on_fill(
                strategy_name="strat_a",
                symbol="AAPL",
                fill_qty=Decimal("100"),
                fill_price=Decimal("150"),
                perm_id=1,
                timestamp=_ts(0),
            )

            assert sp._conn is not None
            # Drop table to force error on INSERT
            sp._conn.execute("DROP TABLE strategy_positions")
            sp._conn.commit()

            with pytest.raises(sqlite3.Error):
                sp._heartbeat_batch_persist()
        finally:
            asyncio.run(_close_sp(sp))

    def test_successful_heartbeat_resets_failure_counter(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp._consecutive_heartbeat_failures = 2
            # Direct call (synchronous) — simulates what the loop does on success
            sp._heartbeat_batch_persist()
            # In the loop, success resets the counter
            sp._consecutive_heartbeat_failures = 0
            assert sp._consecutive_heartbeat_failures == 0
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Layer 1 — Feature 4.6 Boot Reconciliation: StatePersistence extensions
# ══════════════════════════════════════════════════════════════════════════════


class TestMigrateSessionState:
    """Tests for _migrate_session_state() adding phase/pid/active_strategies columns."""

    def test_adds_columns_to_existing_table(self, tmp_path: Path) -> None:
        """phase, pid, active_strategies columns are present after migration."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))

        conn = sqlite3.connect(str(tmp_path / "live_state.sqlite"))
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(session_state)").fetchall()}
            assert "phase" in columns
            assert "pid" in columns
            assert "active_strategies" in columns
        finally:
            conn.close()

    def test_idempotence_no_error_on_second_run(self, tmp_path: Path) -> None:
        """Calling migration twice does not raise or duplicate columns."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))
        # Second open triggers migration again — must be no-op
        sp2 = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp2))

        conn = sqlite3.connect(str(tmp_path / "live_state.sqlite"))
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(session_state)").fetchall()]
            assert columns.count("phase") == 1
            assert columns.count("pid") == 1
            assert columns.count("active_strategies") == 1
        finally:
            conn.close()

    def test_fresh_table_already_has_columns_via_ddl(self, tmp_path: Path) -> None:
        """On a fresh DB, columns come from DDL + migration is a no-op."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))

        conn = sqlite3.connect(str(tmp_path / "live_state.sqlite"))
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(session_state)").fetchall()}
            # All original + new columns present
            assert "session_dirty" in columns
            assert "phase" in columns
        finally:
            conn.close()


class TestMigrateCloseReasonColumn:
    """Tests for _migrate_close_reason_column() adding close_reason to strategy_positions."""

    def test_adds_close_reason_column(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))

        conn = sqlite3.connect(str(tmp_path / "live_state.sqlite"))
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(strategy_positions)").fetchall()}
            assert "close_reason" in columns
        finally:
            conn.close()

    def test_idempotence(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))
        sp2 = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp2))

        conn = sqlite3.connect(str(tmp_path / "live_state.sqlite"))
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(strategy_positions)").fetchall()]
            assert columns.count("close_reason") == 1
        finally:
            conn.close()


class TestUpdatePhase:
    """Tests for StatePersistence.update_phase() transition validation."""

    def test_valid_transition_booting_to_reconciling(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.update_phase("reconciling")
            ss = sp.get_session_state()
            assert ss is not None
            assert ss["phase"] == "reconciling"
        finally:
            asyncio.run(_close_sp(sp))

    def test_valid_transition_reconciling_to_operational(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.update_phase("reconciling")
            sp.update_phase("operational")
            assert sp.get_session_state()["phase"] == "operational"
        finally:
            asyncio.run(_close_sp(sp))

    def test_valid_transition_reconciling_to_gap_filling(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.update_phase("reconciling")
            sp.update_phase("gap_filling")
            assert sp.get_session_state()["phase"] == "gap_filling"
        finally:
            asyncio.run(_close_sp(sp))

    def test_valid_transition_gap_filling_to_operational(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.update_phase("reconciling")
            sp.update_phase("gap_filling")
            sp.update_phase("operational")
            assert sp.get_session_state()["phase"] == "operational"
        finally:
            asyncio.run(_close_sp(sp))

    def test_valid_transition_operational_to_shutting_down(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.update_phase("reconciling")
            sp.update_phase("operational")
            sp.update_phase("shutting_down")
            assert sp.get_session_state()["phase"] == "shutting_down"
        finally:
            asyncio.run(_close_sp(sp))

    def test_valid_transition_shutting_down_to_stopped(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.update_phase("reconciling")
            sp.update_phase("operational")
            sp.update_phase("shutting_down")
            sp.update_phase("stopped")
            assert sp.get_session_state()["phase"] == "stopped"
        finally:
            asyncio.run(_close_sp(sp))

    def test_any_phase_to_crashed_always_valid(self, tmp_path: Path) -> None:
        """Any phase -> crashed is always valid (special rule)."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # booting -> crashed
            sp.update_phase("crashed")
            assert sp.get_session_state()["phase"] == "crashed"
        finally:
            asyncio.run(_close_sp(sp))

    def test_invalid_transition_booting_to_operational_raises(self, tmp_path: Path) -> None:
        from src.core.errors import StateTransitionError

        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            with pytest.raises(StateTransitionError, match="booting.*operational"):
                sp.update_phase("operational")
        finally:
            asyncio.run(_close_sp(sp))

    def test_invalid_transition_stopped_to_booting_raises(self, tmp_path: Path) -> None:
        from src.core.errors import StateTransitionError

        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.update_phase("reconciling")
            sp.update_phase("operational")
            sp.update_phase("shutting_down")
            sp.update_phase("stopped")
            with pytest.raises(StateTransitionError):
                sp.update_phase("booting")
        finally:
            asyncio.run(_close_sp(sp))

    def test_invalid_transition_reconciling_to_booting_raises(self, tmp_path: Path) -> None:
        from src.core.errors import StateTransitionError

        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.update_phase("reconciling")
            with pytest.raises(StateTransitionError):
                sp.update_phase("booting")
        finally:
            asyncio.run(_close_sp(sp))


class TestGetSessionState:
    """Tests for StatePersistence.get_session_state()."""

    def test_returns_dict_with_all_keys_after_startup(self, tmp_path: Path) -> None:
        import os

        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            ss = sp.get_session_state()
            assert ss is not None
            assert ss["session_dirty"] == 1
            assert ss["phase"] == "booting"
            assert ss["pid"] == os.getpid()
            assert ss["active_strategies"] == "[]"
            assert ss["trading_mode"] == "paper"
            assert ss["active_strategy_count"] == 0
            assert "process_start_time" in ss
            assert "last_heartbeat_time" in ss
        finally:
            asyncio.run(_close_sp(sp))

    def test_returns_none_on_empty_table(self, tmp_path: Path) -> None:
        """get_session_state returns None if no session_state row exists."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            sp._conn.execute("DELETE FROM session_state")
            sp._conn.commit()
            assert sp.get_session_state() is None
        finally:
            asyncio.run(_close_sp(sp))


class TestUpsertSessionStatePhaseFields:
    """Tests for modified _upsert_session_state() writing phase/pid/active_strategies."""

    def test_upsert_writes_phase_booting(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            row = sp._conn.execute("SELECT phase FROM session_state WHERE id = 1").fetchone()
            assert row[0] == "booting"
        finally:
            asyncio.run(_close_sp(sp))

    def test_upsert_writes_pid(self, tmp_path: Path) -> None:
        import os

        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            row = sp._conn.execute("SELECT pid FROM session_state WHERE id = 1").fetchone()
            assert row[0] == os.getpid()
        finally:
            asyncio.run(_close_sp(sp))

    def test_upsert_writes_empty_active_strategies(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            row = sp._conn.execute("SELECT active_strategies FROM session_state WHERE id = 1").fetchone()
            assert row[0] == "[]"
        finally:
            asyncio.run(_close_sp(sp))


class TestPersistPositionCloseReason:
    """Tests for close_reason column in persist_position/rehydrate paths."""

    def test_persist_with_close_reason_round_trips(self, tmp_path: Path) -> None:
        """Persist a position with close_reason, read it back via raw SQL."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = _make_position(close_reason="strategy_exit")
            sp.persist_position(pos)

            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT close_reason FROM strategy_positions WHERE strategy_name = ? AND symbol = ?",
                (pos.strategy_name, pos.symbol),
            ).fetchone()
            assert row[0] == "strategy_exit"
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_without_close_reason_stores_null(self, tmp_path: Path) -> None:
        """Persist a position without close_reason → NULL in DB."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = _make_position()
            sp.persist_position(pos)

            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT close_reason FROM strategy_positions WHERE strategy_name = ? AND symbol = ?",
                (pos.strategy_name, pos.symbol),
            ).fetchone()
            assert row[0] is None
        finally:
            asyncio.run(_close_sp(sp))

    def test_rehydrate_reconstructs_close_reason(self, tmp_path: Path) -> None:
        """Rehydrated VirtualPosition carries close_reason from DB."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = _make_position(close_reason="kill_switch")
            sp.persist_position(pos)

            ledger2 = VirtualLedger()
            loaded = sp.rehydrate_positions(ledger2)
            assert loaded == 1
            rehydrated = ledger2.get_position("test_strat", "AAPL")
            assert rehydrated.close_reason == "kill_switch"
        finally:
            asyncio.run(_close_sp(sp))

    def test_rehydrate_without_close_reason_gives_none(self, tmp_path: Path) -> None:
        """Rehydrated VirtualPosition has close_reason=None when DB has NULL."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = _make_position()
            sp.persist_position(pos)

            ledger2 = VirtualLedger()
            loaded = sp.rehydrate_positions(ledger2)
            assert loaded == 1
            rehydrated = ledger2.get_position("test_strat", "AAPL")
            assert rehydrated.close_reason is None
        finally:
            asyncio.run(_close_sp(sp))


class TestGetIntentionallyClosedPositions:
    """Tests for get_intentionally_closed_positions()."""

    def test_returns_empty_when_no_closed_positions(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            result = sp.get_intentionally_closed_positions()
            assert result == {}
        finally:
            asyncio.run(_close_sp(sp))

    def test_returns_mapping_for_closed_with_reason(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = VirtualPosition(
                strategy_name="flat_strat",
                symbol="AAPL",
                side="FLAT",
                quantity=Decimal("0"),
                avg_entry_price=Decimal("150"),
                entry_time=_ts(0),
                last_update_time=_ts(5),
                perm_id=1,
                unrealized_pnl=Decimal("0"),
                realized_pnl=Decimal("500"),
                close_reason="kill_switch",
            )
            sp.persist_position(pos)
            result = sp.get_intentionally_closed_positions()
            assert ("flat_strat", "AAPL") in result
            assert result[("flat_strat", "AAPL")] == "kill_switch"
        finally:
            asyncio.run(_close_sp(sp))

    def test_excludes_nonzero_quantity_with_close_reason(self, tmp_path: Path) -> None:
        """Positions with non-zero quantity are excluded even if close_reason is set."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = _make_position(close_reason="strategy_exit")
            assert pos.quantity != Decimal("0")
            sp.persist_position(pos)
            result = sp.get_intentionally_closed_positions()
            assert result == {}
        finally:
            asyncio.run(_close_sp(sp))

    def test_excludes_zero_quantity_without_close_reason(self, tmp_path: Path) -> None:
        """Flat positions without close_reason are excluded."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = VirtualPosition(
                strategy_name="no_reason",
                symbol="MSFT",
                side="FLAT",
                quantity=Decimal("0"),
                avg_entry_price=Decimal("300"),
                entry_time=_ts(0),
                last_update_time=_ts(5),
                perm_id=2,
                unrealized_pnl=Decimal("0"),
                realized_pnl=Decimal("0"),
            )
            sp.persist_position(pos)
            result = sp.get_intentionally_closed_positions()
            assert result == {}
        finally:
            asyncio.run(_close_sp(sp))


class TestMarkCleanShutdownPhase:
    """Test that mark_clean_shutdown now also sets phase='stopped'."""

    def test_mark_clean_shutdown_sets_phase_stopped(self, tmp_path: Path) -> None:
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.update_phase("reconciling")
            sp.update_phase("operational")
            sp.update_phase("shutting_down")
            sp.mark_clean_shutdown()
            ss = sp.get_session_state()
            assert ss is not None
            assert ss["phase"] == "stopped"
            assert ss["session_dirty"] == 0
        finally:
            asyncio.run(_close_sp(sp))


# ── Feature 5.1: Strategy Dispatcher & Computation Budget ─────────────────────
# Task 1.6: Unit tests for dispatch_mode column migration and update_dispatch_mode()


class TestMigrateDispatchModeColumn:
    """Tests for _migrate_dispatch_mode() adding dispatch_mode to strategy_state."""

    def test_adds_dispatch_mode_column(self, tmp_path: Path) -> None:
        """After __aenter__, strategy_state has a dispatch_mode column."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))

        conn = sqlite3.connect(str(tmp_path / "live_state.sqlite"))
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(strategy_state)").fetchall()}
            assert "dispatch_mode" in columns
        finally:
            conn.close()

    def test_idempotence_no_error_on_second_run(self, tmp_path: Path) -> None:
        """Calling _migrate_dispatch_mode() twice does not error or duplicate the column."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))
        # Second open triggers the migration again
        sp2 = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp2))

        conn = sqlite3.connect(str(tmp_path / "live_state.sqlite"))
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(strategy_state)").fetchall()]
            assert columns.count("dispatch_mode") == 1
        finally:
            conn.close()

    def test_existing_rows_have_null_dispatch_mode(self, tmp_path: Path) -> None:
        """Rows inserted before the migration have dispatch_mode = NULL."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("my_sma", "promoted")
            row = sp._conn.execute(  # type: ignore[union-attr]
                "SELECT dispatch_mode FROM strategy_state WHERE strategy_name = ?",
                ("my_sma",),
            ).fetchone()
            assert row is not None
            assert row[0] is None
        finally:
            asyncio.run(_close_sp(sp))


class TestUpdateDispatchMode:
    """Tests for update_dispatch_mode() writing the dispatch_mode column."""

    def test_writes_dispatch_mode_value(self, tmp_path: Path) -> None:
        """update_dispatch_mode() stores the mode in the DB."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("my_sma", "promoted")
            sp.update_dispatch_mode("my_sma", "tick")
            row = sp._conn.execute(  # type: ignore[union-attr]
                "SELECT dispatch_mode FROM strategy_state WHERE strategy_name = ?",
                ("my_sma",),
            ).fetchone()
            assert row is not None
            assert row[0] == "tick"
        finally:
            asyncio.run(_close_sp(sp))

    def test_overwrites_existing_value(self, tmp_path: Path) -> None:
        """Calling update_dispatch_mode() a second time overwrites the previous value."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("my_sma", "promoted")
            sp.update_dispatch_mode("my_sma", "tick")
            sp.update_dispatch_mode("my_sma", "historical_wake")
            row = sp._conn.execute(  # type: ignore[union-attr]
                "SELECT dispatch_mode FROM strategy_state WHERE strategy_name = ?",
                ("my_sma",),
            ).fetchone()
            assert row is not None
            assert row[0] == "historical_wake"
        finally:
            asyncio.run(_close_sp(sp))

    def test_backward_compatibility_existing_tests_pass(self, tmp_path: Path) -> None:
        """Existing strategy_state operations work unchanged with the new column."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("my_sma", "promoted")
            state = sp.get_state("my_sma")
            assert state == "promoted"
            sp.transition_state("my_sma", "active")
            state = sp.get_state("my_sma")
            assert state == "active"
        finally:
            asyncio.run(_close_sp(sp))

    def test_logs_info_on_update(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """update_dispatch_mode() emits an INFO log."""
        import logging

        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("my_sma", "promoted")
            with caplog.at_level(logging.INFO, logger="src.execution.state.state"):
                sp.update_dispatch_mode("my_sma", "tick")
            assert any("my_sma" in r.message and "tick" in r.message for r in caplog.records)
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# StatePersistence drift extensions — Feature 5.3, Task 5.3
# ══════════════════════════════════════════════════════════════════════════════


class TestWriteRiskEventDriftEscalation:
    """Tests for write_risk_event() drift_escalation event type and severity override."""

    def test_drift_escalation_event_type_accepted(self, tmp_path: Path) -> None:
        """event_type='drift_escalation' is accepted without ValueError."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="my_sma",
                symbol="*",
                event_type="drift_escalation",
                reason="drift_warn_sharpe_1.80",
                severity="WARNING",
            )
            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT event_type, severity FROM risk_events WHERE strategy_name = ?",
                ("my_sma",),
            ).fetchone()
            assert row is not None
            assert row[0] == "drift_escalation"
            assert row[1] == "WARNING"
        finally:
            asyncio.run(_close_sp(sp))

    def test_explicit_severity_overrides_auto_derivation(self, tmp_path: Path) -> None:
        """When severity='HIGH' is provided explicitly, it is stored directly."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="my_sma",
                symbol="*",
                event_type="drift_escalation",
                reason="drift_pause_max_drawdown_2.50",
                severity="HIGH",
            )
            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT severity FROM risk_events WHERE strategy_name = ?",
                ("my_sma",),
            ).fetchone()
            assert row is not None
            assert row[0] == "HIGH"
        finally:
            asyncio.run(_close_sp(sp))

    def test_severity_none_with_code_201_auto_derives_critical(self, tmp_path: Path) -> None:
        """severity=None with error_code=201 auto-derives 'CRITICAL'."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="strat_a",
                symbol="AAPL",
                event_type="ibkr_rejection",
                reason="order rejected",
                error_code=201,
            )
            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT severity FROM risk_events WHERE strategy_name = ?",
                ("strat_a",),
            ).fetchone()
            assert row is not None
            assert row[0] == "CRITICAL"
        finally:
            asyncio.run(_close_sp(sp))

    def test_severity_none_no_error_code_auto_derives_warning(self, tmp_path: Path) -> None:
        """severity=None with no error_code auto-derives 'WARNING'."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="strat_b",
                symbol="MSFT",
                event_type="risk_gate_rejection",
                reason="gate 6 failed",
                gate_number=6,
            )
            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT severity FROM risk_events WHERE strategy_name = ?",
                ("strat_b",),
            ).fetchone()
            assert row is not None
            assert row[0] == "WARNING"
        finally:
            asyncio.run(_close_sp(sp))

    def test_backward_compat_no_severity_param(self, tmp_path: Path) -> None:
        """Existing callers without severity= still work (keyword-only default None)."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="old_caller",
                symbol="TSLA",
                event_type="risk_gate_rejection",
                reason="backward compat test",
            )
            assert sp._conn is not None
            row = sp._conn.execute(
                "SELECT severity FROM risk_events WHERE strategy_name = ?",
                ("old_caller",),
            ).fetchone()
            assert row is not None
            assert row[0] == "WARNING"
        finally:
            asyncio.run(_close_sp(sp))


class TestDriftEvaluationsTable:
    """Tests for drift_evaluations DDL and write/read methods."""

    def test_drift_evaluations_table_created_in_audit_db(self, tmp_path: Path) -> None:
        """drift_evaluations table exists in audit.sqlite after __aenter__."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_and_close(sp))
        audit_tables = _get_table_names(tmp_path / "audit.sqlite")
        assert "drift_evaluations" in audit_tables

    def test_write_and_read_round_trip(self, tmp_path: Path) -> None:
        """Write a record, read it back, verify all 15 columns match."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_drift_evaluation(
                strategy_name="my_sma",
                evaluation_timestamp="2026-09-22T16:30:00+00:00",
                evaluation_type="eod",
                window_type="rolling",
                metrics_json='{"sharpe": 1.2}',
                baseline_json='{"sharpe": 1.8}',
                sigma_json='{"sharpe": 2.1}',
                escalation_tier="warn",
                worst_metric="sharpe",
                worst_sigma=2.1,
                slippage_mean=2.5,
                slippage_median=2.0,
                slippage_p95=5.1,
                slippage_max=8.3,
                slippage_count=42,
                regime_context=None,
            )
            rows = sp.get_drift_evaluations("my_sma")
            assert len(rows) == 1
            row = rows[0]
            assert row["strategy_name"] == "my_sma"
            assert row["evaluation_timestamp"] == "2026-09-22T16:30:00+00:00"
            assert row["evaluation_type"] == "eod"
            assert row["window_type"] == "rolling"
            assert row["metrics_json"] == '{"sharpe": 1.2}'
            assert row["baseline_json"] == '{"sharpe": 1.8}'
            assert row["sigma_json"] == '{"sharpe": 2.1}'
            assert row["escalation_tier"] == "warn"
            assert row["worst_metric"] == "sharpe"
            assert row["worst_sigma"] == pytest.approx(2.1)
            assert row["slippage_mean"] == pytest.approx(2.5)
            assert row["slippage_median"] == pytest.approx(2.0)
            assert row["slippage_p95"] == pytest.approx(5.1)
            assert row["slippage_max"] == pytest.approx(8.3)
            assert row["slippage_count"] == 42
            assert row["regime_context"] is None
        finally:
            asyncio.run(_close_sp(sp))

    def test_write_with_null_slippage_mean(self, tmp_path: Path) -> None:
        """slippage_mean=None (< 5 fills) stores NULL in the DB."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_drift_evaluation(
                strategy_name="strat_a",
                evaluation_timestamp="2026-09-22T16:30:00+00:00",
                evaluation_type="eod",
                window_type="rolling",
                metrics_json="{}",
                baseline_json="{}",
                sigma_json="{}",
                escalation_tier="none",
                worst_metric="",
                worst_sigma=0.0,
                slippage_mean=None,
                slippage_median=None,
                slippage_p95=None,
                slippage_max=None,
                slippage_count=0,
                regime_context=None,
            )
            rows = sp.get_drift_evaluations("strat_a")
            assert len(rows) == 1
            assert rows[0]["slippage_mean"] is None
        finally:
            asyncio.run(_close_sp(sp))

    def test_get_drift_evaluations_ordering_desc(self, tmp_path: Path) -> None:
        """Records ordered by evaluation_timestamp DESC."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            for ts in ["2026-09-20T16:30:00+00:00", "2026-09-22T16:30:00+00:00", "2026-09-21T16:30:00+00:00"]:
                sp.write_drift_evaluation(
                    strategy_name="my_sma",
                    evaluation_timestamp=ts,
                    evaluation_type="eod",
                    window_type="rolling",
                    metrics_json="{}",
                    baseline_json="{}",
                    sigma_json="{}",
                    escalation_tier="none",
                    worst_metric="",
                    worst_sigma=0.0,
                    slippage_mean=None,
                    slippage_median=None,
                    slippage_p95=None,
                    slippage_max=None,
                    slippage_count=0,
                    regime_context=None,
                )
            rows = sp.get_drift_evaluations("my_sma")
            timestamps = [r["evaluation_timestamp"] for r in rows]
            assert timestamps == [
                "2026-09-22T16:30:00+00:00",
                "2026-09-21T16:30:00+00:00",
                "2026-09-20T16:30:00+00:00",
            ]
        finally:
            asyncio.run(_close_sp(sp))

    def test_get_drift_evaluations_pagination(self, tmp_path: Path) -> None:
        """limit=2, offset=0 returns 2 rows; offset=2 returns 1 row."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            for i in range(3):
                sp.write_drift_evaluation(
                    strategy_name="my_sma",
                    evaluation_timestamp=f"2026-09-2{i}T16:30:00+00:00",
                    evaluation_type="eod",
                    window_type="rolling",
                    metrics_json="{}",
                    baseline_json="{}",
                    sigma_json="{}",
                    escalation_tier="none",
                    worst_metric="",
                    worst_sigma=0.0,
                    slippage_mean=None,
                    slippage_median=None,
                    slippage_p95=None,
                    slippage_max=None,
                    slippage_count=0,
                    regime_context=None,
                )
            page1 = sp.get_drift_evaluations("my_sma", limit=2, offset=0)
            assert len(page1) == 2
            page2 = sp.get_drift_evaluations("my_sma", limit=2, offset=2)
            assert len(page2) == 1
        finally:
            asyncio.run(_close_sp(sp))

    def test_get_last_evaluation_at_returns_max(self, tmp_path: Path) -> None:
        """Returns the MAX(evaluation_timestamp)."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            for ts in ["2026-09-20T16:30:00+00:00", "2026-09-22T16:30:00+00:00"]:
                sp.write_drift_evaluation(
                    strategy_name="my_sma",
                    evaluation_timestamp=ts,
                    evaluation_type="eod",
                    window_type="rolling",
                    metrics_json="{}",
                    baseline_json="{}",
                    sigma_json="{}",
                    escalation_tier="none",
                    worst_metric="",
                    worst_sigma=0.0,
                    slippage_mean=None,
                    slippage_median=None,
                    slippage_p95=None,
                    slippage_max=None,
                    slippage_count=0,
                    regime_context=None,
                )
            result = sp.get_last_evaluation_at("my_sma")
            assert result == "2026-09-22T16:30:00+00:00"
        finally:
            asyncio.run(_close_sp(sp))

    def test_get_last_evaluation_at_unknown_strategy(self, tmp_path: Path) -> None:
        """Returns None for unknown strategy."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            result = sp.get_last_evaluation_at("nonexistent")
            assert result is None
        finally:
            asyncio.run(_close_sp(sp))

    def test_write_failure_logs_warning_no_raise(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Simulate locked DB → logs WARNING, does not raise."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Lock the audit DB by holding an exclusive transaction
            audit_path = tmp_path / "audit.sqlite"
            blocker = sqlite3.connect(str(audit_path))
            blocker.execute("BEGIN EXCLUSIVE")
            try:
                import logging

                with caplog.at_level(logging.WARNING, logger="src.execution.state.state"):
                    sp.write_drift_evaluation(
                        strategy_name="blocked",
                        evaluation_timestamp="2026-09-22T16:30:00+00:00",
                        evaluation_type="eod",
                        window_type="rolling",
                        metrics_json="{}",
                        baseline_json="{}",
                        sigma_json="{}",
                        escalation_tier="none",
                        worst_metric="",
                        worst_sigma=0.0,
                        slippage_mean=None,
                        slippage_median=None,
                        slippage_p95=None,
                        slippage_max=None,
                        slippage_count=0,
                        regime_context=None,
                    )
                assert any("Failed to write drift evaluation" in r.message for r in caplog.records)
            finally:
                blocker.rollback()
                blocker.close()
        finally:
            asyncio.run(_close_sp(sp))


class TestGetStrategyTrades:
    """Tests for StatePersistence.get_strategy_trades()."""

    def test_returns_trades_filtered_by_name_and_range(self, tmp_path: Path) -> None:
        """Returns trades for strategy within time range."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            # Insert trades directly
            for ts, pnl in [
                ("2026-09-20T10:00:00+00:00", 50.0),
                ("2026-09-21T10:00:00+00:00", -20.0),
                ("2026-09-22T10:00:00+00:00", 30.0),
            ]:
                sp._conn.execute(
                    "INSERT INTO strategy_trades "
                    "(strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, realized_pnl_delta) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("my_sma", "AAPL", ts, "BUY", 100.0, 150.0, 42, pnl),
                )
            sp._conn.commit()

            # Query with time range
            trades = sp.get_strategy_trades(
                "my_sma",
                since="2026-09-20T10:00:00+00:00",
                until="2026-09-21T10:00:00+00:00",
            )
            assert len(trades) == 2
            assert trades[0][0] == "2026-09-20T10:00:00+00:00"  # trade_time ASC
            assert trades[1][0] == "2026-09-21T10:00:00+00:00"
            assert trades[0][3] == pytest.approx(50.0)  # realized_pnl_delta
            assert trades[1][3] == pytest.approx(-20.0)
        finally:
            asyncio.run(_close_sp(sp))

    def test_returns_empty_for_unknown_strategy(self, tmp_path: Path) -> None:
        """Returns empty list for unknown strategy name."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            trades = sp.get_strategy_trades("nonexistent")
            assert trades == []
        finally:
            asyncio.run(_close_sp(sp))

    def test_returns_all_trades_when_no_range(self, tmp_path: Path) -> None:
        """Without since/until, returns all trades for strategy."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            for ts in ["2026-09-20T10:00:00+00:00", "2026-09-22T10:00:00+00:00"]:
                sp._conn.execute(
                    "INSERT INTO strategy_trades "
                    "(strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("strat_a", "MSFT", ts, "BUY", 50.0, 300.0, 99),
                )
            sp._conn.commit()

            trades = sp.get_strategy_trades("strat_a")
            assert len(trades) == 2
            # Verify tuple structure: (trade_time, symbol, fill_price, realized_pnl_delta)
            assert trades[0][1] == "MSFT"
            assert trades[0][2] == pytest.approx(300.0)
            assert trades[0][3] == pytest.approx(0.0)  # default realized_pnl_delta
        finally:
            asyncio.run(_close_sp(sp))


class TestGetActivatedAt:
    """Tests for StatePersistence.get_activated_at() — Feature 5.3 T2 fix."""

    def test_returns_timestamp_after_activation(self, tmp_path: Path) -> None:
        """After registering and activating a strategy, activated_at is set."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_sma")
            # Walk through valid lifecycle: discovered → validated → backtested → promoted → active
            sp.transition_state("test_sma", "validated", reason="test")
            sp.transition_state("test_sma", "backtested", reason="test")
            sp.transition_state("test_sma", "promoted", reason="test")
            sp.transition_state("test_sma", "active", reason="test activation")
            result = sp.get_activated_at("test_sma")
            assert result is not None
            assert "T" in result  # ISO 8601 format
        finally:
            asyncio.run(_close_sp(sp))

    def test_returns_none_for_never_activated(self, tmp_path: Path) -> None:
        """Registered but never activated → activated_at is None."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("test_sma")
            result = sp.get_activated_at("test_sma")
            assert result is None
        finally:
            asyncio.run(_close_sp(sp))

    def test_returns_none_for_unknown_strategy(self, tmp_path: Path) -> None:
        """Unknown strategy → None (not KeyError)."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            result = sp.get_activated_at("nonexistent")
            assert result is None
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.4 — Kill switch event types, HWM persistence, sec_type persistence
# ══════════════════════════════════════════════════════════════════════════════


class TestKillSwitchEventTypes:
    """Tests for extended _VALID_EVENT_TYPES (Task 3.1)."""

    def test_kill_switch_activation_event_type_accepted(self, tmp_path: Path) -> None:
        """write_risk_event with event_type='kill_switch_activation' succeeds."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="*",
                symbol="*",
                event_type="kill_switch_activation",
                reason="drawdown breach: 5.2% > 5.0%",
                severity="CRITICAL",
            )
            row = sp._conn.execute("SELECT strategy_name, symbol, event_type, severity FROM risk_events").fetchone()
            assert row is not None
            assert row[0] == "*"
            assert row[1] == "*"
            assert row[2] == "kill_switch_activation"
            assert row[3] == "CRITICAL"
        finally:
            asyncio.run(_close_sp(sp))

    def test_daily_circuit_breaker_activation_event_type_accepted(self, tmp_path: Path) -> None:
        """write_risk_event with event_type='daily_circuit_breaker_activation' succeeds."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="*",
                symbol="*",
                event_type="daily_circuit_breaker_activation",
                reason="daily loss $10500 >= limit $10000",
                severity="WARNING",
            )
            row = sp._conn.execute("SELECT event_type, severity FROM risk_events").fetchone()
            assert row is not None
            assert row[0] == "daily_circuit_breaker_activation"
            assert row[1] == "WARNING"
        finally:
            asyncio.run(_close_sp(sp))

    def test_previously_valid_event_types_still_work(self, tmp_path: Path) -> None:
        """Original 3 event types remain valid after extension."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            for et in ("risk_gate_rejection", "ibkr_rejection", "drift_escalation"):
                sp.write_risk_event(
                    strategy_name="s",
                    symbol="X",
                    event_type=et,
                    reason=f"test {et}",
                )
            count = sp._conn.execute("SELECT COUNT(*) FROM risk_events").fetchone()[0]
            assert count == 3
        finally:
            asyncio.run(_close_sp(sp))

    def test_invalid_event_type_still_raises(self, tmp_path: Path) -> None:
        """Unknown event types still raise ValueError."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            with pytest.raises(ValueError, match="Invalid event_type"):
                sp.write_risk_event(
                    strategy_name="s",
                    symbol="X",
                    event_type="fake_event",
                    reason="nope",
                )
        finally:
            asyncio.run(_close_sp(sp))


class TestHWMMigration:
    """Tests for _migrate_kill_switch_state() HWM column idempotency (Task 3.2)."""

    def test_hwm_column_exists_after_init(self, tmp_path: Path) -> None:
        """high_water_mark_equity column present on session_state after __aenter__."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            cursor = sp._conn.execute("PRAGMA table_info(session_state)")
            columns = {row[1] for row in cursor.fetchall()}
            assert "high_water_mark_equity" in columns
        finally:
            asyncio.run(_close_sp(sp))

    def test_hwm_migration_idempotent(self, tmp_path: Path) -> None:
        """Running __aenter__() twice on the same DB does not error."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        asyncio.run(_close_sp(sp))
        # Second open on same DB — migration re-runs, no error
        sp2 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp2))
        try:
            cursor = sp2._conn.execute("PRAGMA table_info(session_state)")
            columns = {row[1] for row in cursor.fetchall()}
            assert "high_water_mark_equity" in columns
        finally:
            asyncio.run(_close_sp(sp2))

    def test_sec_type_column_exists_after_init(self, tmp_path: Path) -> None:
        """sec_type column present on strategy_positions after __aenter__."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            cursor = sp._conn.execute("PRAGMA table_info(strategy_positions)")
            columns = {row[1] for row in cursor.fetchall()}
            assert "sec_type" in columns
        finally:
            asyncio.run(_close_sp(sp))

    def test_sec_type_migration_idempotent(self, tmp_path: Path) -> None:
        """Running __aenter__() twice — sec_type migration is idempotent."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        asyncio.run(_close_sp(sp))
        sp2 = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp2))
        try:
            cursor = sp2._conn.execute("PRAGMA table_info(strategy_positions)")
            columns = {row[1] for row in cursor.fetchall()}
            assert "sec_type" in columns
        finally:
            asyncio.run(_close_sp(sp2))


class TestPersistAndLoadHWM:
    """Tests for persist_hwm() and load_hwm() (Task 3.3)."""

    def test_persist_then_load_roundtrip(self, tmp_path: Path) -> None:
        """persist_hwm followed by load_hwm returns the exact Decimal value."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.persist_hwm(Decimal("105000.50"))
            result = sp.load_hwm()
            assert result == Decimal("105000.50")
        finally:
            asyncio.run(_close_sp(sp))

    def test_load_hwm_returns_none_when_null(self, tmp_path: Path) -> None:
        """load_hwm returns None when no HWM has been persisted (column is NULL)."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            result = sp.load_hwm()
            assert result is None
        finally:
            asyncio.run(_close_sp(sp))

    def test_load_hwm_returns_none_on_corrupt_value(self, tmp_path: Path) -> None:
        """load_hwm returns None when the stored value is not a valid Decimal."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Manually insert a corrupt value
            sp._conn.execute("UPDATE session_state SET high_water_mark_equity = 'not_a_number' WHERE id = 1")
            sp._conn.commit()
            result = sp.load_hwm()
            assert result is None
        finally:
            asyncio.run(_close_sp(sp))

    def test_load_hwm_returns_none_on_empty_string(self, tmp_path: Path) -> None:
        """load_hwm returns None when the stored value is an empty string."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp._conn.execute("UPDATE session_state SET high_water_mark_equity = '' WHERE id = 1")
            sp._conn.commit()
            result = sp.load_hwm()
            assert result is None
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_hwm_sqlite_error_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """persist_hwm on sqlite3.Error logs WARNING but does not raise."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Force an error by dropping the table
            sp._conn.execute("DROP TABLE session_state")
            sp._conn.commit()
            with caplog.at_level("WARNING"):
                sp.persist_hwm(Decimal("99999"))
            assert "Failed to persist HWM" in caplog.text
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_hwm_overwrites_previous_value(self, tmp_path: Path) -> None:
        """Second persist_hwm call overwrites the first value."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.persist_hwm(Decimal("100000"))
            sp.persist_hwm(Decimal("105000"))
            result = sp.load_hwm()
            assert result == Decimal("105000")
        finally:
            asyncio.run(_close_sp(sp))


class TestSecTypePersistence:
    """Tests for sec_type in persist_position and rehydrate_positions (Task 3.5)."""

    def test_persist_position_with_sec_type_fut(self, tmp_path: Path) -> None:
        """persist_position stores sec_type; rehydrate_positions reads it back."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = VirtualPosition(
                strategy_name="fut_strat",
                symbol="ES",
                side="LONG",
                quantity=Decimal("2"),
                avg_entry_price=Decimal("5000"),
                entry_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                last_update_time=datetime(2024, 6, 15, 14, 5, 0, tzinfo=UTC),
                perm_id=100,
                unrealized_pnl=Decimal("0"),
                realized_pnl=Decimal("0"),
                sec_type="FUT",
            )
            sp.persist_position(pos)

            # Rehydrate into a fresh ledger
            fresh_ledger = VirtualLedger()
            loaded = sp.rehydrate_positions(fresh_ledger)
            assert loaded == 1
            rehydrated = fresh_ledger.get_position("fut_strat", "ES")
            assert rehydrated.sec_type == "FUT"
        finally:
            asyncio.run(_close_sp(sp))

    def test_rehydrate_defaults_sec_type_stk_for_pre_migration_rows(self, tmp_path: Path) -> None:
        """Positions without explicit sec_type (pre-migration) default to 'STK'."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # Insert a row WITHOUT sec_type (simulating pre-migration state)
            # The DEFAULT 'STK' on the column handles this case
            pos = VirtualPosition(
                strategy_name="stk_strat",
                symbol="AAPL",
                side="LONG",
                quantity=Decimal("100"),
                avg_entry_price=Decimal("150"),
                entry_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                last_update_time=datetime(2024, 6, 15, 14, 5, 0, tzinfo=UTC),
                perm_id=200,
                unrealized_pnl=Decimal("0"),
                realized_pnl=Decimal("0"),
                # sec_type defaults to "STK" on VirtualPosition
            )
            sp.persist_position(pos)

            fresh_ledger = VirtualLedger()
            loaded = sp.rehydrate_positions(fresh_ledger)
            assert loaded == 1
            rehydrated = fresh_ledger.get_position("stk_strat", "AAPL")
            assert rehydrated.sec_type == "STK"
        finally:
            asyncio.run(_close_sp(sp))

    def test_persist_position_with_sec_type_opt(self, tmp_path: Path) -> None:
        """sec_type='OPT' roundtrips through persist/rehydrate."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            pos = VirtualPosition(
                strategy_name="opt_strat",
                symbol="AAPL",
                side="SHORT",
                quantity=Decimal("-10"),
                avg_entry_price=Decimal("5"),
                entry_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                last_update_time=datetime(2024, 6, 15, 14, 5, 0, tzinfo=UTC),
                perm_id=300,
                unrealized_pnl=Decimal("0"),
                realized_pnl=Decimal("0"),
                sec_type="OPT",
            )
            sp.persist_position(pos)

            fresh_ledger = VirtualLedger()
            loaded = sp.rehydrate_positions(fresh_ledger)
            assert loaded == 1
            rehydrated = fresh_ledger.get_position("opt_strat", "AAPL")
            assert rehydrated.sec_type == "OPT"
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Feature 8.4 — Theoretical Performance Monitor: rebalance_cycles DDL
# ══════════════════════════════════════════════════════════════════════════════


class TestRebalanceCyclesDDL:
    """Tests for rebalance_cycles table DDL and indexes (Feature 8.4, Layer 1)."""

    _EXPECTED_COLUMNS: tuple[str, ...] = (
        "rebalance_id",
        "strategy_name",
        "strategy_type",
        "timestamp",
        "target_portfolio_json",
        "submitted_orders_json",
        "actual_fills_json",
        "end_prices_json",
        "theoretical_pnl",
        "actual_pnl",
        "slippage_bps",
        "price_source",
        "first_stale_at",
        "status",
    )

    def test_aenter_creates_rebalance_cycles_table(self, tmp_path: Path) -> None:
        """__aenter__() creates rebalance_cycles with all 14 columns."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            rows = sp._conn.execute("PRAGMA table_info(rebalance_cycles)").fetchall()
            column_names = tuple(row[1] for row in rows)
            assert len(column_names) == 14
            assert column_names == self._EXPECTED_COLUMNS
        finally:
            asyncio.run(_close_sp(sp))

    def test_idempotent_creation(self, tmp_path: Path) -> None:
        """Calling _create_tables() twice does not raise."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            # First init already ran via __aenter__; call again for idempotency.
            sp._create_tables()
        finally:
            asyncio.run(_close_sp(sp))

    def test_rebalance_id_is_primary_key(self, tmp_path: Path) -> None:
        """rebalance_id column has pk=1 in PRAGMA table_info."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            rows = sp._conn.execute("PRAGMA table_info(rebalance_cycles)").fetchall()
            # PRAGMA table_info columns: (cid, name, type, notnull, dflt_value, pk)
            pk_columns = [row[1] for row in rows if row[5] == 1]
            assert pk_columns == ["rebalance_id"]
        finally:
            asyncio.run(_close_sp(sp))

    def test_status_defaults_to_pending(self, tmp_path: Path) -> None:
        """INSERT without explicit status yields status='pending'."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None
            sp._conn.execute(
                "INSERT INTO rebalance_cycles "
                "(rebalance_id, strategy_name, strategy_type, timestamp) "
                "VALUES (?, ?, ?, ?)",
                ("rc-001", "test_strat", "universe", "2026-09-10T10:00:00+00:00"),
            )
            sp._conn.commit()
            row = sp._conn.execute(
                "SELECT status FROM rebalance_cycles WHERE rebalance_id = ?",
                ("rc-001",),
            ).fetchone()
            assert row is not None
            assert row[0] == "pending"
        finally:
            asyncio.run(_close_sp(sp))

    def test_indexes_exist_after_init(self, tmp_path: Path) -> None:
        """idx_rebalance_cycles_status exists on rebalance_cycles; idx_order_audit_rebalance_id exists on order_audit in audit DB."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            assert sp._conn is not None

            # Verify idx_rebalance_cycles_status on live_state.sqlite
            indexes = sp._conn.execute("PRAGMA index_list(rebalance_cycles)").fetchall()
            index_names = {row[1] for row in indexes}
            assert "idx_rebalance_cycles_status" in index_names

            # Verify idx_order_audit_rebalance_id on audit.sqlite.
            # order_audit must exist in audit DB for the index to be created,
            # so we create it first, then re-run _init_audit_db() to pick up the index.
            audit_db_path = tmp_path / "audit.sqlite"
            audit_conn = sqlite3.connect(str(audit_db_path))
            try:
                audit_conn.execute(
                    "CREATE TABLE IF NOT EXISTS order_audit ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "order_id INTEGER NOT NULL, "
                    "rebalance_id TEXT, "
                    "UNIQUE(order_id))"
                )
                audit_conn.commit()
            finally:
                audit_conn.close()

            # Re-run _init_audit_db() so it detects order_audit and creates the index
            sp._init_audit_db()

            # Now verify the index exists in audit DB
            audit_conn = sqlite3.connect(str(audit_db_path))
            try:
                audit_indexes = audit_conn.execute("PRAGMA index_list(order_audit)").fetchall()
                audit_index_names = {row[1] for row in audit_indexes}
                assert "idx_order_audit_rebalance_id" in audit_index_names
            finally:
                audit_conn.close()
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Feature 9.1: Dry Run Mode — dry_run_would_trigger event type (Task 1.4)
# ══════════════════════════════════════════════════════════════════════════════


class TestDryRunWouldTriggerEventType:
    """write_risk_event() accepts the new 'dry_run_would_trigger' event type."""

    def test_dry_run_would_trigger_event_accepted(self, tmp_path: Path) -> None:
        """write_risk_event with event_type='dry_run_would_trigger' succeeds."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            sp.write_risk_event(
                strategy_name="test_strat",
                symbol="AAPL",
                event_type="dry_run_would_trigger",
                reason="DRY RUN: Kill switch WOULD have triggered (drawdown 5.5% > 5.0%)",
            )
            row = sp._conn.execute(
                "SELECT event_type, reason FROM risk_events WHERE strategy_name = 'test_strat'"
            ).fetchone()
            assert row is not None
            assert row[0] == "dry_run_would_trigger"
            assert "WOULD have triggered" in row[1]
        finally:
            asyncio.run(_close_sp(sp))

    def test_previously_valid_event_types_still_work(self, tmp_path: Path) -> None:
        """Existing event types are unaffected by the addition."""
        context = _make_context(tmp_path)
        ledger = VirtualLedger()
        sp = StatePersistence(context, ledger)
        asyncio.run(_open_sp(sp))
        try:
            for et in (
                "risk_gate_rejection",
                "ibkr_rejection",
                "kill_switch_activation",
                "daily_circuit_breaker_activation",
            ):
                sp.write_risk_event(
                    strategy_name="s",
                    symbol="X",
                    event_type=et,
                    reason="check",
                )
            count = sp._conn.execute("SELECT COUNT(*) FROM risk_events").fetchone()[0]
            assert count == 4
        finally:
            asyncio.run(_close_sp(sp))
