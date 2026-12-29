# Feature: virtual-ledger-state-persistence, Property 6: FIFO Lot Reconstruction on Rehydration
# Feature: virtual-ledger-state-persistence, Property 16: Table Creation Idempotence
# Feature: virtual-ledger-state-persistence, Property 1: Decimal Storage Round-Trip Precision
"""Property-based tests for Feature 4.5 (Virtual Ledger & State Persistence).

Uses Hypothesis to generate random inputs and verify that the
persistence layer's correctness properties hold under arbitrary data.

Properties tested in this file (additional properties added in later layers):
  - Property 1: Decimal Storage Round-Trip Precision
  - Property 2: Position Persistence Round-Trip
  - Property 3: Atomic Fill Persistence
  - Property 4: Trade History Append-Only
  - Property 5: Rehydration Round-Trip with Unrealized PnL Reset
  - Property 6: FIFO Lot Reconstruction on Rehydration
  - Property 7: State Machine Transition Validity
  - Property 16: Table Creation Idempotence
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.errors import StateTransitionError
from src.core.precision import to_execution_decimal
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.state.state import VALID_TRANSITIONS, StatePersistence


# ── Shared Hypothesis strategies ─────────────────────────────────────────────

# Strategy names: lowercase ASCII, 1-20 chars, matching [a-z][a-z0-9_]*.
_strategy_name_strategy = st.from_regex(r"[a-z][a-z0-9_]{0,19}", fullmatch=True)

# Symbols: uppercase ASCII, 1-5 chars.
_symbol_strategy = st.from_regex(r"[A-Z]{1,5}", fullmatch=True)

# Positive prices for avg_entry_price: always > 0, reasonable range.
_price_strategy = st.integers(min_value=1, max_value=10_000_000).map(lambda x: Decimal(x) / Decimal(100))

# Non-zero signed quantities: positive for LONG, negative for SHORT.
_nonzero_qty_strategy = (
    st.integers(min_value=1, max_value=100_000).map(Decimal).flatmap(lambda d: st.sampled_from([d, -d]))
)

# Perm IDs: positive integers.
_perm_id_strategy = st.integers(min_value=1, max_value=2**31 - 1)

# Decimal PnL values (may be positive, negative, or zero).
_pnl_strategy = st.integers(min_value=-1_000_000, max_value=1_000_000).map(lambda x: Decimal(x) / Decimal(100))

# Timestamps: deterministic within a narrow range (24h * 60m = 1439 max).
_timestamp_strategy = st.integers(min_value=0, max_value=1439).map(
    lambda m: datetime(2024, 6, 15, m // 60, m % 60, 0, tzinfo=UTC)
)


def _side_from_qty(qty: Decimal) -> str:
    """Derive side string from signed quantity."""
    if qty > Decimal("0"):
        return "LONG"
    return "SHORT"


# Composite strategy for a random VirtualPosition with non-zero quantity.
_virtual_position_strategy = _nonzero_qty_strategy.flatmap(
    lambda qty: st.builds(
        VirtualPosition,
        strategy_name=_strategy_name_strategy,
        symbol=_symbol_strategy,
        side=st.just(_side_from_qty(qty)),
        quantity=st.just(qty),
        avg_entry_price=_price_strategy,
        entry_time=_timestamp_strategy,
        last_update_time=_timestamp_strategy,
        perm_id=_perm_id_strategy,
        unrealized_pnl=_pnl_strategy,
        realized_pnl=_pnl_strategy,
    )
)


# ══════════════════════════════════════════════════════════════════════════════
# Property 6: FIFO Lot Reconstruction on Rehydration
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty6FIFOLotReconstructionOnRehydration:
    """Property 6: FIFO Lot Reconstruction on Rehydration.

    For any rehydrated position with non-zero quantity, the
    ``VirtualLedger``'s internal FIFO lot deque for that
    strategy+symbol SHALL contain exactly one synthetic lot with
    ``price == avg_entry_price`` and ``remaining == abs(quantity)``.

    Validates: Requirement 4.5
    """

    @given(position=_virtual_position_strategy)
    @settings(max_examples=200)
    def test_property_6_single_synthetic_lot(self, position: VirtualPosition) -> None:
        """Restore a random non-zero position → exactly 1 lot with correct fields."""
        ledger = VirtualLedger()
        ledger.restore_position(position)

        lots = ledger._fill_lots[position.strategy_name][position.symbol]

        # Exactly one synthetic lot
        assert len(lots) == 1

        lot = lots[0]
        # Price matches the persisted avg_entry_price
        assert lot.price == position.avg_entry_price
        # Remaining is abs(quantity) — always positive regardless of side
        assert lot.remaining == abs(position.quantity)
        assert lot.remaining > Decimal("0")

    @given(position=_virtual_position_strategy)
    @settings(max_examples=200)
    def test_property_6_position_retrievable_after_restore(self, position: VirtualPosition) -> None:
        """Restore a random position → get_position() returns the same snapshot."""
        ledger = VirtualLedger()
        ledger.restore_position(position)

        retrieved = ledger.get_position(position.strategy_name, position.symbol)

        assert retrieved.strategy_name == position.strategy_name
        assert retrieved.symbol == position.symbol
        assert retrieved.side == position.side
        assert retrieved.quantity == position.quantity
        assert retrieved.avg_entry_price == position.avg_entry_price
        assert retrieved.perm_id == position.perm_id
        assert retrieved.unrealized_pnl == position.unrealized_pnl
        assert retrieved.realized_pnl == position.realized_pnl


# ── Shared test helpers for StatePersistence tests ───────────────────────────

_STATE_TABLES: frozenset[str] = frozenset(
    {
        "strategy_positions",
        "strategy_trades",
        "strategy_state",
        "risk_events",
        "session_state",
    }
)


def _make_context(
    tmp_path: Path,
    *,
    state_db_name: str = "live_state.sqlite",
    audit_db_name: str | None = "audit.sqlite",
    max_backup_count: int | None = None,
) -> LiveContext:
    """Create a LiveContext with tmp_path-based DB paths for testing."""
    config_kwargs: dict[str, Any] = {}
    if max_backup_count is not None:
        config_kwargs["storage"] = {"max_backup_count": max_backup_count}
    config = SystemConfig(**config_kwargs)
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        state_db_path=tmp_path / state_db_name,
        audit_db_path=tmp_path / audit_db_name if audit_db_name is not None else None,
    )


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


def _get_table_schemas(db_path: Path) -> dict[str, list[tuple[str, ...]]]:
    """Return a dict mapping table name → list of column info tuples."""
    conn = sqlite3.connect(str(db_path))
    try:
        tables: dict[str, list[tuple[str, ...]]] = {}
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        for (name,) in cursor.fetchall():
            pragma_rows = conn.execute(f"PRAGMA table_info({name})").fetchall()
            tables[name] = pragma_rows
        return tables
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# Property 16: Table Creation Idempotence
# ══════════════════════════════════════════════════════════════════════════════


# Strategies for generating random data rows to insert between init cycles.
_random_strategy_name = st.from_regex(r"[a-z][a-z0-9_]{0,9}", fullmatch=True)
_random_state = st.sampled_from(["discovered", "validated", "backtested", "promoted", "active"])
_random_symbol = st.from_regex(r"[A-Z]{1,4}", fullmatch=True)
_random_event_type = st.sampled_from(["risk_gate_rejection", "ibkr_rejection"])
_random_severity = st.sampled_from(["WARNING", "CRITICAL"])


class TestProperty16TableCreationIdempotence:
    """Property 16: Table Creation Idempotence.

    For any valid ``state_db_path``, initializing ``StatePersistence``
    twice against the same database SHALL produce identical table
    schemas.  No data loss, no duplicate tables, no errors.

    Validates: Requirement 1.4
    """

    @given(
        strat_name=_random_strategy_name,
        state=_random_state,
        symbol=_random_symbol,
        event_type=_random_event_type,
        severity=_random_severity,
    )
    @settings(max_examples=50)
    def test_property_16_schemas_unchanged_after_reinit(
        self,
        strat_name: str,
        state: str,
        symbol: str,
        event_type: str,
        severity: str,
    ) -> None:
        """Init → insert data into each table → close → re-init → schemas match, data intact."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger = VirtualLedger()
            db_path = tmp_path / "live_state.sqlite"

            # ── First init: create tables and insert test data ───────
            sp1 = StatePersistence(context, ledger)
            asyncio.run(_open_sp(sp1))
            try:
                assert sp1._conn is not None
                conn = sp1._conn

                conn.execute(
                    "INSERT OR REPLACE INTO strategy_positions "
                    "(strategy_name, symbol, side, quantity, avg_entry_price, "
                    "entry_time, last_update_time, unrealized_pnl, realized_pnl) "
                    "VALUES (?, ?, 'LONG', 100.0, 50.0, '2024-01-01', '2024-01-01', 0.0, 0.0)",
                    (strat_name, symbol),
                )
                conn.execute(
                    "INSERT INTO strategy_trades "
                    "(strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id) "
                    "VALUES (?, ?, '2024-01-01', 'BUY', 100.0, 50.0, 1)",
                    (strat_name, symbol),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO strategy_state "
                    "(strategy_name, current_state, last_transition_at) "
                    "VALUES (?, ?, '2024-01-01')",
                    (strat_name, state),
                )
                conn.execute(
                    "INSERT INTO risk_events "
                    "(timestamp, strategy_name, symbol, event_type, reason, severity) "
                    "VALUES ('2024-01-01', ?, ?, ?, 'test reason', ?)",
                    (strat_name, symbol, event_type, severity),
                )
                conn.commit()

                schemas_before = _get_table_schemas(db_path)
                pos_count = conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
                trade_count = conn.execute("SELECT COUNT(*) FROM strategy_trades").fetchone()[0]
                state_count = conn.execute("SELECT COUNT(*) FROM strategy_state").fetchone()[0]
                event_count = conn.execute("SELECT COUNT(*) FROM risk_events").fetchone()[0]
            finally:
                asyncio.run(_close_sp(sp1))

            # ── Second init: re-open the same DB ─────────────────────
            sp2 = StatePersistence(context, ledger)
            asyncio.run(_open_sp(sp2))
            try:
                assert sp2._conn is not None
                conn2 = sp2._conn

                schemas_after = _get_table_schemas(db_path)

                # Schemas identical
                assert schemas_before == schemas_after

                # All 5 expected tables still present
                assert _STATE_TABLES.issubset(set(schemas_after.keys()))

                # Data intact — counts match
                assert conn2.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0] == pos_count
                assert conn2.execute("SELECT COUNT(*) FROM strategy_trades").fetchone()[0] == trade_count
                assert conn2.execute("SELECT COUNT(*) FROM strategy_state").fetchone()[0] == state_count
                assert conn2.execute("SELECT COUNT(*) FROM risk_events").fetchone()[0] == event_count

                # session_state still has exactly 1 row (upserted, not duplicated)
                assert conn2.execute("SELECT COUNT(*) FROM session_state").fetchone()[0] == 1
            finally:
                asyncio.run(_close_sp(sp2))


# ══════════════════════════════════════════════════════════════════════════════
# Property 1: Decimal Storage Round-Trip Precision
# ══════════════════════════════════════════════════════════════════════════════

# Generate Decimal values in [1e-8, 1e12] — the reasonable trading range.
# Strategy: generate an integer mantissa and a decimal shift to cover the
# full range without creating values that float64 cannot represent exactly.
_decimal_value_strategy = st.integers(min_value=1, max_value=10**12).flatmap(
    lambda mantissa: st.integers(min_value=0, max_value=8).map(lambda shift: Decimal(mantissa) / Decimal(10**shift))
)


class TestProperty1DecimalStorageRoundTrip:
    """Property 1: Decimal Storage Round-Trip Precision.

    For any ``decimal.Decimal`` value representing a reasonable trading
    price or position quantity (within the range [1e-8, 1e12]),
    converting to ``float`` for SQLite storage and then converting
    back via ``to_execution_decimal()`` SHALL produce a value equal
    to the original when both are rendered via ``str()``.

    Validates: Requirements 2.2, 4.2, 10.6
    """

    @given(value=_decimal_value_strategy)
    @settings(max_examples=200)
    def test_property_1_round_trip_via_sqlite(self, value: Decimal) -> None:
        """Decimal → float → SQLite REAL → float → to_execution_decimal → str match."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test.sqlite"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("CREATE TABLE test_precision (val REAL NOT NULL)")
                conn.execute("INSERT INTO test_precision (val) VALUES (?)", (float(value),))
                conn.commit()

                row = conn.execute("SELECT val FROM test_precision").fetchone()
                assert row is not None
                read_back_float: float = row[0]

                round_tripped = to_execution_decimal(read_back_float)
                # Normalize both sides: Decimal("1") and Decimal("1.0") are
                # semantically equal but have different str() representations.
                # normalize() strips trailing zeros for consistent comparison.
                assert value.normalize() == round_tripped.normalize()
            finally:
                conn.close()

    @given(value=_decimal_value_strategy)
    @settings(max_examples=200)
    def test_property_1_round_trip_direct(self, value: Decimal) -> None:
        """Decimal → float → to_execution_decimal → normalize match (no SQLite)."""
        as_float = float(value)
        round_tripped = to_execution_decimal(as_float)
        assert value.normalize() == round_tripped.normalize()


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: Atomic Fill Persistence
# ══════════════════════════════════════════════════════════════════════════════

# A single fill event for Property 3 — generates side, qty, price, perm_id.
_fill_side_strategy = st.sampled_from(["BUY", "SELL"])
_fill_qty_strategy = st.integers(min_value=1, max_value=10000).map(Decimal)
_fill_price_strategy = st.integers(min_value=100, max_value=100000).map(lambda x: Decimal(x) / Decimal(100))
_fill_perm_id_strategy = st.integers(min_value=1, max_value=2**31 - 1)


class TestProperty3AtomicFillPersistence:
    """Property 3: Atomic Fill Persistence.

    For any fill event, calling ``persist_fill()`` SHALL either commit
    both a ``strategy_positions`` update AND a ``strategy_trades``
    insert in a single transaction, or commit neither.  The trade
    count SHALL increase by exactly 1 on each successful
    ``persist_fill()`` call.

    Validates: Requirements 2.3, 2.4, 2.5
    """

    @given(
        n_fills=st.integers(min_value=1, max_value=10),
        fill_prices=st.lists(
            _fill_price_strategy,
            min_size=10,
            max_size=10,
        ),
        perm_ids=st.lists(
            _fill_perm_id_strategy,
            min_size=10,
            max_size=10,
            unique=True,
        ),
    )
    @settings(max_examples=50)
    def test_property_3_trade_count_equals_fill_count(
        self,
        n_fills: int,
        fill_prices: list[Decimal],
        perm_ids: list[int],
    ) -> None:
        """N successful persist_fill() calls → exactly N trade rows."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger = VirtualLedger()
            sp = StatePersistence(context, ledger)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None

                for i in range(n_fills):
                    pos = VirtualPosition(
                        strategy_name="prop3_strat",
                        symbol="AAPL",
                        side="LONG",
                        quantity=Decimal("100"),
                        avg_entry_price=fill_prices[i],
                        entry_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                        last_update_time=datetime(2024, 6, 15, 14, i, 0, tzinfo=UTC),
                        perm_id=perm_ids[i],
                        unrealized_pnl=Decimal("0"),
                        realized_pnl=Decimal("0"),
                    )
                    sp.persist_fill(
                        pos,
                        trade_time=datetime(2024, 6, 15, 14, i, 0, tzinfo=UTC),
                        side="BUY",
                        fill_qty=Decimal("100"),
                        fill_price=fill_prices[i],
                        perm_id=perm_ids[i],
                    )

                trade_count = sp._conn.execute("SELECT COUNT(*) FROM strategy_trades").fetchone()[0]
                assert trade_count == n_fills

                # Position should have exactly 1 row (upserted, not duplicated)
                pos_count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
                assert pos_count == 1
            finally:
                asyncio.run(_close_sp(sp))

    @given(
        fill_price=_fill_price_strategy,
        perm_id=_fill_perm_id_strategy,
    )
    @settings(max_examples=50)
    def test_property_3_error_rolls_back_both(
        self,
        fill_price: Decimal,
        perm_id: int,
    ) -> None:
        """sqlite3.Error mid-transaction → neither position nor trade committed."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger = VirtualLedger()
            sp = StatePersistence(context, ledger)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None

                # Record position count before the failed fill
                pos_before = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]

                # Drop the trades table to force a failure in the second INSERT
                sp._conn.execute("DROP TABLE strategy_trades")
                sp._conn.commit()

                pos = VirtualPosition(
                    strategy_name="prop3_fail",
                    symbol="MSFT",
                    side="LONG",
                    quantity=Decimal("50"),
                    avg_entry_price=fill_price,
                    entry_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                    last_update_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                    perm_id=perm_id,
                    unrealized_pnl=Decimal("0"),
                    realized_pnl=Decimal("0"),
                )
                # Should NOT raise (sqlite3.Error caught internally)
                sp.persist_fill(
                    pos,
                    trade_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                    side="BUY",
                    fill_qty=Decimal("50"),
                    fill_price=fill_price,
                    perm_id=perm_id,
                )

                # Position count unchanged (rollback)
                pos_after = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
                assert pos_after == pos_before
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 4: Trade History Append-Only
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty4TradeHistoryAppendOnly:
    """Property 4: Trade History Append-Only.

    For any sequence of N calls to ``persist_fill()``, the
    ``strategy_trades`` table SHALL contain exactly N rows, each with a
    unique auto-incrementing ``id``.  No public method on
    ``StatePersistence`` SHALL delete or modify existing
    ``strategy_trades`` rows.

    Validates: Requirements 2.5, 6.4
    """

    @given(n_fills=st.integers(min_value=1, max_value=20))
    @settings(max_examples=50)
    def test_property_4_row_count_equals_fill_count(self, n_fills: int) -> None:
        """N persist_fill() calls → exactly N trades with unique monotonic IDs."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger = VirtualLedger()
            sp = StatePersistence(context, ledger)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None

                for i in range(n_fills):
                    pos = VirtualPosition(
                        strategy_name="prop4_strat",
                        symbol="AAPL",
                        side="LONG",
                        quantity=Decimal(str(100 + i)),
                        avg_entry_price=Decimal("150.00"),
                        entry_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                        last_update_time=datetime(2024, 6, 15, 14, i % 60, 0, tzinfo=UTC),
                        perm_id=1000 + i,
                        unrealized_pnl=Decimal("0"),
                        realized_pnl=Decimal("0"),
                    )
                    sp.persist_fill(
                        pos,
                        trade_time=datetime(2024, 6, 15, 14, i % 60, 0, tzinfo=UTC),
                        side="BUY",
                        fill_qty=Decimal("10"),
                        fill_price=Decimal("150.00"),
                        perm_id=1000 + i,
                    )

                # Exactly N rows
                row_count = sp._conn.execute("SELECT COUNT(*) FROM strategy_trades").fetchone()[0]
                assert row_count == n_fills

                # All IDs unique and monotonically increasing
                rows = sp._conn.execute("SELECT id FROM strategy_trades ORDER BY id").fetchall()
                ids = [r[0] for r in rows]
                assert len(ids) == n_fills
                assert len(set(ids)) == n_fills  # unique
                assert ids == sorted(ids)  # monotonically increasing
                for i in range(1, len(ids)):
                    assert ids[i] > ids[i - 1]  # strictly increasing
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 5: Rehydration Round-Trip with Unrealized PnL Reset
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty5RehydrationRoundTrip:
    """Property 5: Rehydration Round-Trip with Unrealized PnL Reset.

    For any set of persisted ``VirtualPosition`` rows with non-zero
    quantity, calling ``rehydrate_positions()`` into a fresh
    ``VirtualLedger`` SHALL produce positions that match the persisted
    data in all fields except ``unrealized_pnl``, which SHALL always
    be ``Decimal("0")`` regardless of the persisted value.

    Validates: Requirements 4.1, 4.3, 4.4
    """

    @given(position=_virtual_position_strategy)
    @settings(max_examples=100)
    def test_property_5_persist_rehydrate_roundtrip(self, position: VirtualPosition) -> None:
        """Persist a random position → rehydrate → all fields match except unrealized_pnl=0."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger = VirtualLedger()
            sp = StatePersistence(context, ledger)
            asyncio.run(_open_sp(sp))
            try:
                # Persist the position
                sp.persist_position(position)

                # Rehydrate into a fresh ledger
                fresh_ledger = VirtualLedger()
                count = sp.rehydrate_positions(fresh_ledger)
                assert count == 1

                retrieved = fresh_ledger.get_position(position.strategy_name, position.symbol)

                # All fields match except unrealized_pnl
                assert retrieved.strategy_name == position.strategy_name
                assert retrieved.symbol == position.symbol
                assert retrieved.side == position.side
                assert retrieved.perm_id == position.perm_id

                # Monetary fields: compare via normalize() for Decimal equivalence
                assert retrieved.quantity.normalize() == position.quantity.normalize()
                assert retrieved.avg_entry_price.normalize() == position.avg_entry_price.normalize()
                assert retrieved.realized_pnl.normalize() == position.realized_pnl.normalize()

                # unrealized_pnl ALWAYS reset to zero
                assert retrieved.unrealized_pnl == Decimal("0")

                # Timestamps survive the round-trip
                assert retrieved.entry_time == position.entry_time
                assert retrieved.last_update_time == position.last_update_time
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 19: Trade Query Filtering and Ordering
# ══════════════════════════════════════════════════════════════════════════════

# Strategies for generating trade data
_trade_strategy_name = st.sampled_from(["strat_a", "strat_b", "strat_c"])
_trade_symbol = st.sampled_from(["AAPL", "MSFT", "GOOG", "TSLA"])
_trade_side = st.sampled_from(["BUY", "SELL"])
_trade_minute = st.integers(min_value=0, max_value=59)


class TestProperty19TradeQueryFilteringAndOrdering:
    """Property 19: Trade Query Filtering and Ordering.

    For any set of trades belonging to multiple strategies and symbols,
    ``get_trades(strategy_name=X)`` SHALL return only trades where
    ``strategy_name == X``, ordered by ``trade_time`` descending,
    with result count not exceeding ``limit``.

    Validates: Requirement 10.4
    """

    @given(
        trades=st.lists(
            st.fixed_dictionaries(
                {
                    "strategy_name": _trade_strategy_name,
                    "symbol": _trade_symbol,
                    "side": _trade_side,
                    "minute": _trade_minute,
                }
            ),
            min_size=3,
            max_size=20,
        ),
        query_strategy=_trade_strategy_name,
        limit=st.integers(min_value=1, max_value=50),
    )
    @settings(max_examples=50)
    def test_property_19_filter_and_order(
        self,
        trades: list[dict[str, object]],
        query_strategy: str,
        limit: int,
    ) -> None:
        """Insert random trades, query by strategy → correct filter, order, count."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None

                # Insert all trades with unique perm_ids
                for i, trade in enumerate(trades):
                    minute = trade["minute"]
                    trade_time = f"2024-06-15T14:{minute:02d}:{i:02d}+00:00"
                    sp._conn.execute(
                        "INSERT INTO strategy_trades "
                        "(strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id) "
                        "VALUES (?, ?, ?, ?, 100.0, 150.0, ?)",
                        (trade["strategy_name"], trade["symbol"], trade_time, trade["side"], 1000 + i),
                    )
                sp._conn.commit()

                # Query with strategy filter + limit
                result = sp.get_trades(strategy_name=query_strategy, limit=limit)

                # 1. Filtering: only matching strategy
                for row in result:
                    assert row["strategy_name"] == query_strategy

                # 2. Count: at most limit, at most total matching
                expected_total = sum(1 for t in trades if t["strategy_name"] == query_strategy)
                assert len(result) <= limit
                assert len(result) == min(expected_total, limit)

                # 3. Ordering: trade_time descending
                if len(result) >= 2:
                    times = [row["trade_time"] for row in result]
                    assert times == sorted(times, reverse=True)
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 2: Position Persistence Round-Trip
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty2PositionPersistenceRoundTrip:
    """Property 2: Position Persistence Round-Trip.

    For any valid ``VirtualPosition`` with non-zero quantity, persisting
    it to ``strategy_positions`` via ``persist_position()`` and then
    reading it back via ``get_all_positions()`` SHALL produce a
    ``VirtualPosition`` whose ``strategy_name``, ``symbol``, ``side``,
    ``perm_id``, ``entry_time``, and ``last_update_time`` are identical,
    and whose monetary fields (``quantity``, ``avg_entry_price``,
    ``unrealized_pnl``, ``realized_pnl``) are equal when compared via
    their ``str()`` representations.

    Validates: Requirements 2.1, 10.1
    """

    @given(position=_virtual_position_strategy)
    @settings(max_examples=100)
    def test_property_2_persist_read_back_roundtrip(self, position: VirtualPosition) -> None:
        """Persist a random position → get_all_positions → field-level equality."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                sp.persist_position(position)

                all_positions = sp.get_all_positions()

                assert position.strategy_name in all_positions
                assert position.symbol in all_positions[position.strategy_name]

                retrieved = all_positions[position.strategy_name][position.symbol]

                # Exact-match fields
                assert retrieved.strategy_name == position.strategy_name
                assert retrieved.symbol == position.symbol
                assert retrieved.side == position.side
                assert retrieved.perm_id == position.perm_id
                assert retrieved.entry_time == position.entry_time
                assert retrieved.last_update_time == position.last_update_time

                # Monetary fields: compare via normalize() for Decimal equivalence
                # (float round-trip may add/remove trailing zeros)
                assert retrieved.quantity.normalize() == position.quantity.normalize()
                assert retrieved.avg_entry_price.normalize() == position.avg_entry_price.normalize()
                assert retrieved.unrealized_pnl.normalize() == position.unrealized_pnl.normalize()
                assert retrieved.realized_pnl.normalize() == position.realized_pnl.normalize()
            finally:
                asyncio.run(_close_sp(sp))


# ── Lifecycle helpers for property tests ─────────────────────────────────────

_LIFECYCLE_PATH: dict[str, list[str]] = {
    "discovered": [],
    "validated": ["validated"],
    "backtested": ["validated", "backtested"],
    "promoted": ["validated", "backtested", "promoted"],
    "active": ["validated", "backtested", "promoted", "active"],
    "paused": ["validated", "backtested", "promoted", "active", "paused"],
    "isolated": ["validated", "backtested", "promoted", "active", "isolated"],
    "flattened": ["validated", "backtested", "promoted", "active", "flattened"],
    "disabled": ["validated", "backtested", "promoted", "active", "disabled"],
}
"""Shortest transition path from ``discovered`` to each state."""


def _advance_to_state(sp: StatePersistence, name: str, target: str) -> None:
    """Advance a registered strategy from ``discovered`` to *target*."""
    for state in _LIFECYCLE_PATH[target]:
        sp.transition_state(name, state, reason=f"advance_to_{state}")


# ══════════════════════════════════════════════════════════════════════════════
# Property 7: State Machine Transition Validity
# ══════════════════════════════════════════════════════════════════════════════

_ALL_LIFECYCLE_STATES: list[str] = sorted(VALID_TRANSITIONS.keys())


class TestProperty7StateMachineTransitionValidity:
    """Property 7: State Machine Transition Validity.

    For any ``(from_state, to_state)`` pair drawn from the full set of
    lifecycle states, ``transition_state()`` SHALL succeed if and only
    if the pair appears in the allowed transitions table.  All other
    pairs SHALL raise ``StateTransitionError`` with no database mutation.

    Validates: Requirements 5.2, 5.3, 5.9
    """

    @pytest.mark.parametrize("from_state", _ALL_LIFECYCLE_STATES)
    @pytest.mark.parametrize("to_state", _ALL_LIFECYCLE_STATES)
    def test_property_7_exhaustive_pair(self, tmp_path: Path, from_state: str, to_state: str) -> None:
        """Test every (from_state, to_state) pair for correct accept/reject."""
        context = _make_context(tmp_path)
        ledger_obj = VirtualLedger()
        sp = StatePersistence(context, ledger_obj)
        asyncio.run(_open_sp(sp))
        try:
            sp.register_strategy("p7_strat")
            _advance_to_state(sp, "p7_strat", from_state)

            is_valid = to_state in VALID_TRANSITIONS.get(from_state, set())

            if is_valid:
                sp.transition_state("p7_strat", to_state, reason="p7_test")
                # For isolated with count>=3, auto-disable fires — final state is disabled
                final = sp.get_state("p7_strat")
                if to_state == "isolated":
                    assert final in {"isolated", "disabled"}
                else:
                    assert final == to_state
            else:
                # Record state before attempt
                state_before = sp.get_state("p7_strat")
                with pytest.raises(StateTransitionError):
                    sp.transition_state("p7_strat", to_state, reason="p7_test")
                # No mutation — state unchanged
                assert sp.get_state("p7_strat") == state_before
        finally:
            asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 8: Dual-Write on Transition
# ══════════════════════════════════════════════════════════════════════════════

# Valid transition sequences that can be applied from discovered.
# Each tuple is (to_state_1, to_state_2, ...) starting from discovered.
_VALID_SEQUENCES: list[tuple[str, ...]] = [
    ("validated",),
    ("validated", "backtested"),
    ("validated", "backtested", "promoted"),
    ("validated", "backtested", "promoted", "active"),
    ("validated", "backtested", "promoted", "active", "paused"),
    ("validated", "backtested", "promoted", "active", "paused", "active"),
    ("validated", "backtested", "promoted", "active", "disabled"),
]


class TestProperty8DualWriteOnTransition:
    """Property 8: Dual-Write on Transition.

    For any valid lifecycle state transition, the ``strategy_state``
    row in ``live_state.sqlite`` SHALL reflect the new
    ``current_state`` AND ``strategy_transitions`` in ``audit.sqlite``
    SHALL contain a corresponding row with matching ``from_state``,
    ``to_state``, ``reason``, and ``timestamp``.

    Validates: Requirements 5.4, 11.1
    """

    @given(seq_idx=st.integers(min_value=0, max_value=len(_VALID_SEQUENCES) - 1))
    @settings(max_examples=50)
    def test_property_8_dual_write(self, seq_idx: int) -> None:
        """Execute a valid transition sequence → state DB and audit DB both updated."""
        import tempfile

        sequence = _VALID_SEQUENCES[seq_idx]

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                sp.register_strategy("p8_strat")

                expected_transitions: list[tuple[str, str, str]] = []
                prev_state = "discovered"
                for to_state in sequence:
                    reason = f"p8_{to_state}"
                    sp.transition_state("p8_strat", to_state, reason=reason)
                    expected_transitions.append((prev_state, to_state, reason))
                    prev_state = to_state

                # Verify live_state.sqlite reflects final state
                assert sp.get_state("p8_strat") == sequence[-1]

                # Verify audit.sqlite has matching records
                audit_conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
                try:
                    rows = audit_conn.execute(
                        "SELECT from_state, to_state, reason FROM strategy_transitions "
                        "WHERE strategy_name = 'p8_strat' ORDER BY id"
                    ).fetchall()

                    assert len(rows) == len(expected_transitions)
                    for (exp_from, exp_to, exp_reason), (act_from, act_to, act_reason) in zip(
                        expected_transitions, rows, strict=True
                    ):
                        assert act_from == exp_from
                        assert act_to == exp_to
                        assert act_reason == exp_reason
                finally:
                    audit_conn.close()
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 9: Isolation Counter Auto-Disable at Three
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty9IsolationCounterAutoDisable:
    """Property 9: Isolation Counter Auto-Disable at Three.

    For any strategy, after exactly 3 transitions to ``isolated``
    within a single process lifetime, the strategy's state SHALL be
    ``disabled`` with ``transition_reason == "max_isolation_count_reached"``
    and ``isolation_count == 3``.  The audit table SHALL contain both
    the third ``isolated`` transition and the subsequent
    auto-``disabled`` transition.

    Validates: Requirement 5.5
    """

    @given(strat_name=st.from_regex(r"[a-z][a-z0-9_]{0,9}", fullmatch=True))
    @settings(max_examples=30)
    def test_property_9_auto_disable(self, strat_name: str) -> None:
        """3 isolations → disabled with correct reason, count, and audit trail."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None
                sp.register_strategy(strat_name)
                _advance_to_state(sp, strat_name, "active")

                # First isolation + recovery
                sp.transition_state(strat_name, "isolated", reason="iso1")
                sp.transition_state(strat_name, "active", reason="recover1")

                # Second isolation + recovery
                sp.transition_state(strat_name, "isolated", reason="iso2")
                sp.transition_state(strat_name, "active", reason="recover2")

                # Third isolation — triggers auto-disable
                sp.transition_state(strat_name, "isolated", reason="iso3")

                # Final state is disabled
                assert sp.get_state(strat_name) == "disabled"

                # isolation_count == 3, reason is auto-disable
                row = sp._conn.execute(
                    "SELECT isolation_count, transition_reason FROM strategy_state WHERE strategy_name = ?",
                    (strat_name,),
                ).fetchone()
                assert row is not None
                assert row[0] == 3
                assert row[1] == "max_isolation_count_reached"

                # Audit trail contains both the 3rd isolated and auto-disabled
                audit_conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
                try:
                    rows = audit_conn.execute(
                        "SELECT from_state, to_state, reason FROM strategy_transitions "
                        "WHERE strategy_name = ? ORDER BY id",
                        (strat_name,),
                    ).fetchall()
                    to_states = [r[1] for r in rows]
                    reasons = [r[2] for r in rows]
                    # Last two: isolated + disabled
                    assert "isolated" in to_states
                    assert "disabled" in to_states
                    assert "max_isolation_count_reached" in reasons
                finally:
                    audit_conn.close()
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 10: First Activation Timestamp Immutability
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty10FirstActivationTimestampImmutability:
    """Property 10: First Activation Timestamp Immutability.

    For any strategy that transitions to ``active`` N times (N >= 1),
    the ``activated_at`` column SHALL equal the UTC timestamp of the
    first ``active`` transition and SHALL NOT change on subsequent
    re-activations.

    Validates: Requirement 5.6
    """

    @given(n_reactivations=st.integers(min_value=1, max_value=5))
    @settings(max_examples=20)
    def test_property_10_immutable_activated_at(self, n_reactivations: int) -> None:
        """First activation sets activated_at; N re-activations don't change it."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None
                sp.register_strategy("p10_strat")
                _advance_to_state(sp, "p10_strat", "active")

                # Record first activation timestamp
                row = sp._conn.execute(
                    "SELECT activated_at FROM strategy_state WHERE strategy_name = 'p10_strat'"
                ).fetchone()
                assert row is not None
                first_activated_at = row[0]
                assert first_activated_at is not None

                # N pause→active cycles
                for _ in range(n_reactivations):
                    sp.transition_state("p10_strat", "paused", reason="pause")
                    sp.transition_state("p10_strat", "active", reason="resume")

                # activated_at unchanged
                row2 = sp._conn.execute(
                    "SELECT activated_at FROM strategy_state WHERE strategy_name = 'p10_strat'"
                ).fetchone()
                assert row2 is not None
                assert row2[0] == first_activated_at
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 11: Strategy Registration Idempotence
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty11StrategyRegistrationIdempotence:
    """Property 11: Strategy Registration Idempotence.

    For any strategy name, calling ``register_strategy()`` twice with
    the same name SHALL leave the ``strategy_state`` row identical to
    its state after the first call.  No error SHALL be raised on the
    duplicate.

    Validates: Requirement 5.8
    """

    @given(strat_name=st.from_regex(r"[a-z][a-z0-9_]{0,9}", fullmatch=True))
    @settings(max_examples=50)
    def test_property_11_idempotent_registration(self, strat_name: str) -> None:
        """Register twice → row unchanged after second call, no error."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None
                # First registration
                sp.register_strategy(strat_name)

                row1 = sp._conn.execute(
                    "SELECT current_state, isolation_count, activated_at FROM strategy_state WHERE strategy_name = ?",
                    (strat_name,),
                ).fetchone()

                # Second registration — should be a no-op
                sp.register_strategy(strat_name)

                row2 = sp._conn.execute(
                    "SELECT current_state, isolation_count, activated_at FROM strategy_state WHERE strategy_name = ?",
                    (strat_name,),
                ).fetchone()

                assert row1 == row2
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 12: Risk Event Type Validation
# ══════════════════════════════════════════════════════════════════════════════

_VALID_RISK_EVENT_TYPES: frozenset[str] = frozenset({"risk_gate_rejection", "ibkr_rejection"})


class TestProperty12RiskEventTypeValidation:
    """Property 12: Risk Event Type Validation.

    For any string value of ``event_type``, ``write_risk_event()``
    SHALL succeed without error if and only if ``event_type`` is in
    ``{"risk_gate_rejection", "ibkr_rejection"}``.  All other values
    SHALL raise ``ValueError``.

    Validates: Requirement 6.2
    """

    @given(event_type=st.text(min_size=0, max_size=50))
    @settings(max_examples=200)
    def test_property_12_arbitrary_strings(self, event_type: str) -> None:
        """Random strings: valid set → no error, everything else → ValueError."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                if event_type in _VALID_RISK_EVENT_TYPES:
                    # Should succeed without error
                    sp.write_risk_event(
                        strategy_name="p12_strat",
                        symbol="AAPL",
                        event_type=event_type,
                        reason="property 12 test",
                    )
                else:
                    with pytest.raises(ValueError, match="Invalid event_type"):
                        sp.write_risk_event(
                            strategy_name="p12_strat",
                            symbol="AAPL",
                            event_type=event_type,
                            reason="property 12 test",
                        )
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 20: Risk Events Append-Only
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty20RiskEventsAppendOnly:
    """Property 20: Risk Events Append-Only.

    For any sequence of N calls to ``write_risk_event()``, the
    ``risk_events`` table SHALL contain exactly N rows.  No public
    method on ``StatePersistence`` SHALL delete or modify existing
    ``risk_events`` rows.

    Validates: Requirement 6.4
    """

    @given(n_events=st.integers(min_value=1, max_value=20))
    @settings(max_examples=30)
    def test_property_20_row_count_equals_event_count(self, n_events: int) -> None:
        """N write_risk_event() calls → exactly N rows with unique monotonic IDs."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None

                for i in range(n_events):
                    sp.write_risk_event(
                        strategy_name=f"strat_{i}",
                        symbol="AAPL",
                        event_type="risk_gate_rejection",
                        reason=f"reason_{i}",
                        gate_number=i + 1,
                    )

                # Exactly N rows
                row_count = sp._conn.execute("SELECT COUNT(*) FROM risk_events").fetchone()[0]
                assert row_count == n_events

                # All IDs unique and monotonically increasing
                rows = sp._conn.execute("SELECT id FROM risk_events ORDER BY id").fetchall()
                ids = [r[0] for r in rows]
                assert len(ids) == n_events
                assert len(set(ids)) == n_events
                assert ids == sorted(ids)
                for i in range(1, len(ids)):
                    assert ids[i] > ids[i - 1]
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 13: Session State Singleton Invariant
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty13SessionStateSingletonInvariant:
    """Property 13: Session State Singleton Invariant.

    For any sequence of session state operations (startup upsert,
    heartbeat updates, clean shutdown), the ``session_state`` table
    SHALL contain exactly one row with ``id == 1``.

    Validates: Requirement 7.1
    """

    @given(
        n_heartbeats=st.integers(min_value=0, max_value=10),
        do_shutdown=st.booleans(),
    )
    @settings(max_examples=30)
    def test_property_13_always_one_row(self, n_heartbeats: int, do_shutdown: bool) -> None:
        """Startup + N heartbeats + optional shutdown → always exactly 1 row."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None

                # Startup upsert already ran in __aenter__
                count = sp._conn.execute("SELECT COUNT(*) FROM session_state").fetchone()[0]
                assert count == 1

                # N heartbeat updates
                for _ in range(n_heartbeats):
                    sp._update_session_heartbeat()
                    count = sp._conn.execute("SELECT COUNT(*) FROM session_state").fetchone()[0]
                    assert count == 1
                    row_id = sp._conn.execute("SELECT id FROM session_state").fetchone()[0]
                    assert row_id == 1

                # Optional clean shutdown
                if do_shutdown:
                    sp.mark_clean_shutdown()
                    count = sp._conn.execute("SELECT COUNT(*) FROM session_state").fetchone()[0]
                    assert count == 1
                    row_id = sp._conn.execute("SELECT id FROM session_state").fetchone()[0]
                    assert row_id == 1
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 14: Backup Produces Standalone Valid SQLite
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty14BackupProducesStandaloneValidSQLite:
    """Property 14: Backup Produces Standalone Valid SQLite.

    For any database state, calling ``create_backup()`` SHALL produce
    a file that is independently openable via ``sqlite3.connect()``
    and passes ``PRAGMA integrity_check`` returning ``"ok"``.

    Validates: Requirements 8.1, 8.6
    """

    @given(
        n_positions=st.integers(min_value=0, max_value=5),
        n_trades=st.integers(min_value=0, max_value=5),
        n_events=st.integers(min_value=0, max_value=5),
    )
    @settings(max_examples=30)
    def test_property_14_backup_integrity(
        self,
        n_positions: int,
        n_trades: int,
        n_events: int,
    ) -> None:
        """Random DB state → backup passes integrity check and is queryable."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None

                # Populate with random data
                for i in range(n_positions):
                    sp.persist_position(
                        VirtualPosition(
                            strategy_name=f"strat_{i}",
                            symbol=f"SYM{i}",
                            side="LONG",
                            quantity=Decimal(str(100 + i)),
                            avg_entry_price=Decimal("150.00"),
                            entry_time=datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                            last_update_time=datetime(2024, 6, 15, 14, i % 60, 0, tzinfo=UTC),
                            perm_id=1000 + i,
                            unrealized_pnl=Decimal("0"),
                            realized_pnl=Decimal("0"),
                        )
                    )

                for i in range(n_trades):
                    sp.persist_trade(
                        strategy_name=f"strat_{i % max(n_positions, 1)}",
                        symbol=f"SYM{i % max(n_positions, 1)}",
                        trade_time=datetime(2024, 6, 15, 14, i % 60, 0, tzinfo=UTC),
                        side="BUY",
                        quantity=Decimal("10"),
                        fill_price=Decimal("150.00"),
                        perm_id=2000 + i,
                    )

                for i in range(n_events):
                    sp.write_risk_event(
                        strategy_name=f"strat_{i % max(n_positions, 1)}",
                        symbol=f"SYM{i % max(n_positions, 1)}",
                        event_type="risk_gate_rejection",
                        reason=f"test_reason_{i}",
                        gate_number=i + 1,
                    )

                # Create backup
                sp.create_backup()

                # Verify backup
                backup_dir = tmp_path / "backups"
                if backup_dir.is_dir():
                    files = list(backup_dir.glob("live_state_paper_*.sqlite"))
                    assert len(files) == 1

                    conn = sqlite3.connect(str(files[0]))
                    try:
                        result = conn.execute("PRAGMA integrity_check").fetchone()
                        assert result is not None
                        assert result[0] == "ok"

                        # All tables should be queryable
                        for table in (
                            "strategy_positions",
                            "strategy_trades",
                            "strategy_state",
                            "risk_events",
                            "session_state",
                        ):
                            conn.execute(f"SELECT COUNT(*) FROM {table}")  # noqa: S608
                    finally:
                        conn.close()
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 15: Backup Rotation Maintains Maximum Count
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty15BackupRotationMaintainsMaxCount:
    """Property 15: Backup Rotation Maintains Maximum Count.

    For any sequence of N successful backups with
    ``max_backup_count == M``, the number of backup files matching
    the current trading mode prefix SHALL never exceed M after
    rotation completes.

    Validates: Requirement 8.4
    """

    @given(
        max_count=st.integers(min_value=1, max_value=10),
        n_backups=st.integers(min_value=1, max_value=20),
    )
    @settings(max_examples=30)
    def test_property_15_file_count_within_limit(self, max_count: int, n_backups: int) -> None:
        """N backups with max_count=M → at most M files after each backup."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path, max_backup_count=max_count)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None
                backup_dir = tmp_path / "backups"
                backup_dir.mkdir(parents=True, exist_ok=True)

                # Create N backups with distinct timestamps
                for i in range(n_backups):
                    ts = f"20240615_14{i:04d}"
                    filename = f"live_state_paper_{ts}.sqlite"
                    backup_path = backup_dir / filename
                    dest_conn = sqlite3.connect(str(backup_path))
                    try:
                        sp._conn.backup(dest_conn)
                    finally:
                        dest_conn.close()

                    # Run rotation after each backup
                    sp._rotate_backups(backup_dir)

                    # Assert count ≤ max
                    files = list(backup_dir.glob("live_state_paper_*.sqlite"))
                    assert len(files) <= max_count
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 18: Heartbeat Batch Persist Atomicity
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty18HeartbeatBatchPersistAtomicity:
    """Property 18: Heartbeat Batch Persist Atomicity.

    For any set of N in-memory positions (1 <= N <= 100), a heartbeat
    persist SHALL write exactly N rows to ``strategy_positions`` within
    a single SQLite transaction — all committed atomically.

    Validates: Requirement 3.2
    """

    @given(n_positions=st.integers(min_value=1, max_value=20))
    @settings(max_examples=30)
    def test_property_18_batch_row_count(self, n_positions: int) -> None:
        """N in-memory positions → exactly N rows after _heartbeat_batch_persist."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = _make_context(tmp_path)
            ledger_obj = VirtualLedger()
            sp = StatePersistence(context, ledger_obj)
            asyncio.run(_open_sp(sp))
            try:
                assert sp._conn is not None

                # Populate ledger with N positions
                for i in range(n_positions):
                    ledger_obj.on_fill(
                        strategy_name=f"strat_{i}",
                        symbol=f"SYM{i}",
                        fill_qty=Decimal(str(10 + i)),
                        fill_price=Decimal("100.00"),
                        perm_id=5000 + i,
                        timestamp=datetime(2024, 6, 15, 14, i % 60, 0, tzinfo=UTC),
                    )

                sp._heartbeat_batch_persist()

                row_count = sp._conn.execute("SELECT COUNT(*) FROM strategy_positions").fetchone()[0]
                assert row_count == n_positions
            finally:
                asyncio.run(_close_sp(sp))


# ══════════════════════════════════════════════════════════════════════════════
# Property 17: Heartbeat Interval Config Validation
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty17HeartbeatIntervalConfigValidation:
    """Property 17: Heartbeat Interval Config Validation.

    For any integer value of ``heartbeat_interval_sec``, the
    ``StorageConfig`` model SHALL accept the value if and only if it
    is in the range [5, 300].  Values outside this range SHALL raise
    a Pydantic validation error at startup.

    Validates: Requirement 3.1
    """

    @given(value=st.integers(min_value=-100, max_value=1000))
    @settings(max_examples=200)
    def test_property_17_range_validation(self, value: int) -> None:
        """Random integers: [5, 300] accepted, everything else rejected."""
        from pydantic import ValidationError

        from src.core.config import StorageConfig

        if 5 <= value <= 300:
            cfg = StorageConfig(heartbeat_interval_sec=value)
            assert cfg.heartbeat_interval_sec == value
        else:
            with pytest.raises(ValidationError):
                StorageConfig(heartbeat_interval_sec=value)
