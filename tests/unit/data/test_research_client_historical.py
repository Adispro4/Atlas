"""Unit tests for ResearchClient.fetch_historical_data() -- Task 6.2.

Tests drive EWrapper callbacks (historicalData, historicalDataEnd, error,
connectionClosed) directly from the test thread to simulate what the
ibapi-msg-loop daemon thread would produce in production.  No real TWS
connection is required.

Requirement Trace: Req 3.1-3.10, 6.1-6.6, 9.3-9.6, 10.1-10.3, E8
"""

import threading
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.core.config import IBKRConfig
from src.core.errors import IBKRConnectionError, IBKRError
from src.core.request_ids import RequestIdDispenser
from src.data.research_client import (
    ResearchClient,
    _bar_to_dict,
    _BarDataSignal,
    _classify_error,
    _DisconnectSignal,
    _EndSignal,
    _ErrorSignal,
)


# -- Fixtures ------------------------------------------------------------------


@pytest.fixture
def config() -> IBKRConfig:
    return IBKRConfig(
        host="127.0.0.1",
        port=7497,
        client_id_live=1,
        client_id_paper=2,
        trading_mode="paper",
    )


@pytest.fixture
def dispenser() -> RequestIdDispenser:
    return RequestIdDispenser(start_id=1000)


@pytest.fixture
def connected_client(config: IBKRConfig, dispenser: RequestIdDispenser) -> ResearchClient:
    """Return a ResearchClient whose isConnected() is patched to True."""
    client = ResearchClient(config=config, request_id_dispenser=dispenser)
    # Patch at instance level so only this instance reports connected
    client.isConnected = MagicMock(return_value=True)  # type: ignore[method-assign]
    return client


def _make_bar(
    date: str = "1710518400",  # 2024-03-15 20:00:00 UTC
    open_: float = 172.50,
    high: float = 173.20,
    low: float = 171.80,
    close: float = 172.95,
    volume: Decimal = Decimal("1234567"),
    wap: Decimal = Decimal("172.80"),
    bar_count: int = 5000,
) -> Any:
    """Build a minimal ibapi BarData-like object."""
    bar = SimpleNamespace()
    bar.date = date
    bar.open = open_
    bar.high = high
    bar.low = low
    bar.close = close
    bar.volume = volume
    bar.wap = wap
    bar.barCount = bar_count
    return bar


def _make_contract(symbol: str = "AAPL") -> Any:
    """Build a minimal ibapi Contract-like object."""
    c = SimpleNamespace()
    c.symbol = symbol
    return c


def _push_bars_then_end(
    client: ResearchClient,
    req_id: int,
    bars: list[Any],
    delay_sec: float = 0.01,
) -> None:
    """Simulate the message-loop thread: push bar signals then an end signal."""

    def _worker() -> None:
        import time as _time

        _time.sleep(delay_sec)
        for bar in bars:
            client.historicalData(reqId=req_id, bar=bar)
        client.historicalDataEnd(reqId=req_id, start="", end="")

    threading.Thread(target=_worker, daemon=True).start()


def _push_error(
    client: ResearchClient,
    req_id: int,
    error_code: int,
    error_string: str = "test error",
    delay_sec: float = 0.01,
) -> None:
    """Simulate the message-loop thread pushing an error signal."""

    def _worker() -> None:
        import time as _time

        _time.sleep(delay_sec)
        client.error(
            reqId=req_id,
            errorTime=0,
            errorCode=error_code,
            errorString=error_string,
        )

    threading.Thread(target=_worker, daemon=True).start()


def _push_disconnect(client: ResearchClient, delay_sec: float = 0.01) -> None:
    """Simulate an unexpected socket disconnect."""

    def _worker() -> None:
        import time as _time

        _time.sleep(delay_sec)
        # Bypass the intentional-disconnect guard to simulate a real disconnect
        client._response_queue.put(_DisconnectSignal())

    threading.Thread(target=_worker, daemon=True).start()


# -- _bar_to_dict (Property 4 subset, Req 3.9) --------------------------------


class TestBarToDict:
    def test_converts_epoch_string_to_utc_datetime(self) -> None:
        epoch = 1710518400
        bar = _make_bar(date=str(epoch))
        result = _bar_to_dict(bar)
        expected = datetime.fromtimestamp(epoch, tz=UTC)
        assert result["timestamp"] == expected

    def test_timestamp_is_utc_aware(self) -> None:
        bar = _make_bar(date="1710518400")
        result = _bar_to_dict(bar)
        assert result["timestamp"].tzinfo is UTC

    def test_ohlc_are_floats(self) -> None:
        bar = _make_bar(open_=100.0, high=101.5, low=99.0, close=100.75)
        result = _bar_to_dict(bar)
        assert isinstance(result["open"], float)
        assert isinstance(result["high"], float)
        assert isinstance(result["low"], float)
        assert isinstance(result["close"], float)

    def test_volume_decimal_converted_to_float(self) -> None:
        bar = _make_bar(volume=Decimal("999999"))
        result = _bar_to_dict(bar)
        assert isinstance(result["volume"], float)
        assert result["volume"] == 999999.0

    def test_ohlc_values_preserved(self) -> None:
        bar = _make_bar(open_=172.50, high=173.20, low=171.80, close=172.95)
        result = _bar_to_dict(bar)
        assert result["open"] == 172.50
        assert result["high"] == 173.20
        assert result["low"] == 171.80
        assert result["close"] == 172.95

    def test_canonical_keys_present(self) -> None:
        bar = _make_bar()
        result = _bar_to_dict(bar)
        assert set(result.keys()) == {"timestamp", "open", "high", "low", "close", "volume", "wap", "bar_count"}

    # ------------------------------------------------------------------
    # Daily-bar branch — YYYYMMDD format (8-char date string)
    # ------------------------------------------------------------------

    def test_daily_bar_yyyymmdd_parsed_correctly(self) -> None:
        """bar.date='20240614' must parse to midnight UTC on that date."""
        bar = _make_bar(date="20240614")
        result = _bar_to_dict(bar)
        expected = datetime(2024, 6, 14, 0, 0, 0, tzinfo=UTC)
        assert result["timestamp"] == expected, (
            f"Daily bar date '20240614' should parse to {expected!r}, got {result['timestamp']!r}"
        )

    def test_daily_bar_timestamp_is_utc_aware(self) -> None:
        """Timestamps from YYYYMMDD dates must carry UTC timezone info."""
        bar = _make_bar(date="20240614")
        result = _bar_to_dict(bar)
        assert result["timestamp"].tzinfo is not None, "Daily bar timestamp must be timezone-aware"
        assert result["timestamp"].utcoffset().total_seconds() == 0, "Daily bar timestamp must be UTC"

    def test_daily_bar_midnight_time_components(self) -> None:
        """YYYYMMDD bars must resolve to midnight (00:00:00.000000) UTC."""
        bar = _make_bar(date="20231231")
        result = _bar_to_dict(bar)
        ts = result["timestamp"]
        assert ts.hour == 0 and ts.minute == 0 and ts.second == 0 and ts.microsecond == 0, (
            f"Daily bar must resolve to midnight UTC, got {ts!r}"
        )

    def test_daily_bar_ohlcv_same_as_intraday(self) -> None:
        """OHLCV float conversion must work identically for daily bars."""
        bar = _make_bar(date="20240614", open_=175.0, high=178.5, low=174.2, close=177.3)
        result = _bar_to_dict(bar)
        assert result["open"] == 175.0
        assert result["high"] == 178.5
        assert result["low"] == 174.2
        assert result["close"] == 177.3

    def test_date_format_detection_boundary_8_chars(self) -> None:
        """Exactly 8-character string must trigger the YYYYMMDD branch, not epoch."""
        # A valid 8-digit date string that would be nonsensical as a Unix epoch
        bar = _make_bar(date="20200101")
        result = _bar_to_dict(bar)
        # If epoch branch was wrongly used: datetime.fromtimestamp(20200101, UTC)
        # would give 1970-08-21, not 2020-01-01.
        assert result["timestamp"].year == 2020, "8-char date '20200101' must parse as 2020-01-01, not as Unix epoch"

    def test_intraday_epoch_not_confused_with_daily(self) -> None:
        """A 10-char epoch string must NOT trigger the 8-char YYYYMMDD branch."""
        # 1710518400 = 2024-03-15 20:00:00 UTC (10 digits — intraday)
        bar = _make_bar(date="1710518400")
        result = _bar_to_dict(bar)
        assert result["timestamp"].year == 2024
        assert result["timestamp"].month == 3
        assert result["timestamp"].day == 15


# -- _classify_error (Property 5 subset, Req 6.1) -----------------------------


class TestClassifyError:
    def test_162_is_transient(self) -> None:
        assert _classify_error(162) == "transient"

    def test_321_is_transient(self) -> None:
        assert _classify_error(321) == "transient"

    def test_326_is_fatal(self) -> None:
        assert _classify_error(326) == "fatal"

    def test_354_is_fatal(self) -> None:
        assert _classify_error(354) == "fatal"

    def test_366_is_informational(self) -> None:
        assert _classify_error(366) == "informational"

    def test_2104_is_informational(self) -> None:
        assert _classify_error(2104) == "informational"

    def test_2106_is_informational(self) -> None:
        assert _classify_error(2106) == "informational"

    def test_2158_is_informational(self) -> None:
        assert _classify_error(2158) == "informational"

    def test_unclassified_below_2000_is_fatal(self) -> None:
        assert _classify_error(999) == "fatal"
        assert _classify_error(1) == "fatal"
        assert _classify_error(1999) == "fatal"

    def test_unclassified_at_or_above_2000_is_informational(self) -> None:
        assert _classify_error(2000) == "informational"
        assert _classify_error(9999) == "informational"
        assert _classify_error(3000) == "informational"


# -- Connection guard (Req E8) -------------------------------------------------


class TestFetchHistoricalDataConnectionGuard:
    def test_raises_immediately_when_not_connected(self, config: IBKRConfig, dispenser: RequestIdDispenser) -> None:
        """fetch_historical_data() when not connected must raise IBKRConnectionError instantly."""
        client = ResearchClient(config=config, request_id_dispenser=dispenser)
        # isConnected() returns False by default on a fresh client

        contract = _make_contract()
        with pytest.raises(IBKRConnectionError, match="not connected"):
            client.fetch_historical_data(
                contract=contract,
                end_datetime="20240315 20:00:00 US/Eastern",
                duration_str="1 W",
                bar_size="5 mins",
            )

    def test_no_request_id_allocated_when_not_connected(
        self, config: IBKRConfig, dispenser: RequestIdDispenser
    ) -> None:
        """Request ID must NOT be allocated if the connection guard fires."""
        client = ResearchClient(config=config, request_id_dispenser=dispenser)
        first_id_before = dispenser.current  # -1 (nothing allocated yet in fresh dispenser)

        with pytest.raises(IBKRConnectionError):
            client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="",
                duration_str="1 W",
                bar_size="1 day",
            )

        # Dispenser must not have advanced
        assert dispenser.current == first_id_before


# -- Full happy-path flow (Req 3.1-3.4) ----------------------------------------


class TestFetchHistoricalDataSuccess:
    def test_returns_list_of_canonical_dicts(self, connected_client: ResearchClient) -> None:
        """Full flow: bars collected and returned as canonical dicts."""
        bar1 = _make_bar(date="1710518400", open_=172.50, high=173.20, low=171.80, close=172.95)
        bar2 = _make_bar(date="1710518700", open_=172.95, high=174.00, low=172.50, close=173.80)

        with patch.object(connected_client, "reqHistoricalData") as mock_req:
            # Simulate the message loop: after reqHistoricalData is called,
            # push bars and end onto the queue.
            def _side_effect(**kwargs: Any) -> None:
                req_id = kwargs["reqId"]
                _push_bars_then_end(connected_client, req_id, [bar1, bar2])

            mock_req.side_effect = _side_effect

            result = connected_client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="20240315 20:00:00 US/Eastern",
                duration_str="1 W",
                bar_size="5 mins",
            )

        assert len(result) == 2
        assert result[0]["timestamp"] == datetime.fromtimestamp(1710518400, tz=UTC)
        assert result[0]["open"] == 172.50
        assert result[0]["volume"] == 1234567.0
        assert result[1]["open"] == 172.95

    def test_uses_format_date_2_and_correct_params(self, connected_client: ResearchClient) -> None:
        """reqHistoricalData must be called with formatDate=2, keepUpToDate=False, chartOptions=[]."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_bars_then_end(connected_client, kwargs["reqId"], [])

            mock_req.side_effect = _side_effect

            connected_client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="20240315 20:00:00 US/Eastern",
                duration_str="1 W",
                bar_size="5 mins",
                what_to_show="TRADES",
                use_rth=1,
            )

        _, kwargs = mock_req.call_args
        assert kwargs["formatDate"] == 2
        assert kwargs["keepUpToDate"] is False
        assert kwargs["chartOptions"] == []
        assert kwargs["whatToShow"] == "TRADES"
        assert kwargs["useRTH"] == 1

    def test_allocates_req_id_from_dispenser(
        self, connected_client: ResearchClient, dispenser: RequestIdDispenser
    ) -> None:
        """fetch_historical_data must allocate a req ID from the dispenser (Req 3.1)."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_bars_then_end(connected_client, kwargs["reqId"], [])

            mock_req.side_effect = _side_effect
            connected_client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="",
                duration_str="1 M",
                bar_size="1 day",
            )

        req_id_used = mock_req.call_args[1]["reqId"]
        assert req_id_used >= 1000  # respects start_id

    def test_req_id_removed_from_tracking_after_success(self, connected_client: ResearchClient) -> None:
        """Active req ID must be removed from tracking after historicalDataEnd (Req 3.10)."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_bars_then_end(connected_client, kwargs["reqId"], [])

            mock_req.side_effect = _side_effect
            connected_client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="",
                duration_str="1 M",
                bar_size="1 day",
            )

        assert len(connected_client._active_req_ids) == 0

    def test_empty_bar_list_returned_when_no_bars(self, connected_client: ResearchClient) -> None:
        """If historicalDataEnd fires with no bars, return empty list (not raise)."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_bars_then_end(connected_client, kwargs["reqId"], bars=[])

            mock_req.side_effect = _side_effect
            result = connected_client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="",
                duration_str="1 D",
                bar_size="1 hour",
            )

        assert result == []


# -- Error 366: no data (Req 3.8) ---------------------------------------------


class TestFetchHistoricalDataError366:
    def test_error_366_returns_empty_list(self, connected_client: ResearchClient) -> None:
        """Error 366 (no data for period) must return [] without raising."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_error(connected_client, kwargs["reqId"], error_code=366)

            mock_req.side_effect = _side_effect
            result = connected_client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="20200101 00:00:00 UTC",
                duration_str="1 D",
                bar_size="1 hour",
            )

        assert result == []

    def test_error_366_req_id_removed_from_tracking(self, connected_client: ResearchClient) -> None:
        """Req ID must be removed from tracking after error 366 (Req 3.10)."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_error(connected_client, kwargs["reqId"], error_code=366)

            mock_req.side_effect = _side_effect
            connected_client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="",
                duration_str="1 D",
                bar_size="1 day",
            )

        assert len(connected_client._active_req_ids) == 0


# -- Fatal error 354 (Req 3.7, 6.3) ------------------------------------------


class TestFetchHistoricalDataFatalError:
    def test_error_354_raises_ibkr_error_immediately(self, connected_client: ResearchClient) -> None:
        """Error 354 (not subscribed) must raise IBKRError with severity='fatal', no retry."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_error(connected_client, kwargs["reqId"], error_code=354)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_historical_data(
                    contract=_make_contract(),
                    end_datetime="",
                    duration_str="1 W",
                    bar_size="5 mins",
                )

        assert exc_info.value.severity == "fatal"
        assert exc_info.value.error_code == 354
        # reqHistoricalData called exactly once (no retry)
        assert mock_req.call_count == 1

    def test_error_354_surfaces_ibkr_code_in_message(self, connected_client: ResearchClient) -> None:
        """The error message must include the raw IBKR error code."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_error(
                    connected_client,
                    kwargs["reqId"],
                    error_code=354,
                    error_string="Market data farm connection is broken",
                )

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_historical_data(
                    contract=_make_contract(), end_datetime="", duration_str="1 W", bar_size="5 mins"
                )

        assert "354" in exc_info.value.message

    def test_fatal_req_id_removed_from_tracking(self, connected_client: ResearchClient) -> None:
        """Req ID must be removed from tracking after fatal error (Req 3.10)."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_error(connected_client, kwargs["reqId"], error_code=354)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError):
                connected_client.fetch_historical_data(
                    contract=_make_contract(), end_datetime="", duration_str="1 W", bar_size="5 mins"
                )

        assert len(connected_client._active_req_ids) == 0


# -- Transient error 162 retry logic (Req 3.6, 6.1-code-162) ------------------


class TestFetchHistoricalDataRetry162:
    def test_error_162_retries_exactly_once_on_first_failure(self, connected_client: ResearchClient) -> None:
        """Error 162 must trigger exactly 1 retry (2 total attempts)."""
        call_count: list[int] = [0]

        with (
            patch.object(connected_client, "reqHistoricalData") as mock_req,
            patch("src.data.research_client.time.sleep") as mock_sleep,
        ):

            def _side_effect(**kwargs: Any) -> None:
                call_count[0] += 1
                req_id = kwargs["reqId"]
                if call_count[0] == 1:
                    # First attempt: error 162
                    _push_error(connected_client, req_id, error_code=162)
                else:
                    # Second attempt: success
                    _push_bars_then_end(connected_client, req_id, [_make_bar()])

            mock_req.side_effect = _side_effect
            result = connected_client.fetch_historical_data(
                contract=_make_contract(), end_datetime="", duration_str="1 W", bar_size="5 mins"
            )

        assert call_count[0] == 2
        assert len(result) == 1
        # Must have included a 60s backoff sleep (worker threads use 0.01s delays internally)
        backoff_calls = [c for c in mock_sleep.call_args_list if c[0][0] == 60.0]
        assert len(backoff_calls) == 1

    def test_error_162_raises_after_retry_exhausted(self, connected_client: ResearchClient) -> None:
        """Error 162 on both attempts must raise IBKRError(transient) after retry exhaustion."""
        call_count: list[int] = [0]

        with (
            patch.object(connected_client, "reqHistoricalData") as mock_req,
            patch("src.data.research_client.time.sleep"),
        ):

            def _side_effect(**kwargs: Any) -> None:
                call_count[0] += 1
                _push_error(connected_client, kwargs["reqId"], error_code=162)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_historical_data(
                    contract=_make_contract(), end_datetime="", duration_str="1 W", bar_size="5 mins"
                )

        assert exc_info.value.severity == "transient"
        assert exc_info.value.error_code == 162
        assert call_count[0] == 2  # max 2 attempts for error 162

    def test_error_162_for_data_that_is_not_offered_is_not_retried(self, connected_client: ResearchClient) -> None:
        """IBKR has no daily bars of options and answers with 162. Waiting a minute changes nothing."""
        text = (
            "Historical Market Data Service error message:No data of type EODChart is available "
            "for the exchange 'BEST' and the security type 'Option' and '1 m' and '1 day'"
        )
        with (
            patch.object(connected_client, "reqHistoricalData") as request,
            patch("src.data.research_client.time.sleep") as sleep,
        ):
            request.side_effect = lambda **kwargs: _push_error(connected_client, kwargs["reqId"], 162, text)
            with pytest.raises(IBKRError) as error:
                connected_client.fetch_historical_data(
                    contract=_make_contract(), end_datetime="", duration_str="1 M", bar_size="1 day"
                )

        assert (error.value.error_code, error.value.severity) == (162, "fatal")
        assert request.call_count == 1
        assert all(call.args[0] < 1 for call in sleep.call_args_list)  # the helper above sleeps 0.01 s

    def test_error_162_partial_data_discarded_before_retry(self, connected_client: ResearchClient) -> None:
        """Bars collected before a transient error must be discarded on retry (Req 6.6)."""
        call_count: list[int] = [0]

        with (
            patch.object(connected_client, "reqHistoricalData") as mock_req,
            patch("src.data.research_client.time.sleep"),
        ):

            def _side_effect(**kwargs: Any) -> None:
                call_count[0] += 1
                req_id = kwargs["reqId"]
                if call_count[0] == 1:
                    # Push one bar then error — partial data
                    connected_client.historicalData(reqId=req_id, bar=_make_bar(date="1710518400"))
                    _push_error(connected_client, req_id, error_code=162, delay_sec=0.02)
                else:
                    # Clean retry: two bars then end
                    _push_bars_then_end(
                        connected_client,
                        req_id,
                        [_make_bar(date="1710518700"), _make_bar(date="1710519000")],
                    )

            mock_req.side_effect = _side_effect
            result = connected_client.fetch_historical_data(
                contract=_make_contract(), end_datetime="", duration_str="1 W", bar_size="5 mins"
            )

        # The stale bar from attempt 1 must not appear in the result
        assert len(result) == 2
        timestamps = [r["timestamp"] for r in result]
        assert datetime(2024, 3, 15, 20, 0, 0, tzinfo=UTC) not in timestamps

    def test_error_162_backoff_is_60_seconds(self, connected_client: ResearchClient) -> None:
        """Backoff for error 162 must be exactly 60 seconds."""
        with (
            patch.object(connected_client, "reqHistoricalData") as mock_req,
            patch("src.data.research_client.time.sleep") as mock_sleep,
        ):

            def _side_effect(**kwargs: Any) -> None:
                _push_error(connected_client, kwargs["reqId"], error_code=162)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError):
                connected_client.fetch_historical_data(
                    contract=_make_contract(), end_datetime="", duration_str="1 W", bar_size="5 mins"
                )

        # Must have included a 60s backoff call (worker threads use 0.01s delays internally)
        backoff_calls = [c for c in mock_sleep.call_args_list if c[0][0] == 60.0]
        assert len(backoff_calls) == 1


# -- Transient error 321 retry logic (Req 3.6, 6.1-code-321) ------------------


class TestFetchHistoricalDataRetry321:
    def test_error_321_retries_up_to_3_times(self, connected_client: ResearchClient) -> None:
        """Error 321 must allow up to 3 retries (4 total attempts) before raising."""
        call_count: list[int] = [0]

        with (
            patch.object(connected_client, "reqHistoricalData") as mock_req,
            patch("src.data.research_client.time.sleep"),
        ):

            def _side_effect(**kwargs: Any) -> None:
                call_count[0] += 1
                _push_error(connected_client, kwargs["reqId"], error_code=321)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError) as exc_info:
                connected_client.fetch_historical_data(
                    contract=_make_contract(), end_datetime="", duration_str="1 W", bar_size="5 mins"
                )

        assert exc_info.value.severity == "transient"
        assert exc_info.value.error_code == 321
        assert call_count[0] == 4  # 1 initial + 3 retries

    def test_error_321_succeeds_on_third_retry(self, connected_client: ResearchClient) -> None:
        """Error 321 followed by success on attempt 3 must return bars."""
        call_count: list[int] = [0]

        with (
            patch.object(connected_client, "reqHistoricalData") as mock_req,
            patch("src.data.research_client.time.sleep"),
        ):

            def _side_effect(**kwargs: Any) -> None:
                call_count[0] += 1
                req_id = kwargs["reqId"]
                if call_count[0] < 3:
                    _push_error(connected_client, req_id, error_code=321)
                else:
                    _push_bars_then_end(connected_client, req_id, [_make_bar()])

            mock_req.side_effect = _side_effect
            result = connected_client.fetch_historical_data(
                contract=_make_contract(), end_datetime="", duration_str="1 W", bar_size="5 mins"
            )

        assert call_count[0] == 3
        assert len(result) == 1

    def test_error_321_backoff_is_30_seconds(self, connected_client: ResearchClient) -> None:
        """Backoff for error 321 must be exactly 30 seconds."""
        with (
            patch.object(connected_client, "reqHistoricalData") as mock_req,
            patch("src.data.research_client.time.sleep") as mock_sleep,
        ):

            def _side_effect(**kwargs: Any) -> None:
                _push_error(connected_client, kwargs["reqId"], error_code=321)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRError):
                connected_client.fetch_historical_data(
                    contract=_make_contract(), end_datetime="", duration_str="1 W", bar_size="5 mins"
                )

        for call_args in mock_sleep.call_args_list:
            # Filter out the 0.01s worker thread delays; only check real backoff calls
            if call_args[0][0] != 0.01:
                assert call_args[0][0] == 30.0


# -- Timeout (Req 3.5, NFR-1) -------------------------------------------------


class TestFetchHistoricalDataTimeout:
    def test_timeout_raises_ibkr_connection_error(self, connected_client: ResearchClient) -> None:
        """If no historicalDataEnd arrives within 60s, raise IBKRConnectionError."""
        with (
            patch.object(connected_client, "reqHistoricalData"),
            patch("src.data.research_client._HIST_REQUEST_TIMEOUT_SEC", 0.05),
            pytest.raises(IBKRConnectionError, match="timed out"),
        ):
            # Nothing pushed to the queue -- simulate a hanging TWS.
            # _HIST_REQUEST_TIMEOUT_SEC patched to 0.05s to keep the test fast.
            connected_client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="",
                duration_str="1 W",
                bar_size="5 mins",
            )

    def test_timeout_req_id_removed_from_tracking(self, connected_client: ResearchClient) -> None:
        """Req ID must be removed from tracking after timeout (Req 3.10)."""
        with (
            patch.object(connected_client, "reqHistoricalData"),
            patch("src.data.research_client._HIST_REQUEST_TIMEOUT_SEC", 0.05),
            pytest.raises(IBKRConnectionError),
        ):
            connected_client.fetch_historical_data(
                contract=_make_contract(),
                end_datetime="",
                duration_str="1 W",
                bar_size="5 mins",
            )

        assert len(connected_client._active_req_ids) == 0


# -- Mid-request disconnect (Req 6.5, E3) -------------------------------------


class TestFetchHistoricalDataDisconnect:
    def test_disconnect_signal_raises_ibkr_connection_error(self, connected_client: ResearchClient) -> None:
        """A _DisconnectSignal mid-request must raise IBKRConnectionError."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_disconnect(connected_client)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRConnectionError, match="disconnected"):
                connected_client.fetch_historical_data(
                    contract=_make_contract(),
                    end_datetime="",
                    duration_str="1 W",
                    bar_size="5 mins",
                )

    def test_disconnect_req_id_removed_from_tracking(self, connected_client: ResearchClient) -> None:
        """Req ID must be removed from tracking after disconnect (Req 3.10)."""
        with patch.object(connected_client, "reqHistoricalData") as mock_req:

            def _side_effect(**kwargs: Any) -> None:
                _push_disconnect(connected_client)

            mock_req.side_effect = _side_effect

            with pytest.raises(IBKRConnectionError):
                connected_client.fetch_historical_data(
                    contract=_make_contract(),
                    end_datetime="",
                    duration_str="1 W",
                    bar_size="5 mins",
                )

        assert len(connected_client._active_req_ids) == 0


# -- Error signal routing via error() callback (Req 6.4, 10.1) ----------------


class TestErrorCallbackRouting:
    def test_error_for_active_req_id_pushed_to_queue(self, connected_client: ResearchClient) -> None:
        """error() with an active req ID must push _ErrorSignal to the queue."""
        req_id = connected_client._dispenser.next()
        connected_client._active_req_ids.add(req_id)

        connected_client.error(
            reqId=req_id,
            errorTime=0,
            errorCode=162,
            errorString="pacing violation",
        )

        signal = connected_client._response_queue.get_nowait()
        assert isinstance(signal, _ErrorSignal)
        assert signal.req_id == req_id
        assert signal.error_code == 162
        assert signal.error_string == "pacing violation"

    def test_error_for_minus_one_not_pushed_to_queue(self, connected_client: ResearchClient) -> None:
        """error() with reqId=-1 must log only, never push to queue (Req E12)."""
        connected_client.error(
            reqId=-1,
            errorTime=0,
            errorCode=2104,
            errorString="Market data farm connected",
        )

        assert connected_client._response_queue.empty()

    def test_error_for_unknown_req_id_not_pushed(self, connected_client: ResearchClient) -> None:
        """error() for an unknown / already-completed req ID must not push to queue."""
        connected_client.error(
            reqId=99999,  # not in _active_req_ids
            errorTime=0,
            errorCode=354,
            errorString="Not subscribed",
        )

        assert connected_client._response_queue.empty()

    def test_historical_data_callback_pushes_bar_signal(self, connected_client: ResearchClient) -> None:
        """historicalData() must push a _BarDataSignal for active req ID."""
        req_id = connected_client._dispenser.next()
        connected_client._active_req_ids.add(req_id)

        connected_client.historicalData(reqId=req_id, bar=_make_bar())

        signal = connected_client._response_queue.get_nowait()
        assert isinstance(signal, _BarDataSignal)
        assert signal.req_id == req_id
        assert "timestamp" in signal.bar
        assert "close" in signal.bar

    def test_historical_data_end_callback_pushes_end_signal(self, connected_client: ResearchClient) -> None:
        """historicalDataEnd() must push a _EndSignal for active req ID."""
        req_id = connected_client._dispenser.next()
        connected_client._active_req_ids.add(req_id)

        connected_client.historicalDataEnd(reqId=req_id, start="", end="")

        signal = connected_client._response_queue.get_nowait()
        assert isinstance(signal, _EndSignal)
        assert signal.req_id == req_id

    def test_historical_data_ignored_for_inactive_req_id(self, connected_client: ResearchClient) -> None:
        """historicalData() for an inactive req ID must not push to queue."""
        connected_client.historicalData(reqId=99999, bar=_make_bar())
        assert connected_client._response_queue.empty()
