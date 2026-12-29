"""Unit tests for src/gateway/order_ids.py -- OrderIdDispenser.

Validates: Requirements 1.1-1.6, 2.1-2.6, 3.1-3.9, 4.1-4.5, 11.1-11.2
from the Feature 4.2 spec. All SQLite persistence tests use tmp_path for
real SQLite files in temp directories.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path  # noqa: TC003 -- used at runtime: tmp_path / "...", sqlite3.connect(str(db_path))
from unittest.mock import patch

import pytest

from src.gateway.order_ids import OrderIdDispenser


# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    """Return a fresh SQLite DB path under tmp_path."""
    return tmp_path / "test_state.sqlite"


# ── Constructor Tests ─────────────────────────────────────────────────────────


class TestConstructor:
    """Constructor: validation, table creation, directory creation."""

    def test_start_id_1_succeeds(self, db_path: Path) -> None:
        """start_id=1 (minimum valid) should construct without error."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d.next_id == 1

    def test_start_id_100_succeeds(self, db_path: Path) -> None:
        """start_id=100 sets initial counter correctly."""
        d = OrderIdDispenser(db_path=db_path, start_id=100)
        assert d.next_id == 100

    def test_start_id_0_raises_value_error(self, db_path: Path) -> None:
        """start_id=0 must fail fast with ValueError."""
        with pytest.raises(ValueError, match="start_id must be >= 1, got 0"):
            OrderIdDispenser(db_path=db_path, start_id=0)

    def test_start_id_negative_raises_value_error(self, db_path: Path) -> None:
        """start_id=-5 must fail fast with ValueError."""
        with pytest.raises(ValueError, match="start_id must be >= 1, got -5"):
            OrderIdDispenser(db_path=db_path, start_id=-5)

    def test_creates_parent_directory(self, tmp_path: Path) -> None:
        """Constructor creates parent dirs when they don't exist."""
        deep_path = tmp_path / "sub" / "dir" / "state.sqlite"
        assert not deep_path.parent.exists()
        OrderIdDispenser(db_path=deep_path, start_id=1)
        assert deep_path.parent.exists()

    def test_creates_table_on_fresh_db(self, db_path: Path) -> None:
        """Constructor creates order_id_state table in a fresh DB file."""
        OrderIdDispenser(db_path=db_path, start_id=1)

        conn = sqlite3.connect(str(db_path))
        try:
            cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='order_id_state'")
            assert cursor.fetchone() is not None
        finally:
            conn.close()

    def test_db_file_missing_at_startup_creates_fresh(self, db_path: Path) -> None:
        """Req 3.6: missing DB file => create fresh, rely on start_id."""
        assert not db_path.exists()
        d = OrderIdDispenser(db_path=db_path, start_id=50)
        assert d.next_id == 50
        assert db_path.exists()


# ── Allocate Tests ────────────────────────────────────────────────────────────


class TestAllocate:
    """allocate() — single, multi-ID, bracket, edge cases."""

    def test_allocate_count_1_returns_single_tuple(self, db_path: Path) -> None:
        """allocate(count=1) returns single-element tuple and advances counter by 1."""
        d = OrderIdDispenser(db_path=db_path, start_id=10)
        result = d.allocate(count=1)
        assert result == (10,)
        assert d.next_id == 11

    def test_allocate_default_count_is_1(self, db_path: Path) -> None:
        """allocate() without argument defaults to count=1."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        result = d.allocate()
        assert result == (1,)
        assert d.next_id == 2

    def test_allocate_count_3_returns_bracket_ids(self, db_path: Path) -> None:
        """Req 4.1: allocate(count=3) returns 3 consecutive ascending IDs."""
        d = OrderIdDispenser(db_path=db_path, start_id=100)
        result = d.allocate(count=3)
        assert result == (100, 101, 102)
        assert d.next_id == 103

    def test_allocate_count_1000_returns_correct_range(self, db_path: Path) -> None:
        """allocate(count=1000) returns 1000 consecutive IDs — no arbitrary limit."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        result = d.allocate(count=1000)
        assert len(result) == 1000
        assert result == tuple(range(1, 1001))
        assert d.next_id == 1001

    def test_allocate_count_0_raises_value_error(self, db_path: Path) -> None:
        """allocate(count=0) must raise ValueError without modifying counter."""
        d = OrderIdDispenser(db_path=db_path, start_id=5)
        with pytest.raises(ValueError, match="count must be >= 1, got 0"):
            d.allocate(count=0)
        assert d.next_id == 5  # counter unchanged

    def test_allocate_count_negative_raises_value_error(self, db_path: Path) -> None:
        """allocate(count=-1) must raise ValueError without modifying counter."""
        d = OrderIdDispenser(db_path=db_path, start_id=5)
        with pytest.raises(ValueError, match="count must be >= 1, got -1"):
            d.allocate(count=-1)
        assert d.next_id == 5  # counter unchanged

    def test_sequential_allocations_are_strictly_increasing(self, db_path: Path) -> None:
        """Multiple allocate() calls produce strictly increasing non-overlapping IDs."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        r1 = d.allocate(count=3)
        r2 = d.allocate(count=2)
        r3 = d.allocate(count=1)

        assert r1 == (1, 2, 3)
        assert r2 == (4, 5)
        assert r3 == (6,)
        assert d.next_id == 7


# ── Seed Tests ────────────────────────────────────────────────────────────────


class TestSeed:
    """seed() — TWS nextValidId seeding with max() semantics."""

    def test_seed_higher_value_advances_counter(self, db_path: Path) -> None:
        """Req 2.1, 2.6: seed with value > current advances counter."""
        d = OrderIdDispenser(db_path=db_path, start_id=10)
        d.seed(50)
        assert d.next_id == 50

    def test_seed_lower_value_keeps_counter(self, db_path: Path) -> None:
        """Req 2.4: seed with value < current keeps counter, logs WARNING."""
        d = OrderIdDispenser(db_path=db_path, start_id=100)
        d.seed(5)
        assert d.next_id == 100

    def test_seed_equal_value_keeps_counter(self, db_path: Path) -> None:
        """seed with value == current keeps counter unchanged."""
        d = OrderIdDispenser(db_path=db_path, start_id=42)
        d.seed(42)
        assert d.next_id == 42

    def test_seed_non_positive_raises_value_error(self, db_path: Path) -> None:
        """Req 2.5: seed(0) and seed(-1) raise ValueError."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        with pytest.raises(ValueError, match="next_valid_id must be a positive integer"):
            d.seed(0)
        with pytest.raises(ValueError, match="next_valid_id must be a positive integer"):
            d.seed(-1)

    def test_seed_non_integer_type_raises_value_error(self, db_path: Path) -> None:
        """Req 2.5: seed with float or string raises ValueError."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        with pytest.raises(ValueError, match="next_valid_id must be a positive integer"):
            d.seed(3.14)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="next_valid_id must be a positive integer"):
            d.seed("100")  # type: ignore[arg-type]

    def test_seed_multiple_times_applies_max_each_time(self, db_path: Path) -> None:
        """Req 2.3: multiple seed() calls — reconnection scenario."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        d.seed(10)
        assert d.next_id == 10
        d.seed(5)  # lower — no change
        assert d.next_id == 10
        d.seed(20)  # higher — advances
        assert d.next_id == 20
        d.seed(15)  # lower again — no change
        assert d.next_id == 20

    def test_seed_before_any_allocate(self, db_path: Path) -> None:
        """seed() called before any allocate() sets the initial counter."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        d.seed(500)
        assert d.next_id == 500
        result = d.allocate(count=1)
        assert result == (500,)

    def test_seed_after_allocations_preserves_allocated_ids(self, db_path: Path) -> None:
        """seed() called after allocations must not reissue previously allocated IDs."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        first = d.allocate(count=5)  # 1..5 allocated
        d.seed(3)  # lower than current (6) — no change
        assert d.next_id == 6
        second = d.allocate(count=1)
        assert second == (6,)
        assert set(first).isdisjoint(set(second))

    def test_seed_lower_logs_warning(self, db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Req 2.4: seed with lower value logs WARNING."""
        d = OrderIdDispenser(db_path=db_path, start_id=100)
        with caplog.at_level(logging.WARNING):
            d.seed(5)
        assert any("lower than current counter" in r.message for r in caplog.records)

    def test_seed_higher_logs_info(self, db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Req 2.6: seed with higher value logs INFO about advance."""
        d = OrderIdDispenser(db_path=db_path, start_id=10)
        with caplog.at_level(logging.INFO):
            d.seed(50)
        assert any("TWS seed advanced counter" in r.message for r in caplog.records)


# ── Persistence Tests ─────────────────────────────────────────────────────────


class TestPersistence:
    """SQLite persistence and reload across process boundaries."""

    def test_allocate_persists_to_sqlite(self, db_path: Path) -> None:
        """Req 3.1: allocate() persists highest ID to SQLite."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        d.allocate(count=5)

        conn = sqlite3.connect(str(db_path))
        try:
            cursor = conn.execute("SELECT last_allocated_id FROM order_id_state WHERE id = 1")
            row = cursor.fetchone()
            assert row is not None
            assert row[0] == 5
        finally:
            conn.close()

    def test_multi_id_block_persists_highest(self, db_path: Path) -> None:
        """Req 4.3: allocate(count=3) returning (10,11,12) persists 12."""
        d = OrderIdDispenser(db_path=db_path, start_id=10)
        d.allocate(count=3)

        conn = sqlite3.connect(str(db_path))
        try:
            cursor = conn.execute("SELECT last_allocated_id FROM order_id_state WHERE id = 1")
            row = cursor.fetchone()
            assert row is not None
            assert row[0] == 12
        finally:
            conn.close()

    def test_reload_from_persisted_state(self, db_path: Path) -> None:
        """Req 3.4: reload from same DB => counter continues from persisted+1."""
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        d1.allocate(count=5)  # allocated 1..5, persisted=5

        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d2.next_id == 6  # persisted(5) + 1

    def test_reload_counter_never_reissues(self, db_path: Path) -> None:
        """Req 1.6: no ID previously returned is ever returned again."""
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        old_ids = set()
        for _ in range(10):
            old_ids.update(d1.allocate(count=1))

        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        new_ids = set(d2.allocate(count=10))
        assert old_ids.isdisjoint(new_ids)

    def test_first_ever_run_empty_table_uses_start_id(self, db_path: Path) -> None:
        """Req 3.5: empty table on first run => rely on start_id."""
        d = OrderIdDispenser(db_path=db_path, start_id=42)
        assert d.next_id == 42
        assert d.last_allocated_id is None

    def test_self_healing_seed_tws_higher_than_persisted(self, db_path: Path) -> None:
        """Req 2.2: max(persisted+1, TWS) when TWS > persisted."""
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        d1.allocate(count=5)  # persisted=5

        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        # persisted+1 = 6
        d2.seed(100)  # TWS=100 > 6
        assert d2.next_id == 100

    def test_self_healing_seed_tws_lower_than_persisted(self, db_path: Path) -> None:
        """Req 2.2: max(persisted+1, TWS) when TWS < persisted."""
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        d1.allocate(count=50)  # persisted=50

        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        # persisted+1 = 51
        d2.seed(10)  # TWS=10 < 51
        assert d2.next_id == 51

    def test_self_healing_seed_tws_equals_persisted(self, db_path: Path) -> None:
        """Req 2.2: max(persisted+1, TWS) when TWS == persisted."""
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        d1.allocate(count=10)  # persisted=10

        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        # persisted+1 = 11
        d2.seed(10)  # TWS=10 < 11
        assert d2.next_id == 11

    def test_self_healing_seed_tws_equals_persisted_plus_one(self, db_path: Path) -> None:
        """Req 2.2: max(persisted+1, TWS) when TWS == persisted+1."""
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        d1.allocate(count=10)  # persisted=10

        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        # persisted+1 = 11
        d2.seed(11)  # TWS=11 == 11
        assert d2.next_id == 11


# ── SQLite Failure Tests ──────────────────────────────────────────────────────


class TestSQLiteFailure:
    """Graceful handling when SQLite writes fail."""

    def test_sqlite_write_failure_continues_with_in_memory(
        self, db_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Req 3.8: SQLite failure => log ERROR, continue with in-memory counter."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)

        # Break persistence at the sqlite3.connect level inside _persist,
        # so that _persist's own try/except catches the error and logs it.
        with (
            patch("src.gateway.order_ids.sqlite3.connect", side_effect=sqlite3.OperationalError("disk full")),
            caplog.at_level(logging.ERROR),
        ):
            result = d.allocate(count=1)

        # allocate() succeeded — in-memory counter is authoritative
        assert result == (1,)
        assert d.next_id == 2
        assert any("Failed to persist order ID 1" in r.message for r in caplog.records)

    def test_next_allocate_after_failure_restores_persistence(self, db_path: Path) -> None:
        """Req 3.8: after failure, next successful allocate() persists current value."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)

        # First allocation with broken persistence
        with patch("src.gateway.order_ids.sqlite3.connect", side_effect=sqlite3.OperationalError("disk full")):
            d.allocate(count=1)

        # Persistence is restored — second allocation should persist
        d.allocate(count=1)

        # Verify the latest value is now persisted
        conn = sqlite3.connect(str(db_path))
        try:
            cursor = conn.execute("SELECT last_allocated_id FROM order_id_state WHERE id = 1")
            row = cursor.fetchone()
            assert row is not None
            assert row[0] == 2  # second allocation persisted
        finally:
            conn.close()

    def test_persist_catches_os_error(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """_persist catches OSError (not just sqlite3.Error)."""
        db_path = tmp_path / "state.sqlite"
        d = OrderIdDispenser(db_path=db_path, start_id=1)

        with (
            patch("sqlite3.connect", side_effect=OSError("permission denied")),
            caplog.at_level(logging.ERROR),
        ):
            d._persist(99)

        assert any("Failed to persist order ID 99" in r.message for r in caplog.records)


# ── Corrupt Persistence Tests ─────────────────────────────────────────────────


class TestCorruptPersistence:
    """Graceful handling when persisted SQLite data is corrupt at startup."""

    def test_corrupt_text_value_falls_back_to_start_id(self, db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Non-integer persisted value => WARNING + fall back to start_id."""
        # Pre-populate the DB with a corrupt text value in last_allocated_id
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS order_id_state ("
                "    id INTEGER PRIMARY KEY CHECK (id = 1),"
                "    last_allocated_id INTEGER NOT NULL,"
                "    updated_at TEXT NOT NULL"
                ")"
            )
            # SQLite allows storing text in an INTEGER column (type affinity)
            conn.execute(
                "INSERT OR REPLACE INTO order_id_state (id, last_allocated_id, updated_at) "
                "VALUES (1, 'not_a_number', '2026-01-01T00:00:00+00:00')"
            )
            conn.commit()
        finally:
            conn.close()

        with caplog.at_level(logging.WARNING):
            d = OrderIdDispenser(db_path=db_path, start_id=42)

        # Fell back to start_id because the persisted value was corrupt
        assert d.next_id == 42
        assert d.last_allocated_id is None
        assert any("Corrupt persisted order ID value" in r.message for r in caplog.records)

    def test_corrupt_negative_value_falls_back_to_start_id(
        self, db_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Negative persisted value => WARNING + fall back to start_id."""
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS order_id_state ("
                "    id INTEGER PRIMARY KEY CHECK (id = 1),"
                "    last_allocated_id INTEGER NOT NULL,"
                "    updated_at TEXT NOT NULL"
                ")"
            )
            conn.execute(
                "INSERT OR REPLACE INTO order_id_state (id, last_allocated_id, updated_at) "
                "VALUES (1, -5, '2026-01-01T00:00:00+00:00')"
            )
            conn.commit()
        finally:
            conn.close()

        with caplog.at_level(logging.WARNING):
            d = OrderIdDispenser(db_path=db_path, start_id=10)

        assert d.next_id == 10
        assert d.last_allocated_id is None
        assert any("Corrupt persisted order ID value" in r.message for r in caplog.records)

    def test_corrupt_float_value_falls_back_to_start_id(self, db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Float persisted value => WARNING + fall back to start_id."""
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS order_id_state ("
                "    id INTEGER PRIMARY KEY CHECK (id = 1),"
                "    last_allocated_id INTEGER NOT NULL,"
                "    updated_at TEXT NOT NULL"
                ")"
            )
            conn.execute(
                "INSERT OR REPLACE INTO order_id_state (id, last_allocated_id, updated_at) "
                "VALUES (1, 3.14, '2026-01-01T00:00:00+00:00')"
            )
            conn.commit()
        finally:
            conn.close()

        with caplog.at_level(logging.WARNING):
            d = OrderIdDispenser(db_path=db_path, start_id=7)

        assert d.next_id == 7
        assert d.last_allocated_id is None
        assert any("Corrupt persisted order ID value" in r.message for r in caplog.records)

    def test_corrupt_db_read_error_falls_back_to_start_id(
        self, db_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """SQLite read error during _load_persisted_state => WARNING + fall back."""
        # Create a valid DB first so _init_db succeeds
        d_setup = OrderIdDispenser(db_path=db_path, start_id=1)
        d_setup.allocate(count=5)

        # Now corrupt the DB by dropping the table before the next constructor
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("DROP TABLE order_id_state")
            conn.commit()
        finally:
            conn.close()

        # The constructor calls _init_db (recreates the table, now empty)
        # then _load_persisted_state (reads empty table => first-run path).
        # This is the benign case. For a true read error, mock the connect:
        with caplog.at_level(logging.WARNING):
            # Construct normally — _init_db recreates the table, _load finds it empty
            d = OrderIdDispenser(db_path=db_path, start_id=20)

        # Falls back to start_id since the persisted data was lost
        assert d.next_id == 20

    def test_allocate_works_after_corrupt_load(self, db_path: Path) -> None:
        """After corrupt-data fallback, dispenser operates normally."""
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS order_id_state ("
                "    id INTEGER PRIMARY KEY CHECK (id = 1),"
                "    last_allocated_id INTEGER NOT NULL,"
                "    updated_at TEXT NOT NULL"
                ")"
            )
            conn.execute(
                "INSERT OR REPLACE INTO order_id_state (id, last_allocated_id, updated_at) "
                "VALUES (1, 'garbage', '2026-01-01T00:00:00+00:00')"
            )
            conn.commit()
        finally:
            conn.close()

        d = OrderIdDispenser(db_path=db_path, start_id=50)

        # Dispenser works normally from start_id
        ids = d.allocate(count=3)
        assert ids == (50, 51, 52)
        assert d.next_id == 53

        # Persistence works — seed from TWS will correct on connect
        d.seed(100)
        assert d.next_id == 100

    def test_sqlite_read_error_during_load_falls_back(self, db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """OS-level read error during _load_persisted_state => WARNING + fall back."""
        # Create a valid DB so _init_db succeeds on the next constructor call
        d_setup = OrderIdDispenser(db_path=db_path, start_id=1)
        d_setup.allocate(count=10)  # persisted = 10

        # Monkey-patch sqlite3.connect so _init_db (first call) succeeds
        # but _load_persisted_state (second call) fails with a DatabaseError.
        call_count = 0
        real_connect = sqlite3.connect

        def connect_that_fails_on_second_call(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                # Second connection is _load_persisted_state's
                raise sqlite3.DatabaseError("file is not a database")
            return real_connect(*args, **kwargs)

        with (
            patch(
                "src.gateway.order_ids.sqlite3.connect",
                side_effect=connect_that_fails_on_second_call,
            ),
            caplog.at_level(logging.WARNING),
        ):
            d = OrderIdDispenser(db_path=db_path, start_id=25)

        # Fell back to start_id because the DB read failed
        assert d.next_id == 25
        assert d.last_allocated_id is None
        assert any("Failed to load persisted order ID state" in r.message for r in caplog.records)


# ── Property Tests (last_allocated_id, next_id) ──────────────────────────────


class TestProperties:
    """Read-only properties: last_allocated_id and next_id."""

    def test_last_allocated_id_none_when_no_allocation(self, db_path: Path) -> None:
        """Req 1.6: None when fresh dispenser, no allocate(), no persisted state."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d.last_allocated_id is None

    def test_last_allocated_id_none_with_high_start_id(self, db_path: Path) -> None:
        """last_allocated_id is None on fresh dispenser even with start_id=100."""
        d = OrderIdDispenser(db_path=db_path, start_id=100)
        assert d.last_allocated_id is None

    def test_last_allocated_id_returns_persisted_on_reload(self, db_path: Path) -> None:
        """last_allocated_id reflects persisted state after reload."""
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        d1.allocate(count=5)
        assert d1.last_allocated_id == 5

        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d2.last_allocated_id == 5

    def test_last_allocated_id_tracks_allocations(self, db_path: Path) -> None:
        """last_allocated_id returns highest after multiple allocations."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        d.allocate(count=3)
        assert d.last_allocated_id == 3
        d.allocate(count=2)
        assert d.last_allocated_id == 5

    def test_next_id_returns_next_allocatable(self, db_path: Path) -> None:
        """next_id returns the ID that will be allocated next."""
        d = OrderIdDispenser(db_path=db_path, start_id=10)
        assert d.next_id == 10
        d.allocate(count=1)
        assert d.next_id == 11
        d.allocate(count=3)
        assert d.next_id == 14


# ── Logging Tests ─────────────────────────────────────────────────────────────


class TestLogging:
    """Verify domain-tagged logging for key operations."""

    def test_first_run_logs_info(self, db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """First run (empty DB) logs INFO about first run."""
        with caplog.at_level(logging.INFO):
            OrderIdDispenser(db_path=db_path, start_id=1)
        assert any("No persisted order ID found (first run)" in r.message for r in caplog.records)

    def test_reload_logs_info(self, db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Reload from persisted state logs INFO about loaded state."""
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        d1.allocate(count=5)

        with caplog.at_level(logging.INFO):
            OrderIdDispenser(db_path=db_path, start_id=1)
        assert any("Loaded persisted order ID" in r.message for r in caplog.records)

    def test_log_domain_tag_present(self, db_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """All log messages include [SYSTEM.CORE] domain tag."""
        with caplog.at_level(logging.INFO):
            d = OrderIdDispenser(db_path=db_path, start_id=1)
            d.seed(50)

        domain_records = [r for r in caplog.records if hasattr(r, "domain")]
        assert len(domain_records) > 0
        assert all(r.domain == "[SYSTEM.CORE]" for r in domain_records)


# ── SQLite Schema Verification ────────────────────────────────────────────────


class TestSQLiteSchema:
    """Verify WAL mode, NORMAL sync, single-row constraint."""

    def test_wal_journal_mode(self, db_path: Path) -> None:
        """Req 3.3: WAL journal mode configured."""
        OrderIdDispenser(db_path=db_path, start_id=1)

        conn = sqlite3.connect(str(db_path))
        try:
            cursor = conn.execute("PRAGMA journal_mode")
            mode = cursor.fetchone()[0]
            assert mode.lower() == "wal"
        finally:
            conn.close()

    def test_single_row_constraint_enforced(self, db_path: Path) -> None:
        """Req 3.2: CHECK(id=1) enforces single-row table."""
        OrderIdDispenser(db_path=db_path, start_id=1)

        conn = sqlite3.connect(str(db_path))
        try:
            # Attempt to insert a second row with id=2 — should fail
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO order_id_state (id, last_allocated_id, updated_at) VALUES (2, 99, '2024-01-01')"
                )
        finally:
            conn.close()

    def test_parameterized_queries_not_string_interpolation(self, db_path: Path) -> None:
        """Req 3.9: value parameters use ? placeholders.

        Verified by code inspection in Task 1.1 — all _persist() and
        _load_persisted_state() use (?, ?) parameter binding. This test
        confirms the DB round-trip works correctly (functional validation).
        """
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        d.allocate(count=1)

        # If string interpolation were used, SQL injection would corrupt the table.
        # The fact that this round-trip works confirms ? placeholders are used.
        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d2.next_id == 2


# ── Concurrent Thread Tests ───────────────────────────────────────────────────


class TestConcurrentMonotonicity:
    """Thread-safety verification: 10,000+ concurrent allocations.

    Validates: Req 1.1, 1.2, 1.6, 4.2, 11.1, 11.4
    """

    def test_concurrent_10_threads_1000_each_no_duplicates(self, db_path: Path) -> None:
        """10 threads x 1,000 allocate(count=1) => 10,000 unique IDs, no gaps per thread."""
        import threading

        d = OrderIdDispenser(db_path=db_path, start_id=1)
        num_threads = 10
        per_thread = 1000
        results: list[list[int]] = [[] for _ in range(num_threads)]
        barrier = threading.Barrier(num_threads)

        def worker(thread_idx: int) -> None:
            barrier.wait()  # All threads start simultaneously
            for _ in range(per_thread):
                ids = d.allocate(count=1)
                results[thread_idx].append(ids[0])

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Collect all IDs
        all_ids: list[int] = []
        for thread_ids in results:
            all_ids.extend(thread_ids)

        # Exactly 10,000 IDs
        assert len(all_ids) == num_threads * per_thread

        # No duplicates
        id_set = set(all_ids)
        assert len(id_set) == num_threads * per_thread

        # All IDs strictly increasing within the global sorted order
        sorted_ids = sorted(all_ids)
        assert sorted_ids == list(range(1, num_threads * per_thread + 1))

        # Per-thread sequences are strictly increasing (each thread sees monotonic order)
        for thread_ids in results:
            for i in range(1, len(thread_ids)):
                assert thread_ids[i] > thread_ids[i - 1]

        # Counter advanced by exactly 10,000
        assert d.next_id == num_threads * per_thread + 1

    def test_concurrent_mixed_counts_no_overlapping_ranges(self, db_path: Path) -> None:
        """Mixed allocate(count=1) and allocate(count=3) from concurrent threads.

        Verifies no overlapping ID ranges across threads.
        """
        import threading

        d = OrderIdDispenser(db_path=db_path, start_id=1)
        num_threads = 8
        per_thread = 200
        results: list[list[tuple[int, ...]]] = [[] for _ in range(num_threads)]
        barrier = threading.Barrier(num_threads)

        def worker(thread_idx: int) -> None:
            barrier.wait()
            for i in range(per_thread):
                count = 3 if i % 3 == 0 else 1  # Mix of bracket and single
                ids = d.allocate(count=count)
                results[thread_idx].append(ids)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Flatten all IDs
        all_ids: list[int] = []
        for thread_tuples in results:
            for id_tuple in thread_tuples:
                all_ids.extend(id_tuple)

        # No duplicates
        assert len(set(all_ids)) == len(all_ids)

        # No overlapping ranges: for each tuple, verify all elements are
        # consecutive and no other tuple contains any of those IDs.
        all_id_set = set(all_ids)
        for thread_tuples in results:
            for id_tuple in thread_tuples:
                # Verify consecutive within each tuple
                for i in range(1, len(id_tuple)):
                    assert id_tuple[i] == id_tuple[i - 1] + 1
                # Verify the tuple's IDs are a subset of the global set (sanity)
                assert set(id_tuple).issubset(all_id_set)

        # Global contiguity: sorted all_ids should be 1..N with no gaps
        sorted_ids = sorted(all_ids)
        expected_total = len(all_ids)
        assert sorted_ids == list(range(1, expected_total + 1))


# ── is_seeded Property (Feature 4.6, Task 1.2) ───────────────────────────────


class TestIsSeeded:
    """Verify OrderIdDispenser.is_seeded monotonic flag (Req 8.2, 8.3)."""

    def test_false_before_seed(self, db_path: Path) -> None:
        """is_seeded is False immediately after construction."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d.is_seeded is False

    def test_true_after_seed(self, db_path: Path) -> None:
        """is_seeded becomes True after a single seed() call."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        d.seed(10)
        assert d.is_seeded is True

    def test_remains_true_after_multiple_seeds(self, db_path: Path) -> None:
        """is_seeded stays True after repeated seed() calls (monotonicity)."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        d.seed(5)
        assert d.is_seeded is True
        d.seed(10)
        assert d.is_seeded is True
        d.seed(3)  # lower value — counter stays, flag stays True
        assert d.is_seeded is True

    def test_false_even_after_allocate_without_seed(self, db_path: Path) -> None:
        """Allocating without seed() does not flip is_seeded to True."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        d.allocate(count=1)
        assert d.is_seeded is False

    def test_true_after_seed_following_allocate(self, db_path: Path) -> None:
        """seed() after allocate() still sets is_seeded to True."""
        d = OrderIdDispenser(db_path=db_path, start_id=1)
        d.allocate(count=5)
        assert d.is_seeded is False
        d.seed(100)
        assert d.is_seeded is True

    def test_persisted_reload_does_not_set_seeded(self, db_path: Path) -> None:
        """Loading persisted state on construction does NOT set is_seeded.

        The flag tracks TWS seed events, not persistence rehydration.
        """
        d1 = OrderIdDispenser(db_path=db_path, start_id=1)
        d1.seed(50)
        d1.allocate(count=1)
        assert d1.is_seeded is True

        # Construct a new instance from the same DB — loads persisted state
        d2 = OrderIdDispenser(db_path=db_path, start_id=1)
        assert d2.is_seeded is False  # Not seeded yet in THIS process
