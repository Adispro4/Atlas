# Feature: live-market-data-feed-bar-aggregator
# Task 6.2: Unit tests for GapFillCoordinator
"""Unit tests for GapFillCoordinator — reconnection gap-fill with pacing and chunking.

All tests use a MockGateway that simulates historical data responses by
feeding events back to the coordinator's on_historical_data / on_historical_data_end
/ on_error handlers.  asyncio.sleep is patched to avoid real delays.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.request_ids import RequestIdDispenser
from src.data.live.gap_fill import (
    _PACING_SECONDS,
    GapFillCoordinator,
    GapFillRequest,
    GapFillResult,
)


# ── Shared helpers ────────────────────────────────────────────────────────────


def _utc(year: int = 2024, month: int = 6, day: int = 15, hour: int = 14, minute: int = 0) -> datetime:
    """Shorthand for a UTC-aware datetime."""
    return datetime(year, month, day, hour, minute, 0, tzinfo=UTC)


def _make_mock_context() -> MagicMock:
    """Create a mock LiveContext with a real RequestIdDispenser."""
    ctx = MagicMock()
    ctx.request_id_dispenser = RequestIdDispenser(start_id=5000)
    ctx.config = MagicMock()
    return ctx


def _make_bar(date_str: str = "20240615 14:00:00") -> dict[str, Any]:
    """Create a minimal bar dict as returned by historicalData callback."""
    return {
        "date": date_str,
        "open": 100.0,
        "high": 105.0,
        "low": 95.0,
        "close": 102.0,
        "volume": 1000.0,
        "wap": 101.0,
        "bar_count": 50,
    }


class MockGateway:
    """Mock gateway that feeds events back to the coordinator on request_historical_data.

    Configured with canned responses per call index.
    """

    def __init__(self, coordinator: GapFillCoordinator) -> None:
        self._coordinator = coordinator
        self._call_count = 0
        self._responses: list[dict[str, Any]] = []
        self.request_calls: list[dict[str, Any]] = []

    def add_success_response(self, bars: list[dict[str, Any]] | None = None) -> None:
        """Add a successful response (bars + end event)."""
        self._responses.append({"type": "success", "bars": bars or [_make_bar()]})

    def add_error_response(self, error_code: int, error_string: str = "") -> None:
        """Add an error response."""
        self._responses.append({"type": "error", "error_code": error_code, "error_string": error_string})

    async def request_historical_data(self, **kwargs: Any) -> None:
        """Mock request that immediately feeds events back to the coordinator."""
        self.request_calls.append(kwargs)
        req_id = kwargs["req_id"]
        idx = self._call_count
        self._call_count += 1

        response = {"type": "success", "bars": [_make_bar()]} if idx >= len(self._responses) else self._responses[idx]

        # Schedule event delivery in the event loop (simulates async gateway behavior)
        loop = asyncio.get_running_loop()
        if response["type"] == "success":
            for bar in response["bars"]:
                loop.call_soon(
                    self._coordinator.on_historical_data,
                    {"req_id": req_id, "bar": bar},
                )
            loop.call_soon(
                self._coordinator.on_historical_data_end,
                {"req_id": req_id, "start": "", "end": ""},
            )
        elif response["type"] == "error":
            loop.call_soon(
                self._coordinator.on_error,
                {
                    "req_id": req_id,
                    "error_code": response["error_code"],
                    "error_string": response.get("error_string", ""),
                },
            )


def _make_coordinator(
    *,
    base: str = "5 mins",
    gateway: Any = None,
) -> tuple[GapFillCoordinator, MockGateway, MagicMock]:
    """Create a GapFillCoordinator with MockGateway."""
    ctx = _make_mock_context()
    coord = GapFillCoordinator(gateway=None, context=ctx, base_bar_interval=base)
    mock_gw = MockGateway(coord) if gateway is None else gateway
    coord._gateway = mock_gw
    return coord, mock_gw, ctx


async def _run_fill(
    coord: GapFillCoordinator,
    requests: list[GapFillRequest],
) -> tuple[GapFillResult, list[tuple[int, list[dict[str, Any]]]]]:
    """Run fill_gaps with a collecting callback, patching asyncio.sleep."""
    recovered: list[tuple[int, list[dict[str, Any]]]] = []

    async def on_bars(con_id: int, bars: list[dict[str, Any]]) -> None:
        recovered.append((con_id, bars))

    with (
        patch("src.data.live.gap_fill.asyncio.sleep", new_callable=AsyncMock),
        patch("src.data.live.gap_fill.datetime") as mock_dt,
    ):
        mock_dt.now.return_value = _utc(hour=15, minute=0)
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
        result = await coord.fill_gaps(requests, on_bars)

    return result, recovered


# ══════════════════════════════════════════════════════════════════════════════
# GapFillResult frozen dataclass
# ══════════════════════════════════════════════════════════════════════════════


class TestGapFillResult:
    """GapFillResult is a frozen dataclass with correct fields."""

    def test_fields_accessible(self) -> None:
        result = GapFillResult(
            total_contracts=3,
            succeeded=2,
            failed=1,
            failed_contracts=["MSFT"],
            elapsed_seconds=5.5,
        )
        assert result.total_contracts == 3
        assert result.succeeded == 2
        assert result.failed == 1
        assert result.failed_contracts == ["MSFT"]
        assert result.elapsed_seconds == 5.5

    def test_frozen_immutability(self) -> None:
        result = GapFillResult(total_contracts=1, succeeded=1, failed=0)
        with pytest.raises(AttributeError):
            result.succeeded = 5  # type: ignore[misc]

    def test_default_values(self) -> None:
        result = GapFillResult(total_contracts=0, succeeded=0, failed=0)
        assert result.failed_contracts == []
        assert result.elapsed_seconds == 0.0


# ══════════════════════════════════════════════════════════════════════════════
# GapFillRequest frozen dataclass
# ══════════════════════════════════════════════════════════════════════════════


class TestGapFillRequest:
    """GapFillRequest is a frozen dataclass."""

    def test_fields_accessible(self) -> None:
        req = GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc())
        assert req.con_id == 1
        assert req.symbol == "AAPL"
        assert req.last_bar_timestamp == _utc()

    def test_none_timestamp(self) -> None:
        req = GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=None)
        assert req.last_bar_timestamp is None


# ══════════════════════════════════════════════════════════════════════════════
# Single-chunk gap (within MAX_DURATION_MAP limit)
# ══════════════════════════════════════════════════════════════════════════════


class TestSingleChunkGap:
    """Gap within max duration produces one request and invokes callback."""

    def test_single_chunk_success(self) -> None:
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_success_response([_make_bar("20240615 14:30:00")])

        requests = [
            GapFillRequest(
                con_id=1,
                symbol="AAPL",
                contract=MagicMock(),
                last_bar_timestamp=_utc(hour=14, minute=30),
            ),
        ]

        result, recovered = asyncio.run(_run_fill(coord, requests))

        assert result.total_contracts == 1
        assert result.succeeded == 1
        assert result.failed == 0
        assert len(recovered) == 1
        assert recovered[0][0] == 1  # con_id
        assert len(recovered[0][1]) == 1  # one bar recovered

    def test_gateway_called_with_correct_params(self) -> None:
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_success_response()

        requests = [
            GapFillRequest(
                con_id=1,
                symbol="AAPL",
                contract=MagicMock(),
                last_bar_timestamp=_utc(hour=14, minute=30),
            ),
        ]

        asyncio.run(_run_fill(coord, requests))

        assert len(mock_gw.request_calls) == 1
        call = mock_gw.request_calls[0]
        assert call["bar_size_setting"] == "5 mins"
        assert call["what_to_show"] == "TRADES"
        assert call["use_rth"] == 1
        assert call["format_date"] == 2
        assert call["keep_up_to_date"] is False


# ══════════════════════════════════════════════════════════════════════════════
# Multi-chunk gap
# ══════════════════════════════════════════════════════════════════════════════


class TestMultiChunkGap:
    """Gap exceeding max duration produces multiple chunked requests."""

    def test_chunks_walk_backwards(self) -> None:
        """For 5-min base, MAX_DURATION is 1 week (7 days).
        A 10-day gap should produce 2 chunks."""
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_success_response([_make_bar("20240610 14:00:00")])
        mock_gw.add_success_response([_make_bar("20240615 14:00:00")])

        gap_start = _utc(year=2024, month=6, day=5, hour=14)
        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=gap_start),
        ]

        result, recovered = asyncio.run(_run_fill(coord, requests))

        assert result.succeeded == 1
        assert len(mock_gw.request_calls) == 2


# ══════════════════════════════════════════════════════════════════════════════
# 11-second pacing
# ══════════════════════════════════════════════════════════════════════════════


class TestPacing:
    """asyncio.sleep(11) called between successive requests."""

    def test_pacing_sleep_called(self) -> None:
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_success_response()

        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        async def _run() -> None:
            async def on_bars(cid: int, bars: list[dict[str, Any]]) -> None:
                pass

            with patch("src.data.live.gap_fill.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
                with patch("src.data.live.gap_fill.datetime") as mock_dt:
                    mock_dt.now.return_value = _utc(hour=15, minute=0)
                    mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
                    await coord.fill_gaps(requests, on_bars)

                # Check that sleep(11) was called (pacing after request)
                sleep_calls = [c.args[0] for c in mock_sleep.call_args_list if len(c.args) > 0]
                assert _PACING_SECONDS in sleep_calls

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Alphabetical ordering
# ══════════════════════════════════════════════════════════════════════════════


class TestAlphabeticalOrdering:
    """Contracts processed in alphabetical order by symbol (Req 7.11)."""

    def test_alphabetical_processing_order(self) -> None:
        coord, mock_gw, _ = _make_coordinator()
        # Add enough responses for all 3 contracts
        for _ in range(3):
            mock_gw.add_success_response()

        processing_order: list[str] = []
        original_fill = coord._fill_single_contract

        async def tracking_fill(
            con_id: int,
            symbol: str,
            contract: Any,
            gap_start: datetime,
            gap_end: datetime,
            on_bars_recovered: Any,
        ) -> bool:
            processing_order.append(symbol)
            return await original_fill(con_id, symbol, contract, gap_start, gap_end, on_bars_recovered)

        coord._fill_single_contract = tracking_fill  # type: ignore[assignment]

        requests = [
            GapFillRequest(con_id=3, symbol="MSFT", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
            GapFillRequest(con_id=2, symbol="GOOG", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        asyncio.run(_run_fill(coord, requests))

        assert processing_order == ["AAPL", "GOOG", "MSFT"]


# ══════════════════════════════════════════════════════════════════════════════
# Error code 162 handling (pacing violation)
# ══════════════════════════════════════════════════════════════════════════════


class TestError162:
    """Code 162: wait 60s, retry once. 2nd failure -> skip chunk."""

    def test_162_retry_then_success(self) -> None:
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_error_response(162, "Historical data pacing violation")
        mock_gw.add_success_response([_make_bar()])

        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        result, recovered = asyncio.run(_run_fill(coord, requests))

        assert result.succeeded == 1
        assert len(mock_gw.request_calls) == 2  # initial + 1 retry

    def test_162_exhausted_retries(self) -> None:
        coord, mock_gw, _ = _make_coordinator()
        # Code 162 has max_retries=1, so 2 errors = exhausted
        mock_gw.add_error_response(162, "pacing violation")
        mock_gw.add_error_response(162, "pacing violation again")

        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        result, _ = asyncio.run(_run_fill(coord, requests))

        assert result.failed == 1
        assert result.failed_contracts == ["AAPL"]


# ══════════════════════════════════════════════════════════════════════════════
# Error code 321 handling (server validation)
# ══════════════════════════════════════════════════════════════════════════════


class TestError321:
    """Code 321: wait 30s, retry up to 3. Final failure -> mark failed."""

    def test_321_retry_then_success(self) -> None:
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_error_response(321, "Server validation error")
        mock_gw.add_error_response(321, "Server validation error")
        mock_gw.add_success_response([_make_bar()])

        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        result, _ = asyncio.run(_run_fill(coord, requests))

        assert result.succeeded == 1
        assert len(mock_gw.request_calls) == 3  # initial + 2 retries

    def test_321_exhausted_retries(self, caplog: pytest.LogCaptureFixture) -> None:
        coord, mock_gw, _ = _make_coordinator()
        # Code 321 has max_retries=3, so 4 errors = exhausted
        for _ in range(4):
            mock_gw.add_error_response(321, "Server validation error")

        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        with caplog.at_level(logging.CRITICAL):
            result, _ = asyncio.run(_run_fill(coord, requests))

        assert result.failed == 1
        assert "exhausted" in caplog.text.lower() or "FAILED" in caplog.text


# ══════════════════════════════════════════════════════════════════════════════
# Error code 366 handling (no data found)
# ══════════════════════════════════════════════════════════════════════════════


class TestError366:
    """Code 366: record as expected gap, move to next chunk."""

    def test_366_records_expected_gap(self) -> None:
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_error_response(366, "No data of type TRADES")

        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        result, recovered = asyncio.run(_run_fill(coord, requests))

        assert result.succeeded == 1  # 366 is not a failure
        assert len(recovered) == 1
        assert recovered[0][1] == []  # empty bar list for expected gap


# ══════════════════════════════════════════════════════════════════════════════
# Fatal error handling (e.g. code 354)
# ══════════════════════════════════════════════════════════════════════════════


class TestFatalError:
    """Fatal error: log CRITICAL, mark contract failed, proceed with rest."""

    def test_fatal_error_marks_contract_failed(self, caplog: pytest.LogCaptureFixture) -> None:
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_error_response(354, "Not subscribed to market data")
        mock_gw.add_success_response()  # for second contract

        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
            GapFillRequest(con_id=2, symbol="MSFT", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        with caplog.at_level(logging.CRITICAL):
            result, _ = asyncio.run(_run_fill(coord, requests))

        assert result.total_contracts == 2
        assert result.succeeded == 1
        assert result.failed == 1
        assert result.failed_contracts == ["AAPL"]
        assert "fatal" in caplog.text.lower() or "FAILED" in caplog.text


# ══════════════════════════════════════════════════════════════════════════════
# Completion summary logging
# ══════════════════════════════════════════════════════════════════════════════


class TestCompletionSummary:
    """INFO log with total/succeeded/failed/elapsed at completion."""

    def test_summary_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_success_response()

        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        with caplog.at_level(logging.INFO):
            asyncio.run(_run_fill(coord, requests))

        assert "Gap-fill complete" in caplog.text
        assert "total=1" in caplog.text
        assert "succeeded=1" in caplog.text


# ══════════════════════════════════════════════════════════════════════════════
# Event handler routing
# ══════════════════════════════════════════════════════════════════════════════


class TestEventHandlers:
    """Event handlers route by req_id correctly."""

    def test_on_historical_data_buffers_bar(self) -> None:
        coord, _, _ = _make_coordinator()
        coord._bar_buffers[42] = []

        coord.on_historical_data({"req_id": 42, "bar": _make_bar()})

        assert len(coord._bar_buffers[42]) == 1

    def test_on_historical_data_ignores_unknown_req_id(self) -> None:
        coord, _, _ = _make_coordinator()
        # No buffer registered for req_id=99
        coord.on_historical_data({"req_id": 99, "bar": _make_bar()})
        assert 99 not in coord._bar_buffers

    def test_on_historical_data_end_signals_completion(self) -> None:
        coord, _, _ = _make_coordinator()
        event = asyncio.Event()
        coord._completion_events[42] = event

        coord.on_historical_data_end({"req_id": 42, "start": "", "end": ""})

        assert event.is_set()

    def test_on_error_stores_event_and_signals(self) -> None:
        coord, _, _ = _make_coordinator()
        event = asyncio.Event()
        coord._completion_events[42] = event

        coord.on_error({"req_id": 42, "error_code": 162, "error_string": "pacing"})

        assert event.is_set()
        assert coord._error_events[42]["error_code"] == 162

    def test_on_error_ignores_unknown_req_id(self) -> None:
        coord, _, _ = _make_coordinator()
        coord.on_error({"req_id": 99, "error_code": 162})
        assert 99 not in coord._error_events


# ══════════════════════════════════════════════════════════════════════════════
# Chunking computation
# ══════════════════════════════════════════════════════════════════════════════


class TestChunkComputation:
    """_compute_chunks produces correct chunk boundaries."""

    def test_single_chunk_within_max(self) -> None:
        coord, _, _ = _make_coordinator()
        gap_start = _utc(hour=14, minute=0)
        gap_end = _utc(hour=14, minute=30)
        max_dur = timedelta(weeks=1)

        chunks = coord._compute_chunks(gap_start, gap_end, max_dur)

        assert len(chunks) == 1
        assert chunks[0][0] == gap_end  # end_dt

    def test_multiple_chunks_for_large_gap(self) -> None:
        coord, _, _ = _make_coordinator()
        gap_start = _utc(year=2024, month=5, day=1)
        gap_end = _utc(year=2024, month=6, day=15)
        max_dur = timedelta(weeks=1)

        chunks = coord._compute_chunks(gap_start, gap_end, max_dur)

        # 45 days / 7 days per chunk = ceil(6.43) = 7 chunks
        assert len(chunks) >= 6

    def test_zero_gap_produces_no_chunks(self) -> None:
        coord, _, _ = _make_coordinator()
        same_time = _utc(hour=14, minute=0)

        chunks = coord._compute_chunks(same_time, same_time, timedelta(weeks=1))

        assert len(chunks) == 0


# ══════════════════════════════════════════════════════════════════════════════
# Duration string formatting
# ══════════════════════════════════════════════════════════════════════════════


class TestDurationStrFormatting:
    """_seconds_to_duration_str produces valid IBKR duration strings."""

    def test_seconds_range(self) -> None:
        assert GapFillCoordinator._seconds_to_duration_str(3600) == "3600 S"

    def test_days_range(self) -> None:
        result = GapFillCoordinator._seconds_to_duration_str(86400 * 3)
        assert result == "3 D"

    def test_weeks_range(self) -> None:
        result = GapFillCoordinator._seconds_to_duration_str(86400 * 14)
        assert result == "2 W"

    def test_zero_seconds(self) -> None:
        assert GapFillCoordinator._seconds_to_duration_str(0) == "1 S"

    def test_negative_seconds(self) -> None:
        assert GapFillCoordinator._seconds_to_duration_str(-100) == "1 S"


# ══════════════════════════════════════════════════════════════════════════════
# endDateTime formatting
# ══════════════════════════════════════════════════════════════════════════════


class TestEndDtFormatting:
    """_format_end_dt produces IBKR-compatible date strings."""

    def test_format(self) -> None:
        dt = datetime(2024, 6, 15, 14, 30, 0, tzinfo=UTC)
        result = GapFillCoordinator._format_end_dt(dt)
        assert result == "20240615 14:30:00 UTC"


# ══════════════════════════════════════════════════════════════════════════════
# Gap-fill blocks until all contracts processed
# ══════════════════════════════════════════════════════════════════════════════


class TestBlocksUntilComplete:
    """fill_gaps returns only after all contracts are attempted (Req 7.8)."""

    def test_result_covers_all_contracts(self) -> None:
        coord, mock_gw, _ = _make_coordinator()
        mock_gw.add_success_response()
        mock_gw.add_success_response()
        mock_gw.add_success_response()

        requests = [
            GapFillRequest(con_id=1, symbol="AAPL", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
            GapFillRequest(con_id=2, symbol="GOOG", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
            GapFillRequest(con_id=3, symbol="MSFT", contract=MagicMock(), last_bar_timestamp=_utc(hour=14, minute=55)),
        ]

        result, recovered = asyncio.run(_run_fill(coord, requests))

        assert result.total_contracts == 3
        assert result.succeeded == 3
        assert result.failed == 0
        assert len(recovered) == 3
