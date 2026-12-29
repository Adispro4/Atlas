"""Unit tests for src/data/historical/market_hours.py - Task 1.6 (data-download-standalone).

Covers:
  Req 11.1 - MarketHoursError raised when market open AND positions active
  Req 11.2 - Download permitted when market closed (regardless of positions)
  Req 11.3 - Download permitted when no positions (regardless of market)
  Req 11.4 - Two-condition OR-gate logic
  Req 11.5 - DB inaccessible treated as no positions
  Req 11.7 - session_dirty=1 triggers auto-reconciliation
  Req 11.8 - TWS unreachable with dirty flag raises MarketHoursError
  Req 11.9 - DST-aware timezone handling

Test structure:
  TestIsMarketOpen           -- RTH boundary tests (weekday, weekend, exact boundaries)
  TestIsMarketOpenDST        -- DST transition dates (March, November)
  TestHasLivePositions       -- DB queries, missing DB, dirty flag detection
  TestAutoReconcilePositions -- TWS mock connect/disconnect, dirty flag clearing
  TestCheckDownloadSafety    -- all 6 combinations from the spec
  TestDBInaccessible         -- WARNING logged, no exception raised
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st


if TYPE_CHECKING:
    from pathlib import Path

from src.core.config import IBKRConfig
from src.core.errors import IBKRConnectionError, MarketHoursError
from src.core.request_ids import RequestIdDispenser
from src.data.historical.market_hours import (
    _DIRTY_FLAG_SET,
    auto_reconcile_positions,
    check_download_safety,
    has_live_positions,
    is_market_open,
)


_EASTERN: ZoneInfo = ZoneInfo("US/Eastern")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> Path:
    """Return a path for a temporary live_state.sqlite file."""
    return tmp_path / "live_state.sqlite"


@pytest.fixture
def db_with_positions(tmp_db_path: Path) -> Path:
    """Create a live_state.sqlite with active positions (quantity > 0)."""
    conn = sqlite3.connect(str(tmp_db_path))
    conn.execute(
        "CREATE TABLE strategy_positions ("
        "  strategy_name TEXT NOT NULL,"
        "  symbol TEXT NOT NULL,"
        "  quantity REAL NOT NULL"
        ")"
    )
    conn.execute(
        "INSERT INTO strategy_positions (strategy_name, symbol, quantity) VALUES ('ma_crossover', 'AAPL', 100.0)"
    )
    conn.commit()
    conn.close()
    return tmp_db_path


@pytest.fixture
def db_empty_positions(tmp_db_path: Path) -> Path:
    """Create a live_state.sqlite with strategy_positions table but no active rows."""
    conn = sqlite3.connect(str(tmp_db_path))
    conn.execute(
        "CREATE TABLE strategy_positions ("
        "  strategy_name TEXT NOT NULL,"
        "  symbol TEXT NOT NULL,"
        "  quantity REAL NOT NULL"
        ")"
    )
    conn.commit()
    conn.close()
    return tmp_db_path


@pytest.fixture
def db_zero_quantity(tmp_db_path: Path) -> Path:
    """Create a live_state.sqlite with positions where quantity = 0 (flat)."""
    conn = sqlite3.connect(str(tmp_db_path))
    conn.execute(
        "CREATE TABLE strategy_positions ("
        "  strategy_name TEXT NOT NULL,"
        "  symbol TEXT NOT NULL,"
        "  quantity REAL NOT NULL"
        ")"
    )
    conn.execute(
        "INSERT INTO strategy_positions (strategy_name, symbol, quantity) VALUES ('ma_crossover', 'AAPL', 0.0)"
    )
    conn.commit()
    conn.close()
    return tmp_db_path


@pytest.fixture
def db_with_dirty_flag(tmp_db_path: Path) -> Path:
    """Create a live_state.sqlite with session_dirty=1."""
    conn = sqlite3.connect(str(tmp_db_path))
    conn.execute("CREATE TABLE session_state (session_dirty INTEGER NOT NULL)")
    conn.execute("INSERT INTO session_state (session_dirty) VALUES (1)")
    conn.execute(
        "CREATE TABLE strategy_positions ("
        "  strategy_name TEXT NOT NULL,"
        "  symbol TEXT NOT NULL,"
        "  quantity REAL NOT NULL"
        ")"
    )
    conn.execute(
        "INSERT INTO strategy_positions (strategy_name, symbol, quantity) VALUES ('ma_crossover', 'AAPL', 50.0)"
    )
    conn.commit()
    conn.close()
    return tmp_db_path


@pytest.fixture
def db_clean_flag(tmp_db_path: Path) -> Path:
    """Create a live_state.sqlite with session_dirty=0 and active positions."""
    conn = sqlite3.connect(str(tmp_db_path))
    conn.execute("CREATE TABLE session_state (session_dirty INTEGER NOT NULL)")
    conn.execute("INSERT INTO session_state (session_dirty) VALUES (0)")
    conn.execute(
        "CREATE TABLE strategy_positions ("
        "  strategy_name TEXT NOT NULL,"
        "  symbol TEXT NOT NULL,"
        "  quantity REAL NOT NULL"
        ")"
    )
    conn.execute(
        "INSERT INTO strategy_positions (strategy_name, symbol, quantity) VALUES ('ma_crossover', 'AAPL', 100.0)"
    )
    conn.commit()
    conn.close()
    return tmp_db_path


@pytest.fixture
def ibkr_config() -> IBKRConfig:
    """Provide a minimal IBKRConfig for tests."""
    return IBKRConfig(host="127.0.0.1", port=7497, trading_mode="paper")


@pytest.fixture
def request_id_dispenser() -> RequestIdDispenser:
    """Provide a RequestIdDispenser for tests."""
    return RequestIdDispenser(start_id=9000)


def _eastern_to_utc(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
    """Helper to construct a datetime in US/Eastern then convert to UTC."""
    eastern_dt = datetime(year, month, day, hour, minute, second, tzinfo=_EASTERN)
    return eastern_dt.astimezone(UTC)


# ---------------------------------------------------------------------------
# TestIsMarketOpen
# ---------------------------------------------------------------------------


class TestIsMarketOpen:
    """Tests for is_market_open() — RTH boundary detection."""

    def test_weekday_0930_et_returns_true(self) -> None:
        """Exactly 09:30:00 ET on a Monday → market open."""
        # 2024-01-08 is a Monday
        now = _eastern_to_utc(2024, 1, 8, 9, 30, 0)
        assert is_market_open(now=now) is True

    def test_weekday_0929_et_returns_false(self) -> None:
        """09:29:59 ET on a Monday → market NOT open (one second before)."""
        now = _eastern_to_utc(2024, 1, 8, 9, 29, 59)
        assert is_market_open(now=now) is False

    def test_weekday_1600_et_returns_false(self) -> None:
        """Exactly 16:00:00 ET on a Tuesday → market closed (exclusive end)."""
        # 2024-01-09 is a Tuesday
        now = _eastern_to_utc(2024, 1, 9, 16, 0, 0)
        assert is_market_open(now=now) is False

    def test_weekday_1559_et_returns_true(self) -> None:
        """15:59:59 ET on a Tuesday → still open (last second before close)."""
        now = _eastern_to_utc(2024, 1, 9, 15, 59, 59)
        assert is_market_open(now=now) is True

    def test_saturday_midday_returns_false(self) -> None:
        """Saturday 12:00 ET → market closed (weekend)."""
        # 2024-01-13 is a Saturday
        now = _eastern_to_utc(2024, 1, 13, 12, 0, 0)
        assert is_market_open(now=now) is False

    def test_sunday_midday_returns_false(self) -> None:
        """Sunday 12:00 ET → market closed (weekend)."""
        # 2024-01-14 is a Sunday
        now = _eastern_to_utc(2024, 1, 14, 12, 0, 0)
        assert is_market_open(now=now) is False

    def test_friday_1500_returns_true(self) -> None:
        """Friday 15:00 ET → market open."""
        # 2024-01-12 is a Friday
        now = _eastern_to_utc(2024, 1, 12, 15, 0, 0)
        assert is_market_open(now=now) is True

    def test_weekday_midnight_returns_false(self) -> None:
        """Weekday midnight → market closed."""
        now = _eastern_to_utc(2024, 1, 8, 0, 0, 0)
        assert is_market_open(now=now) is False

    def test_weekday_2000_returns_false(self) -> None:
        """Weekday 20:00 ET → market closed (after hours)."""
        now = _eastern_to_utc(2024, 1, 8, 20, 0, 0)
        assert is_market_open(now=now) is False

    def test_midday_wednesday_returns_true(self) -> None:
        """Wednesday 12:00 ET → market open."""
        # 2024-01-10 is a Wednesday
        now = _eastern_to_utc(2024, 1, 10, 12, 0, 0)
        assert is_market_open(now=now) is True


class TestIsMarketOpenDST:
    """Tests for DST transition dates to verify correct boundary behavior."""

    def test_spring_forward_march_2024(self) -> None:
        """March 10, 2024: DST starts (clocks spring forward at 2:00 AM).

        At 09:30 ET (which is now EDT, UTC-4), the UTC time is 13:30.
        """
        # 2024-03-11 is Monday after spring forward
        now = _eastern_to_utc(2024, 3, 11, 9, 30, 0)
        assert is_market_open(now=now) is True

        # Before market open on DST day
        now = _eastern_to_utc(2024, 3, 11, 9, 29, 0)
        assert is_market_open(now=now) is False

    def test_fall_back_november_2024(self) -> None:
        """November 3, 2024: DST ends (clocks fall back at 2:00 AM).

        At 09:30 ET (which is now EST, UTC-5), the UTC time is 14:30.
        """
        # 2024-11-04 is Monday after fall back
        now = _eastern_to_utc(2024, 11, 4, 9, 30, 0)
        assert is_market_open(now=now) is True

        # Market close at 16:00 EST → UTC 21:00
        now = _eastern_to_utc(2024, 11, 4, 16, 0, 0)
        assert is_market_open(now=now) is False

    def test_edt_period_july(self) -> None:
        """July 15, 2024 (EDT active): 09:30 EDT = 13:30 UTC."""
        # 2024-07-15 is a Monday
        now = _eastern_to_utc(2024, 7, 15, 9, 30, 0)
        assert is_market_open(now=now) is True

    def test_est_period_january(self) -> None:
        """January 8, 2024 (EST active): 09:30 EST = 14:30 UTC."""
        now = _eastern_to_utc(2024, 1, 8, 9, 30, 0)
        assert is_market_open(now=now) is True


# ---------------------------------------------------------------------------
# TestHasLivePositions
# ---------------------------------------------------------------------------


class TestHasLivePositions:
    """Tests for has_live_positions() — DB queries and edge cases."""

    def test_returns_true_with_active_positions(self, db_with_positions: Path) -> None:
        """DB has rows with quantity > 0 → returns True."""
        assert has_live_positions(db_with_positions) is True

    def test_returns_false_with_empty_table(self, db_empty_positions: Path) -> None:
        """DB has strategy_positions table but no rows → returns False."""
        assert has_live_positions(db_empty_positions) is False

    def test_returns_false_with_zero_quantity(self, db_zero_quantity: Path) -> None:
        """DB has rows but all quantity=0 (flat) → returns False."""
        assert has_live_positions(db_zero_quantity) is False

    def test_returns_false_when_db_does_not_exist(self, tmp_path: Path) -> None:
        """DB file does not exist → returns False (no crash)."""
        nonexistent = tmp_path / "nonexistent.sqlite"
        assert has_live_positions(nonexistent) is False

    def test_returns_false_when_table_missing(self, tmp_db_path: Path) -> None:
        """DB exists but strategy_positions table does not → returns False."""
        conn = sqlite3.connect(str(tmp_db_path))
        conn.execute("CREATE TABLE other_table (x INTEGER)")
        conn.commit()
        conn.close()
        assert has_live_positions(tmp_db_path) is False

    def test_detects_session_dirty_flag(self, db_with_dirty_flag: Path) -> None:
        """DB has session_dirty=1 → returns _DIRTY_FLAG_SET sentinel."""
        result = has_live_positions(db_with_dirty_flag)
        assert result == _DIRTY_FLAG_SET

    def test_clean_flag_reads_positions_normally(self, db_clean_flag: Path) -> None:
        """DB has session_dirty=0 → reads positions normally, returns True."""
        assert has_live_positions(db_clean_flag) is True

    def test_missing_session_state_table_treated_as_clean(self, db_with_positions: Path) -> None:
        """No session_state table → dirty flag is False, positions are checked normally."""
        assert has_live_positions(db_with_positions) is True

    def test_negative_quantity_treated_as_active(self, tmp_db_path: Path) -> None:
        """Short positions (quantity < 0) are active — ABS(quantity) > 0."""
        conn = sqlite3.connect(str(tmp_db_path))
        conn.execute(
            "CREATE TABLE strategy_positions ("
            "  strategy_name TEXT NOT NULL,"
            "  symbol TEXT NOT NULL,"
            "  quantity REAL NOT NULL"
            ")"
        )
        conn.execute(
            "INSERT INTO strategy_positions (strategy_name, symbol, quantity) VALUES ('mean_reversion', 'SPY', -50.0)"
        )
        conn.commit()
        conn.close()
        assert has_live_positions(tmp_db_path) is True


# ---------------------------------------------------------------------------
# TestAutoReconcilePositions
# ---------------------------------------------------------------------------


class TestAutoReconcilePositions:
    """Tests for auto_reconcile_positions() — TWS mock lifecycle."""

    def test_successful_reconciliation_clears_dirty_flag(
        self,
        db_with_dirty_flag: Path,
        ibkr_config: IBKRConfig,
        request_id_dispenser: RequestIdDispenser,
    ) -> None:
        """Successful TWS connection → clears session_dirty, returns True."""
        mock_client = MagicMock()
        mock_client.connect.return_value = None
        mock_client.disconnect.return_value = None

        with patch(
            "src.data.research_client.ResearchClient",
            return_value=mock_client,
        ):
            result = auto_reconcile_positions(db_with_dirty_flag, ibkr_config, request_id_dispenser)

        assert result is True

        # Verify dirty flag was cleared
        conn = sqlite3.connect(str(db_with_dirty_flag))
        cursor = conn.execute("SELECT session_dirty FROM session_state LIMIT 1")
        row = cursor.fetchone()
        conn.close()
        assert row is not None
        assert row[0] == 0

    def test_tws_unreachable_returns_false(
        self,
        db_with_dirty_flag: Path,
        ibkr_config: IBKRConfig,
        request_id_dispenser: RequestIdDispenser,
    ) -> None:
        """TWS connection fails → returns False, dirty flag NOT cleared."""
        mock_client = MagicMock()
        mock_client.connect.side_effect = IBKRConnectionError("TWS not running")

        with patch(
            "src.data.research_client.ResearchClient",
            return_value=mock_client,
        ):
            result = auto_reconcile_positions(db_with_dirty_flag, ibkr_config, request_id_dispenser)

        assert result is False

        # Verify dirty flag is still set
        conn = sqlite3.connect(str(db_with_dirty_flag))
        cursor = conn.execute("SELECT session_dirty FROM session_state LIMIT 1")
        row = cursor.fetchone()
        conn.close()
        assert row is not None
        assert row[0] == 1

    def test_disconnect_always_called_on_success(
        self,
        db_with_dirty_flag: Path,
        ibkr_config: IBKRConfig,
        request_id_dispenser: RequestIdDispenser,
    ) -> None:
        """Disconnect is guaranteed even on successful reconciliation."""
        mock_client = MagicMock()
        mock_client.connect.return_value = None
        mock_client.disconnect.return_value = None

        with patch(
            "src.data.research_client.ResearchClient",
            return_value=mock_client,
        ):
            auto_reconcile_positions(db_with_dirty_flag, ibkr_config, request_id_dispenser)

        mock_client.disconnect.assert_called_once()


# ---------------------------------------------------------------------------
# TestCheckDownloadSafety
# ---------------------------------------------------------------------------


class TestCheckDownloadSafety:
    """Tests for check_download_safety() — all 6 spec combinations."""

    def test_market_closed_no_positions_permits(self, db_empty_positions: Path) -> None:
        """Combination 1: Market closed + no positions → no exception."""
        # Saturday — market closed
        now = _eastern_to_utc(2024, 1, 13, 12, 0, 0)
        check_download_safety(db_empty_positions, now=now)  # Should not raise

    def test_market_closed_positions_active_permits(self, db_with_positions: Path) -> None:
        """Combination 2: Market closed + positions active → no exception (Condition A satisfied)."""
        # Sunday — market closed
        now = _eastern_to_utc(2024, 1, 14, 12, 0, 0)
        check_download_safety(db_with_positions, now=now)  # Should not raise

    def test_market_open_no_positions_permits(self, db_empty_positions: Path) -> None:
        """Combination 3: Market open + no positions → no exception (Condition B satisfied)."""
        # Monday 10:00 ET — market open, but no positions
        now = _eastern_to_utc(2024, 1, 8, 10, 0, 0)
        check_download_safety(db_empty_positions, now=now)  # Should not raise

    def test_market_open_positions_active_raises(self, db_with_positions: Path) -> None:
        """Combination 4: Market open + positions active → raises MarketHoursError."""
        # Monday 10:00 ET — market open AND positions active
        now = _eastern_to_utc(2024, 1, 8, 10, 0, 0)
        with pytest.raises(MarketHoursError, match="market is currently open"):
            check_download_safety(db_with_positions, now=now)

    def test_session_dirty_tws_available_reconciles(
        self,
        db_with_dirty_flag: Path,
        ibkr_config: IBKRConfig,
        request_id_dispenser: RequestIdDispenser,
    ) -> None:
        """Combination 5: session_dirty=1 + TWS available → auto-reconciles, then re-evaluates.

        After reconciliation clears the dirty flag, positions still exist (50 shares AAPL).
        If market is open, should raise. If market closed, should permit.
        """
        mock_client = MagicMock()
        mock_client.connect.return_value = None
        mock_client.disconnect.return_value = None

        # Market closed scenario — should permit after reconciliation
        now = _eastern_to_utc(2024, 1, 13, 12, 0, 0)  # Saturday

        with patch(
            "src.data.research_client.ResearchClient",
            return_value=mock_client,
        ):
            check_download_safety(
                db_with_dirty_flag,
                ibkr_config=ibkr_config,
                request_id_dispenser=request_id_dispenser,
                now=now,
            )  # Should not raise

    def test_session_dirty_tws_available_market_open_raises(
        self,
        db_with_dirty_flag: Path,
        ibkr_config: IBKRConfig,
        request_id_dispenser: RequestIdDispenser,
    ) -> None:
        """session_dirty=1 + TWS available + market open + positions → raises after reconciliation."""
        mock_client = MagicMock()
        mock_client.connect.return_value = None
        mock_client.disconnect.return_value = None

        # Monday 10:00 — market open
        now = _eastern_to_utc(2024, 1, 8, 10, 0, 0)

        with (
            patch(
                "src.data.research_client.ResearchClient",
                return_value=mock_client,
            ),
            pytest.raises(MarketHoursError, match="market is currently open"),
        ):
            check_download_safety(
                db_with_dirty_flag,
                ibkr_config=ibkr_config,
                request_id_dispenser=request_id_dispenser,
                now=now,
            )

    def test_session_dirty_tws_unreachable_raises(
        self,
        db_with_dirty_flag: Path,
        ibkr_config: IBKRConfig,
        request_id_dispenser: RequestIdDispenser,
    ) -> None:
        """Combination 6: session_dirty=1 + TWS unreachable → raises MarketHoursError."""
        mock_client = MagicMock()
        mock_client.connect.side_effect = IBKRConnectionError("TWS not running")

        with (
            patch(
                "src.data.research_client.ResearchClient",
                return_value=mock_client,
            ),
            pytest.raises(MarketHoursError, match="TWS is not available"),
        ):
            check_download_safety(
                db_with_dirty_flag,
                ibkr_config=ibkr_config,
                request_id_dispenser=request_id_dispenser,
                now=_eastern_to_utc(2024, 1, 13, 12, 0, 0),  # Saturday (irrelevant — dirty blocks first)
            )

    def test_dirty_flag_without_config_raises(self, db_with_dirty_flag: Path) -> None:
        """session_dirty=1 but no ibkr_config/dispenser provided → raises MarketHoursError."""
        with pytest.raises(MarketHoursError, match="TWS connection parameters"):
            check_download_safety(
                db_with_dirty_flag,
                now=_eastern_to_utc(2024, 1, 13, 12, 0, 0),
            )

    def test_db_does_not_exist_permits(self, tmp_path: Path) -> None:
        """DB does not exist → has_live_positions returns False → permits download."""
        nonexistent = tmp_path / "nonexistent.sqlite"
        now = _eastern_to_utc(2024, 1, 8, 10, 0, 0)  # Market open
        check_download_safety(nonexistent, now=now)  # Should not raise

    def test_market_open_zero_quantity_permits(self, db_zero_quantity: Path) -> None:
        """All positions flat (quantity=0) → Condition B satisfied → permits."""
        now = _eastern_to_utc(2024, 1, 8, 10, 0, 0)  # Market open
        check_download_safety(db_zero_quantity, now=now)  # Should not raise


# ---------------------------------------------------------------------------
# TestDBInaccessible
# ---------------------------------------------------------------------------


class TestDBInaccessible:
    """Tests for DB inaccessible scenarios — WARNING logged, no exception."""

    def test_db_inaccessible_treated_as_no_positions(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """DB exists but is a directory (not a file) → WARNING logged, returns False."""
        # Create a directory where the DB file should be
        fake_db = tmp_path / "live_state.sqlite"
        fake_db.mkdir()

        # has_live_positions should return False and log a warning
        with caplog.at_level(logging.WARNING):
            result = has_live_positions(fake_db)

        assert result is False

    def test_check_download_safety_with_inaccessible_db_permits(self, tmp_path: Path) -> None:
        """Inaccessible DB → treated as no positions → download permitted (even during market hours)."""
        fake_db = tmp_path / "live_state.sqlite"
        fake_db.mkdir()  # Directory, not a file — will fail sqlite3.connect

        now = _eastern_to_utc(2024, 1, 8, 10, 0, 0)  # Market open
        check_download_safety(fake_db, now=now)  # Should not raise


# ---------------------------------------------------------------------------
# Property Test — Task 1.7
# ---------------------------------------------------------------------------

# Feature: data-download-standalone, Property 1: Two-condition safety gate correctness


# Strategy: generate random UTC datetimes across 2024 (covering both EST and EDT),
# paired with a boolean flag representing whether positions exist.  Mock
# has_live_positions to return the generated boolean, then assert that
# check_download_safety raises MarketHoursError if and only if
# is_market_open(now=dt) AND positions_exist are both True.

_PROPERTY_DATETIMES = st.datetimes(
    min_value=datetime(2024, 1, 1, 0, 0, 0),
    max_value=datetime(2024, 12, 31, 23, 59, 59),
    timezones=st.just(UTC),
)


@given(dt=_PROPERTY_DATETIMES, positions_exist=st.booleans())
@settings(max_examples=200)
def test_property_1_two_condition_safety_gate(dt: datetime, positions_exist: bool) -> None:
    """Property 1: Two-condition safety gate correctness.

    Validates: Requirements 11.1, 11.2, 11.3, 11.4

    For any (datetime, has_positions) pair:
    - Raises MarketHoursError if and only if market is open AND positions_exist is True
    - All other combinations (closed+any, open+no_positions) do NOT raise

    The dirty-flag path is excluded from this property test (tested in unit tests).
    We mock has_live_positions to return a clean boolean to isolate the
    two-condition OR-gate logic.
    """
    from pathlib import Path

    market_open = is_market_open(now=dt)
    fake_path = Path("/fake/live_state.sqlite")

    with patch(
        "src.data.historical.market_hours.has_live_positions",
        return_value=positions_exist,
    ):
        if market_open and positions_exist:
            # Both conditions fail → must raise
            with pytest.raises(MarketHoursError):
                check_download_safety(fake_path, now=dt)
        else:
            # At least one condition satisfied → must NOT raise
            check_download_safety(fake_path, now=dt)
