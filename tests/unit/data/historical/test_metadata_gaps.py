"""Unit tests for MetadataIndex trading_schedule functionality.

Coverage targets per tasks.md Task 1.1 and Task 1.3:

Unit tests (example-based)
───────────────────────────
* get_trading_schedule returns None for non-existent key
* Round-trip: upsert followed by get returns identical values
* Upsert with same key overwrites previous values atomically
* Idempotent table creation on repeated _initialise_schema() calls
* Parameterised SQL (symbols with SQL metacharacters are safe)
* Upsert with None/empty trading_hours stores NULL and logs WARNING
* Upsert with None/empty liquid_hours stores NULL and logs WARNING
* Different (symbol, sec_type, exchange, currency) keys are independent
* Single row per contract key after multiple upserts (no duplicates)
* Tables exist including trading_schedule after construction

All tests use pytest's ``tmp_path`` fixture for ephemeral SQLite files.
No live TWS connection is required.
"""

from __future__ import annotations

import logging
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.data.historical.metadata import MetadataIndex


# ---------------------------------------------------------------------------
# Shared factory helpers
# ---------------------------------------------------------------------------


def _make_index(tmp_path: Path) -> MetadataIndex:
    """Return a fresh MetadataIndex backed by an ephemeral SQLite file."""
    return MetadataIndex(db_path=tmp_path / "metadata.sqlite")


# ---------------------------------------------------------------------------
# trading_schedule — get/upsert
# ---------------------------------------------------------------------------


class TestTradingScheduleGet:
    """Tests for get_trading_schedule()."""

    def test_returns_none_for_nonexistent_key(self, tmp_path: Path) -> None:
        """Req 6.5: get_trading_schedule returns None when no record exists."""
        idx = _make_index(tmp_path)
        result = idx.get_trading_schedule("AAPL", "STK", "SMART", "USD")
        idx.close()
        assert result is None

    def test_returns_none_different_exchange(self, tmp_path: Path) -> None:
        """Query with different exchange returns None."""
        idx = _make_index(tmp_path)
        idx.upsert_trading_schedule(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "20090507:0930-1600",
            "20090507:0930-1600",
            "US/Eastern",
        )
        result = idx.get_trading_schedule("AAPL", "STK", "NYSE", "USD")
        idx.close()
        assert result is None


class TestTradingScheduleUpsert:
    """Tests for upsert_trading_schedule()."""

    def test_round_trip_returns_identical_values(self, tmp_path: Path) -> None:
        """Req 6.3/6.4: upsert then get returns the same values."""
        idx = _make_index(tmp_path)
        trading = "20090507:0930-1600;20090508:0930-1600"
        liquid = "20090507:0930-1600;20090508:0930-1600"
        tz_id = "US/Eastern"

        idx.upsert_trading_schedule("AAPL", "STK", "SMART", "USD", trading, liquid, tz_id)
        result = idx.get_trading_schedule("AAPL", "STK", "SMART", "USD")
        idx.close()

        assert result is not None
        assert result == (trading, liquid, tz_id)

    def test_upsert_overwrites_previous_values(self, tmp_path: Path) -> None:
        """Req 6.3: second upsert with same key overwrites atomically."""
        idx = _make_index(tmp_path)
        idx.upsert_trading_schedule(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "OLD_TRADING",
            "OLD_LIQUID",
            "US/Eastern",
        )
        idx.upsert_trading_schedule(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "NEW_TRADING",
            "NEW_LIQUID",
            "US/Central",
        )
        result = idx.get_trading_schedule("AAPL", "STK", "SMART", "USD")
        idx.close()

        assert result is not None
        assert result == ("NEW_TRADING", "NEW_LIQUID", "US/Central")

    def test_different_keys_are_independent(self, tmp_path: Path) -> None:
        """Different composite keys store independent records."""
        idx = _make_index(tmp_path)
        idx.upsert_trading_schedule(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "AAPL_TH",
            "AAPL_LH",
            "US/Eastern",
        )
        idx.upsert_trading_schedule(
            "ES",
            "FUT",
            "CME",
            "USD",
            "ES_TH",
            "ES_LH",
            "US/Central",
        )

        aapl = idx.get_trading_schedule("AAPL", "STK", "SMART", "USD")
        es = idx.get_trading_schedule("ES", "FUT", "CME", "USD")
        idx.close()

        assert aapl == ("AAPL_TH", "AAPL_LH", "US/Eastern")
        assert es == ("ES_TH", "ES_LH", "US/Central")

    def test_single_row_per_key_after_multiple_upserts(self, tmp_path: Path) -> None:
        """UPSERT must not create duplicate rows."""
        idx = _make_index(tmp_path)
        for i in range(5):
            idx.upsert_trading_schedule(
                "AAPL",
                "STK",
                "SMART",
                "USD",
                f"TH_{i}",
                f"LH_{i}",
                "US/Eastern",
            )

        cursor = idx._conn.execute(
            "SELECT COUNT(*) FROM trading_schedule "
            "WHERE symbol='AAPL' AND sec_type='STK' AND exchange='SMART' AND currency='USD';"
        )
        count = cursor.fetchone()[0]
        idx.close()
        assert count == 1


class TestTradingScheduleNullHandling:
    """Tests for None/empty trading_hours and liquid_hours (Req 1.2)."""

    def test_none_trading_hours_stores_null_logs_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Req 1.2: None trading_hours stores NULL and logs WARNING."""
        idx = _make_index(tmp_path)
        with caplog.at_level(logging.WARNING):
            idx.upsert_trading_schedule(
                "AAPL",
                "STK",
                "SMART",
                "USD",
                None,
                "20090507:0930-1600",
                "US/Eastern",
            )

        result = idx.get_trading_schedule("AAPL", "STK", "SMART", "USD")
        idx.close()

        assert result is not None
        assert result[0] is None  # trading_hours stored as NULL
        assert result[1] == "20090507:0930-1600"
        assert result[2] == "US/Eastern"
        assert any("trading_hours is None/empty" in msg for msg in caplog.messages)

    def test_empty_trading_hours_stores_null_logs_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Req 1.2: empty string trading_hours stores NULL and logs WARNING."""
        idx = _make_index(tmp_path)
        with caplog.at_level(logging.WARNING):
            idx.upsert_trading_schedule(
                "MSFT",
                "STK",
                "SMART",
                "USD",
                "",
                "20090507:0930-1600",
                "US/Eastern",
            )

        result = idx.get_trading_schedule("MSFT", "STK", "SMART", "USD")
        idx.close()

        assert result is not None
        assert result[0] is None
        assert any("trading_hours is None/empty" in msg for msg in caplog.messages)

    def test_none_liquid_hours_stores_null_logs_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Req 1.2: None liquid_hours stores NULL and logs WARNING."""
        idx = _make_index(tmp_path)
        with caplog.at_level(logging.WARNING):
            idx.upsert_trading_schedule(
                "AAPL",
                "STK",
                "SMART",
                "USD",
                "20090507:0930-1600",
                None,
                "US/Eastern",
            )

        result = idx.get_trading_schedule("AAPL", "STK", "SMART", "USD")
        idx.close()

        assert result is not None
        assert result[0] == "20090507:0930-1600"
        assert result[1] is None  # liquid_hours stored as NULL
        assert any("liquid_hours is None/empty" in msg for msg in caplog.messages)

    def test_empty_liquid_hours_stores_null_logs_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Req 1.2: empty string liquid_hours stores NULL and logs WARNING."""
        idx = _make_index(tmp_path)
        with caplog.at_level(logging.WARNING):
            idx.upsert_trading_schedule(
                "MSFT",
                "STK",
                "SMART",
                "USD",
                "20090507:0930-1600",
                "",
                "US/Eastern",
            )

        result = idx.get_trading_schedule("MSFT", "STK", "SMART", "USD")
        idx.close()

        assert result is not None
        assert result[1] is None
        assert any("liquid_hours is None/empty" in msg for msg in caplog.messages)


class TestTradingScheduleSchema:
    """Tests for schema correctness and parameterised SQL safety."""

    def test_tables_exist_including_trading_schedule(self, tmp_path: Path) -> None:
        """trading_schedule table must exist after construction."""
        idx = _make_index(tmp_path)
        cursor = idx._conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;")
        tables = {row[0] for row in cursor.fetchall()}
        idx.close()
        assert "trading_schedule" in tables

    def test_idempotent_schema_creation(self, tmp_path: Path) -> None:
        """Req 6.2: repeated _initialise_schema() calls do not error."""
        idx = _make_index(tmp_path)
        # Insert data before re-running schema creation.
        idx.upsert_trading_schedule(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "TH",
            "LH",
            "US/Eastern",
        )
        # Re-run schema creation (idempotent via IF NOT EXISTS).
        idx._initialise_schema()

        # Data must survive the second schema init call.
        result = idx.get_trading_schedule("AAPL", "STK", "SMART", "USD")
        idx.close()
        assert result == ("TH", "LH", "US/Eastern")

    def test_sql_injection_in_symbol_is_safe(self, tmp_path: Path) -> None:
        """Req 6.6: SQL metacharacters in symbols are safely parameterised."""
        idx = _make_index(tmp_path)
        malicious_symbol = "A'; DROP TABLE trading_schedule; --"
        idx.upsert_trading_schedule(
            malicious_symbol,
            "STK",
            "SMART",
            "USD",
            "TH",
            "LH",
            "US/Eastern",
        )

        # Table must still exist.
        cursor = idx._conn.execute("SELECT name FROM sqlite_master WHERE name='trading_schedule';")
        assert cursor.fetchone() is not None

        # Value must round-trip correctly.
        result = idx.get_trading_schedule(malicious_symbol, "STK", "SMART", "USD")
        idx.close()
        assert result == ("TH", "LH", "US/Eastern")

    def test_sql_injection_in_exchange_is_safe(self, tmp_path: Path) -> None:
        """Req 6.6: SQL metacharacters in exchange are safely parameterised."""
        idx = _make_index(tmp_path)
        malicious_exchange = "SMART'; DELETE FROM trading_schedule WHERE '1'='1"
        idx.upsert_trading_schedule(
            "AAPL",
            "STK",
            malicious_exchange,
            "USD",
            "TH",
            "LH",
            "US/Eastern",
        )

        result = idx.get_trading_schedule("AAPL", "STK", malicious_exchange, "USD")
        idx.close()
        assert result == ("TH", "LH", "US/Eastern")


# ---------------------------------------------------------------------------
# data_gaps — DDL, CRUD, and edge cases
# ---------------------------------------------------------------------------


class TestDataGaps:
    """Tests for data_gaps table and associated public methods (Task 1.4)."""

    def test_data_gaps_table_exists(self, tmp_path: Path) -> None:
        """data_gaps table must exist after construction."""
        idx = _make_index(tmp_path)
        cursor = idx._conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;")
        tables = {row[0] for row in cursor.fetchall()}
        idx.close()
        assert "data_gaps" in tables

    def test_data_gaps_index_exists(self, tmp_path: Path) -> None:
        """idx_data_gaps_contract index must exist after construction."""
        idx = _make_index(tmp_path)
        cursor = idx._conn.execute("SELECT name FROM sqlite_master WHERE type='index' ORDER BY name;")
        indexes = {row[0] for row in cursor.fetchall()}
        idx.close()
        assert "idx_data_gaps_contract" in indexes

    def test_get_data_gaps_returns_empty_list_for_no_records(self, tmp_path: Path) -> None:
        """Req 5.5: get_data_gaps returns empty list when no records exist."""
        idx = _make_index(tmp_path)
        result = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()
        assert result == []

    def test_record_data_gap_and_get_round_trip(self, tmp_path: Path) -> None:
        """Insert one gap, get it back, verify fields."""
        idx = _make_index(tmp_path)
        ts = datetime(2024, 3, 15, 14, 30, 0, tzinfo=UTC)
        idx.record_data_gap("AAPL", "STK", "5 mins", ts, "missing_bar")
        idx._conn.commit()  # Caller controls commit for record_data_gap

        gaps = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()

        assert len(gaps) == 1
        assert gaps[0]["symbol"] == "AAPL"
        assert gaps[0]["sec_type"] == "STK"
        assert gaps[0]["bar_size"] == "5 mins"
        assert gaps[0]["gap_type"] == "missing_bar"
        assert "2024-03-15T14:30:00" in gaps[0]["expected_timestamp"]

    def test_record_data_gap_idempotent_insert_or_ignore(self, tmp_path: Path) -> None:
        """Same gap inserted twice, count is still 1 (INSERT OR IGNORE)."""
        idx = _make_index(tmp_path)
        ts = datetime(2024, 3, 15, 14, 30, 0, tzinfo=UTC)
        idx.record_data_gap("AAPL", "STK", "5 mins", ts, "missing_bar")
        idx.record_data_gap("AAPL", "STK", "5 mins", ts, "missing_bar")
        idx._conn.commit()

        gaps = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()
        assert len(gaps) == 1

    def test_record_data_gap_invalid_gap_type_raises_value_error(self, tmp_path: Path) -> None:
        """Req 5.6: ValueError raised BEFORE SQL for invalid gap_type."""
        idx = _make_index(tmp_path)
        ts = datetime(2024, 3, 15, 14, 30, 0, tzinfo=UTC)
        with pytest.raises(ValueError, match="Invalid gap_type"):
            idx.record_data_gap("AAPL", "STK", "5 mins", ts, "invalid_type")
        idx.close()

    def test_record_data_gaps_batch_inserts_and_commits(self, tmp_path: Path) -> None:
        """Batch insert multiple gaps, verify all present after single commit."""
        idx = _make_index(tmp_path)
        gaps = [
            (datetime(2024, 3, 15, 14, 30, 0, tzinfo=UTC), "missing_bar"),
            (datetime(2024, 3, 15, 15, 0, 0, tzinfo=UTC), "missing_session"),
            (datetime(2024, 3, 15, 15, 30, 0, tzinfo=UTC), "missing_bar"),
        ]
        idx.record_data_gaps_batch("AAPL", "STK", "5 mins", gaps)

        result = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()
        assert len(result) == 3

    def test_record_data_gaps_batch_invalid_type_raises_before_sql(self, tmp_path: Path) -> None:
        """One bad type in batch, ValueError raised, no records inserted."""
        idx = _make_index(tmp_path)
        gaps = [
            (datetime(2024, 3, 15, 14, 30, 0, tzinfo=UTC), "missing_bar"),
            (datetime(2024, 3, 15, 15, 0, 0, tzinfo=UTC), "bad_type"),
        ]
        with pytest.raises(ValueError, match="Invalid gap_type"):
            idx.record_data_gaps_batch("AAPL", "STK", "5 mins", gaps)

        # No records should exist since validation is upfront.
        result = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()
        assert result == []

    def test_delete_data_gaps_removes_all_for_contract(self, tmp_path: Path) -> None:
        """Insert 3 gaps, delete, verify empty."""
        idx = _make_index(tmp_path)
        gaps = [
            (datetime(2024, 3, 15, 14, 30, 0, tzinfo=UTC), "missing_bar"),
            (datetime(2024, 3, 15, 15, 0, 0, tzinfo=UTC), "missing_bar"),
            (datetime(2024, 3, 15, 15, 30, 0, tzinfo=UTC), "missing_session"),
        ]
        idx.record_data_gaps_batch("AAPL", "STK", "5 mins", gaps)

        idx.delete_data_gaps("AAPL", "STK", "5 mins")

        result = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()
        assert result == []

    def test_get_data_gaps_ordered_by_timestamp_asc(self, tmp_path: Path) -> None:
        """Insert in random order, get returns sorted by expected_timestamp ASC."""
        idx = _make_index(tmp_path)
        # Insert out of chronological order.
        gaps = [
            (datetime(2024, 3, 15, 16, 0, 0, tzinfo=UTC), "missing_bar"),
            (datetime(2024, 3, 15, 14, 0, 0, tzinfo=UTC), "missing_bar"),
            (datetime(2024, 3, 15, 15, 0, 0, tzinfo=UTC), "missing_session"),
        ]
        idx.record_data_gaps_batch("AAPL", "STK", "5 mins", gaps)

        result = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()

        timestamps = [row["expected_timestamp"] for row in result]
        assert timestamps == sorted(timestamps)
        assert "14:00:00" in timestamps[0]
        assert "15:00:00" in timestamps[1]
        assert "16:00:00" in timestamps[2]


class TestDataGapsEdgeCases:
    """Edge-case tests for data_gaps methods (Task 1.6)."""

    def test_record_data_gap_does_not_auto_commit(self, tmp_path: Path) -> None:
        """record_data_gap() does NOT auto-commit — caller controls transaction."""
        idx = _make_index(tmp_path)
        ts = datetime(2024, 6, 1, 10, 0, 0, tzinfo=UTC)
        idx.record_data_gap("AAPL", "STK", "5 mins", ts, "missing_bar")
        # No explicit commit — data should NOT be visible to a second connection.

        db_file = tmp_path / "metadata.sqlite"
        conn2 = sqlite3.connect(str(db_file))
        conn2.row_factory = sqlite3.Row
        rows = conn2.execute(
            "SELECT * FROM data_gaps WHERE symbol='AAPL' AND sec_type='STK' AND bar_size='5 mins';"
        ).fetchall()
        assert len(rows) == 0, "Uncommitted data should not be visible to second connection"

        # Now commit on original connection
        idx._conn.commit()

        rows = conn2.execute(
            "SELECT * FROM data_gaps WHERE symbol='AAPL' AND sec_type='STK' AND bar_size='5 mins';"
        ).fetchall()
        assert len(rows) == 1, "Committed data should now be visible"

        conn2.close()
        idx.close()

    def test_record_data_gaps_batch_commits_once(self, tmp_path: Path) -> None:
        """Batch insert commits internally; single insert does NOT commit."""
        idx = _make_index(tmp_path)
        db_file = tmp_path / "metadata.sqlite"

        # Batch inserts and commits internally
        gaps_batch = [
            (datetime(2024, 6, 1, 10, 0, 0, tzinfo=UTC), "missing_bar"),
            (datetime(2024, 6, 1, 10, 5, 0, tzinfo=UTC), "missing_bar"),
        ]
        idx.record_data_gaps_batch("AAPL", "STK", "5 mins", gaps_batch)

        # Verify batch records are visible (committed)
        conn2 = sqlite3.connect(str(db_file))
        conn2.row_factory = sqlite3.Row
        rows = conn2.execute(
            "SELECT * FROM data_gaps WHERE symbol='AAPL' AND sec_type='STK' AND bar_size='5 mins';"
        ).fetchall()
        assert len(rows) == 2, "Batch should have committed"

        # Now insert via single record_data_gap WITHOUT commit
        ts_single = datetime(2024, 6, 1, 10, 10, 0, tzinfo=UTC)
        idx.record_data_gap("AAPL", "STK", "5 mins", ts_single, "missing_bar")

        # Second connection should NOT see the uncommitted single insert
        rows = conn2.execute(
            "SELECT * FROM data_gaps WHERE symbol='AAPL' AND sec_type='STK' AND bar_size='5 mins';"
        ).fetchall()
        assert len(rows) == 2, "Single insert without commit should not be visible"

        conn2.close()
        idx.close()

    def test_database_error_propagation_locked_db(self, tmp_path: Path) -> None:
        """Req 5.4: database errors propagate immediately (not swallowed)."""
        idx = _make_index(tmp_path)
        db_file = tmp_path / "metadata.sqlite"

        # Reduce busy timeout so test completes quickly
        idx._conn.execute("PRAGMA busy_timeout = 100;")

        # Open second connection and acquire exclusive lock
        conn2 = sqlite3.connect(str(db_file))
        conn2.execute("BEGIN EXCLUSIVE;")

        gaps = [
            (datetime(2024, 6, 1, 10, 0, 0, tzinfo=UTC), "missing_bar"),
        ]

        with pytest.raises(sqlite3.OperationalError):
            idx.record_data_gaps_batch("AAPL", "STK", "5 mins", gaps)

        conn2.rollback()
        conn2.close()
        idx.close()

    def test_delete_then_reinsert_cycle(self, tmp_path: Path) -> None:
        """Idempotent re-run pattern: insert N → delete → insert M → verify M."""
        idx = _make_index(tmp_path)

        # Insert 5 gaps
        gaps_5 = [(datetime(2024, 6, 1, 10, i * 5, 0, tzinfo=UTC), "missing_bar") for i in range(5)]
        idx.record_data_gaps_batch("AAPL", "STK", "5 mins", gaps_5)
        assert len(idx.get_data_gaps("AAPL", "STK", "5 mins")) == 5

        # Delete all
        idx.delete_data_gaps("AAPL", "STK", "5 mins")
        assert len(idx.get_data_gaps("AAPL", "STK", "5 mins")) == 0

        # Insert 3 NEW gaps
        gaps_3 = [(datetime(2024, 7, 1, 14, i * 10, 0, tzinfo=UTC), "missing_session") for i in range(3)]
        idx.record_data_gaps_batch("AAPL", "STK", "5 mins", gaps_3)

        result = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()
        assert len(result) == 3

    def test_record_data_gap_different_gap_types_same_timestamp_both_stored(self, tmp_path: Path) -> None:
        """UNIQUE constraint includes gap_type — same timestamp, different types coexist."""
        idx = _make_index(tmp_path)
        ts = datetime(2024, 6, 1, 10, 0, 0, tzinfo=UTC)

        idx.record_data_gap("AAPL", "STK", "5 mins", ts, "missing_bar")
        idx.record_data_gap("AAPL", "STK", "5 mins", ts, "missing_session")
        idx._conn.commit()

        result = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()
        assert len(result) == 2

    def test_delete_data_gaps_does_not_affect_other_contracts(self, tmp_path: Path) -> None:
        """Deleting gaps for one contract leaves other contracts intact."""
        idx = _make_index(tmp_path)

        # Insert gaps for AAPL/STK/5 mins
        aapl_gaps = [
            (datetime(2024, 6, 1, 10, 0, 0, tzinfo=UTC), "missing_bar"),
            (datetime(2024, 6, 1, 10, 5, 0, tzinfo=UTC), "missing_bar"),
        ]
        idx.record_data_gaps_batch("AAPL", "STK", "5 mins", aapl_gaps)

        # Insert gaps for ES/FUT/1 day
        es_gaps = [
            (datetime(2024, 6, 1, 0, 0, 0, tzinfo=UTC), "missing_session"),
            (datetime(2024, 6, 2, 0, 0, 0, tzinfo=UTC), "missing_session"),
            (datetime(2024, 6, 3, 0, 0, 0, tzinfo=UTC), "missing_session"),
        ]
        idx.record_data_gaps_batch("ES", "FUT", "1 day", es_gaps)

        # Delete AAPL gaps only
        idx.delete_data_gaps("AAPL", "STK", "5 mins")

        # ES gaps should still be present
        es_result = idx.get_data_gaps("ES", "FUT", "1 day")
        aapl_result = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()

        assert len(aapl_result) == 0
        assert len(es_result) == 3


# ---------------------------------------------------------------------------
# Property test — Property 9: Trading schedule upsert round-trip
# Feature: data-normalization-gap-detection, Property 9: Trading schedule round-trip
# **Validates: Requirements 6.3, 6.4**
# ---------------------------------------------------------------------------

# Hypothesis strategies for valid trading schedule components.
_st_symbol = st.text(
    alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd")),
    min_size=1,
    max_size=10,
)
_st_sec_type = st.sampled_from(["STK", "OPT", "FUT"])
_st_exchange = st.text(
    min_size=1,
    max_size=20,
    alphabet=st.characters(whitelist_categories=("Lu",)),
)
_st_currency = st.from_regex(r"[A-Z]{3}", fullmatch=True)
_st_trading_hours = st.text(
    min_size=1,
    max_size=200,
    alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd", "P")),
)
_st_liquid_hours = st.text(
    min_size=1,
    max_size=200,
    alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd", "P")),
)
_st_timezone_id = st.sampled_from(
    ["US/Eastern", "US/Central", "US/Pacific", "Europe/London", "Asia/Tokyo", "Australia/Sydney"]
)

# Hypothesis strategies for data_gaps property tests (Properties 6, 7, 8).
_st_bar_size = st.sampled_from(["1 min", "5 mins", "15 mins", "30 mins", "1 hour", "1 day"])
_st_gap_type = st.sampled_from(["missing_bar", "missing_session"])
_st_utc_datetime = st.datetimes(
    min_value=datetime(2000, 1, 1),
    max_value=datetime(2099, 12, 31, 23, 59, 59, 999999),
    timezones=st.just(UTC),
)


@given(
    symbol=_st_symbol,
    sec_type=_st_sec_type,
    exchange=_st_exchange,
    currency=_st_currency,
    trading_hours=_st_trading_hours,
    liquid_hours=_st_liquid_hours,
    timezone_id=_st_timezone_id,
    trading_hours_2=_st_trading_hours,
    liquid_hours_2=_st_liquid_hours,
    timezone_id_2=_st_timezone_id,
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_property_9_trading_schedule_round_trip(  # noqa: PLR0913
    symbol: str,
    sec_type: str,
    exchange: str,
    currency: str,
    trading_hours: str,
    liquid_hours: str,
    timezone_id: str,
    trading_hours_2: str,
    liquid_hours_2: str,
    timezone_id_2: str,
) -> None:
    """Property 9: upsert_trading_schedule → get_trading_schedule returns identical values.

    For any valid composite key (symbol, sec_type, exchange, currency) and any
    valid trading schedule data (trading_hours, liquid_hours, timezone_id):
    1. Upserting followed by get MUST return the exact same values.
    2. A second upsert with the same key MUST atomically overwrite previous values.

    Uses a fresh temporary directory per test invocation (via tempfile) so that
    Hypothesis can manage the example lifecycle independently of pytest fixtures.

    **Validates: Requirements 6.3, 6.4**
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "prop9.sqlite"
        idx = MetadataIndex(db_path=db_file)

        # First upsert + round-trip assertion
        idx.upsert_trading_schedule(symbol, sec_type, exchange, currency, trading_hours, liquid_hours, timezone_id)
        result = idx.get_trading_schedule(symbol, sec_type, exchange, currency)

        assert result is not None, "Expected a tuple, got None after first upsert"
        assert result == (trading_hours, liquid_hours, timezone_id), (
            f"Round-trip mismatch: stored ({trading_hours!r}, {liquid_hours!r}, {timezone_id!r}), got {result!r}"
        )

        # Second upsert with different values — overwrite assertion
        idx.upsert_trading_schedule(
            symbol, sec_type, exchange, currency, trading_hours_2, liquid_hours_2, timezone_id_2
        )
        result_2 = idx.get_trading_schedule(symbol, sec_type, exchange, currency)

        assert result_2 is not None, "Expected a tuple, got None after second upsert"
        assert result_2 == (trading_hours_2, liquid_hours_2, timezone_id_2), (
            f"Overwrite mismatch: stored ({trading_hours_2!r}, {liquid_hours_2!r}, {timezone_id_2!r}), got {result_2!r}"
        )

        idx.close()


# ---------------------------------------------------------------------------
# Property test — Property 6: data_gaps insert idempotency
# Feature: data-normalization-gap-detection, Property 6
# **Validates: Requirements 5.4**
# ---------------------------------------------------------------------------


@given(
    symbol=_st_symbol,
    sec_type=_st_sec_type,
    bar_size=_st_bar_size,
    expected_timestamp=_st_utc_datetime,
    gap_type=_st_gap_type,
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_property_6_data_gaps_insert_idempotency(
    symbol: str,
    sec_type: str,
    bar_size: str,
    expected_timestamp: datetime,
    gap_type: str,
) -> None:
    """Property 6: Inserting the same data gap twice results in exactly 1 record.

    INSERT OR IGNORE guarantees idempotent writes for the same composite key
    (symbol, sec_type, bar_size, expected_timestamp, gap_type).

    **Validates: Requirements 5.4**
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "prop6.sqlite"
        idx = MetadataIndex(db_path=db_file)

        # Insert the same gap twice
        idx.record_data_gap(symbol, sec_type, bar_size, expected_timestamp, gap_type)
        idx._conn.commit()
        idx.record_data_gap(symbol, sec_type, bar_size, expected_timestamp, gap_type)
        idx._conn.commit()

        gaps = idx.get_data_gaps(symbol, sec_type, bar_size)
        idx.close()

        assert len(gaps) == 1, f"Expected exactly 1 record after duplicate insert, got {len(gaps)}"


# ---------------------------------------------------------------------------
# Property test — Property 7: data_gaps query ordering
# Feature: data-normalization-gap-detection, Property 7
# **Validates: Requirements 5.5**
# ---------------------------------------------------------------------------


@given(
    timestamps=st.lists(_st_utc_datetime, min_size=3, max_size=10),
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_property_7_data_gaps_query_ordering(
    timestamps: list[datetime],
) -> None:
    """Property 7: get_data_gaps() always returns results sorted by expected_timestamp ASC.

    Regardless of insertion order, the query result must be ordered ascending
    by the expected_timestamp column.

    **Validates: Requirements 5.5**
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "prop7.sqlite"
        idx = MetadataIndex(db_path=db_file)

        gaps = [(ts, "missing_bar") for ts in timestamps]
        idx.record_data_gaps_batch("TEST", "STK", "5 mins", gaps)

        result = idx.get_data_gaps("TEST", "STK", "5 mins")
        idx.close()

        result_timestamps = [row["expected_timestamp"] for row in result]
        assert result_timestamps == sorted(result_timestamps), f"Results not sorted ascending: {result_timestamps}"


# ---------------------------------------------------------------------------
# Property test — Property 8: Invalid gap_type rejection
# Feature: data-normalization-gap-detection, Property 8
# **Validates: Requirements 5.6, 9.5**
# ---------------------------------------------------------------------------


@given(
    invalid_type=st.text(min_size=1, max_size=30).filter(lambda s: s not in {"missing_bar", "missing_session"}),
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_property_8_invalid_gap_type_rejection(
    invalid_type: str,
) -> None:
    """Property 8: Invalid gap_type raises ValueError before any SQL execution.

    Both record_data_gap() and record_data_gaps_batch() must reject invalid
    gap_type values with a ValueError, and no records should be written.

    **Validates: Requirements 5.6, 9.5**
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "prop8.sqlite"
        idx = MetadataIndex(db_path=db_file)

        ts = datetime(2024, 6, 1, 12, 0, 0, tzinfo=UTC)

        # Single insert must raise ValueError
        with pytest.raises(ValueError, match="Invalid gap_type"):
            idx.record_data_gap("AAPL", "STK", "5 mins", ts, invalid_type)

        # Batch insert with invalid type must also raise ValueError
        with pytest.raises(ValueError, match="Invalid gap_type"):
            idx.record_data_gaps_batch("AAPL", "STK", "5 mins", [(ts, invalid_type)])

        # No records should have been written
        gaps = idx.get_data_gaps("AAPL", "STK", "5 mins")
        idx.close()

        assert gaps == [], f"Expected no records after invalid gap_type, got {len(gaps)}"
