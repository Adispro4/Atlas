"""Unit tests for MetadataIndex (src/data/historical/metadata.py).

Coverage targets per tasks.md §3.2 and §3.3:

Unit tests (example-based)
───────────────────────────
* Round-trip: write timestamp → read timestamp → assert equal
* UPSERT behaviour: update existing key → latest value returned
* record_gap() inserts a retrievable row
* get_active_status() returns True when no record exists (implicit default)
* set_active_status() transitions: active → inactive, inactive → active
* WAL journal mode is active after connection
* Parameterised queries: symbols containing SQL metacharacters are safe
* ValueError raised on relative db_path

Property test
─────────────
* Property 7: MetadataIndex state persistence round-trip
  For any valid ContractKey + timestamp, update_last_downloaded() followed by
  get_last_downloaded() SHALL return the identical timestamp value.

All tests use pytest's ``tmp_path`` fixture for ephemeral SQLite files.
No live TWS connection is required.
"""

from __future__ import annotations

import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.data.historical.metadata import MetadataIndex, _from_iso


# ---------------------------------------------------------------------------
# Shared factory helpers
# ---------------------------------------------------------------------------


def _make_index(tmp_path: Path) -> MetadataIndex:
    """Return a fresh MetadataIndex backed by an ephemeral SQLite file."""
    return MetadataIndex(db_path=tmp_path / "metadata.sqlite")


def _utcnow() -> datetime:
    return datetime.now(tz=UTC)


# ---------------------------------------------------------------------------
# Constructor validation
# ---------------------------------------------------------------------------


class TestConstructor:
    def test_absolute_path_succeeds(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        idx.close()

    def test_relative_path_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="absolute"):
            MetadataIndex(db_path=Path("relative/path.sqlite"))

    def test_dot_relative_path_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="absolute"):
            MetadataIndex(db_path=Path("./metadata.sqlite"))

    def test_creates_file_when_absent(self, tmp_path: Path) -> None:
        db_file = tmp_path / "new_db.sqlite"
        assert not db_file.exists()
        idx = MetadataIndex(db_path=db_file)
        idx.close()
        assert db_file.exists()

    def test_wal_journal_mode_applied(self, tmp_path: Path) -> None:
        """PRAGMA journal_mode=WAL must be active after construction."""
        idx = _make_index(tmp_path)
        # Query the journal mode directly on the same connection.
        cursor = idx._conn.execute("PRAGMA journal_mode;")
        mode = cursor.fetchone()[0]
        idx.close()
        assert mode == "wal"

    def test_tables_created_on_construction(self, tmp_path: Path) -> None:
        """All three tables must exist after construction."""
        idx = _make_index(tmp_path)
        cursor = idx._conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;")
        tables = {row[0] for row in cursor.fetchall()}
        idx.close()
        assert {"download_state", "download_gaps", "contract_status"}.issubset(tables)


# ---------------------------------------------------------------------------
# download_state — get_last_downloaded / update_last_downloaded
# ---------------------------------------------------------------------------


class TestDownloadState:
    def test_get_returns_none_when_no_record(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        result = idx.get_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day")
        idx.close()
        assert result is None

    def test_round_trip_microsecond_precision(self, tmp_path: Path) -> None:
        """Write a timestamp and read it back — must be byte-identical."""
        idx = _make_index(tmp_path)
        ts = datetime(2024, 3, 15, 16, 0, 0, 123456, tzinfo=UTC)
        idx.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", ts)
        result = idx.get_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day")
        idx.close()
        assert result == ts

    def test_round_trip_utc_awareness_preserved(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        ts = datetime(2023, 6, 1, 9, 30, 0, tzinfo=UTC)
        idx.update_last_downloaded("MSFT", "STK", "SMART", "USD", "5 mins", ts)
        result = idx.get_last_downloaded("MSFT", "STK", "SMART", "USD", "5 mins")
        idx.close()
        assert result is not None
        assert result.tzinfo is not None
        assert result.utcoffset() == timedelta(0)

    def test_upsert_updates_existing_row(self, tmp_path: Path) -> None:
        """Calling update_last_downloaded twice must replace the first value."""
        idx = _make_index(tmp_path)
        ts_old = datetime(2024, 1, 1, tzinfo=UTC)
        ts_new = datetime(2024, 6, 1, tzinfo=UTC)
        idx.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", ts_old)
        idx.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", ts_new)
        result = idx.get_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day")
        idx.close()
        assert result == ts_new

    def test_different_bar_sizes_are_independent_keys(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        ts_day = datetime(2024, 1, 1, tzinfo=UTC)
        ts_min = datetime(2024, 3, 1, tzinfo=UTC)
        idx.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", ts_day)
        idx.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 min", ts_min)

        assert idx.get_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day") == ts_day
        assert idx.get_last_downloaded("AAPL", "STK", "SMART", "USD", "1 min") == ts_min
        idx.close()

    def test_different_exchange_currency_are_independent_keys(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        ts1 = datetime(2024, 1, 1, tzinfo=UTC)
        ts2 = datetime(2024, 2, 1, tzinfo=UTC)
        idx.update_last_downloaded("ES", "FUT", "CME", "USD", "1 day", ts1)
        idx.update_last_downloaded("ES", "FUT", "GLOBEX", "USD", "1 day", ts2)

        assert idx.get_last_downloaded("ES", "FUT", "CME", "USD", "1 day") == ts1
        assert idx.get_last_downloaded("ES", "FUT", "GLOBEX", "USD", "1 day") == ts2
        idx.close()

    def test_sql_injection_in_symbol_is_safe(self, tmp_path: Path) -> None:
        """Symbols with SQL metacharacters must be stored and retrieved safely."""
        idx = _make_index(tmp_path)
        malicious_symbol = "A'; DROP TABLE download_state; --"
        ts = datetime(2024, 1, 1, tzinfo=UTC)
        idx.update_last_downloaded(malicious_symbol, "STK", "SMART", "USD", "1 day", ts)

        # Table must still exist.
        cursor = idx._conn.execute("SELECT name FROM sqlite_master WHERE name='download_state';")
        assert cursor.fetchone() is not None

        # Value must round-trip correctly.
        result = idx.get_last_downloaded(malicious_symbol, "STK", "SMART", "USD", "1 day")
        idx.close()
        assert result == ts

    def test_single_row_per_contract_key_after_multiple_upserts(self, tmp_path: Path) -> None:
        """UPSERT must not create duplicate rows."""
        idx = _make_index(tmp_path)
        for i in range(5):
            ts = datetime(2024, 1, i + 1, tzinfo=UTC)
            idx.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", ts)

        cursor = idx._conn.execute("SELECT COUNT(*) FROM download_state WHERE symbol='AAPL';")
        count = cursor.fetchone()[0]
        idx.close()
        assert count == 1


# ---------------------------------------------------------------------------
# download_gaps — record_gap
# ---------------------------------------------------------------------------


class TestRecordGap:
    def test_inserts_gap_row(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        start = datetime(2024, 1, 1, tzinfo=UTC)
        end = datetime(2024, 1, 2, tzinfo=UTC)
        idx.record_gap("AAPL", "STK", "SMART", "USD", "1 day", start, end, "no_data")

        cursor = idx._conn.execute("SELECT COUNT(*) FROM download_gaps;")
        count = cursor.fetchone()[0]
        idx.close()
        assert count == 1

    def test_gap_fields_stored_correctly(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        start = datetime(2024, 3, 1, 9, 30, tzinfo=UTC)
        end = datetime(2024, 3, 1, 16, 0, tzinfo=UTC)
        idx.record_gap(
            "ES",
            "FUT",
            "CME",
            "USD",
            "5 mins",
            start,
            end,
            "pacing_exhausted",
        )

        cursor = idx._conn.execute(
            "SELECT symbol, sec_type, exchange, currency, bar_size, reason FROM download_gaps LIMIT 1;"
        )
        row = cursor.fetchone()
        idx.close()
        assert row["symbol"] == "ES"
        assert row["sec_type"] == "FUT"
        assert row["exchange"] == "CME"
        assert row["currency"] == "USD"
        assert row["bar_size"] == "5 mins"
        assert row["reason"] == "pacing_exhausted"

    def test_multiple_gaps_accumulate(self, tmp_path: Path) -> None:
        """record_gap must INSERT (not upsert) — rows accumulate."""
        idx = _make_index(tmp_path)
        for day in range(1, 4):
            start = datetime(2024, 1, day, tzinfo=UTC)
            end = datetime(2024, 1, day + 1, tzinfo=UTC)
            idx.record_gap("AAPL", "STK", "SMART", "USD", "1 day", start, end, "server_error")

        cursor = idx._conn.execute("SELECT COUNT(*) FROM download_gaps;")
        count = cursor.fetchone()[0]
        idx.close()
        assert count == 3

    def test_gap_timestamps_round_trip_utc(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        start = datetime(2024, 6, 1, 14, 30, 0, 500000, tzinfo=UTC)
        end = datetime(2024, 6, 1, 15, 0, 0, 500000, tzinfo=UTC)
        idx.record_gap("AAPL", "STK", "SMART", "USD", "30 mins", start, end, "network_error")

        cursor = idx._conn.execute("SELECT expected_start, expected_end FROM download_gaps LIMIT 1;")
        row = cursor.fetchone()
        idx.close()
        assert _from_iso(row["expected_start"]) == start
        assert _from_iso(row["expected_end"]) == end


# ---------------------------------------------------------------------------
# contract_status — get_active_status / set_active_status
# ---------------------------------------------------------------------------


class TestContractStatus:
    def test_implicit_default_is_active(self, tmp_path: Path) -> None:
        """A contract with no status record is implicitly active."""
        idx = _make_index(tmp_path)
        result = idx.get_active_status("AAPL", "STK")
        idx.close()
        assert result is True

    def test_set_active_to_false(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        idx.set_active_status("AAPL", "STK", active=False, status_reason="subscription_missing")
        result = idx.get_active_status("AAPL", "STK")
        idx.close()
        assert result is False

    def test_set_active_to_true_after_false(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        idx.set_active_status("AAPL", "STK", active=False, status_reason="delisted")
        idx.set_active_status("AAPL", "STK", active=True)
        result = idx.get_active_status("AAPL", "STK")
        idx.close()
        assert result is True

    def test_status_reason_stored_when_inactive(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        idx.set_active_status("MSFT", "STK", active=False, status_reason="delisted")

        cursor = idx._conn.execute("SELECT status_reason FROM contract_status WHERE symbol='MSFT';")
        row = cursor.fetchone()
        idx.close()
        assert row["status_reason"] == "delisted"

    def test_status_reason_cleared_on_reactivation(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        idx.set_active_status("MSFT", "STK", active=False, status_reason="delisted")
        idx.set_active_status("MSFT", "STK", active=True)

        cursor = idx._conn.execute("SELECT status_reason FROM contract_status WHERE symbol='MSFT';")
        row = cursor.fetchone()
        idx.close()
        # After reactivation the UPSERT expression sets reason to NULL.
        assert row["status_reason"] is None

    def test_different_sec_types_independent(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        idx.set_active_status("SPY", "STK", active=True)
        idx.set_active_status("SPY", "OPT", active=False, status_reason="subscription_missing")

        assert idx.get_active_status("SPY", "STK") is True
        assert idx.get_active_status("SPY", "OPT") is False
        idx.close()

    def test_upsert_single_row_per_contract(self, tmp_path: Path) -> None:
        """set_active_status called multiple times must not duplicate rows."""
        idx = _make_index(tmp_path)
        for active in [True, False, True, False, True]:
            idx.set_active_status("AAPL", "STK", active=active)

        cursor = idx._conn.execute("SELECT COUNT(*) FROM contract_status WHERE symbol='AAPL' AND sec_type='STK';")
        count = cursor.fetchone()[0]
        idx.close()
        assert count == 1


# ---------------------------------------------------------------------------
# Persistence across close/reopen
# ---------------------------------------------------------------------------


class TestPersistenceAcrossReconnection:
    def test_data_survives_close_and_reopen(self, tmp_path: Path) -> None:
        """Data written before close() must be readable after reopen."""
        db_file = tmp_path / "persist_test.sqlite"
        ts = datetime(2024, 6, 15, 12, 0, 0, tzinfo=UTC)

        # First session — write data.
        idx1 = MetadataIndex(db_path=db_file)
        idx1.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", ts)
        idx1.record_gap(
            "AAPL",
            "STK",
            "SMART",
            "USD",
            "1 day",
            ts,
            ts + timedelta(days=1),
            "no_data",
        )
        idx1.set_active_status("AAPL", "STK", active=False, status_reason="delisted")
        idx1.close()

        # Second session — all data must still be present.
        idx2 = MetadataIndex(db_path=db_file)
        assert idx2.get_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day") == ts

        cursor = idx2._conn.execute("SELECT COUNT(*) FROM download_gaps;")
        assert cursor.fetchone()[0] == 1

        assert idx2.get_active_status("AAPL", "STK") is False
        idx2.close()


# ---------------------------------------------------------------------------
# Property test — Property 7: MetadataIndex state persistence round-trip
# Feature: historical-data-downloader, Property 7: MetadataIndex round-trip
# ---------------------------------------------------------------------------

# Hypothesis strategies for valid contract-key components.
_st_symbol = st.text(
    alphabet=st.characters(
        whitelist_categories=("Lu", "Ll", "Nd"),
    ),
    min_size=1,
    max_size=10,
)
_st_sec_type = st.sampled_from(["STK", "OPT", "FUT"])
_st_exchange = st.text(min_size=1, max_size=20, alphabet=st.characters(whitelist_categories=("Lu",)))
_st_currency = st.from_regex(r"[A-Z]{3}", fullmatch=True)
_st_bar_size = st.sampled_from(
    [
        "1 sec",
        "5 secs",
        "15 secs",
        "30 secs",
        "1 min",
        "2 mins",
        "3 mins",
        "5 mins",
        "15 mins",
        "30 mins",
        "1 hour",
        "1 day",
    ]
)

# Generate arbitrary UTC datetimes spanning a wide range.
# Hypothesis st.datetimes() requires naive bounds; timezone is applied by the strategy.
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
    bar_size=_st_bar_size,
    timestamp=_st_utc_datetime,
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_property_7_metadata_round_trip(
    symbol: str,
    sec_type: str,
    exchange: str,
    currency: str,
    bar_size: str,
    timestamp: datetime,
) -> None:
    """Property 7: update_last_downloaded → get_last_downloaded returns identical value.

    For any valid ContractKey tuple and any UTC datetime, writing the timestamp
    and reading it back MUST return the identical value (same epoch, same
    microsecond precision, UTC-aware).

    Uses a fresh temporary directory per test invocation (via tempfile) so that
    Hypothesis can manage the example lifecycle independently of pytest fixtures.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "prop7.sqlite"
        idx = MetadataIndex(db_path=db_file)

        idx.update_last_downloaded(symbol, sec_type, exchange, currency, bar_size, timestamp)
        result = idx.get_last_downloaded(symbol, sec_type, exchange, currency, bar_size)
        idx.close()

    assert result is not None, "Expected a datetime, got None"
    assert result == timestamp, f"Round-trip mismatch: stored {timestamp!r}, got {result!r}"
    # Timezone-awareness must be preserved.
    assert result.tzinfo is not None
    assert result.utcoffset() == timedelta(0)


# ---------------------------------------------------------------------------
# close() idempotency
# ---------------------------------------------------------------------------


class TestClose:
    def test_close_is_idempotent(self, tmp_path: Path) -> None:
        """Calling close() more than once must not raise."""
        idx = _make_index(tmp_path)
        idx.close()
        idx.close()  # Second call — must not raise.


# ---------------------------------------------------------------------------
# Migration — _migrate_first_downloaded() (lines 404-405)
# ---------------------------------------------------------------------------


class TestMigration:
    """Tests for the _migrate_first_downloaded() migration path."""

    def test_legacy_db_without_first_downloaded_ts_gets_column_added(self, tmp_path: Path) -> None:
        """Opening a legacy DB missing first_downloaded_ts column triggers migration."""
        import sqlite3

        db_path = tmp_path / "legacy.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS download_state ("
            "symbol TEXT NOT NULL, sec_type TEXT NOT NULL, exchange TEXT NOT NULL, "
            "currency TEXT NOT NULL, bar_size TEXT NOT NULL, "
            "last_downloaded_ts TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY (symbol, sec_type, exchange, currency, bar_size));"
        )
        conn.commit()
        conn.close()

        idx = MetadataIndex(db_path=db_path)
        cursor = idx._conn.execute("PRAGMA table_info(download_state);")
        columns = {row["name"] for row in cursor.fetchall()}
        idx.close()
        assert "first_downloaded_ts" in columns


# ---------------------------------------------------------------------------
# get_first_downloaded() (lines 521-544)
# ---------------------------------------------------------------------------


class TestGetFirstDownloaded:
    """Tests for get_first_downloaded()."""

    def test_returns_none_when_no_record(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        result = idx.get_first_downloaded("AAPL", "STK", "SMART", "USD", "1 day")
        idx.close()
        assert result is None

    def test_returns_none_when_first_ts_not_set(self, tmp_path: Path) -> None:
        """update_last_downloaded does not set first_downloaded_ts."""
        idx = _make_index(tmp_path)
        ts = datetime(2024, 1, 1, tzinfo=UTC)
        idx.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", ts)
        result = idx.get_first_downloaded("AAPL", "STK", "SMART", "USD", "1 day")
        idx.close()
        assert result is None

    def test_returns_datetime_when_set_via_update_download_range(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        first = datetime(2023, 1, 1, tzinfo=UTC)
        last = datetime(2024, 6, 1, tzinfo=UTC)
        idx.update_download_range("AAPL", "STK", "SMART", "USD", "1 day", first, last)
        result = idx.get_first_downloaded("AAPL", "STK", "SMART", "USD", "1 day")
        idx.close()
        assert result == first


# ---------------------------------------------------------------------------
# list_tracked_contracts() (lines 653-677)
# ---------------------------------------------------------------------------


class TestListTrackedContracts:
    """Tests for list_tracked_contracts()."""

    def test_returns_empty_list_when_no_records(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        result = idx.list_tracked_contracts()
        idx.close()
        assert result == []

    def test_returns_all_records(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        ts1 = datetime(2024, 1, 1, tzinfo=UTC)
        ts2 = datetime(2024, 6, 1, tzinfo=UTC)
        idx.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", ts1)
        idx.update_last_downloaded("MSFT", "STK", "SMART", "USD", "5 mins", ts2)
        contracts = idx.list_tracked_contracts()
        idx.close()
        assert len(contracts) == 2
        symbols = {c["symbol"] for c in contracts}
        assert symbols == {"AAPL", "MSFT"}

    def test_first_ts_is_none_when_not_explicitly_set(self, tmp_path: Path) -> None:
        idx = _make_index(tmp_path)
        ts = datetime(2024, 1, 1, tzinfo=UTC)
        idx.update_last_downloaded("AAPL", "STK", "SMART", "USD", "1 day", ts)
        contracts = idx.list_tracked_contracts()
        idx.close()
        assert contracts[0]["first_downloaded_ts"] is None
        assert contracts[0]["last_downloaded_ts"] == ts


# ---------------------------------------------------------------------------
# close() exception handling (lines 1107-1112)
# ---------------------------------------------------------------------------


class TestCloseExceptionHandling:
    """Tests for close() exception suppression."""

    def test_close_suppresses_exception_from_broken_connection(self, tmp_path: Path) -> None:
        """close() must not raise even if the underlying connection errors.

        Closing the raw sqlite3 connection first forces the subsequent
        MetadataIndex.close() to hit the except branch — sqlite3 raises
        ProgrammingError on a double-close.
        """
        idx = _make_index(tmp_path)
        # Break the connection at the driver level so MetadataIndex.close()
        # encounters an exception path.
        idx._conn.close()
        idx.close()  # Must not raise — exception is suppressed internally
