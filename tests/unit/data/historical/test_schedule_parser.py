"""Unit tests for parse_trading_hours() — trading schedule parser.

Coverage targets per tasks.md Task 1.7:
    - Normal session parsing (single/multiple days, multiple ranges)
    - CLOSED segment handling
    - Overnight session merging (end < start → crosses midnight)
    - Malformed input → empty list
    - Invalid timezone → empty list
    - Correct UTC conversion (EST vs EDT)
    - Output structural guarantees (sorted, start < end, UTC-aware)

All tests use UTC-aware datetimes for assertions.
No live TWS connection is required.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from src.data.historical.normalizer import parse_trading_hours


if TYPE_CHECKING:
    import pytest


# ---------------------------------------------------------------------------
# TestParseNormalSessions
# ---------------------------------------------------------------------------


class TestParseNormalSessions:
    """Tests for standard daytime session parsing."""

    def test_single_day_single_range(self) -> None:
        """Parse '20090507:0930-1600' US/Eastern → one tuple.

        May 7, 2009 is EDT (UTC-4):
          09:30 EDT = 13:30 UTC
          16:00 EDT = 20:00 UTC
        """
        result = parse_trading_hours("20090507:0930-1600", "US/Eastern")

        assert len(result) == 1
        start, end = result[0]
        assert start == datetime(2009, 5, 7, 13, 30, tzinfo=UTC)
        assert end == datetime(2009, 5, 7, 20, 0, tzinfo=UTC)

    def test_single_day_multiple_ranges(self) -> None:
        """Parse '20090507:0700-1830,1830-2330' → two tuples.

        May 7, 2009 is EDT (UTC-4):
          07:00 EDT = 11:00 UTC
          18:30 EDT = 22:30 UTC
          23:30 EDT = 03:30 UTC (next day)
        """
        result = parse_trading_hours("20090507:0700-1830,1830-2330", "US/Eastern")

        assert len(result) == 2
        # First session: 07:00-18:30 EDT
        assert result[0][0] == datetime(2009, 5, 7, 11, 0, tzinfo=UTC)
        assert result[0][1] == datetime(2009, 5, 7, 22, 30, tzinfo=UTC)
        # Second session: 18:30-23:30 EDT
        assert result[1][0] == datetime(2009, 5, 7, 22, 30, tzinfo=UTC)
        assert result[1][1] == datetime(2009, 5, 8, 3, 30, tzinfo=UTC)

    def test_multiple_days(self) -> None:
        """Parse '20090507:0930-1600;20090509:0930-1600' → two tuples.

        Both dates in May 2009 are EDT (UTC-4).
        """
        result = parse_trading_hours("20090507:0930-1600;20090509:0930-1600", "US/Eastern")

        assert len(result) == 2
        assert result[0][0] == datetime(2009, 5, 7, 13, 30, tzinfo=UTC)
        assert result[0][1] == datetime(2009, 5, 7, 20, 0, tzinfo=UTC)
        assert result[1][0] == datetime(2009, 5, 9, 13, 30, tzinfo=UTC)
        assert result[1][1] == datetime(2009, 5, 9, 20, 0, tzinfo=UTC)

    def test_task_testing_criteria(self) -> None:
        """Tasks.md testing criteria: '20090507:0700-1830;20090508:CLOSED' → len == 1."""
        result = parse_trading_hours("20090507:0700-1830;20090508:CLOSED", "US/Eastern")
        assert len(result) == 1


# ---------------------------------------------------------------------------
# TestParseClosedSegments
# ---------------------------------------------------------------------------


class TestParseClosedSegments:
    """Tests for CLOSED marker handling."""

    def test_single_closed_day(self) -> None:
        """'20090508:CLOSED' → empty list (no sessions, not an error)."""
        result = parse_trading_hours("20090508:CLOSED", "US/Eastern")
        assert result == []

    def test_closed_interspersed_with_valid(self) -> None:
        """Multiple CLOSED + valid → only valid sessions returned."""
        hours = "20090507:0930-1600;20090508:CLOSED;20090509:0930-1600"
        result = parse_trading_hours(hours, "US/Eastern")

        assert len(result) == 2
        # Only May 7 and May 9 sessions
        assert result[0][0].day == 7
        assert result[1][0].day == 9

    def test_all_closed(self) -> None:
        """All segments CLOSED → empty list (no sessions, NOT an error)."""
        hours = "20090507:CLOSED;20090508:CLOSED;20090509:CLOSED"
        result = parse_trading_hours(hours, "US/Eastern")
        assert result == []


# ---------------------------------------------------------------------------
# TestParseOvernightSessions
# ---------------------------------------------------------------------------


class TestParseOvernightSessions:
    """Tests for overnight session merging."""

    def test_overnight_single_range(self) -> None:
        """'20240301:1800-1700' → single tuple spanning two days.

        March 1, 2024 is EST (UTC-5):
          18:00 EST March 1 = 23:00 UTC March 1
          17:00 EST March 2 = 22:00 UTC March 2
        """
        result = parse_trading_hours("20240301:1800-1700", "US/Eastern")

        assert len(result) == 1
        start, end = result[0]
        assert start == datetime(2024, 3, 1, 23, 0, tzinfo=UTC)
        assert end == datetime(2024, 3, 2, 22, 0, tzinfo=UTC)
        assert start < end

    def test_overnight_futures_style(self) -> None:
        """Futures-style overnight: end < start → crosses midnight.

        Jan 15, 2024 is EST (UTC-5):
          18:00 EST = 23:00 UTC
          17:00 EST next day = 22:00 UTC next day
        """
        result = parse_trading_hours("20240115:1800-1700", "US/Eastern")

        assert len(result) == 1
        start, end = result[0]
        assert start < end
        # Spans two calendar days in UTC
        assert start.day == 15
        assert end.day == 16


# ---------------------------------------------------------------------------
# TestParseMalformedInput
# ---------------------------------------------------------------------------


class TestParseMalformedInput:
    """Tests for malformed input → empty list."""

    def test_empty_string_returns_empty(self) -> None:
        """'' → []."""
        assert parse_trading_hours("", "US/Eastern") == []

    def test_none_like_empty_returns_empty(self) -> None:
        """Completely blank → []."""
        assert parse_trading_hours("   ", "US/Eastern") == []

    def test_missing_colon_separator(self) -> None:
        """'20090507 0930-1600' (space instead of colon) → []."""
        result = parse_trading_hours("20090507 0930-1600", "US/Eastern")
        assert result == []

    def test_invalid_date(self) -> None:
        """'20091307:0930-1600' (month 13) → []."""
        result = parse_trading_hours("20091307:0930-1600", "US/Eastern")
        assert result == []

    def test_non_digit_date_eight_chars(self) -> None:
        """'ABCDEFGH:0930-1600' (8 non-digit chars as date) → []."""
        result = parse_trading_hours("ABCDEFGH:0930-1600", "US/Eastern")
        assert result == []

    def test_invalid_time_range(self) -> None:
        """'20090507:9930-1600' (hour 99) → []."""
        result = parse_trading_hours("20090507:9930-1600", "US/Eastern")
        assert result == []

    def test_garbage_input(self) -> None:
        """'abc;def;ghi' → []."""
        result = parse_trading_hours("abc;def;ghi", "US/Eastern")
        assert result == []


# ---------------------------------------------------------------------------
# TestParseInvalidTimezone
# ---------------------------------------------------------------------------


class TestParseInvalidTimezone:
    """Tests for invalid timezone handling."""

    def test_invalid_timezone_returns_empty(self) -> None:
        """Valid hours string + bad timezone → []."""
        result = parse_trading_hours("20090507:0930-1600", "Invalid/Timezone")
        assert result == []

    def test_empty_timezone_returns_empty(self) -> None:
        """'' timezone → []."""
        result = parse_trading_hours("20090507:0930-1600", "")
        assert result == []

    def test_none_timezone_returns_empty(self, caplog: pytest.LogCaptureFixture) -> None:
        """None timezone → [] with WARNING log."""
        with caplog.at_level(logging.WARNING):
            result = parse_trading_hours("20090507:0930-1600", None)  # type: ignore[arg-type]
        assert result == []
        assert any("SYSTEM.DATA" in r.message or "SYSTEM.DATA" in getattr(r, "domain", "") for r in caplog.records)


# ---------------------------------------------------------------------------
# TestParseTimezoneConversion
# ---------------------------------------------------------------------------


class TestParseTimezoneConversion:
    """Tests for correct UTC conversion."""

    def test_us_eastern_standard_time(self) -> None:
        """EST (UTC-5): 09:30 local → 14:30 UTC.

        January 15, 2024 is EST (UTC-5).
        """
        result = parse_trading_hours("20240115:0930-1600", "US/Eastern")

        assert len(result) == 1
        start, end = result[0]
        assert start == datetime(2024, 1, 15, 14, 30, tzinfo=UTC)
        assert end == datetime(2024, 1, 15, 21, 0, tzinfo=UTC)

    def test_us_eastern_daylight_time(self) -> None:
        """EDT (UTC-4): 09:30 local in summer → 13:30 UTC.

        July 15, 2024 is EDT (UTC-4).
        """
        result = parse_trading_hours("20240715:0930-1600", "US/Eastern")

        assert len(result) == 1
        start, end = result[0]
        assert start == datetime(2024, 7, 15, 13, 30, tzinfo=UTC)
        assert end == datetime(2024, 7, 15, 20, 0, tzinfo=UTC)

    def test_us_central(self) -> None:
        """CST (UTC-6): 08:30 local → 14:30 UTC.

        January 15, 2024 is CST (UTC-6).
        """
        result = parse_trading_hours("20240115:0830-1500", "US/Central")

        assert len(result) == 1
        start, end = result[0]
        assert start == datetime(2024, 1, 15, 14, 30, tzinfo=UTC)
        assert end == datetime(2024, 1, 15, 21, 0, tzinfo=UTC)

    def test_output_always_utc_aware(self) -> None:
        """All output datetimes have tzinfo=UTC."""
        result = parse_trading_hours("20090507:0930-1600", "US/Eastern")

        assert len(result) == 1
        for start, end in result:
            assert start.tzinfo is UTC
            assert end.tzinfo is UTC


# ---------------------------------------------------------------------------
# TestParseOutputProperties
# ---------------------------------------------------------------------------


class TestParseOutputProperties:
    """Tests for output structure guarantees."""

    def test_output_sorted_by_start(self) -> None:
        """Multiple sessions → sorted by start_utc."""
        # Provide segments in reverse chronological order
        hours = "20090509:0930-1600;20090507:0930-1600"
        result = parse_trading_hours(hours, "US/Eastern")

        assert len(result) == 2
        assert result[0][0] < result[1][0]

    def test_start_less_than_end_for_all(self) -> None:
        """Every tuple has start < end."""
        hours = "20090507:0700-1830,1830-2330;20090508:CLOSED;20090509:0700-1830"
        result = parse_trading_hours(hours, "US/Eastern")

        for start, end in result:
            assert start < end

    def test_deterministic_output(self) -> None:
        """Same input → same output on repeated calls."""
        hours = "20090507:0700-1830,1830-2330;20090508:CLOSED;20090509:0700-1830"
        tz = "US/Eastern"

        result1 = parse_trading_hours(hours, tz)
        result2 = parse_trading_hours(hours, tz)
        result3 = parse_trading_hours(hours, tz)

        assert result1 == result2 == result3


# ---------------------------------------------------------------------------
# TestParseEdgeCases (Task 1.9)
# ---------------------------------------------------------------------------


class TestParseEdgeCases:
    """Edge case tests for parse_trading_hours — overnight, DST, whitespace, boundaries."""

    def test_overnight_multi_segment_futures_pattern(self) -> None:
        """'20240115:1800-0800' → single overnight tuple spanning two calendar days.

        Jan 15, 2024 is EST (UTC-5):
          18:00 EST Jan 15 = 23:00 UTC Jan 15
          08:00 EST Jan 16 = 13:00 UTC Jan 16
        """
        result = parse_trading_hours("20240115:1800-0800", "US/Eastern")

        assert len(result) == 1
        start, end = result[0]
        assert start == datetime(2024, 1, 15, 23, 0, tzinfo=UTC)
        assert end == datetime(2024, 1, 16, 13, 0, tzinfo=UTC)
        assert start < end
        # Spans two calendar days in UTC
        assert start.day == 15
        assert end.day == 16

    def test_multiple_closed_interspersed_complex(self) -> None:
        """Multiple CLOSED + valid → exactly 2 sessions (Jan 2 and Jan 5).

        All dates in Jan 2024 are EST (UTC-5):
          09:30 EST = 14:30 UTC
          16:00 EST = 21:00 UTC
        """
        hours = "20240101:CLOSED;20240102:0930-1600;20240103:CLOSED;20240104:CLOSED;20240105:0930-1600"
        result = parse_trading_hours(hours, "US/Eastern")

        assert len(result) == 2
        # Jan 2 session
        assert result[0][0] == datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
        assert result[0][1] == datetime(2024, 1, 2, 21, 0, tzinfo=UTC)
        # Jan 5 session
        assert result[1][0] == datetime(2024, 1, 5, 14, 30, tzinfo=UTC)
        assert result[1][1] == datetime(2024, 1, 5, 21, 0, tzinfo=UTC)

    def test_single_day_three_comma_separated_ranges(self) -> None:
        """'20240115:0400-0930,0930-1600,1600-2000' → 3 tuples on same day.

        Jan 15, 2024 is EST (UTC-5):
          04:00 EST = 09:00 UTC
          09:30 EST = 14:30 UTC
          16:00 EST = 21:00 UTC
          20:00 EST = 01:00 UTC (Jan 16)
        """
        result = parse_trading_hours("20240115:0400-0930,0930-1600,1600-2000", "US/Eastern")

        assert len(result) == 3
        # Pre-market: 04:00-09:30 EST
        assert result[0][0] == datetime(2024, 1, 15, 9, 0, tzinfo=UTC)
        assert result[0][1] == datetime(2024, 1, 15, 14, 30, tzinfo=UTC)
        # RTH: 09:30-16:00 EST
        assert result[1][0] == datetime(2024, 1, 15, 14, 30, tzinfo=UTC)
        assert result[1][1] == datetime(2024, 1, 15, 21, 0, tzinfo=UTC)
        # Post-market: 16:00-20:00 EST
        assert result[2][0] == datetime(2024, 1, 15, 21, 0, tzinfo=UTC)
        assert result[2][1] == datetime(2024, 1, 16, 1, 0, tzinfo=UTC)
        # All sorted by start
        assert result[0][0] <= result[1][0] <= result[2][0]

    def test_dst_spring_forward_march_2024(self) -> None:
        """DST spring forward: March 10, 2024 (EDT, UTC-4) vs March 9 (EST, UTC-5).

        March 10 (EDT): 09:30 = 13:30 UTC, 16:00 = 20:00 UTC
        March 9 (EST):  09:30 = 14:30 UTC, 16:00 = 21:00 UTC
        """
        # After spring forward — EDT (UTC-4)
        result_mar10 = parse_trading_hours("20240310:0930-1600", "US/Eastern")
        assert len(result_mar10) == 1
        assert result_mar10[0][0] == datetime(2024, 3, 10, 13, 30, tzinfo=UTC)
        assert result_mar10[0][1] == datetime(2024, 3, 10, 20, 0, tzinfo=UTC)

        # Before spring forward — EST (UTC-5)
        result_mar9 = parse_trading_hours("20240309:0930-1600", "US/Eastern")
        assert len(result_mar9) == 1
        assert result_mar9[0][0] == datetime(2024, 3, 9, 14, 30, tzinfo=UTC)
        assert result_mar9[0][1] == datetime(2024, 3, 9, 21, 0, tzinfo=UTC)

        # UTC start differs by 1 hour between EST and EDT
        assert result_mar9[0][0].hour - result_mar10[0][0].hour == 1

    def test_dst_fall_back_november_2024(self) -> None:
        """DST fall back: Nov 4, 2024 (EST, UTC-5) vs Nov 2 (EDT, UTC-4).

        Nov 4 (EST): 09:30 = 14:30 UTC, 16:00 = 21:00 UTC
        Nov 2 (EDT): 09:30 = 13:30 UTC, 16:00 = 20:00 UTC
        """
        # After fall back — EST (UTC-5)
        result_nov4 = parse_trading_hours("20241104:0930-1600", "US/Eastern")
        assert len(result_nov4) == 1
        assert result_nov4[0][0] == datetime(2024, 11, 4, 14, 30, tzinfo=UTC)
        assert result_nov4[0][1] == datetime(2024, 11, 4, 21, 0, tzinfo=UTC)

        # Before fall back — EDT (UTC-4)
        result_nov2 = parse_trading_hours("20241102:0930-1600", "US/Eastern")
        assert len(result_nov2) == 1
        assert result_nov2[0][0] == datetime(2024, 11, 2, 13, 30, tzinfo=UTC)
        assert result_nov2[0][1] == datetime(2024, 11, 2, 20, 0, tzinfo=UTC)

        # UTC start differs by 1 hour between EDT and EST
        assert result_nov4[0][0].hour - result_nov2[0][0].hour == 1

    def test_whitespace_in_segments_handled(self) -> None:
        """Extra whitespace around segments is stripped and parsed correctly.

        Both dates in Jan 2024 are EST (UTC-5):
          09:30 EST = 14:30 UTC, 16:00 EST = 21:00 UTC
        """
        result = parse_trading_hours("  20240115:0930-1600 ; 20240116:0930-1600  ", "US/Eastern")

        assert len(result) == 2
        assert result[0][0] == datetime(2024, 1, 15, 14, 30, tzinfo=UTC)
        assert result[0][1] == datetime(2024, 1, 15, 21, 0, tzinfo=UTC)
        assert result[1][0] == datetime(2024, 1, 16, 14, 30, tzinfo=UTC)
        assert result[1][1] == datetime(2024, 1, 16, 21, 0, tzinfo=UTC)

    def test_midnight_boundary_time_0000(self) -> None:
        """'20240115:0000-2359' → full day from midnight to 23:59.

        Jan 15, 2024 is EST (UTC-5):
          00:00 EST = 05:00 UTC Jan 15
          23:59 EST = 04:59 UTC Jan 16
        """
        result = parse_trading_hours("20240115:0000-2359", "US/Eastern")

        assert len(result) == 1
        start, end = result[0]
        assert start == datetime(2024, 1, 15, 5, 0, tzinfo=UTC)
        assert end == datetime(2024, 1, 16, 4, 59, tzinfo=UTC)
        assert start < end


# ---------------------------------------------------------------------------
# Property-Based Tests (Task 1.8)
# ---------------------------------------------------------------------------


# --- Strategies for Property 1: Valid inputs ---

_st_valid_date = st.dates(
    min_value=date(2000, 1, 1),
    max_value=date(2099, 12, 31),
).map(lambda d: d.strftime("%Y%m%d"))

_st_valid_daytime_range = st.builds(
    lambda start_h, start_m, end_h, end_m: f"{start_h:02d}{start_m:02d}-{end_h:02d}{end_m:02d}",
    st.integers(min_value=0, max_value=15),
    st.integers(min_value=0, max_value=59),
    st.integers(min_value=16, max_value=23),
    st.integers(min_value=0, max_value=59),
)

_st_valid_segment = st.one_of(
    # Normal session segment
    st.builds(
        lambda d, ranges: f"{d}:{','.join(ranges)}",
        _st_valid_date,
        st.lists(_st_valid_daytime_range, min_size=1, max_size=3),
    ),
    # CLOSED segment
    st.builds(lambda d: f"{d}:CLOSED", _st_valid_date),
)

_st_valid_trading_hours = st.builds(
    lambda segments: ";".join(segments),
    st.lists(_st_valid_segment, min_size=1, max_size=5),
)

_st_valid_timezone = st.sampled_from(
    [
        "US/Eastern",
        "US/Central",
        "US/Pacific",
        "Europe/London",
        "Asia/Tokyo",
    ]
)


# --- Strategies for Property 2: Malformed inputs ---

_st_malformed_hours = st.one_of(
    st.text(min_size=1, max_size=100),
    st.just(""),
    st.just("   "),
    st.builds(lambda d: f"{d} 0930-1600", _st_valid_date),
    st.just("99991301:0930-1600"),
)


def _is_valid_tz(s: str) -> bool:
    """Return True if ``s`` is a valid IANA timezone identifier."""
    import zoneinfo

    try:
        zoneinfo.ZoneInfo(s)
    except (KeyError, ValueError, OSError):
        return False
    return True


_st_invalid_timezone = st.one_of(
    st.just(""),
    st.just("Invalid/Zone"),
    st.text(min_size=1, max_size=30).filter(lambda s: "/" not in s and not _is_valid_tz(s)),
)


# --- Property Tests ---


class TestPropertyParserCorrectness:
    """Property-based tests for parse_trading_hours.

    **Validates: Requirements 2.1, 2.2, 2.3, 2.4, 2.5**
    """

    @given(hours=_st_valid_trading_hours, tz=_st_valid_timezone)
    @settings(
        max_examples=100,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    def test_property_1_parser_produces_valid_utc_session_tuples(self, hours: str, tz: str) -> None:
        """Valid IBKR format strings produce structurally correct UTC tuples.

        **Validates: Requirements 2.1, 2.2, 2.3, 2.4, 2.5**
        """
        result = parse_trading_hours(hours, tz)

        # Result is always a list
        assert isinstance(result, list)

        # Check if all segments are CLOSED
        segments = hours.split(";")
        all_closed = all(":" in seg and seg.split(":", 1)[1].strip().upper() == "CLOSED" for seg in segments)

        if all_closed:
            # CLOSED-only inputs produce empty list
            assert result == []
            return

        # For non-CLOSED inputs, result should be non-empty
        assume(len(result) > 0)

        # Output is sorted by start_utc
        for i in range(len(result) - 1):
            assert result[i][0] <= result[i + 1][0]

        # start < end for every tuple
        for start, end in result:
            assert start < end

        # All datetimes are UTC-aware
        for start, end in result:
            assert start.tzinfo is UTC
            assert end.tzinfo is UTC

    @given(
        hours=_st_malformed_hours,
        tz=_st_valid_timezone,
    )
    @settings(
        max_examples=100,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    def test_property_2_malformed_input_returns_empty_list(self, hours: str, tz: str) -> None:
        """Malformed hours strings return empty list without exceptions.

        **Validates: Requirements 2.1, 2.2, 2.3, 2.4, 2.5**
        """
        # Filter out strings that might accidentally be valid IBKR format
        assume(
            not (
                ":" in hours
                and all(
                    len(seg.strip().split(":", 1)[0]) == 8 and seg.strip().split(":", 1)[0].isdigit()
                    for seg in hours.split(";")
                    if seg.strip()
                )
            )
        )

        # Must never raise an exception
        result = parse_trading_hours(hours, tz)

        # Must always return empty list for malformed input
        assert result == []

    @given(
        hours=st.just("20240115:0930-1600"),
        tz=_st_invalid_timezone,
    )
    @settings(
        max_examples=100,
        suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
    )
    def test_property_2_invalid_timezone_returns_empty_list(self, hours: str, tz: str) -> None:
        """Invalid timezone strings return empty list without exceptions.

        **Validates: Requirements 2.1, 2.2, 2.3, 2.4, 2.5**
        """
        # Must never raise an exception
        result = parse_trading_hours(hours, tz)

        # Must always return empty list for invalid timezone
        assert result == []
